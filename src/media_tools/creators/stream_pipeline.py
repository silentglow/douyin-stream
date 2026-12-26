from __future__ import annotations

"""阶段 3：单博主边抓、边下、边转、边归档的流式同步流水线。

设计要点：
- 元数据走 ``DouyinCookiePoolSession``（Cookie 池 + 鉴权失败自检轮换），视频流走独立 ``httpx.AsyncClient``；
- 列表先落账本（``task_items``）再入队下载，崩溃/重启不丢在途条目；
- 单条作品失败只落单条 ``failed`` 并记入 ``sync_debt:{uid}``，不毒化整批；
- 归档严格依赖文稿文件存在且 ``archive_completed_transcript`` 返回 >=1 才删除本地 mp4。
"""

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from media_tools.assets.service import AssetUpdateService, MediaAssetService
from media_tools.common.paths import get_download_path, get_transcripts_path
from media_tools.core.config import (
    AppConfig,
    get_runtime_setting,
    get_runtime_setting_bool,
    get_runtime_setting_int,
    load_pipeline_config,
    set_runtime_setting,
)
from media_tools.creators.sync import _resolve_sync_plan
from media_tools.douyin.core.cancel_registry import is_task_cancelled
from media_tools.douyin.core.file_ops import _clean_video_title
from media_tools.download.native.cookie_pool import (
    AllDouyinCookiesUnavailableError,
    DouyinCookiePoolSession,
)
from media_tools.download.native.gateway import (
    NativeAweme,
    TaskCancelledError,
    _to_int,
    is_supported_public_video,
    normalize_aweme,
    parse_interval_ms,
)
from media_tools.download.native.service import (
    _build_folder,
    _find_existing_file,
    _find_local_file_in_dir,
    _record_asset_on_landed,
)
from media_tools.download.native.stream import (
    MIN_VIDEO_BYTES,
    build_video_filename,
    download_item_stream,
    is_probably_valid_mp4,
)
from media_tools.logger import get_logger
from media_tools.scheduler import ledger as task_ledger
from media_tools.scheduler.pipeline_queue import suspend_for_cookie
from media_tools.scheduler.state import is_task_deleted, is_task_pause_requested
from media_tools.store.db import get_table_columns, open_db_connection
from media_tools.store.path_utils import resolve_safe_path

logger = get_logger("creators.stream_pipeline")

_PAGE_SIZE = 20
_MAX_DEBT_FETCH = 50
_MAX_MISSING_SCAN = 100
_NON_RETRYABLE_DL_ERRORS = {"no_play_url", "io_error"}


class _PipelineTranscribeConfig(AppConfig):
    """让转写输出落到 ``get_transcripts_path()``，保证资产 API 按同一根目录读取。"""

    @property
    def output_dir(self) -> str:
        return str(get_transcripts_path())

    @property
    def pipeline_output_dir(self) -> str:
        return str(get_transcripts_path())

    @property
    def delete_after_export(self) -> bool:
        return False

    @property
    def pipeline_delete_after_export(self) -> bool:
        return False


@dataclass
class _StreamState:
    task_id: str
    uid: str
    task_type: str
    nickname: str
    folder_name: str
    target_dir: Path
    mode: str
    batch_size: int | None
    skip_existing: bool
    auto_transcribe: bool
    auto_delete: bool
    retry_delays: list[float]
    page_interval: float
    dl_conc: int
    tr_conc: int
    min_video_bytes: int
    run_start_ts: int
    discovered_order: list[str] = field(default_factory=list)
    discovered_set: set[str] = field(default_factory=set)
    item_status: dict[str, str] = field(default_factory=dict)
    prior_status: dict[str, str] = field(default_factory=dict)
    live_files: dict[str, dict[str, Any]] = field(default_factory=dict)
    path_to_aid: dict[str, str] = field(default_factory=dict)
    list_complete: bool = False
    hit_max: bool = False
    max_create_time: int = 0
    fetch_error_text: str = ""
    unfetched_debt: list[str] = field(default_factory=list)
    last_fetch_error: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def check_stop(self) -> None:
        if (
            is_task_pause_requested(self.task_id)
            or is_task_cancelled(self.task_id)
            or is_task_deleted(self.task_id)
        ):
            raise asyncio.CancelledError

    def live_files_snapshot(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for aid in self.discovered_order:
            row = self.live_files.get(aid)
            if row:
                out.append(dict(row))
        return out

    def calc_progress(self) -> float:
        total = len(self.discovered_set)
        if total <= 0:
            return 0.05 if self.list_complete else 0.02
        done = sum(1 for st in self.item_status.values() if st in ("completed", "skipped"))
        failed = sum(1 for st in self.item_status.values() if st == "failed")
        frac = (done + 0.5 * failed) / total
        return min(0.97, max(0.05, 0.05 + 0.85 * frac))


def _parse_retry_delays(raw: Any = None) -> list[float]:
    text = str(raw if raw is not None else os.environ.get("MEDIA_TOOLS_PIPELINE_RETRY_DELAYS", "3,10,30"))
    out: list[float] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            val = float(part)
        except ValueError:
            continue
        if val >= 0:
            out.append(val)
    return out if out or raw is not None or "MEDIA_TOOLS_PIPELINE_RETRY_DELAYS" in os.environ else [3.0, 10.0, 30.0]


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        return None


def _load_debt_ids(uid: str) -> list[str]:
    raw = get_runtime_setting(f"sync_debt:{uid}", "[]") or "[]"
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in data:
        aid = str(item or "").strip()
        if aid and aid not in seen:
            seen.add(aid)
            out.append(aid)
    return out[:_MAX_DEBT_FETCH]


def _save_debt_ids(uid: str, debt_ids: list[str]) -> None:
    deduped = list(dict.fromkeys(a for a in debt_ids if a))[:_MAX_DEBT_FETCH]
    set_runtime_setting(f"sync_debt:{uid}", json.dumps(deduped, ensure_ascii=False))


def _load_creator_row(uid: str) -> dict[str, Any] | None:
    conn = open_db_connection()
    try:
        row = conn.execute(
            "SELECT uid, sec_user_id, nickname, last_fetch_time, platform FROM creators WHERE uid = ? LIMIT 1",
            (uid,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _load_missing_asset_ids(uid: str) -> list[str]:
    conn = open_db_connection()
    try:
        cols = get_table_columns(conn, "media_assets")
        video_status_expr = "video_status" if "video_status" in cols else "'pending'"
        rows = conn.execute(
            f"SELECT asset_id FROM media_assets WHERE creator_uid = ? AND COALESCE({video_status_expr}, '') != 'archived' "
            "ORDER BY update_time DESC LIMIT ?",
            (uid, _MAX_MISSING_SCAN),
        ).fetchall()
        return [str(r["asset_id"]) for r in rows if r["asset_id"]]
    except Exception as exc:  # noqa: BLE001 - 历史缺失扫描失败不阻塞主列表同步
        logger.debug("读取历史未归档素材失败 uid=%s: %s", uid, exc)
        return []
    finally:
        conn.close()


def _load_assets_map(asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not asset_ids:
        return {}
    conn = open_db_connection()
    out: dict[str, dict[str, Any]] = {}
    try:
        for start in range(0, len(asset_ids), 500):
            chunk = asset_ids[start : start + 500]
            placeholders = ",".join(["?"] * len(chunk))
            rows = conn.execute(
                f"SELECT asset_id, video_status, transcript_status, transcript_path, video_path "
                f"FROM media_assets WHERE asset_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for r in rows:
                out[str(r["asset_id"])] = dict(r)
    finally:
        conn.close()
    return out


def _load_task_items_status(task_id: str) -> dict[str, str]:
    rows = task_ledger.load_items_map_sync([task_id]).get(task_id, [])
    return {str(r["aweme_id"]): str(r["status"]) for r in rows if r.get("aweme_id")}


def _resolve_transcript_file(asset_row: dict[str, Any] | None) -> Path | None:
    if not asset_row or asset_row.get("transcript_status") != "completed":
        return None
    tp = str(asset_row.get("transcript_path") or "").strip()
    if not tp:
        return None
    p = Path(tp)
    candidates: list[Path] = []
    if p.is_absolute():
        candidates.append(p)
    else:
        resolved = resolve_safe_path(get_transcripts_path(), tp)
        if resolved is not None:
            candidates.append(resolved)
        candidates.append(Path(load_pipeline_config().output_dir) / tp)
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _is_archived_healthy(asset_row: dict[str, Any] | None) -> bool:
    return (
        asset_row is not None
        and asset_row.get("video_status") == "archived"
        and asset_row.get("transcript_status") == "completed"
        and _resolve_transcript_file(asset_row) is not None
    )


def _clean_corrupt_mp4(target_dir: Path, aid: str, min_video_bytes: int) -> None:
    existing = _find_existing_file(target_dir, aid)
    if existing is not None and not is_probably_valid_mp4(existing, min_video_bytes):
        try:
            existing.unlink()
        except OSError:
            pass


def _update_last_fetch_time_if_newer(uid: str, new_dt: datetime) -> None:
    new_dt_utc = new_dt.astimezone(UTC)
    conn = open_db_connection()
    try:
        row = conn.execute("SELECT last_fetch_time FROM creators WHERE uid = ?", (uid,)).fetchone()
        cur_dt = _parse_iso_dt(row["last_fetch_time"]) if row else None
        if cur_dt is None or new_dt_utc > cur_dt:
            conn.execute(
                "UPDATE creators SET last_fetch_time = ? WHERE uid = ?",
                (new_dt_utc.isoformat(), uid),
            )
            conn.commit()
    finally:
        conn.close()


async def _sleep_interruptible(st: _StreamState, seconds: float) -> None:
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        st.check_stop()
        step = min(0.2, remaining)
        await asyncio.sleep(step)
        remaining -= step
    st.check_stop()


def _set_live_file(st: _StreamState, aid: str, *, title: str | None = None, status: str, stage: str) -> None:
    entry = st.live_files.get(aid) or {"title": title or aid}
    if title:
        entry["title"] = title
    entry["status"] = status
    entry["stage"] = stage
    st.live_files[aid] = entry


async def _write_state(
    st: _StreamState,
    *,
    entries: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    progress: float | None = None,
    msg: str | None = None,
    stage: str = "downloading",
    extra_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    allowed = ("PENDING", "RUNNING")
    async with st.lock:
        snap: dict[str, Any] | None = None
        with task_ledger.ledger_conn() as conn:
            row = conn.execute("SELECT status FROM task_queue WHERE task_id = ?", (st.task_id,)).fetchone()
            if row is None or str(row["status"]) not in allowed:
                return None
            for e in entries:
                aid = str(e.get("aweme_id") or "").strip()
                if not aid:
                    continue
                task_ledger.upsert_item_in_conn(
                    conn,
                    st.task_id,
                    aid,
                    title=e.get("title"),
                    status=e.get("status"),
                    stage=e.get("stage"),
                    error_msg=e.get("error_msg"),
                    error_type=e.get("error_type"),
                    local_path=e.get("local_path"),
                    attempts_delta=int(e.get("attempts_delta") or 0),
                    clear_error=bool(e.get("clear_error", False)),
                    reset_local_path=bool(e.get("reset_local_path", False)),
                    bytes_done=e.get("bytes_done"),
                    bytes_total=e.get("bytes_total"),
                )
                if e.get("status") is not None:
                    st.item_status[aid] = str(e["status"])
            prog = progress if progress is not None else st.calc_progress()
            snap = task_ledger.write_task_state_in_conn(
                conn,
                st.task_id,
                progress=prog,
                msg=msg,
                task_type=st.task_type,
                stage=stage,
                pipeline_progress={"files": st.live_files_snapshot()},
                monotonic_progress=True,
                allowed_from_statuses=allowed,
                extra_payload=extra_payload,
            )
    if snap:
        await task_ledger.broadcast_serialized(snap)
    return snap


async def _run_pipeline_workers(
    worker: Any,
    st: _StreamState,
    *,
    creator_row: dict[str, Any],
    plan: dict[str, Any],
    debt_candidates: list[str],
    cookie_pool: DouyinCookiePoolSession,
    orchestrator_factory: Any,
) -> None:
    download_q: asyncio.Queue[Any] = asyncio.Queue()
    transcribe_q: asyncio.Queue[Any] = asyncio.Queue()
    st.prior_status = await asyncio.to_thread(_load_task_items_status, st.task_id)
    stream_client = httpx.AsyncClient(
        headers={
            "User-Agent": cookie_pool.headers.get(
                "User-Agent",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            ),
            "Referer": "https://www.douyin.com/",
        },
        timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
        follow_redirects=True,
    )
    orch: Any = None
    if st.auto_transcribe:
        if orchestrator_factory is not None:
            orch = orchestrator_factory()
        else:
            from media_tools.transcribe.service import create_orchestrator

            orch = create_orchestrator(
                config=_PipelineTranscribeConfig(),
                creator_folder_override=st.folder_name,
            )
        pool_svc = getattr(orch, "_account_pool_service", None)
        if pool_svc is not None:
            try:
                if getattr(pool_svc, "account_pool", None) is None:
                    pool_svc.resolve_accounts()
                eff = int(getattr(pool_svc, "effective_concurrency", 0) or 0)
                if eff > 0:
                    st.tr_conc = max(1, min(st.tr_conc, eff))
            except Exception as exc:  # noqa: BLE001 - 读取账号并发上限失败时沿用配置并发
                logger.debug("读取转写账号池并发上限失败: %s", exc)

        def _on_tr_progress(
            current: int,
            total: int,
            video_path: Path,
            status_text: str,
            account_id: str | None = None,
        ) -> None:
            try:
                aid = st.path_to_aid.get(str(Path(video_path).resolve()))
                if aid and status_text:
                    st.live_files.setdefault(aid, {"title": aid, "status": "running"})["stage"] = str(status_text)[:60]
            except Exception:  # noqa: BLE001 - 进度回调绝不抛异常打断转写
                pass

        try:
            orch.on_progress = _on_tr_progress
        except Exception:  # noqa: BLE001 - 自定义假 orchestrator 可能不允许属性赋值
            pass

    sec_user_id = str(creator_row.get("sec_user_id") or "")
    display_nick = st.nickname

    async def _with_cookie_retry(coro_factory: Any, *, label: str) -> Any:
        attempt = 0
        while True:
            st.check_stop()
            try:
                return await coro_factory()
            except TaskCancelledError:
                raise asyncio.CancelledError from None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一在此分类鉴权失败与瞬态错误重试
                from media_tools.download.native.cookie_pool import is_auth_related_error

                msg = str(exc) or type(exc).__name__
                st.last_fetch_error = msg
                http_status = int(getattr(exc, "http_status", 0) or 0)
                api_code = getattr(exc, "api_status_code", None)
                if http_status == 0 and "HTTP " in msg:
                    for token in msg.split():
                        if token.isdigit() and len(token) == 3:
                            http_status = int(token)
                            break
                if is_auth_related_error(exc, http_status=http_status, api_status_code=api_code):
                    rotated = await cookie_pool.handle_auth_failure(
                        exc, http_status=http_status, api_status_code=api_code
                    )
                    if rotated:
                        st.check_stop()
                        continue
                if attempt < len(st.retry_delays):
                    delay = st.retry_delays[attempt]
                    attempt += 1
                    await _write_state(
                        st,
                        msg=f"{label}异常，{delay:g}s 后重试（第 {attempt} 次）...",
                    )
                    await _sleep_interruptible(st, delay)
                    continue
                raise

    async def _enqueue_batch(batch: list[NativeAweme]) -> None:
        """按页先批量落账本再入下载队列；已完成/已归档且产物仍在的条目直接落终态不重下。"""
        if not batch:
            return
        st.check_stop()
        assets = await asyncio.to_thread(_load_assets_map, [aw.aweme_id for aw in batch])
        entries: list[dict[str, Any]] = []
        to_download: list[NativeAweme] = []
        skipped_archived = 0
        for aw in batch:
            aid = aw.aweme_id
            title = aw.desc or aid
            asset_row = assets.get(aid)
            local_mp4 = (
                _find_local_file_in_dir(st.target_dir, aid, st.min_video_bytes)
                if st.prior_status.get(aid) in ("completed", "skipped")
                else None
            )

            if _is_archived_healthy(asset_row):
                _set_live_file(st, aid, title=title, status="completed", stage="已归档")
                st.item_status[aid] = "completed"
                entries.append({
                    "aweme_id": aid,
                    "title": title,
                    "status": "completed",
                    "stage": "transcribing",
                    "clear_error": True,
                    "reset_local_path": True,
                })
                skipped_archived += 1
                continue

            if local_mp4 is not None and st.prior_status.get(aid) == "completed" and not st.auto_transcribe:
                _set_live_file(st, aid, title=title, status="completed", stage="下载完成")
                st.item_status[aid] = "completed"
                entries.append({
                    "aweme_id": aid,
                    "title": title,
                    "status": "completed",
                    "stage": "downloading",
                    "local_path": str(local_mp4),
                    "clear_error": True,
                })
                continue

            if (
                local_mp4 is not None
                and st.prior_status.get(aid) == "skipped"
                and (not st.auto_transcribe or _resolve_transcript_file(asset_row) is not None)
            ):
                _set_live_file(st, aid, title=title, status="skipped", stage="本地已有，跳过")
                st.item_status[aid] = "skipped"
                entries.append({
                    "aweme_id": aid,
                    "title": title,
                    "status": "skipped",
                    "stage": "downloading",
                    "local_path": str(local_mp4),
                    "clear_error": True,
                })
                continue

            _set_live_file(st, aid, title=title, status="pending", stage="排队中")
            st.item_status[aid] = "pending"
            entries.append({
                "aweme_id": aid,
                "title": title,
                "status": "pending",
                "stage": "downloading",
            })
            to_download.append(aw)

        msg = f"已发现 {len(st.discovered_set)} 个作品"
        if skipped_archived:
            msg += f"（其中 {skipped_archived} 个已归档跳过）"
        msg += "，边下边转..." if st.auto_transcribe else "，边下边同步..."
        await _write_state(
            st,
            entries=entries,
            msg=msg,
            extra_payload={"_list_complete": False},
        )
        for aw in to_download:
            st.check_stop()
            download_q.put_nowait(aw)

    async def producer() -> None:
        await _write_state(st, progress=0.03, msg=f"开始获取 {st.nickname} 的作品列表...", stage="fetching")
        interval = plan.get("interval")
        max_counts = plan.get("max_counts")
        start_ms, end_ms = parse_interval_ms(interval)
        cur_cursor = end_ms if end_ms > 0 else 0
        seen_cursors: set[int] = {cur_cursor}
        seen_ids: set[str] = set()
        seen_raw_ids: set[str] = set()
        pages = 0

        while True:
            st.check_stop()
            if pages > 0 and st.page_interval > 0:
                await _sleep_interruptible(st, st.page_interval)
            remaining: int | None = None
            if max_counts and int(max_counts) > 0:
                remaining = max(0, int(max_counts) - len(st.discovered_set))
                if remaining <= 0:
                    st.hit_max = True
                    st.list_complete = False
                    break
            count = _PAGE_SIZE if remaining is None else min(_PAGE_SIZE, remaining)

            cursor_for_page = cur_cursor
            try:
                data = await _with_cookie_retry(
                    lambda c=cursor_for_page, n=count: cookie_pool.gateway.fetch_user_post_page(
                        sec_user_id,
                        cursor_ms=c,
                        count=n,
                        task_id=st.task_id,
                    ),
                    label="作品列表接口",
                )
            except AllDouyinCookiesUnavailableError:
                raise
            except Exception as exc:  # noqa: BLE001 - 列表重试耗尽后记录错误并进入终态决策
                st.fetch_error_text = str(exc) or type(exc).__name__
                st.list_complete = False
                break

            st.check_stop()
            pages += 1
            raw_list = data.get("aweme_list") if isinstance(data, dict) else None
            aweme_list = [a for a in raw_list if isinstance(a, dict)] if isinstance(raw_list, list) else []
            has_more = bool(_to_int(data.get("has_more"), 0))

            reached_before_start = False
            page_accepted: list[NativeAweme] = []
            for a in aweme_list:
                create_time_sec = _to_int(a.get("create_time"), 0)
                create_ms = create_time_sec * 1000
                if start_ms > 0 and create_time_sec > 0 and create_ms < start_ms:
                    reached_before_start = True
                    break
                if end_ms > 0 and create_time_sec > 0 and create_ms > end_ms:
                    continue
                raw_aid = str(a.get("aweme_id") or "").strip()
                if raw_aid and raw_aid not in seen_raw_ids:
                    seen_raw_ids.add(raw_aid)
                if not is_supported_public_video(a):
                    continue
                aid = str(a.get("aweme_id") or "").strip()
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                aw = normalize_aweme(a)
                st.max_create_time = max(st.max_create_time, int(aw.create_time or 0))
                if aid not in st.discovered_set:
                    st.discovered_set.add(aid)
                    st.discovered_order.append(aid)
                page_accepted.append(aw)
                if max_counts and int(max_counts) > 0 and len(st.discovered_set) >= int(max_counts):
                    break

            await _enqueue_batch(page_accepted)

            if max_counts and int(max_counts) > 0 and len(st.discovered_set) >= int(max_counts):
                st.hit_max = True
                st.list_complete = False
                break
            if reached_before_start or not has_more:
                st.list_complete = True
                break
            if not aweme_list:
                st.list_complete = False
                break
            next_cursor = _to_int(data.get("max_cursor"), 0)
            if next_cursor <= 0 or next_cursor in seen_cursors:
                st.list_complete = False
                break
            if start_ms > 0 and next_cursor < start_ms:
                st.list_complete = True
                break
            seen_cursors.add(next_cursor)
            cur_cursor = next_cursor

        # 欠账 / 缺失补拉：只针对不在本轮列表目标集合中的欠账 ID，绝不扫历史 video_metadata 当 missing_items
        pending_debt = [aid for aid in debt_candidates if aid not in st.discovered_set][:_MAX_DEBT_FETCH]
        debt_batch: list[NativeAweme] = []
        for aid in pending_debt:
            st.check_stop()
            try:
                detail = await _with_cookie_retry(
                    lambda a=aid: cookie_pool.gateway.fetch_aweme_detail(a, task_id=st.task_id),
                    label="欠账作品详情接口",
                )
            except AllDouyinCookiesUnavailableError:
                raise
            except Exception:  # noqa: BLE001 - 单个欠账拉不到详情仅记入未取回欠账
                if aid not in st.unfetched_debt:
                    st.unfetched_debt.append(aid)
                continue
            if not detail or not isinstance(detail, dict) or not is_supported_public_video(detail):
                # 作品已删除/不可见：不再作为欠账无限重试
                continue
            aw = normalize_aweme(detail)
            st.max_create_time = max(st.max_create_time, int(aw.create_time or 0))
            if aid not in st.discovered_set:
                st.discovered_set.add(aid)
                st.discovered_order.append(aid)
            debt_batch.append(aw)
        await _enqueue_batch(debt_batch)

        st.list_complete = bool(st.list_complete and not st.fetch_error_text)
        await _write_state(
            st,
            msg=f"列表获取完成，共 {len(st.discovered_set)} 个目标作品" + ("" if st.list_complete else "（列表未完整拉取）"),
            stage="downloading",
            extra_payload={"_list_complete": st.list_complete},
        )

    async def _handle_existing_local_for_transcribe(aw: NativeAweme, lp: Path) -> bool:
        """skip_existing 下本地已有合法 mp4 时的处理；返回 True 表示无需 CDN 下载。"""
        aid = aw.aweme_id
        assets = await asyncio.to_thread(_load_assets_map, [aid])
        asset_row = assets.get(aid)
        title = aw.desc or aid
        if not st.auto_transcribe:
            if asset_row is None:
                await asyncio.to_thread(_record_asset_on_landed, aw, st.uid, display_nick, st.folder_name, lp)
            size = lp.stat().st_size if lp.exists() else 0
            _set_live_file(st, aid, title=title, status="skipped", stage="本地已有，跳过")
            await _write_state(
                st,
                entries=[{
                    "aweme_id": aid,
                    "title": title,
                    "status": "skipped",
                    "stage": "downloading",
                    "local_path": str(lp),
                    "clear_error": True,
                    "bytes_done": size,
                    "bytes_total": size,
                }],
                msg=f"本地已有 {aid[-6:]}，跳过下载",
            )
            return True

        if asset_row is None or not asset_row.get("video_path"):
            await asyncio.to_thread(_record_asset_on_landed, aw, st.uid, display_nick, st.folder_name, lp)
        st.path_to_aid[str(lp.resolve())] = aid
        _set_live_file(st, aid, title=title, status="running", stage="待转写")
        await _write_state(
            st,
            entries=[{
                "aweme_id": aid,
                "title": title,
                "status": "running",
                "stage": "transcribing",
                "local_path": str(lp),
                "clear_error": True,
            }],
            msg=f"复用本地视频转写 {title[:20]}",
        )
        transcribe_q.put_nowait((aw, lp))
        return True

    async def download_consumer() -> None:
        while True:
            aw = await download_q.get()
            if aw is None:
                return
            st.check_stop()
            aid = aw.aweme_id
            title = aw.desc or aid

            assets = await asyncio.to_thread(_load_assets_map, [aid])
            if _is_archived_healthy(assets.get(aid)):
                _set_live_file(st, aid, title=title, status="completed", stage="已归档")
                await _write_state(
                    st,
                    entries=[{
                        "aweme_id": aid,
                        "title": title,
                        "status": "completed",
                        "stage": "transcribing",
                        "clear_error": True,
                        "reset_local_path": True,
                    }],
                )
                continue

            lp = _find_local_file_in_dir(st.target_dir, aid, st.min_video_bytes)
            if lp is not None and st.skip_existing:
                await _handle_existing_local_for_transcribe(aw, lp)
                continue

            await asyncio.to_thread(_clean_corrupt_mp4, st.target_dir, aid, st.min_video_bytes)

            if not aw.play_urls:
                _set_live_file(st, aid, title=title, status="failed", stage="无播放地址")
                await _write_state(
                    st,
                    entries=[{
                        "aweme_id": aid,
                        "title": title,
                        "status": "failed",
                        "stage": "failed",
                        "error_type": "no_play_url",
                        "error_msg": "作品缺少可用的公开播放地址",
                        "attempts_delta": 1,
                    }],
                )
                continue

            filename = build_video_filename(aid, aw.desc, _clean_video_title)
            _set_live_file(st, aid, title=title, status="running", stage="下载中 0%")
            await _write_state(
                st,
                entries=[{
                    "aweme_id": aid,
                    "title": title,
                    "status": "running",
                    "stage": "downloading",
                    "clear_error": True,
                    "bytes_done": 0,
                    "bytes_total": None,
                }],
                msg=f"正在下载 {title[:24]}",
            )

            settled = False
            for attempt in range(1, len(st.retry_delays) + 2):
                st.check_stop()
                last_bytes_flush = 0.0

                async def _on_bytes(done: int, total: int | None, _aid: str = aid, _t: str = title) -> None:
                    nonlocal last_bytes_flush
                    now_mono = time.monotonic()
                    if now_mono - last_bytes_flush < 0.4 and total is not None and done < total:
                        return
                    last_bytes_flush = now_mono
                    pct = int(done * 100 / total) if total and total > 0 else 0
                    stage_text = f"下载中 {pct}%" if total else f"下载中 {done}B"
                    _set_live_file(st, _aid, title=_t, status="running", stage=stage_text)
                    await _write_state(
                        st,
                        entries=[{
                            "aweme_id": _aid,
                            "title": _t,
                            "status": "running",
                            "stage": "downloading",
                            "bytes_done": int(done or 0),
                            "bytes_total": int(total) if total else None,
                        }],
                    )

                try:
                    res = await download_item_stream(
                        stream_client,
                        aweme_id=aid,
                        title=title,
                        candidate_urls=list(aw.play_urls),
                        target_dir=st.target_dir,
                        filename=filename,
                        clean_title_fn=_clean_video_title,
                        task_id=st.task_id,
                        max_attempts=1,
                        min_video_bytes=st.min_video_bytes,
                        retry_backoff=0,
                        progress_interval=0.2,
                        on_bytes=_on_bytes,
                    )
                except TaskCancelledError:
                    raise asyncio.CancelledError from None

                st.check_stop()
                if res.success and res.local_path and is_probably_valid_mp4(
                    Path(res.local_path), st.min_video_bytes
                ):
                    vp = Path(res.local_path)
                    await asyncio.to_thread(
                        _record_asset_on_landed, aw, st.uid, display_nick, st.folder_name, vp
                    )
                    if st.auto_transcribe:
                        st.path_to_aid[str(vp.resolve())] = aid
                        _set_live_file(st, aid, title=title, status="running", stage="下载完成，待转写")
                        await _write_state(
                            st,
                            entries=[{
                                "aweme_id": aid,
                                "title": title,
                                "status": "running",
                                "stage": "transcribing",
                                "local_path": str(vp),
                                "bytes_done": res.bytes_done,
                                "bytes_total": res.bytes_total or res.bytes_done,
                                "clear_error": True,
                            }],
                            msg=f"{title[:20]} 下载完成，进入转写",
                        )
                        transcribe_q.put_nowait((aw, vp))
                    else:
                        _set_live_file(st, aid, title=title, status="completed", stage="下载完成")
                        await _write_state(
                            st,
                            entries=[{
                                "aweme_id": aid,
                                "title": title,
                                "status": "completed",
                                "stage": "downloading",
                                "local_path": str(vp),
                                "bytes_done": res.bytes_done,
                                "bytes_total": res.bytes_total or res.bytes_done,
                                "clear_error": True,
                            }],
                            msg=f"{title[:20]} 下载完成",
                        )
                    settled = True
                    break

                err_type = res.error_type or "download_error"
                err_msg = res.error_msg or "下载失败"
                if err_type in _NON_RETRYABLE_DL_ERRORS or attempt > len(st.retry_delays):
                    _set_live_file(st, aid, title=title, status="failed", stage=err_msg[:60])
                    await _write_state(
                        st,
                        entries=[{
                            "aweme_id": aid,
                            "title": title,
                            "status": "failed",
                            "stage": "failed",
                            "error_type": err_type,
                            "error_msg": err_msg,
                            "attempts_delta": 1,
                        }],
                        msg=f"{title[:16]} 下载失败（{err_type}）",
                    )
                    settled = True
                    break

                delay = st.retry_delays[attempt - 1]
                await _write_state(
                    st,
                    entries=[{
                        "aweme_id": aid,
                        "title": title,
                        "status": "running",
                        "stage": "downloading",
                        "error_type": err_type,
                        "error_msg": err_msg,
                        "attempts_delta": 1,
                    }],
                    msg=f"{title[:16]} 下载失败，{delay:g}s 后重试 ({attempt}/{len(st.retry_delays)})",
                )
                await _sleep_interruptible(st, delay)

            if not settled:
                await _write_state(
                    st,
                    entries=[{
                        "aweme_id": aid,
                        "title": title,
                        "status": "failed",
                        "stage": "failed",
                        "error_type": "download_error",
                        "error_msg": "下载未完成",
                    }],
                )

    async def transcribe_consumer() -> None:
        while True:
            item = await transcribe_q.get()
            if item is None:
                return
            aw, vp = item
            st.check_stop()
            aid = aw.aweme_id
            title = aw.desc or aid
            vp = Path(vp)
            st.path_to_aid[str(vp.resolve())] = aid

            assets = await asyncio.to_thread(_load_assets_map, [aid])
            existing_tp = _resolve_transcript_file(assets.get(aid))
            if existing_tp is not None:
                if st.auto_delete:
                    archived_n = await asyncio.to_thread(
                        MediaAssetService.archive_completed_transcript,
                        vp,
                        asset_id=aid,
                        transcript_path=existing_tp,
                    )
                    if archived_n >= 1:
                        try:
                            vp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        _set_live_file(st, aid, title=title, status="completed", stage="已转写归档")
                        await _write_state(
                            st,
                            entries=[{
                                "aweme_id": aid,
                                "title": title,
                                "status": "completed",
                                "stage": "transcribing",
                                "clear_error": True,
                                "reset_local_path": True,
                            }],
                            msg=f"{title[:20]} 已有文稿，已归档",
                        )
                        continue
                else:
                    await asyncio.to_thread(
                        AssetUpdateService.mark_transcribe_completed,
                        vp,
                        existing_tp,
                        get_transcripts_path(),
                    )
                _set_live_file(st, aid, title=title, status="completed", stage="已转写")
                await _write_state(
                    st,
                    entries=[{
                        "aweme_id": aid,
                        "title": title,
                        "status": "completed",
                        "stage": "transcribing",
                        "local_path": str(vp),
                        "clear_error": True,
                    }],
                    msg=f"{title[:20]} 已有文稿",
                )
                continue

            _set_live_file(st, aid, title=title, status="running", stage="转写中")
            await _write_state(
                st,
                entries=[{
                    "aweme_id": aid,
                    "title": title,
                    "status": "running",
                    "stage": "transcribing",
                    "local_path": str(vp),
                    "clear_error": True,
                }],
                msg=f"正在转写 {title[:24]}",
            )

            tr_task = asyncio.create_task(orch.transcribe_with_retry(vp))
            res: Any = None
            try:
                while not tr_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(tr_task), timeout=0.5)
                    except TimeoutError:
                        await _write_state(st, msg=f"正在转写 {title[:24]}")
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - 转写异常在下方统一读取结果
                        break
                res = await tr_task
            except asyncio.CancelledError:
                if not tr_task.done():
                    tr_task.cancel()
                await asyncio.gather(tr_task, return_exceptions=True)
                raise
            except Exception as exc:  # noqa: BLE001 - 转写器异常记单条失败，继续后续作品
                res = SimpleNamespace(
                    success=False,
                    transcript_path=None,
                    error=str(exc) or type(exc).__name__,
                    error_type="transcribe_error",
                )

            st.check_stop()
            tp_raw = getattr(res, "transcript_path", None)
            tp_path = Path(tp_raw).resolve() if tp_raw else None
            if getattr(res, "success", False) and tp_path is not None and tp_path.is_file():
                if st.auto_delete:
                    archived_n = await asyncio.to_thread(
                        MediaAssetService.archive_completed_transcript,
                        vp,
                        asset_id=aid,
                        transcript_path=tp_path,
                    )
                    if archived_n >= 1:
                        try:
                            vp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        _set_live_file(st, aid, title=title, status="completed", stage="已转写归档")
                        await _write_state(
                            st,
                            entries=[{
                                "aweme_id": aid,
                                "title": title,
                                "status": "completed",
                                "stage": "transcribing",
                                "clear_error": True,
                                "reset_local_path": True,
                            }],
                            msg=f"{title[:20]} 转写完成并已归档",
                        )
                    else:
                        err_msg = "转写完成但归档记录失败，已保留源视频"
                        _set_live_file(st, aid, title=title, status="failed", stage=err_msg)
                        await _write_state(
                            st,
                            entries=[{
                                "aweme_id": aid,
                                "title": title,
                                "status": "failed",
                                "stage": "failed",
                                "error_type": "archive_error",
                                "error_msg": err_msg,
                                "local_path": str(vp),
                            }],
                        )
                else:
                    await asyncio.to_thread(
                        AssetUpdateService.mark_transcribe_completed,
                        vp,
                        tp_path,
                        get_transcripts_path(),
                    )
                    _set_live_file(st, aid, title=title, status="completed", stage="转写完成")
                    await _write_state(
                        st,
                        entries=[{
                            "aweme_id": aid,
                            "title": title,
                            "status": "completed",
                            "stage": "transcribing",
                            "local_path": str(vp),
                            "clear_error": True,
                        }],
                        msg=f"{title[:20]} 转写完成",
                    )
            else:
                err_type_obj = getattr(res, "error_type", None)
                err_type = getattr(err_type_obj, "value", str(err_type_obj or "transcribe_error"))
                err_detail = str(getattr(res, "error", None) or "转写失败")
                err_msg = f"转写失败: {err_detail}"
                try:
                    await asyncio.to_thread(
                        AssetUpdateService.mark_transcribe_failed, vp, err_type, err_detail
                    )
                except Exception:  # noqa: BLE001 - 资产失败回写失败不影响任务账目结算
                    pass
                _set_live_file(st, aid, title=title, status="failed", stage=err_msg[:60])
                await _write_state(
                    st,
                    entries=[{
                        "aweme_id": aid,
                        "title": title,
                        "status": "failed",
                        "stage": "failed",
                        "error_type": err_type,
                        "error_msg": err_msg,
                        "local_path": str(vp) if vp.is_file() else None,
                    }],
                    msg=f"{title[:20]} 转写失败",
                )

    producer_t = asyncio.create_task(producer(), name=f"stream-producer-{st.task_id}")
    dl_ts = [
        asyncio.create_task(download_consumer(), name=f"stream-dl-{st.task_id}-{i}")
        for i in range(st.dl_conc)
    ]
    tr_ts = (
        [asyncio.create_task(transcribe_consumer(), name=f"stream-tr-{st.task_id}-{i}") for i in range(st.tr_conc)]
        if st.auto_transcribe
        else []
    )
    all_tasks: list[asyncio.Task[Any]] = [producer_t, *dl_ts, *tr_ts]

    async def _produce_and_signal_dl() -> None:
        await producer_t
        for _ in range(st.dl_conc):
            download_q.put_nowait(None)

    async def _drain_dl_and_signal_tr() -> None:
        await asyncio.gather(*dl_ts)
        if st.auto_transcribe and tr_ts:
            for _ in range(st.tr_conc):
                transcribe_q.put_nowait(None)

    async def _drain_tr() -> None:
        if tr_ts:
            await asyncio.gather(*tr_ts)

    try:
        # 正常路径接力发送哨兵（producer 完→dl 排空→tr 排空）；任一环节抛异常时
        # gather(return_exceptions=False) 立即向上传播，由 finally 取消并回收全部子任务。
        await asyncio.gather(
            _produce_and_signal_dl(),
            _drain_dl_and_signal_tr(),
            _drain_tr(),
        )
    finally:
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        await stream_client.aclose()


async def run_creator_stream_sync(
    worker: Any,
    task_id: str,
    *,
    uid: str,
    mode: str = "incremental",
    batch_size: int | None = None,
    orchestrator_factory: Any = None,
    cookie_pool: DouyinCookiePoolSession | None = None,
    retry_delays: list[float] | None = None,
    min_video_bytes: int = MIN_VIDEO_BYTES,
) -> None:
    norm_mode = mode if mode in ("incremental", "missing", "full") else "incremental"
    task_type = f"creator_sync_{norm_mode}"
    worker.task_type = task_type
    worker._mode = norm_mode

    creator_row = await asyncio.to_thread(_load_creator_row, uid)
    if not creator_row:
        raise RuntimeError(f"Creator not found: {uid}")
    platform = str(creator_row.get("platform") or "douyin")
    if platform != "douyin":
        raise RuntimeError(f"流式自动流水线仅支持抖音创作者，当前平台: {platform}")
    sec_user_id = str(creator_row.get("sec_user_id") or "").strip()
    if not sec_user_id:
        raise RuntimeError("创作者缺少 sec_user_id，无法拉取作品列表")

    nickname = str(creator_row.get("nickname") or uid)
    last_fetch_time = creator_row.get("last_fetch_time")
    plan = _resolve_sync_plan(norm_mode, batch_size, last_fetch_time)
    downloads_path = Path(get_download_path())
    folder_name, target_dir = await asyncio.to_thread(
        _build_folder, downloads_path, nickname, uid, sec_user_id
    )

    auto_transcribe = get_runtime_setting_bool("auto_transcribe", False)
    auto_delete = get_runtime_setting_bool("auto_delete", True)
    delays = list(retry_delays) if retry_delays is not None else _parse_retry_delays()
    try:
        page_interval = float(os.environ.get("MEDIA_TOOLS_PIPELINE_PAGE_INTERVAL", "1.0"))
    except ValueError:
        page_interval = 1.0
    dl_conc = max(1, min(8, get_runtime_setting_int("pipeline_download_concurrency", 3)))
    tr_conc = max(1, min(8, get_runtime_setting_int("pipeline_transcribe_concurrency", 2)))

    st = _StreamState(
        task_id=task_id,
        uid=uid,
        task_type=task_type,
        nickname=nickname,
        folder_name=folder_name,
        target_dir=target_dir,
        mode=norm_mode,
        batch_size=batch_size,
        skip_existing=bool(plan.get("skip_existing", True)),
        auto_transcribe=auto_transcribe,
        auto_delete=auto_delete,
        retry_delays=delays,
        page_interval=max(0.0, page_interval),
        dl_conc=dl_conc,
        tr_conc=tr_conc,
        min_video_bytes=min_video_bytes,
        run_start_ts=int(datetime.now(UTC).timestamp()),
    )

    debt_ids = _load_debt_ids(uid)
    if debt_ids:
        assets_for_debt = await asyncio.to_thread(_load_assets_map, debt_ids)
        debt_ids = [aid for aid in debt_ids if not _is_archived_healthy(assets_for_debt.get(aid))]
    debt_candidates = list(debt_ids)
    if norm_mode == "missing":
        for aid in await asyncio.to_thread(_load_missing_asset_ids, uid):
            if aid not in debt_candidates:
                debt_candidates.append(aid)
            if len(debt_candidates) >= _MAX_DEBT_FETCH:
                break

    own_pool = cookie_pool is None
    pool = cookie_pool or DouyinCookiePoolSession(page_size=_PAGE_SIZE, page_interval=page_interval)
    try:
        await pool.start()
        await _run_pipeline_workers(
            worker,
            st,
            creator_row=creator_row,
            plan=plan,
            debt_candidates=debt_candidates,
            cookie_pool=pool,
            orchestrator_factory=orchestrator_factory,
        )
    except AllDouyinCookiesUnavailableError:
        await suspend_for_cookie(
            task_id,
            task_type,
            "所有抖音 Cookie 均不可用，已暂停任务，更新或恢复 Cookie 后将自动续跑",
        )
        return
    finally:
        if own_pool:
            await pool.aclose()

    # 全部子任务正常退出后才进入终态对账与收尾
    with task_ledger.ledger_conn() as conn:
        items_map = task_ledger._load_items_map_in_conn(conn, [task_id])
        items_before = items_map.get(task_id, [])
        target_ids = set(st.discovered_set)

        if st.list_complete:
            stale_aids = [str(it["aweme_id"]) for it in items_before if str(it["aweme_id"]) not in target_ids]
            for start in range(0, len(stale_aids), 500):
                chunk = stale_aids[start : start + 500]
                placeholders = ",".join(["?"] * len(chunk))
                conn.execute(
                    f"DELETE FROM task_items WHERE task_id = ? AND aweme_id IN ({placeholders})",
                    (task_id, *chunk),
                )

        items_after_clean = task_ledger._load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        now_iso = datetime.now().isoformat()
        for it in items_after_clean:
            if it.get("status") in (task_ledger.ITEM_RUNNING, task_ledger.ITEM_PENDING):
                conn.execute(
                    "UPDATE task_items SET status = ?, stage = 'failed', error_msg = COALESCE(error_msg, ?), "
                    "error_type = COALESCE(error_type, 'interrupted'), updated_at = ? "
                    "WHERE task_id = ? AND aweme_id = ?",
                    (task_ledger.ITEM_FAILED, "任务结束时该作品仍未完成", now_iso, task_id, it["aweme_id"]),
                )

        settled_items = task_ledger._load_items_map_in_conn(conn, [task_id]).get(task_id, [])

    s = sum(1 for it in settled_items if it.get("status") == "completed")
    sk = sum(1 for it in settled_items if it.get("status") == "skipped")
    f_cnt = sum(1 for it in settled_items if it.get("status") == "failed")
    result_summary = {"success": s, "skipped": sk, "failed": f_cnt, "total": s + sk + f_cnt}

    missing_items = [
        {
            "aweme_id": str(it["aweme_id"]),
            "title": it.get("title") or str(it["aweme_id"]),
            "status": "failed",
            "reason": it.get("error_msg") or "失败",
            "error_type": it.get("error_type") or "",
            "attempts": int(it.get("attempts") or 0),
        }
        for it in settled_items
        if it.get("status") == "failed"
    ]
    failed_aids = {str(it["aweme_id"]) for it in settled_items if it.get("status") == "failed"}
    failed_debt_ids = list(dict.fromkeys(
        [str(it["aweme_id"]) for it in settled_items if it.get("status") == "failed"]
        + [d for d in st.unfetched_debt if d not in failed_aids]
    ))

    subtasks: list[dict[str, Any]] = []
    for it in settled_items[:100]:
        sub: dict[str, Any] = {
            "title": it.get("title") or str(it["aweme_id"]),
            "status": it.get("status") or "pending",
        }
        if it.get("status") == "failed":
            sub["error"] = it.get("error_msg") or ""
            sub["error_type"] = it.get("error_type") or ""
        lp_str = it.get("local_path")
        if lp_str and Path(str(lp_str)).exists():
            sub["video_path"] = str(lp_str)
        subtasks.append(sub)

    _save_debt_ids(uid, failed_debt_ids)

    if st.list_complete and batch_size is None:
        wm_ts = min(st.max_create_time or st.run_start_ts, st.run_start_ts)
        if wm_ts > 0:
            await asyncio.to_thread(
                _update_last_fetch_time_if_newer, uid, datetime.fromtimestamp(wm_ts, tz=UTC)
            )

    await _write_state(
        st,
        progress=min(0.97, st.calc_progress()),
        msg="正在汇总同步结果...",
        stage="auditing",
        extra_payload={
            "_list_complete": True,
            "missing_items": missing_items,
            "debt_aweme_ids": failed_debt_ids,
        },
    )

    if st.fetch_error_text and s + sk == 0:
        await worker.finalize_failure(
            f"获取作品列表失败：{st.fetch_error_text[:60]}",
            error_msg=st.fetch_error_text,
            result_summary=result_summary,
            subtasks=subtasks,
        )
    elif f_cnt == 0:
        msg = f"同步完成：成功 {s} 个，跳过 {sk} 个" if (s or sk) else "同步完成：暂无新作品"
        await worker.finalize_success(msg, result_summary=result_summary, subtasks=subtasks)
    else:
        await worker.finalize_partial(
            f"同步完成：成功 {s} 个，跳过 {sk} 个，失败 {f_cnt} 个（失败项已记入欠账，下轮自动补下）",
            error_msg=f"{f_cnt} 个作品处理失败",
            result_summary=result_summary,
            subtasks=subtasks,
        )
