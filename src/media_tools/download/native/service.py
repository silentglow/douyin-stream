from __future__ import annotations

"""自研原生 async 下载编排层。

职责：
- 在主事件循环原生执行：元数据网关翻页 → 本地/DB 去重 → httpx 流式落盘 → media_assets/video_metadata 入库 → 落盘核对；
- 单博主并发单飞互斥（同一博主的并发任务串行执行，后来者重新扫盘合并结果）；
- 字节级真实进度节流上报（task_ledger_enabled 开/关均对齐）；
- 取消直达 stream：取消后绝不写资产表、不移动文件、不推进水位，统一向上抛 asyncio.CancelledError。
"""

import asyncio
import contextlib
import inspect
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from media_tools.core.task_progress import Stage
from media_tools.douyin.core.cancel_registry import (
    add_download_error,
    init_download_progress,
    set_current_video,
    set_total_count,
    update_stage,
    update_video_progress,
)
from media_tools.douyin.core.cancel_registry import (
    increment_downloaded as cr_increment_downloaded,
)
from media_tools.douyin.core.cancel_registry import (
    increment_skipped as cr_increment_skipped,
)
from media_tools.douyin.core.file_ops import _clean_video_title, _update_last_fetch_time
from media_tools.download.native.gateway import (
    DouyinMetadataGateway,
    NativeAweme,
    TaskCancelledError,
    safe_resolve_headers,
)
from media_tools.download.native.singleflight import (
    creator_singleflight,
    is_task_stopped,
)
from media_tools.download.native.stream import (
    MIN_VIDEO_BYTES,
    download_item_stream,
    is_probably_valid_mp4,
)
from media_tools.logger import get_logger
from media_tools.scheduler import ledger as task_ledger
from media_tools.store.db import resolve_safe_path

logger = get_logger("native.service")

ProgressCallback = Callable[..., Awaitable[None] | None]


@dataclass
class _DownloadContext:
    task_id: str | None
    downloads_path: Path
    progress_start: float
    progress_end: float
    progress_callback: ProgressCallback | None
    task_type: str = "download"
    http_client: httpx.AsyncClient | None = None
    max_attempts: int = 3
    retry_backoff: float = 0.5
    progress_interval: float = 0.25
    min_video_bytes: int = MIN_VIDEO_BYTES
    read_timeout: float = 30.0
    connect_timeout: float = 10.0
    ledger_on: bool = False
    list_complete: bool = True
    last_progress: float = 0.0
    last_report_ts: float = 0.0
    file_rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    ordered_keys: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.last_progress = self.progress_start

    def map_progress(self, fraction: float) -> float:
        frac = max(0.0, min(1.0, float(fraction)))
        value = self.progress_start + (self.progress_end - self.progress_start) * frac
        return round(max(self.progress_start, min(self.progress_end, value)), 4)


def _safe_component(text: str, fallback: str) -> str:
    clean = str(text or "").strip()
    for ch in '/\\:*?"<>|\r\n\t':
        clean = clean.replace(ch, "_")
    clean = clean.strip(" .")
    return clean[:60] if clean else fallback


def _lookup_creator_in_db(sec_user_id: str) -> tuple[str, str]:
    """按 sec_user_id 精确查 creators 表（绝不回退到别的博主）。"""
    if not sec_user_id:
        return "", ""
    try:
        from media_tools.store.db import open_db_connection

        conn = open_db_connection()
        try:
            row = conn.execute(
                "SELECT uid, nickname FROM creators WHERE sec_user_id = ? LIMIT 1",
                (sec_user_id,),
            ).fetchone()
            if not row:
                return "", ""
            uid = row["uid"] if isinstance(row, sqlite3.Row) else row[0]
            nickname = row["nickname"] if isinstance(row, sqlite3.Row) else row[1]
            return str(uid or ""), str(nickname or "")
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as e:
        logger.debug("查询 creators 失败: %s", e)
        return "", ""


def _resolve_downloads_path() -> Path:
    from media_tools.douyin.core.config_mgr import get_config

    return Path(get_config().get_download_path())


def _build_default_client(connect_timeout: float, read_timeout: float) -> httpx.AsyncClient:
    """构建带浏览器 UA / Referer（及可用 Cookie）的共享 httpx.AsyncClient。

    元数据签名 UA 与请求 UA 必须一致（ABogus/XBogus 均把 UA 纳入签名），因此 gateway 与 stream
    共用这一个 client 的 headers。
    """
    headers: dict[str, str] = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.douyin.com/",
        "Accept": "*/*",
    }
    cookie_value = ""
    try:
        from media_tools.douyin.core.f2_helper import get_f2_kwargs

        kwargs = get_f2_kwargs() or {}
        for k, v in (kwargs.get("headers") or {}).items():
            if k and v:
                headers[str(k)] = str(v)
        headers.setdefault("Referer", "https://www.douyin.com/")
        cookie_value = str(kwargs.get("cookie") or "")
    except Exception as exc:  # noqa: BLE001 - 读取 F2 配置失败时用默认 UA 兜底
        logger.debug("读取 F2 kwargs 失败，使用默认请求头: %s", exc)
    if cookie_value:
        cookie_header = "Cookie"
        headers[cookie_header] = cookie_value
    return httpx.AsyncClient(
        headers=headers,
        timeout=httpx.Timeout(connect=connect_timeout, read=read_timeout, write=30.0, pool=10.0),
        follow_redirects=True,
    )


def _make_gateway(
    client: httpx.AsyncClient,
    *,
    page_interval: float = 1.0,
    page_size: int = 20,
    api_base_url: str | None = None,
) -> DouyinMetadataGateway:
    import os

    ua = client.headers.get("User-Agent") or ""
    hdrs = {k: v for k, v in client.headers.items() if k.lower() != "cookie"}
    hdrs["User-Agent"] = ua
    effective_base = api_base_url or (os.environ.get("MEDIA_TOOLS_NATIVE_API_BASE_URL") or "").strip() or None
    return DouyinMetadataGateway(
        kwargs={"headers": hdrs},
        client=client,
        api_base_url=effective_base,
        page_interval=page_interval,
        page_size=page_size,
    )


def _drop_seed_url_item(task_id: str | None, url: str, ctx: _DownloadContext) -> None:
    """主页展开为真实 aweme_id 列表后，清掉创建任务时以整条 URL 预置的占位行，避免孤儿 pending 行。"""
    if not ctx.ledger_on or not task_id or not url:
        return
    try:
        with task_ledger.ledger_conn() as conn:
            cur = conn.execute(
                "DELETE FROM task_items WHERE task_id = ? AND aweme_id = ? AND status = ?",
                (task_id, url, task_ledger.ITEM_PENDING),
            )
            if cur.rowcount:
                task_ledger.bump_revision_in_conn(conn, task_id)
                row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
                if row is not None:
                    items = task_ledger._load_items_map_in_conn(conn, [task_id]).get(task_id, [])
                    serialized = task_ledger.serialize_task(dict(row), items)
                    conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (serialized["payload"], task_id))
    except sqlite3.Error as e:
        logger.warning("清理预置 URL 占位条目失败 task_id=%s: %s", task_id, e)


def _rekey_item(task_id: str | None, old_key: str, new_key: str, ctx: _DownloadContext) -> None:
    if not ctx.ledger_on or not task_id:
        return
    task_ledger.rekey_item_sync(task_id, old_key, new_key)


async def _report_progress(
    ctx: _DownloadContext,
    fraction: float,
    msg: str,
    *,
    ledger_stage: str = "downloading",
    ledger_entries: list[dict[str, Any]] | None = None,
    list_complete: bool | None = None,
    force: bool = False,
) -> None:
    """统一进度上报：先检查取消，再按节流规则写账本/广播。

    ledger ON：直接 ``upsert_items_sync``（单事务写条目+进度+bump revision）+ 当前 loop ``broadcast_serialized``，
    保证 WS 与 REST 同源同 revision，不经过额外线程跳转。
    ledger OFF：走 ``ops.update_task_progress``（内部做状态保护与 WS 广播），pipeline_progress 携带
    ``native=True``、真实 ``download`` 计数与 ``files`` 行，同时附带 ``subtasks`` 兜底。
    """
    if is_task_stopped(ctx.task_id):
        raise TaskCancelledError(f"任务 {ctx.task_id} 已停止")

    value = ctx.map_progress(fraction)
    value = max(value, ctx.last_progress)
    now = time.monotonic()
    interval_s = max(0.2, float(ctx.progress_interval or 0.25))
    if not force and value < ctx.progress_end and (now - ctx.last_report_ts) < interval_s:
        return
    ctx.last_progress = value
    ctx.last_report_ts = now

    if task_id := ctx.task_id:
        # 内存态进度表（供旧轮询/诊断读取，不写 DB）
        try:
            if ledger_stage in ("fetching", "created"):
                update_stage(task_id, Stage.FETCHING)
            elif ledger_stage == "downloading":
                update_stage(task_id, Stage.DOWNLOADING)
            elif ledger_stage == "auditing":
                update_stage(task_id, Stage.AUDITING)
            elif ledger_stage == "completed":
                update_stage(task_id, Stage.COMPLETED)
        except (KeyError, RuntimeError):
            pass

    if ctx.ledger_on and ctx.task_id:
        snap = task_ledger.upsert_items_sync(
            ctx.task_id,
            ledger_entries or [],
            progress=value,
            msg=msg,
            stage=ledger_stage,
            list_complete=ctx.list_complete if list_complete is None else list_complete,
        )
        if snap is not None:
            await task_ledger.broadcast_serialized(snap)
        return

    # ledger OFF 或无账本 task_id：通过 update_task_progress 推进度与实时文件行
    all_rows = [ctx.file_rows[k] for k in ctx.ordered_keys if k in ctx.file_rows]
    files = all_rows[:100]
    subtasks = [
        {k: v for k, v in row.items() if k in ("title", "status", "stage", "error", "error_type", "video_path")}
        for row in files
        if row.get("status") != task_ledger.ITEM_PENDING
    ]
    done_count = sum(1 for r in all_rows if r.get("status") in (task_ledger.ITEM_COMPLETED, task_ledger.ITEM_SKIPPED))
    running_key = next(
        (k for k in ctx.ordered_keys if ctx.file_rows[k].get("status") == task_ledger.ITEM_RUNNING),
        None,
    )
    running = ctx.file_rows[running_key] if running_key is not None else None
    total_count = len(all_rows)
    dl_block: dict[str, Any] = {
        "done": done_count,
        "total": total_count or 1,
        "current_title": (running or {}).get("title", "") if running else "",
        "current_index": (ctx.ordered_keys.index(running_key) + 1) if running_key is not None else done_count,
    }
    if running:
        if running.get("current_progress") is not None:
            dl_block["current_video_progress"] = running["current_progress"]
            dl_block["current_progress"] = running["current_progress"]
        if running.get("bytes_total"):
            dl_block["bytes_done"] = running.get("bytes_done", 0)
            dl_block["bytes_total"] = running["bytes_total"]

    pipeline_progress: dict[str, Any] = {
        "native": True,
        "stage": ledger_stage,
        "download": dl_block,
        "files": files,
    }
    stage_for_progress = "download" if ledger_stage in ("fetching", "downloading", "auditing") else ledger_stage

    if ctx.task_id:
        from media_tools.scheduler.ops import update_task_progress

        await update_task_progress(
            ctx.task_id,
            value,
            msg,
            ctx.task_type,
            subtasks=subtasks or None,
            stage=stage_for_progress,
            pipeline_progress=pipeline_progress,
        )
    elif ctx.progress_callback is not None:
        await _invoke_callback(ctx.progress_callback, value, msg, stage_for_progress, pipeline_progress)


async def _invoke_callback(cb: ProgressCallback, *args: Any) -> None:
    for n in (len(args), 4, 3, 2):
        try:
            res = cb(*args[:n])
        except TypeError:
            continue
        if inspect.isawaitable(res):
            await res
        return


def _set_file_row(
    ctx: _DownloadContext,
    key: str,
    *,
    title: str,
    status: str,
    stage: str = "",
    error: str = "",
    error_type: str = "",
    local_path: str = "",
    bytes_done: int | None = None,
    bytes_total: int | None = None,
    current_progress: int | None = None,
) -> None:
    if key not in ctx.file_rows:
        ctx.ordered_keys.append(key)
    row: dict[str, Any] = {"title": title or key, "status": status}
    if stage:
        row["stage"] = stage
    if error:
        row["error"] = error
    if error_type:
        row["error_type"] = error_type
    if local_path:
        row["video_path"] = local_path
    if bytes_done is not None:
        row["bytes_done"] = bytes_done
    if bytes_total is not None:
        row["bytes_total"] = bytes_total
    if current_progress is not None:
        row["current_progress"] = current_progress
    ctx.file_rows[key] = row


def _upsert_metadata_on_landed(aweme: NativeAweme, nickname: str, final_path: Path) -> None:
    """仅为已落盘核实的文件写 video_metadata，并立即回填 local_filename/file_size。

    不调用 legacy ``INSERT OR REPLACE``（它会把已有 local_filename 清成 NULL），
    改用 ``ON CONFLICT(aweme_id) DO UPDATE`` 精确保留/更新 local_filename。
    """
    from datetime import datetime

    from media_tools.store.db import open_db_connection

    raw = aweme.raw or {}
    stats = raw.get("statistics") or {}
    author = raw.get("author") or {}
    uid = str(author.get("uid") or raw.get("uid") or "")
    nick = str(author.get("nickname") or nickname or "")
    now_ts = int(datetime.now().timestamp())
    size_bytes = final_path.stat().st_size if final_path.exists() else 0

    conn = open_db_connection()
    try:
        conn.execute(
            """INSERT INTO video_metadata
               (aweme_id, uid, nickname, desc, create_time, duration,
                digg_count, comment_count, collect_count, share_count, play_count,
                local_filename, file_size, fetch_time)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(aweme_id) DO UPDATE SET
                 uid = excluded.uid,
                 nickname = excluded.nickname,
                 desc = excluded.desc,
                 create_time = excluded.create_time,
                 duration = excluded.duration,
                 digg_count = excluded.digg_count,
                 comment_count = excluded.comment_count,
                 collect_count = excluded.collect_count,
                 share_count = excluded.share_count,
                 play_count = excluded.play_count,
                 local_filename = excluded.local_filename,
                 file_size = excluded.file_size,
                 fetch_time = excluded.fetch_time""",
            (
                aweme.aweme_id,
                uid,
                nick,
                str(raw.get("desc") or aweme.desc or ""),
                int(aweme.create_time or raw.get("create_time") or 0),
                int(aweme.duration_ms or 0),
                int(stats.get("digg_count") or 0),
                int(stats.get("comment_count") or 0),
                int(stats.get("collect_count") or 0),
                int(stats.get("share_count") or 0),
                int(stats.get("play_count") or 0),
                final_path.name,
                size_bytes,
                now_ts,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _record_asset_on_landed(aweme: NativeAweme, uid: str, nickname: str, folder_name: str, final_path: Path) -> None:
    from media_tools.assets.service import MediaAssetService

    rel_path = f"{folder_name}/{final_path.name}"
    MediaAssetService.mark_downloaded(
        asset_id=aweme.aweme_id,
        creator_uid=uid,
        title=aweme.desc or aweme.aweme_id,
        video_path=rel_path,
        source_platform="douyin",
        source_url=f"https://www.douyin.com/video/{aweme.aweme_id}",
        folder_path=folder_name,
        duration=int(aweme.duration_ms / 1000) if aweme.duration_ms else None,
        video_status="downloaded",
    )
    _upsert_metadata_on_landed(aweme, nickname, final_path)


def _build_folder(downloads_path: Path, nickname: str, uid: str, sec_user_id: str, fallback_name: str = "") -> tuple[str, Path]:
    for candidate in (nickname, uid, sec_user_id, fallback_name, "douyin_native"):
        folder = _safe_component(candidate, "")
        if not folder:
            continue
        p = resolve_safe_path(downloads_path, folder)
        if p is not None:
            p.mkdir(parents=True, exist_ok=True)
            return folder, p
    fallback = downloads_path / "douyin_native"
    fallback.mkdir(parents=True, exist_ok=True)
    return "douyin_native", fallback


def _find_existing_file(target_dir: Path, aweme_id: str) -> Path | None:
    direct = target_dir / f"{aweme_id}.mp4"
    if direct.exists():
        return direct
    for p in target_dir.glob(f"{aweme_id}_*.mp4"):
        if p.is_file():
            return p
    # 兼容历史 F2 命名（文件名中包含 aweme_id）
    for p in target_dir.glob("*.mp4"):
        if aweme_id in p.stem:
            return p
    return None


def _find_local_file_in_dir(target_dir: Path, aweme_id: str, min_bytes: int = MIN_VIDEO_BYTES) -> Path | None:
    found = _find_existing_file(target_dir, aweme_id)
    if found is not None and is_probably_valid_mp4(found, min_bytes):
        return found
    return None


async def _download_single_item(
    ctx: _DownloadContext,
    client: httpx.AsyncClient,
    aweme: NativeAweme,
    *,
    uid: str,
    nickname: str,
    folder_name: str,
    target_dir: Path,
    done_before: int,
    total_items: int,
) -> tuple[str, str]:
    """下载并核对单个作品。返回 (status, path_or_error)，status ∈ completed/failed。

    取消（含 task.cancel 与协作取消事件）直接抛 CancelledError / TaskCancelledError，绝不吞掉。
    """
    from media_tools.platform.douyin import _lookup_ledger_downloaded_path

    aid = aweme.aweme_id
    title = aweme.desc or aid
    _set_file_row(ctx, aid, title=title, status=task_ledger.ITEM_RUNNING, stage="下载中 0%", bytes_done=0)
    if ctx.task_id:
        set_current_video(ctx.task_id, title)
        update_video_progress(ctx.task_id, 0.0)

    fraction0 = done_before / max(1, total_items)
    await _report_progress(
        ctx,
        fraction0,
        f"正在下载 {title[:30]}（{done_before + 1}/{total_items}）",
        ledger_stage="downloading",
        ledger_entries=[
            {
                "aweme_id": aid,
                "title": title,
                "status": task_ledger.ITEM_RUNNING,
                "stage": "downloading",
                "bytes_done": 0,
                "bytes_total": None,
                "attempts_delta": 1,
            }
        ],
        force=True,
    )

    filename = _build_filename(aid, title)

    async def on_bytes(done_bytes: int, total_bytes: int | None) -> None:
        if is_task_stopped(ctx.task_id):
            raise TaskCancelledError(f"任务 {ctx.task_id} 已停止")
        pct = min(100, int(done_bytes * 100 / total_bytes)) if total_bytes and total_bytes > 0 else None
        stage_text = f"下载中 {pct}%" if pct is not None else _format_bytes_stage(done_bytes)
        _set_file_row(
            ctx,
            aid,
            title=title,
            status=task_ledger.ITEM_RUNNING,
            stage=stage_text,
            bytes_done=done_bytes,
            bytes_total=total_bytes,
            current_progress=pct,
        )
        if ctx.task_id:
            update_video_progress(ctx.task_id, float(pct if pct is not None else 0))
        overall_frac = (done_before + (pct / 100.0 if pct is not None else 0.0)) / max(1, total_items)
        ledger_stage_entries = None
        if ctx.ledger_on:
            ledger_stage_entries = [
                {
                    "aweme_id": aid,
                    "title": title,
                    "status": task_ledger.ITEM_RUNNING,
                    "stage": "downloading",
                    "bytes_done": done_bytes,
                    "bytes_total": total_bytes,
                }
            ]
        await _report_progress(
            ctx,
            overall_frac,
            f"下载中 {title[:24]} {stage_text.replace('下载中 ', '')}",
            ledger_stage="downloading",
            ledger_entries=ledger_stage_entries,
            force=(done_bytes == 0),
        )

    res = await download_item_stream(
        client,
        aweme_id=aid,
        title=title,
        candidate_urls=aweme.play_urls,
        target_dir=target_dir,
        filename=filename,
        clean_title_fn=_clean_video_title,
        task_id=ctx.task_id,
        max_attempts=ctx.max_attempts,
        min_video_bytes=ctx.min_video_bytes,
        connect_timeout=ctx.connect_timeout,
        read_timeout=ctx.read_timeout,
        retry_backoff=ctx.retry_backoff,
        progress_interval=ctx.progress_interval,
        on_bytes=on_bytes,
    )
    # 落盘成功后、写任何 DB 之前再次检查取消：取消后绝不写资产/水位/DB，也不再动文件
    # （os.replace 到返回间无 await；已原子落盘的完整文件下次同步会被本地去重识别）。
    if is_task_stopped(ctx.task_id):
        raise TaskCancelledError(f"任务 {ctx.task_id} 已停止")

    attempts_used = max(1, int(res.attempts or 1))

    if res.success and res.local_path:
        final_p = Path(res.local_path)
        _record_asset_on_landed(aweme, uid, nickname, folder_name, final_p)
        landed = _lookup_ledger_downloaded_path(aid, ctx.downloads_path)
        if is_task_stopped(ctx.task_id):
            raise TaskCancelledError(f"任务 {ctx.task_id} 已停止")
        if landed:
            total_bytes = res.bytes_total or res.bytes_done
            _set_file_row(
                ctx,
                aid,
                title=title,
                status=task_ledger.ITEM_COMPLETED,
                stage="已完成",
                local_path=landed,
                bytes_done=total_bytes,
                bytes_total=total_bytes,
                current_progress=100,
            )
            if ctx.task_id:
                cr_increment_downloaded(ctx.task_id, title)
            ledger_entries = None
            if ctx.ledger_on:
                ledger_entries = [
                    {
                        "aweme_id": aid,
                        "title": title,
                        "status": task_ledger.ITEM_COMPLETED,
                        "stage": "completed",
                        "local_path": landed,
                        "clear_error": True,
                        "bytes_done": total_bytes,
                        "bytes_total": total_bytes,
                        "attempts_delta": attempts_used - 1,
                    }
                ]
            await _report_progress(
                ctx,
                (done_before + 1) / max(1, total_items),
                f"已完成 {title[:24]}",
                ledger_stage="downloading",
                ledger_entries=ledger_entries,
                force=True,
            )
            return "completed", landed

        # 文件在磁盘但 DB 未核对到：不删文件（避免“取消后再动文件”歧义），如实记失败，下次同步会补登
        err_msg = "下载声明完成但未在 media_assets 核对到落盘文件"
        return await _mark_item_failed(
            ctx, aid, title, "silent_fail", err_msg, done_before, total_items, attempts=attempts_used
        )

    return await _mark_item_failed(
        ctx,
        aid,
        title,
        res.error_type or "download_error",
        res.error_msg or "下载失败",
        done_before,
        total_items,
        attempts=attempts_used,
    )


def _build_filename(aweme_id: str, title: str) -> str:
    from media_tools.download.native.stream import build_video_filename

    return build_video_filename(aweme_id, title, _clean_video_title)


def _format_bytes_stage(done_bytes: int) -> str:
    mb = done_bytes / (1024 * 1024)
    return f"下载中 {mb:.1f}MB" if mb >= 1 else f"下载中 {done_bytes}B"


async def _mark_item_failed(
    ctx: _DownloadContext,
    aid: str,
    title: str,
    error_type: str,
    err_msg: str,
    done_before: int,
    total_items: int,
    attempts: int = 1,
) -> tuple[str, str]:
    if ctx.task_id:
        with contextlib.suppress(KeyError, RuntimeError):
            add_download_error(ctx.task_id, title, err_msg)
    _set_file_row(ctx, aid, title=title, status=task_ledger.ITEM_FAILED, stage=err_msg[:60], error=err_msg, error_type=error_type)
    await _report_progress(
        ctx,
        (done_before + 1) / max(1, total_items),
        f"下载失败：{title[:20]}（{err_msg[:30]}）",
        ledger_stage="downloading",
        ledger_entries=[
            {
                "aweme_id": aid,
                "title": title,
                "status": task_ledger.ITEM_FAILED,
                "stage": "failed",
                "error_type": error_type,
                "error_msg": err_msg,
                "attempts_delta": max(0, int(attempts or 1) - 1),
            }
        ],
        force=True,
    )
    return "failed", err_msg


async def _emit_outer_progress(
    ctx: _DownloadContext,
    fraction: float,
    msg: str,
    stage_label: str,
) -> None:
    """仅更新 task_queue 进度与阶段（不碰 task_items），用于阶段切换消息（如准备转写）。"""
    if is_task_stopped(ctx.task_id):
        raise TaskCancelledError(f"任务 {ctx.task_id} 已停止")
    value = max(ctx.last_progress, ctx.map_progress(fraction))
    ctx.last_progress = value
    ctx.last_report_ts = time.monotonic()
    if ctx.ledger_on and ctx.task_id:
        snap = task_ledger.upsert_items_sync(ctx.task_id, [], progress=value, msg=msg, stage=stage_label)
        if snap is not None:
            await task_ledger.broadcast_serialized(snap)
    elif ctx.task_id:
        from media_tools.scheduler.ops import update_task_progress

        all_rows = [ctx.file_rows[k] for k in ctx.ordered_keys if k in ctx.file_rows]
        files = all_rows[:100]
        dl_done = sum(1 for r in all_rows if r.get("status") in (task_ledger.ITEM_COMPLETED, task_ledger.ITEM_SKIPPED))
        pp: dict[str, Any] = {
            "native": True,
            "stage": stage_label,
            "download": {"done": dl_done, "total": len(all_rows) or 1},
            "files": files,
        }
        await update_task_progress(
            ctx.task_id,
            value,
            msg,
            ctx.task_type,
            stage="download" if stage_label != "transcribing" else "transcribe",
            pipeline_progress=pp,
        )


async def native_download_user(
    target: str,
    *,
    max_counts: int | None = None,
    skip_existing: bool = True,
    interval: str | None = None,
    existing_source: str = "file+db",
    task_id: str | None = None,
    on_progress: ProgressCallback | None = None,
    progress_start: float = 0.05,
    progress_end: float = 0.68,
    task_type: str = "download",
    gateway: DouyinMetadataGateway | None = None,
    http_client: httpx.AsyncClient | None = None,
    page_interval: float = 1.0,
    page_size: int = 20,
    max_attempts: int = 3,
    retry_backoff: float = 0.5,
    progress_interval: float = 0.25,
    min_video_bytes: int = MIN_VIDEO_BYTES,
    read_timeout: float = 30.0,
    connect_timeout: float = 10.0,
    expected_url_for_rekey: str | None = None,
    api_base_url: str | None = None,
    advance_watermark: bool = True,
) -> dict[str, Any]:
    """原生下载博主主页作品（直落 ``downloads_path/<nickname>/``，不做跨目录搬运）。

    取消语义：任何取消/暂停/删除信号（含 task.cancel()）最终都以 ``asyncio.CancelledError`` 抛出，
    取消抛出前绝不写 media_assets、不移动文件、不推进水位。
    """
    ledger_on = bool(task_id) and task_ledger.is_ledger_enabled()
    ctx = _DownloadContext(
        task_id=task_id,
        downloads_path=_resolve_downloads_path(),
        progress_start=progress_start,
        progress_end=progress_end,
        progress_callback=on_progress,
        task_type=task_type,
        http_client=http_client,
        max_attempts=max_attempts,
        retry_backoff=retry_backoff,
        progress_interval=progress_interval,
        min_video_bytes=min_video_bytes,
        read_timeout=read_timeout,
        connect_timeout=connect_timeout,
        ledger_on=ledger_on,
    )

    own_client = http_client is None
    client = http_client or _build_default_client(connect_timeout, read_timeout)
    gw = gateway or _make_gateway(client, page_interval=page_interval, page_size=page_size, api_base_url=api_base_url)
    if gw._client is None:
        gw._client = client

    try:

        # 1. 锁外解析 sec_user_id（仅做轻量 URL 解析/重定向，不做列表抓取与落盘）
        sec_user_id = await gw.resolve_sec_user_id(target, task_id=task_id)
        if not sec_user_id:
            raise RuntimeError(f"无法从链接解析 sec_user_id: {target}")

        lock_key = f"sec:{sec_user_id}"

        async def _on_queued() -> None:
            await _emit_outer_progress(ctx, 0.0, "同一博主已有任务在执行，排队等待中...", "fetching")

        async with creator_singleflight(lock_key, task_id=task_id, on_queued=_on_queued):
            _raise_if_stopped_local(task_id)
            # 拿到锁后重新检查取消与本地状态，确保后到的排队任务合并先到任务的结果
            ctx.last_progress = ctx.progress_start
            if task_id:
                init_download_progress(task_id, total=max_counts or 0, stage=Stage.FETCHING)
                update_stage(task_id, Stage.FETCHING)

            # 预置 URL 行清理由主页展开后的真实 aweme_id 行替代（致命拉取失败时保留并标记失败）
            seed_url = expected_url_for_rekey or target

            await _emit_outer_progress(ctx, 0.0, "正在获取视频列表...", "fetching")
            if ledger_on and task_id:
                snap = task_ledger.upsert_items_sync(
                    task_id, [], progress=ctx.progress_start, msg="正在获取视频列表...", stage="fetching", list_complete=False
                )
                if snap is not None:
                    await task_ledger.broadcast_serialized(snap)

            # 博主资料（best-effort，失败不阻断列表拉取）
            profile: dict[str, Any] = {}
            try:
                profile = await gw.fetch_user_profile(sec_user_id, task_id=task_id) or {}
            except TaskCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - profile 失败可用首页 author / DB 兜底
                logger.debug("获取博主资料失败（继续拉取列表）: %s", exc)

            _raise_if_stopped_local(task_id)

            fetch_res = await gw.fetch_user_post_pages(
                sec_user_id,
                interval=interval,
                max_counts=max_counts,
                task_id=task_id,
            )
            _raise_if_stopped_local(task_id)

            db_uid, db_nick = _lookup_creator_in_db(sec_user_id)
            uid = str(
                (profile.get("uid") if profile else "")
                or fetch_res.uid
                or db_uid
                or ""
            )
            nickname = str(
                (profile.get("nickname") if profile else "")
                or fetch_res.nickname
                or db_nick
                or ""
            )
            expected_aweme_count = 0
            if profile:
                try:
                    expected_aweme_count = int(profile.get("aweme_count") or 0)
                except (TypeError, ValueError):
                    expected_aweme_count = 0

            fallback_id = uid or sec_user_id[:12]
            folder_name, target_dir = _build_folder(ctx.downloads_path, nickname, uid, sec_user_id, fallback_id)

            fetch_error = fetch_res.fetch_error
            incomplete_fetch_error = ""
            if not fetch_error and not fetch_res.hit_max_counts and interval is None and expected_aweme_count > 0:
                from media_tools.platform.douyin import _detect_incomplete_creator_fetch

                incomplete_fetch_error = _detect_incomplete_creator_fetch(
                    expected_aweme_count=expected_aweme_count,
                    fetched_aweme_count=fetch_res.raw_item_count,
                    max_counts=max_counts,
                )

            items = fetch_res.items
            total_discovered = len(items)
            if task_id:
                set_total_count(task_id, total_discovered)

            if fetch_error and total_discovered == 0:
                if task_id:
                    with contextlib.suppress(KeyError, RuntimeError):
                        add_download_error(task_id, nickname or fallback_id, fetch_error)
                    update_stage(task_id, Stage.FAILED)
                _set_file_row(ctx, seed_url, title=nickname or fallback_id, status=task_ledger.ITEM_FAILED, error=fetch_error)
                await _report_progress(
                    ctx,
                    1.0,
                    f"获取视频列表失败：{fetch_error[:40]}",
                    ledger_stage="failed",
                    ledger_entries=[
                        {
                            "aweme_id": seed_url,
                            "title": nickname or fallback_id,
                            "status": task_ledger.ITEM_FAILED,
                            "stage": "failed",
                            "error_type": "fetch_error",
                            "error_msg": fetch_error,
                        }
                    ],
                    list_complete=False,
                    force=True,
                )
                return {
                    "success": False,
                    "error": fetch_error,
                    "fetch_error": fetch_error,
                    "uid": uid,
                    "nickname": nickname,
                    "folder_name": folder_name,
                    "new_files": [],
                    "skipped_files": [],
                    "failed_count": 0,
                    "discovered_count": 0,
                }

            _drop_seed_url_item(task_id, seed_url, ctx)

            # 本地已有/DB 已下载判定（在锁内、列表拿到后统一做）
            from media_tools.platform.douyin import _load_db_downloaded_aweme_ids

            db_ids: set[str] = set()
            if skip_existing and existing_source != "file" and uid:
                db_ids = _load_db_downloaded_aweme_ids(uid)

            initial_entries: list[dict[str, Any]] = []
            to_download: list[NativeAweme] = []
            skipped_files: list[str] = []
            for aw in items:
                aid = aw.aweme_id
                title = aw.desc or aid
                existing_local: Path | None = None
                if skip_existing:
                    existing_local = _find_local_file_in_dir(target_dir, aid, min_video_bytes)
                    if existing_local is None and aid in db_ids:
                        _set_file_row(ctx, aid, title=title, status=task_ledger.ITEM_SKIPPED, stage="本地已有，跳过")
                        skipped_files.append(aid)
                        if task_id:
                            cr_increment_skipped(task_id, title)
                        initial_entries.append(
                            {
                                "aweme_id": aid,
                                "title": title,
                                "status": task_ledger.ITEM_SKIPPED,
                                "stage": "downloading",
                                "clear_error": True,
                                "reset_local_path": True,
                            }
                        )
                        continue
                    if existing_local is not None:
                        _set_file_row(
                            ctx,
                            aid,
                            title=title,
                            status=task_ledger.ITEM_SKIPPED,
                            stage="本地已有，跳过",
                            local_path=str(existing_local),
                        )
                        skipped_files.append(str(existing_local))
                        if task_id:
                            cr_increment_skipped(task_id, title)
                        initial_entries.append(
                            {
                                "aweme_id": aid,
                                "title": title,
                                "status": task_ledger.ITEM_SKIPPED,
                                "stage": "downloading",
                                "local_path": str(existing_local),
                                "clear_error": True,
                            }
                        )
                        continue
                    # 检查同名/同 ID 损坏文件：清理后重下（仅限目标目录内该 aweme_id 的文件）
                    for bad in list(target_dir.glob(f"{aid}*.mp4")):
                        if not is_probably_valid_mp4(bad, min_video_bytes):
                            with contextlib.suppress(OSError):
                                bad.unlink(missing_ok=True)
                to_download.append(aw)
                _set_file_row(ctx, aid, title=title, status=task_ledger.ITEM_PENDING, stage="等待下载")
                initial_entries.append(
                    {
                        "aweme_id": aid,
                        "title": title,
                        "status": task_ledger.ITEM_PENDING,
                        "stage": "created",
                    }
                )

            # 阶段切到 downloading，标记列表已完整（或带明确错误说明）
            stage_msg = f"已发现 {total_discovered} 个作品（跳过 {len(skipped_files)} 个已有），开始下载 {len(to_download)} 个"
            if fetch_error:
                stage_msg = f"列表翻页中途异常（已获取 {total_discovered} 个）：{fetch_error[:40]}"
            ledger_init_stage = "downloading"
            ctx.list_complete = bool(fetch_res.list_complete and not fetch_error and not incomplete_fetch_error)
            if ctx.ledger_on and task_id:
                snap = task_ledger.upsert_items_sync(
                    task_id,
                    initial_entries,
                    progress=ctx.progress_start,
                    msg=stage_msg,
                    stage=ledger_init_stage,
                    list_complete=ctx.list_complete,
                )
                if snap is not None:
                    await task_ledger.broadcast_serialized(snap)
            else:
                await _report_progress(ctx, 0.0, stage_msg, ledger_stage="downloading", force=True)

            new_files: list[str] = []
            failed_count = 0
            failed_errors: list[str] = []
            work_total = max(1, len(to_download))

            for idx, aw in enumerate(to_download):
                _raise_if_stopped_local(task_id)
                status, info_str = await _download_single_item(
                    ctx,
                    client,
                    aw,
                    uid=uid,
                    nickname=nickname,
                    folder_name=folder_name,
                    target_dir=target_dir,
                    done_before=idx,
                    total_items=work_total,
                )
                if status == "completed":
                    new_files.append(info_str)
                else:
                    failed_count += 1
                    failed_errors.append(f"{aw.aweme_id}: {info_str}")

            _raise_if_stopped_local(task_id)

            # 下载收尾：取消时绝不推水位；水位推进要求列表完整且 0 失败。
            # 与 legacy 对齐：只要列表抓取成功且不是“声称下载了但 0 落盘”的假成功，
            # 部分 item 失败时 success 仍为 True、error 为空，failed_count/partial 由 worker 折算 PARTIAL_FAILED。
            list_error = fetch_error or incomplete_fetch_error or ""
            silent_fail_error = ""
            if failed_count > 0 and not list_error and not new_files and not skipped_files:
                silent_fail_error = f"全部 {failed_count} 个作品均下载失败（首个错误：{failed_errors[0] if failed_errors else ''}）"
            final_error = list_error or silent_fail_error

            can_advance_watermark = (
                not is_task_stopped(task_id)
                and not list_error
                and failed_count == 0
                and fetch_res.list_complete
            )
            if can_advance_watermark and advance_watermark and uid:
                _update_last_fetch_time(uid, nickname or folder_name)

            if task_id:
                update_stage(task_id, Stage.COMPLETED if not final_error else Stage.FAILED)

            await _emit_outer_progress(
                ctx,
                1.0,
                (
                    f"下载完成：新增 {len(new_files)} 个，跳过 {len(skipped_files)} 个"
                    + (f"，失败 {failed_count} 个" if failed_count else "")
                )
                if not final_error
                else f"下载结束（存在问题）：{final_error[:40]}",
                "auditing" if not final_error else "downloading",
            )

            return {
                "success": not final_error,
                "error": final_error,
                "partial": failed_count > 0 and bool(new_files or skipped_files),
                "fetch_error": list_error,
                "uid": uid,
                "nickname": nickname,
                "folder_name": folder_name,
                "new_files": new_files,
                "skipped_files": skipped_files,
                "failed_count": failed_count,
                "failed_files": failed_errors,
                "discovered_count": total_discovered,
                "list_complete": ctx.list_complete,
                "cancelled": False,
            }
    except (asyncio.CancelledError, TaskCancelledError):
        # 取消后：不写资产、不移动文件、不推水位、不写 task_items（终态由 cancel 端点/BaseWorker 收口），
        # 只更新内存阶段为 CANCELLED 并向上抛原生 CancelledError。
        if task_id:
            with contextlib.suppress(Exception):
                update_stage(task_id, Stage.CANCELLED)
        raise asyncio.CancelledError
    finally:
        if own_client:
            await client.aclose()


def _raise_if_stopped_local(task_id: str | None) -> None:
    if is_task_stopped(task_id):
        raise TaskCancelledError(f"任务 {task_id} 已停止")


async def native_download_aweme(
    url: str,
    *,
    task_id: str | None = None,
    on_progress: ProgressCallback | None = None,
    progress_start: float = 0.05,
    progress_end: float = 0.68,
    task_type: str = "download",
    skip_existing: bool = True,
    gateway: DouyinMetadataGateway | None = None,
    http_client: httpx.AsyncClient | None = None,
    max_attempts: int = 3,
    retry_backoff: float = 0.5,
    progress_interval: float = 0.25,
    min_video_bytes: int = MIN_VIDEO_BYTES,
    read_timeout: float = 30.0,
    connect_timeout: float = 10.0,
    api_base_url: str | None = None,
    expected_url_for_rekey: str | None = None,
) -> dict[str, Any]:
    """原生下载单个抖音视频（/video/xxx 或 /note/xxx）。

    与 ``aweme_recover_worker`` 契约兼容：取消时直接抛 ``asyncio.CancelledError``（绝不返回 success=False）。
    """
    ledger_on = bool(task_id) and task_ledger.is_ledger_enabled()
    ctx = _DownloadContext(
        task_id=task_id,
        downloads_path=_resolve_downloads_path(),
        progress_start=progress_start,
        progress_end=progress_end,
        progress_callback=on_progress,
        task_type=task_type,
        max_attempts=max_attempts,
        retry_backoff=retry_backoff,
        progress_interval=progress_interval,
        min_video_bytes=min_video_bytes,
        read_timeout=read_timeout,
        connect_timeout=connect_timeout,
        ledger_on=ledger_on,
    )

    own_client = http_client is None
    client = http_client or _build_default_client(connect_timeout, read_timeout)
    gw = gateway or _make_gateway(client, api_base_url=api_base_url)
    if gw._client is None:
        gw._client = client
    seed_key = (expected_url_for_rekey or url).strip() or url

    try:

        aweme_id = await gw.resolve_aweme_id(url, task_id=task_id)
        if not aweme_id:
            if seed_key != url:
                _drop_seed_url_item(task_id, url, ctx)
            if ctx.ledger_on and task_id:
                snap = task_ledger.upsert_items_sync(
                    task_id,
                    [
                        {
                            "aweme_id": seed_key,
                            "title": url,
                            "status": task_ledger.ITEM_FAILED,
                            "stage": "failed",
                            "error_type": "resolve_error",
                            "error_msg": "无法解析作品 ID",
                        }
                    ],
                    progress=ctx.map_progress(1.0),
                    msg="无法解析作品 ID",
                    stage="downloading",
                    list_complete=True,
                )
                if snap is not None:
                    await task_ledger.broadcast_serialized(snap)
            return {"success": False, "error": f"无法从链接解析作品 ID: {url}", "uid": "", "nickname": "", "aweme_id": "", "new_files": []}

        _rekey_item(task_id, seed_key, aweme_id, ctx)
        if task_id:
            init_download_progress(task_id, total=1, stage=Stage.FETCHING)
            set_total_count(task_id, 1)

        _raise_if_stopped_local(task_id)
        try:
            raw_detail = await gw.fetch_aweme_detail(aweme_id, task_id=task_id)
        except TaskCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 详情抓取失败按 item 失败记账并返回失败
            _raise_if_stopped_local(task_id)
            await _report_progress(
                ctx,
                1.0,
                f"获取视频详情失败：{exc}",
                ledger_stage="downloading",
                ledger_entries=[
                    {
                        "aweme_id": aweme_id,
                        "title": aweme_id,
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "failed",
                        "error_type": "fetch_error",
                        "error_msg": f"获取视频详情失败: {exc}",
                    }
                ],
                list_complete=True,
                force=True,
            )
            return {
                "success": False,
                "error": f"获取视频详情失败: {exc}",
                "uid": "",
                "nickname": "",
                "aweme_id": aweme_id,
                "new_files": [],
            }

        if not raw_detail:
            await _report_progress(
                ctx,
                1.0,
                "获取视频详情为空",
                ledger_stage="downloading",
                ledger_entries=[
                    {
                        "aweme_id": aweme_id,
                        "title": aweme_id,
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "failed",
                        "error_type": "fetch_error",
                        "error_msg": "视频不存在或已被删除",
                    }
                ],
                list_complete=True,
                force=True,
            )
            return {
                "success": False,
                "error": "视频不存在或已被删除",
                "uid": "",
                "nickname": "",
                "aweme_id": aweme_id,
                "new_files": [],
            }

        from media_tools.download.native.gateway import is_supported_public_video, normalize_aweme

        if not is_supported_public_video(raw_detail):
            raw_detail = {**raw_detail, "aweme_type": 0}
        aw = normalize_aweme(raw_detail)
        author = raw_detail.get("author") or {}
        uid = str(author.get("uid") or raw_detail.get("uid") or "")
        nickname = str(author.get("nickname") or raw_detail.get("nickname") or "")
        sec_uid = str(author.get("sec_uid") or author.get("sec_user_id") or "")
        lock_key = f"sec:{sec_uid}" if sec_uid else f"aweme:{aweme_id}"

        async with creator_singleflight(lock_key, task_id=task_id):
            _raise_if_stopped_local(task_id)
            folder_name, target_dir = _build_folder(ctx.downloads_path, nickname, uid, sec_uid, aweme_id)
            if skip_existing:
                existing = _find_local_file_in_dir(target_dir, aweme_id, min_video_bytes)
                if existing is not None:
                    _record_asset_on_landed(aw, uid, nickname, folder_name, existing)
                    # 单作品下载不推博主 last_fetch_time（否则增量同步会漏掉该作品之前的未下载作品）
                    _set_file_row(
                        ctx,
                        aweme_id,
                        title=aw.desc or aweme_id,
                        status=task_ledger.ITEM_SKIPPED,
                        stage="本地已有，跳过",
                        local_path=str(existing),
                    )
                    if task_id:
                        cr_increment_skipped(task_id, aw.desc or aweme_id)
                    await _report_progress(
                        ctx,
                        1.0,
                        "本地已有该作品，跳过下载",
                        ledger_stage="downloading",
                        ledger_entries=[
                            {
                                "aweme_id": aweme_id,
                                "title": aw.desc or aweme_id,
                                "status": task_ledger.ITEM_SKIPPED,
                                "stage": "downloading",
                                "local_path": str(existing),
                                "clear_error": True,
                            }
                        ],
                        list_complete=True,
                        force=True,
                    )
                    return {
                        "success": True,
                        "uid": uid,
                        "nickname": nickname,
                        "aweme_id": aweme_id,
                        "new_files": [],
                        "skipped_files": [str(existing)],
                    }

            status, info_str = await _download_single_item(
                ctx,
                client,
                aw,
                uid=uid,
                nickname=nickname,
                folder_name=folder_name,
                target_dir=target_dir,
                done_before=0,
                total_items=1,
            )
            if is_task_stopped(task_id):
                raise TaskCancelledError(f"任务 {task_id} 已停止")
            if status == "completed":
                if task_id:
                    update_stage(task_id, Stage.COMPLETED)
                return {
                    "success": True,
                    "uid": uid,
                    "nickname": nickname,
                    "aweme_id": aweme_id,
                    "new_files": [info_str],
                }

            if task_id:
                update_stage(task_id, Stage.FAILED)
            return {
                "success": False,
                "error": info_str,
                "uid": uid,
                "nickname": nickname,
                "aweme_id": aweme_id,
                "new_files": [],
            }
    except (asyncio.CancelledError, TaskCancelledError):
        if task_id:
            with contextlib.suppress(Exception):
                update_stage(task_id, Stage.CANCELLED)
        raise asyncio.CancelledError
    finally:
        if own_client:
            await client.aclose()


async def native_download_by_url(
    url: str,
    max_counts: int | None = None,
    disable_auto_transcribe: bool = True,
    skip_existing: bool = True,
    task_id: str | None = None,
    interval: str | None = None,
    existing_source: str = "file+db",
    on_progress: ProgressCallback | None = None,
    progress_start: float = 0.05,
    progress_end: float = 0.68,
    task_type: str = "download",
    http_client: httpx.AsyncClient | None = None,
    page_interval: float = 1.0,
    page_size: int = 20,
    max_attempts: int = 3,
    retry_backoff: float = 0.5,
    progress_interval: float = 0.25,
    min_video_bytes: int = MIN_VIDEO_BYTES,
    read_timeout: float = 30.0,
    connect_timeout: float = 10.0,
    api_base_url: str | None = None,
    advance_watermark: bool = True,
) -> dict[str, Any]:
    """统一 URL 入口：识别单作品链接或博主主页/短链，全程主 loop 原生 async 执行。"""
    del disable_auto_transcribe  # native 本身从不内嵌自动转写，转写由外层 worker 统一触发

    import re as _re

    text = (url or "").strip()
    own_client = http_client is None
    client = http_client or _build_default_client(connect_timeout, read_timeout)

    common = {
        "task_id": task_id,
        "on_progress": on_progress,
        "progress_start": progress_start,
        "progress_end": progress_end,
        "task_type": task_type,
        "http_client": client,
        "max_attempts": max_attempts,
        "retry_backoff": retry_backoff,
        "progress_interval": progress_interval,
        "min_video_bytes": min_video_bytes,
        "read_timeout": read_timeout,
        "connect_timeout": connect_timeout,
        "api_base_url": api_base_url,
    }
    user_common = {**common, "advance_watermark": advance_watermark}

    try:
        # 直链判断
        if _re.search(r"/(?:video|note)/\d+", text):
            return await native_download_aweme(
                text, skip_existing=skip_existing, expected_url_for_rekey=text, **common
            )
        m_user = _re.search(r"user/([^/?#\s]+)", text)
        if m_user and m_user.group(1).lower() not in ("self", "me"):
            return await native_download_user(
                text,
                max_counts=max_counts,
                skip_existing=skip_existing,
                interval=interval,
                existing_source=existing_source,
                page_interval=page_interval,
                page_size=page_size,
                expected_url_for_rekey=text,
                **user_common,
            )

        # 短链/分享文本：跟随重定向一次判断最终落地类型
        resolved_url = text
        if "http" in text and not _re.match(r"^https?://", text):
            m_http = _re.search(r"https?://[^\s，。]+", text)
            if m_http:
                resolved_url = m_http.group(0)
        try:
            _raise_if_stopped_local(task_id)
            resp = await client.get(
                resolved_url, follow_redirects=True, headers=safe_resolve_headers(resolved_url)
            )
            final_url = str(resp.url)
        except (asyncio.CancelledError, TaskCancelledError):
            raise
        except httpx.HTTPError as exc:
            msg = f"链接重定向解析失败: {exc}"
            ledger_on = bool(task_id) and task_ledger.is_ledger_enabled()
            if ledger_on and task_id:
                snap = task_ledger.upsert_items_sync(
                    task_id,
                    [
                        {
                            "aweme_id": text,
                            "title": text,
                            "status": task_ledger.ITEM_FAILED,
                            "stage": "failed",
                            "error_type": "resolve_error",
                            "error_msg": msg,
                        }
                    ],
                    progress=progress_end,
                    msg=msg,
                    stage="downloading",
                    list_complete=True,
                )
                if snap is not None:
                    await task_ledger.broadcast_serialized(snap)
            return {
                "success": False,
                "error": msg,
                "new_files": [],
            }

        _raise_if_stopped_local(task_id)
        if _re.search(r"/(?:video|note)/\d+", final_url) or _re.search(r"[?&](?:aweme_id|group_id|item_id)=\d+", final_url):
            return await native_download_aweme(
                final_url, skip_existing=skip_existing, expected_url_for_rekey=text, **common
            )
        if "user/" in final_url:
            return await native_download_user(
                final_url,
                max_counts=max_counts,
                skip_existing=skip_existing,
                interval=interval,
                existing_source=existing_source,
                page_interval=page_interval,
                page_size=page_size,
                expected_url_for_rekey=text,
                **user_common,
            )
        # 回退按主页逻辑尝试（由 gateway 自行解析 sec_uid）
        return await native_download_user(
            final_url or resolved_url,
            max_counts=max_counts,
            skip_existing=skip_existing,
            interval=interval,
            existing_source=existing_source,
            page_interval=page_interval,
            page_size=page_size,
            expected_url_for_rekey=text,
            **user_common,
        )
    except (asyncio.CancelledError, TaskCancelledError):
        raise asyncio.CancelledError
    finally:
        if own_client:
            await client.aclose()
