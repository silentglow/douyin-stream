from __future__ import annotations

"""原生 httpx 流式下载器：.part → 校验 → 原子改名，取消直达 stream，字节进度节流回调。"""

import asyncio
import contextlib
import inspect
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from media_tools.download.native.gateway import TaskCancelledError, _raise_if_cancelled, _sleep_cancel_aware
from media_tools.logger import get_logger

logger = get_logger("native.stream")

MIN_VIDEO_BYTES = 10240
_BYTES_CALLBACK = Callable[[int, int | None], Awaitable[None] | None]


@dataclass
class StreamItemResult:
    aweme_id: str
    success: bool = False
    local_path: str = ""
    bytes_done: int = 0
    bytes_total: int | None = None
    error_type: str = ""
    error_msg: str = ""
    attempts: int = 0


class _StreamFailure(Exception):
    def __init__(self, error_type: str, message: str, bytes_done: int = 0, bytes_total: int | None = None) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.bytes_done = bytes_done
        self.bytes_total = bytes_total


def build_video_filename(aweme_id: str, title: str, clean_title_fn: Callable[[str], str]) -> str:
    """生成以 aweme_id 开头的安全文件名。

    _extract_aweme_id_from_filename 用 ``re.search(r"\\d{15,}", stem)`` 提取首个 15+ 位数字，
    因此必须把 aweme_id 放在文件名最前面，避免标题中的长数字串被误识别为作品 ID。
    """
    raw_clean = clean_title_fn(str(title or "")) if title else ""
    clean = str(raw_clean or "").strip()
    for ch in '/\\:*?"<>|\r\n\t':
        clean = clean.replace(ch, "_")
    clean = clean.strip(" .")
    if len(clean) > 40:
        clean = clean[:40].rstrip(" .")
    safe_id = "".join(c for c in str(aweme_id) if c.isalnum() or c in ("-", "_")) or "aweme"
    return f"{safe_id}_{clean}.mp4" if clean else f"{safe_id}.mp4"


def is_probably_valid_mp4(path: Path, min_bytes: int = MIN_VIDEO_BYTES) -> bool:
    try:
        if not path.exists() or path.stat().st_size < min_bytes:
            return False
        with open(path, "rb") as f:
            header = f.read(12)
        return len(header) >= 12 and header[4:8] == b"ftyp"
    except OSError:
        return False


async def _emit_bytes(cb: _BYTES_CALLBACK | None, done: int, total: int | None) -> None:
    if cb is None:
        return
    res = cb(done, total)
    if inspect.isawaitable(res):
        await res


async def download_item_stream(
    client: httpx.AsyncClient,
    *,
    aweme_id: str,
    title: str,
    candidate_urls: list[str],
    target_dir: Path,
    filename: str,
    clean_title_fn: Callable[[str], str],
    task_id: str | None = None,
    max_attempts: int = 3,
    min_video_bytes: int = MIN_VIDEO_BYTES,
    connect_timeout: float = 10.0,
    read_timeout: float = 30.0,
    retry_backoff: float = 0.5,
    progress_interval: float = 0.25,
    on_bytes: _BYTES_CALLBACK | None = None,
    on_attempt: Callable[[int, int, int | None], Awaitable[None] | None] | None = None,
) -> StreamItemResult:
    """下载单个作品到 ``target_dir/filename``，返回结果（取消抛 TaskCancelledError / CancelledError）。

    - 每次尝试写 ``target_dir/{aweme_id}.part``，失败/取消在同步 finally 中清理；
    - 校验通过后在同一同步块内完成 ``os.replace``，不含 await 插入点；
    - 按 URL 顺序 failover（每次 attempt 轮换起点），耗尽重试后返回 success=False。
    """
    del clean_title_fn  # 文件名已由调用方用 build_video_filename 生成，此处保留参数仅为调用兼容
    target_dir.mkdir(parents=True, exist_ok=True)
    final_path = target_dir / filename
    part_path = target_dir / f"{aweme_id}.part"

    urls = [u for u in candidate_urls if isinstance(u, str) and u.startswith("http")]
    timeout_cfg = httpx.Timeout(connect=connect_timeout, read=read_timeout, write=30.0, pool=10.0)
    attempts_limit = max(1, int(max_attempts or 1))

    if not urls:
        return StreamItemResult(
            aweme_id=aweme_id,
            success=False,
            error_type="no_play_url",
            error_msg="未找到可用播放地址",
        )

    last_error_type = "download_error"
    last_error_msg = "下载失败"
    last_done = 0
    last_total: int | None = None

    for attempt in range(1, attempts_limit + 1):
        _raise_if_cancelled(task_id)
        n = len(urls)
        offset = (attempt - 1) % n
        ordered = urls[offset:] + urls[:offset]

        for url in ordered:
            _raise_if_cancelled(task_id)
            try:
                done, total = await _attempt_one_url(
                    client,
                    url=url,
                    aweme_id=aweme_id,
                    part_path=part_path,
                    final_path=final_path,
                    timeout_cfg=timeout_cfg,
                    min_video_bytes=min_video_bytes,
                    progress_interval=progress_interval,
                    on_bytes=on_bytes,
                    task_id=task_id,
                    attempt=attempt,
                    on_attempt=on_attempt,
                )
                return StreamItemResult(
                    aweme_id=aweme_id,
                    success=True,
                    local_path=str(final_path),
                    bytes_done=done,
                    bytes_total=total if total and total > 0 else done,
                    attempts=attempt,
                )
            except (asyncio.CancelledError, TaskCancelledError):
                # 取消绝不重试，交由上层统一走取消终态
                raise
            except _StreamFailure as e:
                last_error_type = e.error_type
                last_error_msg = str(e)
                last_done = e.bytes_done
                last_total = e.bytes_total
                logger.debug("native 下载失败 attempt=%s aweme=%s err=%s", attempt, aweme_id, last_error_msg)
            except httpx.TimeoutException as e:
                last_error_type = "timeout"
                last_error_msg = f"下载超时: {e or type(e).__name__}"
            except httpx.RemoteProtocolError as e:
                last_error_type = "incomplete"
                last_error_msg = f"连接中断（疑似断流）: {e or type(e).__name__}"
            except httpx.TransportError as e:
                last_error_type = "network"
                last_error_msg = f"网络传输错误: {e or type(e).__name__}"
            except OSError as e:
                last_error_type = "io_error"
                last_error_msg = f"写盘错误: {e}"

        # 本轮所有候选 URL 都失败：进入下一 attempt 前做可取消退避
        if attempt < attempts_limit and retry_backoff > 0:
            await _sleep_cancel_aware(retry_backoff * attempt, task_id)

    return StreamItemResult(
        aweme_id=aweme_id,
        success=False,
        bytes_done=last_done,
        bytes_total=last_total,
        error_type=last_error_type,
        error_msg=last_error_msg,
        attempts=attempts_limit,
    )


async def _attempt_one_url(
    client: httpx.AsyncClient,
    *,
    url: str,
    aweme_id: str,
    part_path: Path,
    final_path: Path,
    timeout_cfg: httpx.Timeout,
    min_video_bytes: int,
    progress_interval: float,
    on_bytes: _BYTES_CALLBACK | None,
    task_id: str | None,
    attempt: int,
    on_attempt: Callable[[int, int, int | None], Awaitable[None] | None] | None = None,
) -> tuple[int, int | None]:
    # 清理上次残留 .part（不续传，每次完整重下保证一致性）
    part_path.unlink(missing_ok=True)
    done = 0
    total: int | None = None
    completed_ok = False

    try:
        async with client.stream(
            "GET",
            url,
            headers={"Referer": "https://www.douyin.com/", "Accept": "*/*"},
            timeout=timeout_cfg,
            follow_redirects=True,
        ) as resp:
            if resp.status_code not in (200, 206):
                raise _StreamFailure("http_status", f"HTTP {resp.status_code}")

            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ctype in ("text/html", "application/xhtml+xml", "application/json", "text/plain"):
                raise _StreamFailure("html_response", f"返回非媒体内容类型: {ctype}")

            raw_len = resp.headers.get("content-length")
            if raw_len:
                try:
                    parsed_len = int(raw_len)
                    if parsed_len > 0:
                        total = parsed_len
                except ValueError:
                    pass

            if on_attempt is not None:
                r = on_attempt(attempt, done, total)
                if inspect.isawaitable(r):
                    await r
            await _emit_bytes(on_bytes, 0, total)

            header = bytearray()
            last_emit = time.monotonic()
            _raise_if_cancelled(task_id)
            with open(part_path, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    _raise_if_cancelled(task_id)
                    if not chunk:
                        continue
                    if len(header) < 32:
                        header.extend(chunk[: 32 - len(header)])
                        _validate_magic(bytes(header))
                    f.write(chunk)
                    done += len(chunk)

                    now = time.monotonic()
                    if progress_interval <= 0 or (now - last_emit) >= progress_interval:
                        _raise_if_cancelled(task_id)
                        await _emit_bytes(on_bytes, done, total)
                        last_emit = time.monotonic()

            _raise_if_cancelled(task_id)
            if total is not None and done != total:
                raise _StreamFailure("incomplete", f"字节数不完整：收到 {done}，预期 {total}", done, total)
            if done < min_video_bytes:
                raise _StreamFailure("too_small", f"文件过小（{done} 字节 < {min_video_bytes}）", done, total)

            with open(part_path, "rb") as vf:
                disk_head = vf.read(12)
            if len(disk_head) < 12 or disk_head[4:8] != b"ftyp":
                raise _StreamFailure("invalid_mp4", "文件头不是合法 MP4（缺少 ftyp box）", done, total)

            _raise_if_cancelled(task_id)
            # 原子改名：同目录 os.replace 为原子系统调用，从 replace 到函数返回之间无任何 await，
            # 因此 task.cancel() 不可能插在“文件已落盘”与“返回成功”之间造成悬空残片。
            os.replace(part_path, final_path)
            completed_ok = True
            return done, total
    finally:
        if not completed_ok:
            with contextlib.suppress(OSError):
                part_path.unlink(missing_ok=True)


def _validate_magic(header: bytes) -> None:
    stripped = header.lstrip()
    if b"<html" in header.lower() or stripped.startswith(b"<!doctype") or stripped.startswith(b"<"):
        raise _StreamFailure("html_response", "响应内容为 HTML 页面而非视频")
    if len(header) >= 12 and header[4:8] != b"ftyp":
        raise _StreamFailure("invalid_mp4", "流起始字节不含 MP4 ftyp 标识")
