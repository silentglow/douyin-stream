from __future__ import annotations

"""阶段 3：DB 持久队列 + 优先级调度 + 全局并发闸门 + 单博主互斥 + Cookie 自愈恢复。

所有队列 SQL 集中在本模块（workers/ 不直接写 task_queue.status）。
开关 ``auto_pipeline_enabled`` 默认关闭；队列里的托管任务通过
``payload.managed_by == "auto_queue"`` 标识，即使账本开关关闭也走账本事务保护。
"""

import asyncio
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Any

from media_tools.core import background
from media_tools.core.config import (
    get_pipeline_max_concurrent_tasks,
    is_auto_pipeline_enabled,
)
from media_tools.scheduler import ledger as task_ledger

logger = logging.getLogger(__name__)

MANAGED_BY = task_ledger.MANAGED_BY_VALUE
SUSPEND_COOKIE_REASON = "douyin_cookie_expired"

_MODE_STRENGTH = {"incremental": 1, "missing": 2, "full": 3}
_COOKIE_RECHECK_INTERVAL_SECONDS = 30.0


def _now_iso() -> str:
    return datetime.now().isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _parse_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return {}


def normalize_creator_mode(task_type: str, params: dict[str, Any]) -> str:
    mode = str(params.get("mode") or "").strip().lower()
    if mode not in _MODE_STRENGTH:
        suffix = str(task_type or "").removeprefix("creator_sync_")
        mode = suffix if suffix in _MODE_STRENGTH else "incremental"
    return mode


def _extract_creator_uid(payload: dict[str, Any], task_type: str) -> str:
    direct = str(payload.get("creator_uid") or "").strip()
    if direct:
        return direct
    if str(task_type or "").startswith("creator_sync"):
        uid = str(payload.get("uid") or "").strip()
        if uid:
            return uid
        params = payload.get("params")
        if isinstance(params, dict):
            return str(params.get("uid") or "").strip()
    return ""


def _build_creator_payload(clean_params: dict[str, Any], creator_uid: str, source: str) -> dict[str, Any]:
    extra: dict[str, Any] = {
        "managed_by": MANAGED_BY,
        "source": source,
        "_list_complete": False,
        "_retry_count": 0,
    }
    if creator_uid:
        extra["creator_uid"] = creator_uid
    return task_ledger.build_initial_payload(clean_params, "排队等待中...", extra)


def _merge_pending_creator_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    clean_params: dict[str, Any],
    new_mode: str,
    new_priority: int,
    source: str,
) -> tuple[str, dict[str, Any]]:
    task_id = str(row["task_id"])
    payload = _parse_dict(row["payload"])
    old_mode = normalize_creator_mode(str(row["task_type"]), payload.get("params") or payload)
    best_mode = old_mode if _MODE_STRENGTH[old_mode] >= _MODE_STRENGTH[new_mode] else new_mode

    old_params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    old_batch = old_params.get("batch_size", payload.get("batch_size"))
    new_batch = clean_params.get("batch_size")
    merged_batch: int | None
    if "batch_size" not in clean_params:
        merged_batch = int(old_batch) if old_batch is not None else None
    elif old_batch is None or new_batch is None:
        merged_batch = None
    else:
        try:
            merged_batch = max(int(old_batch), int(new_batch))
        except (TypeError, ValueError):
            merged_batch = new_batch

    merged_params = {**old_params, **clean_params, "mode": best_mode, "batch_size": merged_batch}
    for k in ("params", "msg", "pipeline_progress"):
        merged_params.pop(k, None)
    merged_params = task_ledger.clean_request_params(merged_params)

    best_priority = max(int(row["priority"] or 0), int(new_priority))
    payload.update(merged_params)
    payload["mode"] = best_mode
    payload["batch_size"] = merged_batch
    payload["params"] = dict(merged_params)
    payload["managed_by"] = MANAGED_BY
    payload["coalesce_sources"] = sorted({str(payload.get("source") or ""), source} - {""})
    payload["msg"] = f"已合并重复同步请求（{best_mode}），排队等待中..."

    now = _now_iso()
    conn.execute(
        "UPDATE task_queue SET task_type = ?, priority = ?, payload = ?, update_time = ?, "
        "revision = COALESCE(revision, 0) + 1 WHERE task_id = ?",
        (f"creator_sync_{best_mode}", best_priority, json.dumps(payload, ensure_ascii=False), now, task_id),
    )
    snap = task_ledger.refresh_serialized_in_conn(conn, task_id)
    assert snap is not None
    return task_id, snap


def enqueue_task_sync(
    task_type: str,
    params: dict[str, Any],
    *,
    task_id: str | None = None,
    priority: int = 0,
    coalesce: bool = True,
    source: str = "manual",
) -> tuple[str, bool]:
    """同步投递任务到持久队列（可在主 loop、APScheduler 线程或测试线程中调用）。

    返回 ``(task_id, is_new)``。同一博主：
    - 已有托管 PENDING：合并参数（取更宽 mode、更高 priority、更大 batch_size），不新增行；
    - 正在 RUNNING 或 Cookie 挂起 PAUSED：同模式直接合并跳过；更宽 mode 最多排 1 个后续 PENDING；
    - 不同博主互不影响，各自按 priority DESC, create_time ASC 排队。
    """
    clean_params = task_ledger.clean_request_params(params or {})
    is_creator = str(task_type or "").startswith("creator_sync")
    creator_uid = str(clean_params.get("uid") or "").strip() if is_creator else ""
    if is_creator and not creator_uid:
        raise ValueError("creator_sync 任务缺少 uid")

    norm_type = task_type
    mode = ""
    if is_creator:
        mode = normalize_creator_mode(task_type, clean_params)
        clean_params["mode"] = mode
        norm_type = f"creator_sync_{mode}"
    norm_priority = int(priority or clean_params.get("priority") or 0)
    clean_params.pop("priority", None)
    clean_params.pop("managed_by", None)

    snapshots: list[dict[str, Any]] = []
    created_tid = task_id or str(uuid.uuid4())
    is_new = True
    result_tid = created_tid

    with task_ledger.ledger_conn() as conn:
        if is_creator and coalesce:
            rows = conn.execute(
                "SELECT task_id, task_type, status, priority, payload FROM task_queue "
                "WHERE status IN ('PENDING', 'RUNNING', 'PAUSED') AND task_type LIKE 'creator_sync%' "
                "ORDER BY create_time ASC, rowid ASC"
            ).fetchall()
            matching = [
                r for r in rows if _extract_creator_uid(_parse_dict(r["payload"]), str(r["task_type"])) == creator_uid
            ]
            pending_rows = [r for r in matching if r["status"] == "PENDING" and task_ledger.is_pipeline_managed_payload(r["payload"])]
            if pending_rows:
                result_tid, snap = _merge_pending_creator_row(
                    conn, pending_rows[0], clean_params, mode, norm_priority, source
                )
                is_new = False
                snapshots.append(snap)

            if is_new:
                active_rows = [
                    r
                    for r in matching
                    if task_ledger.is_pipeline_managed_payload(r["payload"])
                    and (
                        r["status"] == "RUNNING"
                        or (
                            r["status"] == "PAUSED"
                            and _parse_dict(r["payload"]).get("suspend_reason") == SUSPEND_COOKIE_REASON
                        )
                    )
                ]
                if active_rows:
                    running_modes = {
                        normalize_creator_mode(str(r["task_type"]), _parse_dict(r["payload"]).get("params") or {})
                        for r in active_rows
                    }
                    max_running_strength = max(_MODE_STRENGTH.get(m, 1) for m in running_modes)
                    if _MODE_STRENGTH[mode] <= max_running_strength:
                        result_tid = str(active_rows[0]["task_id"])
                        is_new = False

        if is_new:
            payload = _build_creator_payload(clean_params, creator_uid, source)
            for k, v in clean_params.items():
                payload.setdefault(k, v)
            now = _now_iso()
            conn.execute(
                """INSERT INTO task_queue
                   (task_id, task_type, payload, status, progress, create_time, update_time,
                    priority, revision, auto_retry, next_run_at)
                   VALUES (?, ?, ?, 'PENDING', 0.0, ?, ?, ?, 1, 0, NULL)""",
                (created_tid, norm_type, json.dumps(payload, ensure_ascii=False), now, now, norm_priority),
            )
            task_ledger.seed_items_from_params_in_conn(conn, created_tid, norm_type, clean_params)
            snap = task_ledger.refresh_serialized_in_conn(conn, created_tid)
            if snap:
                snapshots.append(snap)

    for snap in snapshots:
        task_ledger.broadcast_snapshot_threadsafe(snap)
    wake_pipeline_dispatcher_threadsafe()
    return result_tid, is_new


async def enqueue_task(
    task_type: str,
    params: dict[str, Any],
    *,
    task_id: str | None = None,
    priority: int = 0,
    coalesce: bool = True,
    source: str = "manual",
) -> tuple[str, bool]:
    return enqueue_task_sync(
        task_type,
        params,
        task_id=task_id,
        priority=priority,
        coalesce=coalesce,
        source=source,
    )


def requeue_task_sync(
    task_id: str,
    *,
    preserve_completed: bool = True,
    next_run_delay: float = 0.0,
    clear_suspend: bool = True,
    msg: str | None = None,
    inc_retry: bool = False,
    shutdown_requeue: bool = False,
    require_statuses: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    snap: dict[str, Any] | None = None
    with task_ledger.ledger_conn() as conn:
        row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if require_statuses is not None and str(row["status"]) not in require_statuses:
            return None
        payload = _parse_dict(row["payload"])
        payload.setdefault("managed_by", MANAGED_BY)
        payload["params"] = task_ledger.extract_original_params(payload)
        for key in ("result_summary", "subtasks", "missing_items", "error_msg"):
            payload.pop(key, None)
        payload.pop("pending_modes", None)
        payload.pop("total", None)
        payload.pop("completed", None)
        payload.pop("failed", None)
        payload["_list_complete"] = False
        payload["_resumed"] = True
        payload["_shutdown_requeue"] = bool(shutdown_requeue)
        if clear_suspend:
            payload.pop("suspend_reason", None)
        if inc_retry:
            payload["_retry_count"] = int(payload.get("_retry_count") or 0) + 1

        now = datetime.now()
        now_iso = now.isoformat()
        conn.execute(
            "UPDATE task_items SET status = ?, updated_at = ? WHERE task_id = ? AND status = 'running'",
            (task_ledger.ITEM_PENDING, now_iso, task_id),
        )
        if preserve_completed:
            conn.execute(
                "UPDATE task_items SET status = ?, error_msg = NULL, error_type = NULL, updated_at = ? "
                "WHERE task_id = ? AND status = 'failed'",
                (task_ledger.ITEM_PENDING, now_iso, task_id),
            )
        else:
            conn.execute(
                "UPDATE task_items SET status = ?, stage = 'created', error_msg = NULL, error_type = NULL, "
                "attempts = 0, updated_at = ? WHERE task_id = ?",
                (task_ledger.ITEM_PENDING, now_iso, task_id),
            )

        items_after = task_ledger._load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        summary = task_ledger.summarize_items(items_after)
        settled = summary["success"] + summary["skipped"] + summary["failed"]
        total_items = summary["discovered"]
        base_progress = min(0.9, 0.85 * settled / total_items) if total_items > 0 and preserve_completed else 0.0

        next_run_at = (now + timedelta(seconds=float(next_run_delay))).isoformat() if next_run_delay > 0 else None
        msg_text = msg or ("任务已重新加入持久队列，保留已完成进度续跑..." if preserve_completed else "任务已重新加入持久队列...")
        payload["msg"] = msg_text
        conn.execute(
            """UPDATE task_queue
               SET status = 'PENDING', progress = ?, payload = ?, error_msg = NULL,
                   update_time = ?, end_time = NULL, next_run_at = ?,
                   revision = COALESCE(revision, 0) + 1
               WHERE task_id = ?""",
            (base_progress, json.dumps(payload, ensure_ascii=False), now_iso, next_run_at, task_id),
        )
        snap = task_ledger.refresh_serialized_in_conn(conn, task_id)

    if snap:
        task_ledger.broadcast_snapshot_threadsafe(snap)
    wake_pipeline_dispatcher_threadsafe()
    return snap


async def requeue_task(
    task_id: str,
    *,
    preserve_completed: bool = True,
    next_run_delay: float = 0.0,
    clear_suspend: bool = True,
    msg: str | None = None,
    inc_retry: bool = False,
    shutdown_requeue: bool = False,
) -> dict[str, Any] | None:
    return requeue_task_sync(
        task_id,
        preserve_completed=preserve_completed,
        next_run_delay=next_run_delay,
        clear_suspend=clear_suspend,
        msg=msg,
        inc_retry=inc_retry,
        shutdown_requeue=shutdown_requeue,
    )


def recover_startup_tasks() -> set[str]:
    """服务启动时接管上次未跑完的托管任务（崩溃残留的 RUNNING 回到 PENDING）。"""
    protected_ids: set[str] = set()
    snapshots: list[dict[str, Any]] = []
    now = datetime.now()
    now_iso = now.isoformat()
    with task_ledger.ledger_conn() as conn:
        rows = conn.execute("SELECT * FROM task_queue WHERE status IN ('RUNNING', 'PENDING', 'CANCELLED')").fetchall()
        for row in rows:
            payload = _parse_dict(row["payload"])
            if not task_ledger.is_pipeline_managed_payload(payload):
                continue
            tid = str(row["task_id"])
            status = str(row["status"])
            protected_ids.add(tid)
            if status == "PENDING":
                continue
            if status == "CANCELLED" and not payload.get("_shutdown_requeue"):
                continue
            conn.execute(
                "UPDATE task_items SET status = 'pending', error_msg = NULL, error_type = NULL, updated_at = ? "
                "WHERE task_id = ? AND status IN ('running', 'failed')",
                (now_iso, tid),
            )
            payload["_list_complete"] = False
            payload["_resumed"] = True
            payload.pop("result_summary", None)
            payload.pop("subtasks", None)
            payload["msg"] = "服务重启，自动接管未完成任务续跑中..."
            items_after = task_ledger._load_items_map_in_conn(conn, [tid]).get(tid, [])
            summary = task_ledger.summarize_items(items_after)
            settled = summary["success"] + summary["skipped"] + summary["failed"]
            base_progress = min(0.9, 0.85 * settled / summary["discovered"]) if summary["discovered"] else 0.0
            conn.execute(
                "UPDATE task_queue SET status = 'PENDING', progress = ?, payload = ?, error_msg = NULL, "
                "end_time = NULL, next_run_at = NULL, update_time = ?, revision = COALESCE(revision, 0) + 1 "
                "WHERE task_id = ?",
                (base_progress, json.dumps(payload, ensure_ascii=False), now_iso, tid),
            )
            snap = task_ledger.refresh_serialized_in_conn(conn, tid)
            if snap:
                snapshots.append(snap)
    for snap in snapshots:
        task_ledger.broadcast_snapshot_threadsafe(snap)
    return protected_ids


def suspend_for_cookie_sync(task_id: str, task_type: str, msg: str) -> dict[str, Any] | None:
    snap: dict[str, Any] | None = None
    with task_ledger.ledger_conn() as conn:
        row = conn.execute("SELECT status, payload FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        cur_payload = _parse_dict(row["payload"])
        cur_stage = ((cur_payload.get("pipeline_progress") or {}).get("stage")) or "downloading"
        res = task_ledger.write_task_state_in_conn(
            conn,
            task_id,
            status="PAUSED",
            msg=msg,
            task_type=task_type,
            stage=cur_stage,
            allowed_from_statuses=("RUNNING", "PENDING"),
        )
        if res is None:
            return None
        base = task_ledger._parse_payload(res["payload"])
        base["suspend_reason"] = SUSPEND_COOKIE_REASON
        base["managed_by"] = MANAGED_BY
        base["subtasks"] = []
        base.pop("result_summary", None)
        conn.execute(
            "UPDATE task_queue SET payload = ?, revision = COALESCE(revision, 0) + 1 WHERE task_id = ?",
            (json.dumps(base, ensure_ascii=False), task_id),
        )
        conn.execute(
            "UPDATE task_items SET status = 'pending', updated_at = ? WHERE task_id = ? AND status = 'running'",
            (_now_iso(), task_id),
        )
        snap = task_ledger.refresh_serialized_in_conn(conn, task_id)
    return snap


async def suspend_for_cookie(task_id: str, task_type: str, msg: str) -> dict[str, Any] | None:
    snap = suspend_for_cookie_sync(task_id, task_type, msg)
    if snap:
        await task_ledger.broadcast_serialized(snap)
    return snap


def notify_douyin_cookie_available() -> None:
    """外部（新增 Cookie / Cookie 自检通过）通知调度器立即检查并恢复挂起任务。"""
    _dispatcher._cookie_check_requested = True
    wake_pipeline_dispatcher_threadsafe()


def wake_pipeline_dispatcher_threadsafe() -> None:
    loop = background.get_main_loop()
    if loop is not None and loop.is_running():
        try:
            loop.call_soon_threadsafe(_dispatcher.wakeup)
        except RuntimeError:
            pass


class PersistentQueueDispatcher:
    """持久队列调度循环：按 priority DESC, create_time ASC 出队，全局并发闸门 + 单博主互斥。"""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}
        self._wake: asyncio.Event | None = None
        self._loop_task: asyncio.Task | None = None
        self._stop = False
        self._cookie_check_requested = False
        self._last_cookie_recheck = 0.0
        self._checker_override: Any = None

    def start(self) -> None:
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop = False
        self._wake = asyncio.Event()
        self._loop_task = background.create(self.run_forever(), name="pipeline-dispatcher")

    async def stop(self) -> None:
        self._stop = True
        self.wakeup()
        if self._loop_task is not None and not self._loop_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._loop_task), timeout=3.0)
            except TimeoutError:
                if self._loop_task and not self._loop_task.done():
                    self._loop_task.cancel()
            except asyncio.CancelledError:
                if self._loop_task and not self._loop_task.done():
                    self._loop_task.cancel()
                raise
            except Exception:  # noqa: BLE001 - 停止调度器时忽略循环内残留异常
                if self._loop_task and not self._loop_task.done():
                    self._loop_task.cancel()
        self._loop_task = None

    def wakeup(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def run_forever(self) -> None:
        self._wake = asyncio.Event()
        self._stop = False
        try:
            while not self._stop:
                try:
                    await self.tick_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 调度循环任何异常都不应退出导致队列停摆
                    logger.exception("持久队列调度 tick 异常: %s", exc)
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise

    def _prune_finished_tasks(self) -> None:
        done_ids = [tid for tid, t in self._tasks.items() if t.done()]
        for tid in done_ids:
            self._tasks.pop(tid, None)

    async def tick_once(self) -> list[str]:
        if not is_auto_pipeline_enabled():
            return []
        self._prune_finished_tasks()
        await self._maybe_resume_cookie_suspended()

        started: list[str] = []
        max_conc = get_pipeline_max_concurrent_tasks()
        while len(self._tasks) < max_conc and not self._stop:
            claimed = self._claim_one_sync()
            if claimed is None:
                break
            task_id, task_type, params, snap = claimed
            from media_tools.douyin.core.cancel_registry import clear_cancel_event
            from media_tools.scheduler.dispatcher import build_worker_coroutine
            from media_tools.scheduler.state import (
                _register_background_task,
                clear_task_deletion,
                clear_task_pause_request,
            )

            clear_task_pause_request(task_id)
            clear_cancel_event(task_id)
            clear_task_deletion(task_id)
            try:
                worker_coro = build_worker_coroutine(task_id, task_type, params)
            except Exception as exc:  # noqa: BLE001 - 无法构造 worker 的任务直接判失败并继续调度其他任务
                await task_ledger.fail_task(task_id, task_type, f"不支持的任务类型: {exc}")
                continue

            async def _run_guarded(coro=worker_coro, tid=task_id):
                try:
                    await coro
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - BaseWorker 内部已处理，这里兜底防未捕获异常泄漏
                    logger.exception("托管任务执行未捕获异常 task_id=%s", tid)

            t = _register_background_task(task_id, _run_guarded())
            self._tasks[task_id] = t

            def _on_done(_t: asyncio.Task, tid: str = task_id) -> None:
                self._tasks.pop(tid, None)
                self.wakeup()
                try:
                    asyncio.get_running_loop().create_task(self._after_managed_done(tid))
                except RuntimeError:
                    pass

            t.add_done_callback(_on_done)
            await task_ledger.broadcast_serialized(snap)
            started.append(task_id)
        return started

    def _claim_one_sync(self) -> tuple[str, str, dict[str, Any], dict[str, Any]] | None:
        now = datetime.now()
        now_iso = now.isoformat()
        claimed_cuids: set[str] = set()
        with task_ledger.ledger_conn() as conn:
            running_rows = conn.execute("SELECT task_type, payload FROM task_queue WHERE status = 'RUNNING'").fetchall()
            active_cuids = {
                cuid
                for r in running_rows
                for cuid in [_extract_creator_uid(_parse_dict(r["payload"]), str(r["task_type"]))]
                if cuid
            }
            active_cuids.update(
                cuid
                for tid in self._tasks
                if (cuid := self._creator_uid_for_task(conn, tid))
            )

            candidates = conn.execute(
                "SELECT * FROM task_queue WHERE status = 'PENDING' "
                "AND (next_run_at IS NULL OR next_run_at <= ?) "
                "ORDER BY COALESCE(priority, 0) DESC, create_time ASC, rowid ASC LIMIT 100",
                (now_iso,),
            ).fetchall()
            for row in candidates:
                tid = str(row["task_id"])
                if tid in self._tasks:
                    continue
                payload = _parse_dict(row["payload"])
                if not task_ledger.is_pipeline_managed_payload(payload):
                    continue
                ttype = str(row["task_type"] or "")
                cuid = _extract_creator_uid(payload, ttype)
                if cuid and (cuid in active_cuids or cuid in claimed_cuids):
                    continue
                cur = conn.execute(
                    "UPDATE task_queue SET status = 'RUNNING', start_time = COALESCE(start_time, ?), "
                    "end_time = NULL, next_run_at = NULL, update_time = ?, revision = COALESCE(revision, 0) + 1 "
                    "WHERE task_id = ? AND status = 'PENDING'",
                    (now_iso, now_iso, tid),
                )
                if cur.rowcount != 1:
                    continue
                claimed_cuids.add(cuid)
                if cuid:
                    active_cuids.add(cuid)
                snap = task_ledger.refresh_serialized_in_conn(conn, tid)
                if snap is None:
                    continue
                params = task_ledger.extract_original_params(payload)
                return tid, ttype, params, snap
        return None

    def _creator_uid_for_task(self, conn: sqlite3.Connection, task_id: str) -> str:
        row = conn.execute("SELECT task_type, payload FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            return ""
        return _extract_creator_uid(_parse_dict(row["payload"]), str(row["task_type"]))

    async def _after_managed_done(self, task_id: str) -> None:
        from media_tools.douyin.core.cancel_registry import is_task_cancelled
        from media_tools.scheduler.state import is_task_pause_requested

        if background.is_shutting_down() or is_task_pause_requested(task_id) or is_task_cancelled(task_id):
            return
        conn = None
        try:
            from media_tools.store.db import open_db_connection

            conn = open_db_connection()
            row = conn.execute("SELECT status, task_type, payload FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        except sqlite3.Error:
            return
        finally:
            if conn is not None:
                conn.close()
        if row is None or str(row["status"]) != "FAILED":
            return
        payload = _parse_dict(row["payload"])
        if not task_ledger.is_pipeline_managed_payload(payload):
            return
        retry_count = int(payload.get("_retry_count") or 0)
        if retry_count >= 2:
            return
        delay = 5.0 * (2**retry_count)
        requeue_task_sync(
            task_id,
            preserve_completed=True,
            next_run_delay=delay,
            clear_suspend=True,
            msg=f"任务异常失败，{delay:.0f}s 后自动重试 ({retry_count + 1}/2)",
            inc_retry=True,
            require_statuses=("FAILED",),
        )

    async def _maybe_resume_cookie_suspended(self) -> int:
        conn = None
        try:
            from media_tools.store.db import open_db_connection

            conn = open_db_connection()
            rows = conn.execute("SELECT task_id, payload FROM task_queue WHERE status = 'PAUSED'").fetchall()
        except sqlite3.Error:
            return 0
        finally:
            if conn is not None:
                conn.close()

        suspended_ids = [
            str(r["task_id"])
            for r in rows
            if _parse_dict(r["payload"]).get("suspend_reason") == SUSPEND_COOKIE_REASON
            and task_ledger.is_pipeline_managed_payload(_parse_dict(r["payload"]))
        ]
        if not suspended_ids:
            return 0

        now_mono = asyncio.get_running_loop().time()
        forced = self._cookie_check_requested
        if not forced and now_mono - self._last_cookie_recheck < _COOKIE_RECHECK_INTERVAL_SECONDS:
            return 0
        self._cookie_check_requested = False
        self._last_cookie_recheck = now_mono

        valid_found = await self._has_valid_cookie_for_resume()
        if not valid_found:
            return 0
        resumed = 0
        for tid in suspended_ids:
            snap = requeue_task_sync(
                tid,
                preserve_completed=True,
                next_run_delay=0.0,
                clear_suspend=True,
                msg="检测到可用抖音 Cookie，自动恢复任务",
                require_statuses=("PAUSED",),
            )
            if snap is not None:
                resumed += 1
        if resumed:
            logger.info("Cookie 恢复可用，已自动重新入队 %d 个挂起任务", resumed)
        return resumed

    async def _has_valid_cookie_for_resume(self) -> bool:
        from media_tools.douyin.core.cookie_check import check_douyin_cookie

        checker = self._checker_override or check_douyin_cookie
        candidates: list[str] = []
        try:
            from media_tools.core.cookie_manager import get_cookie_manager

            cm = get_cookie_manager()
            active = cm.get_active_account("douyin")
            if active and active.cookie_data:
                candidates.append(active.cookie_data)
            for acc in cm.list_accounts("douyin"):
                if acc.status == "active" and acc.cookie_data and acc.cookie_data not in candidates:
                    candidates.append(acc.cookie_data)
            from media_tools.douyin.core.config_mgr import get_config

            primary = str(get_config().get_cookie() or "").strip()
            if primary and primary not in candidates:
                candidates.append(primary)
        except Exception:  # noqa: BLE001 - 账号池读取异常不阻塞其他候选
            logger.warning("读取抖音 Cookie 池失败", exc_info=True)

        for cookie in candidates[:5]:
            try:
                try:
                    coro = checker(cookie, timeout=6.0)
                except TypeError:
                    coro = checker(cookie)
                res = await asyncio.wait_for(coro, timeout=8.0)
            except Exception as exc:  # noqa: BLE001 - 自检异常视为本次不可用继续试下一个
                logger.warning("Cookie 自动恢复自检异常: %s", exc)
                continue
            if getattr(res, "valid", False):
                return True
        return False


_dispatcher = PersistentQueueDispatcher()


def get_pipeline_dispatcher() -> PersistentQueueDispatcher:
    return _dispatcher
