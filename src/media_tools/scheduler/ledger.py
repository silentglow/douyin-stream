from __future__ import annotations

"""阶段 1：统一任务进度账本（task_ledger_enabled 开关默认关闭）。

设计原则：
1. 数据库只增不改：新增 task_items 表与 task_queue.revision 列，不改旧列语义。
2. 开关默认关闭：is_ledger_enabled() 为 False 时，ops / REST 完全走原代码路径，
   不读写 task_items、不引用 revision 列，保证随时可切回旧展示。
3. 单一写入事务：task_items、task_queue、revision 在同一事务提交；使用独立短连接
   （避免线程本地缓存连接的嵌套 with 提前 commit 外层事务）。
4. REST 与 WS 共用 serialize_task：绝不调用 build_pipeline_progress 做比例估算。
"""

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from media_tools.core.config import get_runtime_setting_bool
from media_tools.store.db import get_db_path, open_db_connection

logger = logging.getLogger(__name__)

LEDGER_SETTING_KEY = "task_ledger_enabled"
MANAGED_BY_KEY = "managed_by"
MANAGED_BY_VALUE = "auto_queue"
ITEM_COMPLETED = "completed"
ITEM_SKIPPED = "skipped"
ITEM_FAILED = "failed"
ITEM_RUNNING = "running"
ITEM_PENDING = "pending"

ITEM_STATUSES = (
    ITEM_COMPLETED,
    ITEM_SKIPPED,
    ITEM_FAILED,
    ITEM_RUNNING,
    ITEM_PENDING,
)

TERMINAL_TASK_STATUSES = ("COMPLETED", "FAILED", "CANCELLED", "PARTIAL_FAILED")

# task_items 表达转写结果（而非下载落盘结果）的任务类型
LOCAL_TRANSCRIBE_TASK_TYPES = frozenset({"local_transcribe", "creator_transcribe"})

# 处于这些非下载展示阶段时，文件行的实时状态以 worker 上报的 pp["files"] 为准（不污染 task_items 落盘口径）
NON_DOWNLOAD_DISPLAY_STAGES = frozenset({"transcribing", "uploading", "exporting", "cleanup"})

# 运行过程中产生/变化的键，不属于用户原始入参
RUNTIME_PAYLOAD_KEYS = frozenset(
    {
        "msg",
        "params",
        "result_summary",
        "subtasks",
        "total",
        "completed",
        "failed",
        "pipeline_progress",
        "missing_items",
        "error_msg",
        "_retry_count",
        "_resumed",
        "_list_complete",
        "_shutdown_requeue",
        "cleanup_failed_count",
        "cleanup_failed_paths",
        "cleanup_retry_at",
        "cleanup_deleted_count",
        "export_file",
        "export_status",
        "pending_modes",
        "debt_aweme_ids",
        "suspend_reason",
        "coalesce_sources",
    }
)

STAGE_LABELS = {
    "created": "等待中",
    "fetching": "获取列表",
    "auditing": "整理核对中",
    "downloading": "下载中",
    "uploading": "上传中",
    "transcribing": "转写中",
    "exporting": "导出中",
    "cleanup": "清理中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}

_STAGE_ALIASES = {
    "download": "downloading",
    "transcribe": "transcribing",
    "export": "exporting",
    "done": "completed",
    "success": "completed",
    "error": "failed",
    "canceled": "cancelled",
    "scanning": "fetching",
    "listing": "fetching",
    "queued": "created",
    "upload": "uploading",
}


def is_ledger_enabled() -> bool:
    """读取账本开关（SystemSettings 缓存 5 秒，默认关闭走老路）。"""
    try:
        return get_runtime_setting_bool(LEDGER_SETTING_KEY, False)
    except Exception:  # noqa: BLE001 - 配置读取异常时安全回退旧路径
        return False


def is_pipeline_managed_payload(payload: dict[str, Any] | str | None) -> bool:
    data = _parse_payload(payload)
    return data.get(MANAGED_BY_KEY) == MANAGED_BY_VALUE


def is_task_pipeline_managed(task_id: str) -> bool:
    if not task_id:
        return False
    conn = None
    try:
        conn = open_db_connection()
        row = conn.execute("SELECT payload FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        return bool(row) and is_pipeline_managed_payload(row["payload"])
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def should_use_ledger(task_id: str) -> bool:
    return is_ledger_enabled() or is_task_pipeline_managed(task_id)


def _now_iso() -> str:
    return datetime.now().isoformat()


@contextmanager
def ledger_conn(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """独立短连接 + BEGIN IMMEDIATE，保证多表写入原子提交，退出时自动关闭。

    不使用 store.db.get_db_connection() 的线程本地共享连接，防止嵌套 with 提前提交。
    """
    conn = open_db_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:  # noqa: BLE001 - 事务边界统一回滚并原样抛出任何写入异常
        with _suppress_sqlite():
            conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def _suppress_sqlite():
    try:
        yield
    except sqlite3.Error:
        pass


def normalize_stage(stage: str | None, status: str = "") -> str:
    """统一阶段枚举；cancelled 永远不映射为 failed，cleanup 独立保留。"""
    st = (status or "").upper()
    if st == "CANCELLED":
        return "cancelled"
    if st == "COMPLETED":
        return "completed"
    if st == "FAILED":
        return "failed"
    raw = (stage or "").strip().lower()
    if raw in ("cancelled", "canceled"):
        return "cancelled"
    if not raw:
        return "created" if st in ("PENDING", "") else "downloading"
    if raw in STAGE_LABELS:
        return raw
    return _STAGE_ALIASES.get(raw, raw)


def extract_original_params(payload: dict[str, Any] | None) -> dict[str, Any]:
    """从任务 payload 中提取不可变的原始入参（优先读 params 快照）。"""
    if not isinstance(payload, dict):
        return {}
    params = payload.get("params")
    source = params if isinstance(params, dict) else payload
    return {k: v for k, v in source.items() if k not in RUNTIME_PAYLOAD_KEYS}


def clean_request_params(request_params: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(request_params, dict):
        return {}
    return {k: v for k, v in request_params.items() if k not in RUNTIME_PAYLOAD_KEYS and k != MANAGED_BY_KEY}


def build_initial_payload(
    request_params: dict[str, Any] | None,
    msg: str = "",
    extra_runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """params 快照与运行进度分开存；顶层仍保留原始键以便切回旧代码后 resume/rerun 可用。"""
    clean = clean_request_params(request_params)
    payload: dict[str, Any] = {**clean, "params": dict(clean), "msg": msg}
    if extra_runtime:
        for k, v in extra_runtime.items():
            if k not in ("params",) and not k.startswith("__"):
                payload[k] = v
    return payload


# ---------------------------------------------------------------------------
# 序列化器（REST / WS / DB payload 共用）
# ---------------------------------------------------------------------------


def _load_items_map_in_conn(conn: sqlite3.Connection, task_ids: Iterable[str]) -> dict[str, list[dict]]:
    ids = [str(t) for t in task_ids if t]
    if not ids:
        return {}
    result: dict[str, list[dict]] = {tid: [] for tid in ids}
    # 分批查询，避免 SQLite 变量上限
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        placeholders = ",".join(["?"] * len(chunk))
        try:
            rows = conn.execute(
                f"SELECT * FROM task_items WHERE task_id IN ({placeholders}) ORDER BY updated_at DESC, rowid DESC",
                tuple(chunk),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        for row in rows:
            item = dict(row)
            result.setdefault(str(item["task_id"]), []).append(item)
    return result


def load_items_map_sync(task_ids: Iterable[str], db_path: str | None = None) -> dict[str, list[dict]]:
    ids = [str(t) for t in task_ids if t]
    if not ids:
        return {}
    conn = open_db_connection(db_path)
    try:
        return _load_items_map_in_conn(conn, ids)
    finally:
        conn.close()


def summarize_items(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = {ITEM_COMPLETED: 0, ITEM_SKIPPED: 0, ITEM_FAILED: 0, ITEM_RUNNING: 0, ITEM_PENDING: 0}
    for item in items:
        st = item.get("status")
        if st in counts:
            counts[st] += 1
    success = counts[ITEM_COMPLETED]
    skipped = counts[ITEM_SKIPPED]
    failed = counts[ITEM_FAILED]
    running = counts[ITEM_RUNNING]
    pending = counts[ITEM_PENDING]
    # 恒等式：五桶之和严格等于已发现条目数
    discovered = success + skipped + failed + running + pending
    return {
        "success": success,
        "skipped": skipped,
        "failed": failed,
        "running": running,
        "pending": pending,
        "discovered": discovered,
    }


def _item_to_file_entry(item: dict[str, Any], live_stage_map: dict[str, str]) -> dict[str, Any]:
    st = item.get("status") or ITEM_PENDING
    stage_code = normalize_stage(item.get("stage"), "")
    title = item.get("title") or item.get("aweme_id") or ""
    entry: dict[str, Any] = {"title": title, "status": st}
    if st == ITEM_RUNNING:
        stage_text = live_stage_map.get(str(title)) or STAGE_LABELS.get(stage_code, "处理中")
        bytes_done = item.get("bytes_done")
        bytes_total = item.get("bytes_total")
        if stage_code == "downloading" and bytes_total and int(bytes_total) > 0:
            done_val = max(0, int(bytes_done or 0))
            total_val = int(bytes_total)
            pct = min(100, int(done_val * 100 / total_val))
            # 实时字节百分比优先于旧 worker 写入的泛化文案（如“下载中”），
            # 使前端无需改动即可在 running 行右侧展示真实单文件进度。
            if not live_stage_map.get(str(title)) or "%" not in live_stage_map[str(title)]:
                stage_text = f"下载中 {pct}%"
            entry["bytes_done"] = done_val
            entry["bytes_total"] = total_val
            entry["current_progress"] = pct
        elif stage_code == "downloading" and bytes_done and int(bytes_done) > 0:
            done_val = int(bytes_done)
            mb = done_val / (1024 * 1024)
            if mb >= 1:
                entry["stage"] = f"下载中 {mb:.1f}MB"
            else:
                entry["stage"] = f"下载中 {done_val}B"
            entry["bytes_done"] = done_val
        else:
            entry["stage"] = stage_text
        if "stage" not in entry:
            entry["stage"] = stage_text
    elif st == ITEM_FAILED:
        err = item.get("error_msg") or "失败"
        entry["error"] = err
        entry["stage"] = err[:60]
        if item.get("error_type"):
            entry["error_type"] = item["error_type"]
    elif st == ITEM_SKIPPED:
        entry["stage"] = "本地已有，跳过"
    if item.get("local_path"):
        entry["video_path"] = item["local_path"]
    return entry


def _parse_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return {}


def serialize_task(task_row: dict[str, Any] | sqlite3.Row, items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """唯一任务序列化器：REST 响应、WS 广播、DB 内 payload 均由它产生。"""
    row = dict(task_row)
    items = list(items or [])
    payload = _parse_payload(row.get("payload"))
    status = str(row.get("status") or "PENDING")
    existing_pp = payload.get("pipeline_progress")
    pp: dict[str, Any] = dict(existing_pp) if isinstance(existing_pp, dict) else {}

    stage = normalize_stage(pp.get("stage"), status)
    pp["stage"] = stage

    summary = summarize_items(items)
    is_active = status in ("PENDING", "RUNNING")
    stage_for_growth = stage in ("created", "fetching", "downloading", "auditing")
    list_growing = bool(is_active and stage_for_growth and not payload.get("_list_complete", False) and items)
    # 抖音主页抓取阶段（尚未产出 item 但正处于 fetching）也标记仍在增长
    if is_active and stage == "fetching" and not payload.get("_list_complete", False):
        list_growing = True

    summary_out: dict[str, Any] = {**summary, "list_growing": list_growing}
    pp["ledger"] = summary_out

    # 真实下载计数：来自 task_items 落盘核对结果，绝不按比例估算
    current_running = next((i for i in items if i.get("status") == ITEM_RUNNING), None)
    if items and (summary["success"] or summary["skipped"] or summary["failed"] or current_running or pp.get("download")):
        dl_counter: dict[str, Any] = {
            "done": summary["success"] + summary["skipped"],
            "total": summary["discovered"],
            "skipped": summary["skipped"],
        }
        if current_running:
            dl_counter["current_title"] = current_running.get("title") or ""
            c_total = current_running.get("bytes_total")
            c_done = current_running.get("bytes_done")
            if c_total and int(c_total) > 0:
                done_val = max(0, int(c_done or 0))
                total_val = int(c_total)
                dl_counter["bytes_done"] = done_val
                dl_counter["bytes_total"] = total_val
                dl_counter["current_progress"] = min(100, int(done_val * 100 / total_val))
        elif isinstance(pp.get("download"), dict) and pp["download"].get("current_title"):
            dl_counter["current_title"] = pp["download"]["current_title"]
        pp["download"] = dl_counter

    # 文件行：task_items 非空时以账本为准（与计数严格一致），但沿用 worker 实时的文件内阶段文案；
    # 在转写/上传/导出/清理等非下载阶段，文件行的展示状态叠加 worker 上报的实时转写状态。
    existing_files = [f for f in pp.get("files", []) if isinstance(f, dict)] if isinstance(pp.get("files"), list) else []
    if items and stage in NON_DOWNLOAD_DISPLAY_STAGES and existing_files and str(task_row.get("task_type") or "") not in LOCAL_TRANSCRIBE_TASK_TYPES:
        shown_files = [dict(f) for f in existing_files[:100]]
        known_titles = {str(f.get("title") or "") for f in shown_files}
        running_items = [i for i in items if i.get("status") == ITEM_RUNNING]
        others = sorted(
            [i for i in items if i.get("status") != ITEM_RUNNING],
            key=lambda i: str(i.get("updated_at") or ""),
            reverse=True,
        )
        # 尚未出现在转写列表中的条目（如下载阶段刚落盘、还未进入转写队列）补在末尾，保证行数与账本一致
        for i in (running_items + others):
            if len(shown_files) >= 100:
                break
            t = str(i.get("title") or i.get("aweme_id") or "")
            if t not in known_titles:
                shown_files.append(_item_to_file_entry(i, {}))
                known_titles.add(t)
        pp["files"] = shown_files
    elif items:
        live_stage_map: dict[str, str] = {}
        for f in existing_files:
            if f.get("status") == ITEM_RUNNING and f.get("stage") and f.get("title"):
                live_stage_map[str(f["title"])] = str(f["stage"])
        running_items = [i for i in items if i.get("status") == ITEM_RUNNING]
        others = sorted(
            [i for i in items if i.get("status") != ITEM_RUNNING],
            key=lambda i: str(i.get("updated_at") or ""),
            reverse=True,
        )
        display_items = (running_items + others)[:100]
        pp["files"] = [_item_to_file_entry(i, live_stage_map) for i in display_items]

    # 终态且 worker 未提供 subtasks 时，用账本 items 生成一致的终态子任务列表
    if items and not payload.get("subtasks") and status in TERMINAL_TASK_STATUSES + ("PAUSED",):
        subtasks: list[dict[str, Any]] = []
        for f in pp.get("files", []):
            sub = {"title": f.get("title", ""), "status": f.get("status", ITEM_PENDING)}
            if f.get("error"):
                sub["error"] = f["error"]
            if f.get("error_type"):
                sub["error_type"] = f["error_type"]
            if f.get("video_path"):
                sub["video_path"] = f["video_path"]
            subtasks.append(sub)
        payload["subtasks"] = subtasks

    payload["pipeline_progress"] = pp

    out = dict(row)
    out["progress"] = float(row.get("progress") or 0.0)
    out["payload"] = json.dumps(payload, ensure_ascii=False)
    if "revision" in row and row["revision"] is not None:
        out["revision"] = int(row["revision"])
    else:
        out["revision"] = 0
    if payload.get("suspend_reason"):
        out["suspend_reason"] = payload["suspend_reason"]
    return out


def build_ws_payload(serialized_task: dict[str, Any]) -> dict[str, Any]:
    """由 REST 序列化结果构造 WS 帧 payload，二者同源同 revision。"""
    payload = _parse_payload(serialized_task.get("payload"))
    frame: dict[str, Any] = {
        "task_id": serialized_task["task_id"],
        "task_type": serialized_task.get("task_type"),
        "status": serialized_task.get("status"),
        "progress": serialized_task.get("progress", 0.0),
        "update_time": serialized_task.get("update_time"),
        "revision": serialized_task.get("revision", 0),
        # 完整任务快照：前端拿到 revision 帧时直接采用它，与 REST 返回完全一致
        "task": serialized_task,
        "msg": payload.get("msg", ""),
    }
    if serialized_task.get("error_msg"):
        frame["error_msg"] = serialized_task["error_msg"]
    if isinstance(payload.get("pipeline_progress"), dict):
        frame["pipeline_progress"] = payload["pipeline_progress"]
    if isinstance(payload.get("subtasks"), list):
        frame["subtasks"] = payload["subtasks"]
    if isinstance(payload.get("result_summary"), dict):
        frame["result_summary"] = payload["result_summary"]
    return frame


async def broadcast_serialized(serialized_task: dict[str, Any] | None) -> None:
    if not serialized_task:
        return
    from media_tools.api.websocket_manager import manager

    try:
        await manager.broadcast({"type": "task_update", "payload": build_ws_payload(serialized_task)})
    except Exception as e:  # noqa: BLE001 - 广播失败不影响已提交的 DB 状态
        logger.warning(f"账本 WS 广播失败 task_id={serialized_task.get('task_id')}: {e}")


# ---------------------------------------------------------------------------
# 事务内写入原语（由调用方持有 ledger_conn 或已有连接，不在此 commit）
# ---------------------------------------------------------------------------


def bump_revision_in_conn(conn: sqlite3.Connection, task_id: str) -> None:
    conn.execute(
        "UPDATE task_queue SET revision = COALESCE(revision, 0) + 1 WHERE task_id = ?",
        (task_id,),
    )


def upsert_item_in_conn(
    conn: sqlite3.Connection,
    task_id: str,
    aweme_id: str,
    *,
    title: str | None = None,
    status: str | None = None,
    stage: str | None = None,
    error_msg: str | None = None,
    error_type: str | None = None,
    local_path: str | None = None,
    attempts_delta: int = 0,
    clear_error: bool = False,
    reset_local_path: bool = False,
    bytes_done: int | None = None,
    bytes_total: int | None = None,
) -> None:
    key = str(aweme_id or "").strip()
    if not task_id or not key:
        return
    if status is not None and status not in ITEM_STATUSES:
        raise ValueError(f"非法的账本条目状态: {status!r}（只允许 {ITEM_STATUSES}）")
    now = _now_iso()
    clean_title = str(title) if title else ""
    clean_stage = normalize_stage(stage, "") if stage else ""
    clean_bytes_done = max(0, int(bytes_done)) if bytes_done is not None else 0
    clean_bytes_total = max(0, int(bytes_total)) if bytes_total is not None else 0
    conn.execute(
        """
        INSERT INTO task_items (
            task_id, aweme_id, title, stage, status,
            attempts, error_type, error_msg, local_path, updated_at,
            bytes_done, bytes_total
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_id, aweme_id) DO UPDATE SET
            title = CASE WHEN excluded.title != '' THEN excluded.title ELSE task_items.title END,
            stage = CASE WHEN excluded.stage != '' THEN excluded.stage ELSE task_items.stage END,
            status = CASE WHEN ? THEN task_items.status ELSE excluded.status END,
            attempts = task_items.attempts + ?,
            error_type = CASE
                WHEN ? THEN NULL
                WHEN excluded.error_type IS NOT NULL THEN excluded.error_type
                ELSE task_items.error_type
            END,
            error_msg = CASE
                WHEN ? THEN NULL
                WHEN excluded.error_msg IS NOT NULL THEN excluded.error_msg
                ELSE task_items.error_msg
            END,
            local_path = CASE
                WHEN ? THEN NULL
                WHEN excluded.local_path IS NOT NULL THEN excluded.local_path
                ELSE task_items.local_path
            END,
            bytes_done = CASE WHEN ? THEN excluded.bytes_done ELSE task_items.bytes_done END,
            bytes_total = CASE WHEN ? THEN excluded.bytes_total ELSE task_items.bytes_total END,
            updated_at = excluded.updated_at
        """,
        (
            str(task_id),
            key,
            clean_title,
            clean_stage,
            status or ITEM_PENDING,
            max(0, int(attempts_delta or 0)),
            error_type,
            error_msg,
            str(local_path) if local_path else None,
            now,
            clean_bytes_done,
            clean_bytes_total,
            1 if status is None else 0,
            max(0, int(attempts_delta or 0)),
            1 if clear_error else 0,
            1 if clear_error else 0,
            1 if reset_local_path else 0,
            1 if bytes_done is not None else 0,
            1 if bytes_total is not None else 0,
        ),
    )


def _merge_runtime_payload(
    existing_raw: Any,
    msg: str | None,
    result_summary: dict | None,
    subtasks: list | None,
    stage: str | None,
    pipeline_progress: dict | None,
    extra_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = _parse_payload(existing_raw)
    if msg is not None:
        base["msg"] = msg
    if result_summary:
        base["total"] = result_summary.get("total", 0)
        base["completed"] = result_summary.get("success", 0)
        base["failed"] = result_summary.get("failed", 0)
        base["result_summary"] = result_summary
    if subtasks is not None:
        # 允许显式空列表清空旧子任务
        base["subtasks"] = list(subtasks)[-100:] if subtasks else []
    if stage or pipeline_progress:
        pp = base.get("pipeline_progress")
        pp = dict(pp) if isinstance(pp, dict) else {}
        if stage:
            pp["stage"] = stage
        if pipeline_progress:
            pp.update(pipeline_progress)
        base["pipeline_progress"] = pp
    if extra_payload:
        base.update(extra_payload)
    # params 快照兜底：老任务首次在开关开启下被写入时补建
    if "params" not in base:
        base["params"] = extract_original_params(base)
    return base


def write_task_state_in_conn(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    status: str | None = None,
    progress: float | None = None,
    msg: str | None = None,
    task_type: str | None = None,
    stage: str | None = None,
    pipeline_progress: dict | None = None,
    result_summary: dict | None = None,
    subtasks: list | None = None,
    error_msg: str | None = None,
    set_error_msg: bool = False,
    monotonic_progress: bool = True,
    allowed_from_statuses: tuple[str, ...] | None = None,
    insert_if_missing: bool = False,
    reset_items_to_pending: bool = False,
    clear_error: bool = False,
    bump: bool = True,
    extra_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """在调用方事务内统一写 task_queue，并返回提交后待广播的序列化快照。

    返回 None 表示因状态机保护或记录不存在而未写入（不广播、不 bump revision）。
    """
    row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
    now = _now_iso()

    if row is None:
        if not insert_if_missing:
            return None
        st = status or "RUNNING"
        payload = _merge_runtime_payload(None, msg, result_summary, subtasks, stage, pipeline_progress, extra_payload)
        payload_str = json.dumps(payload, ensure_ascii=False)
        prog = 1.0 if st == "COMPLETED" else float(progress or 0.0)
        conn.execute(
            """INSERT INTO task_queue
               (task_id, task_type, payload, status, progress, error_msg, create_time, update_time, revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (task_id, task_type or "pipeline", payload_str, st, prog, error_msg if set_error_msg else None, now, now),
        )
        new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        return serialize_task(dict(new_row), items)

    current_status = str(row["status"] or "RUNNING")
    if allowed_from_statuses is not None and current_status not in allowed_from_statuses:
        return None

    new_status = status or current_status
    old_progress = float(row["progress"] or 0.0)
    if new_status == "COMPLETED":
        new_progress = 1.0
    elif progress is None:
        new_progress = old_progress
    elif monotonic_progress:
        new_progress = max(old_progress, float(progress))
    else:
        new_progress = float(progress)
    new_progress = min(1.0, max(0.0, new_progress))

    merged = _merge_runtime_payload(row["payload"], msg, result_summary, subtasks, stage, pipeline_progress, extra_payload)
    eff_stage = stage or (merged.get("pipeline_progress") or {}).get("stage") or ""
    merged["pipeline_progress"] = {
        **(merged.get("pipeline_progress") if isinstance(merged.get("pipeline_progress"), dict) else {}),
        "stage": normalize_stage(eff_stage, new_status),
    }
    if clear_error or new_status == "COMPLETED":
        new_error_msg = None
    elif set_error_msg:
        new_error_msg = error_msg
    else:
        new_error_msg = row["error_msg"]

    end_time = now if new_status in TERMINAL_TASK_STATUSES else row["end_time"]
    start_time = row["start_time"] or (now if new_status == "RUNNING" else None)

    bump_sql = ", revision = COALESCE(revision, 0) + 1" if bump else ""
    conn.execute(
        f"""UPDATE task_queue
           SET task_type = ?, status = ?, progress = ?, payload = ?, error_msg = ?,
               update_time = ?, start_time = ?, end_time = ?{bump_sql}
           WHERE task_id = ?""",
        (
            task_type or row["task_type"] or "pipeline",
            new_status,
            new_progress,
            json.dumps(merged, ensure_ascii=False),
            new_error_msg,
            now,
            start_time,
            end_time,
            task_id,
        ),
    )

    if reset_items_to_pending:
        conn.execute(
            "UPDATE task_items SET status = ?, error_msg = NULL, error_type = NULL, updated_at = ? "
            "WHERE task_id = ? AND status != ?",
            (ITEM_PENDING, now, task_id, ITEM_SKIPPED),
        )

    new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
    items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
    final_serialized = serialize_task(dict(new_row), items)
    # 将账本补充后的 pipeline_progress（ledger 汇总 / files）回写 DB，确保 DB 与 REST/WS 完全一致
    final_payload_str = final_serialized["payload"]
    if final_payload_str != (dict(new_row).get("payload") or ""):
        conn.execute(
            "UPDATE task_queue SET payload = ? WHERE task_id = ?",
            (final_payload_str, task_id),
        )
        new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        return serialize_task(dict(new_row), items)
    return final_serialized


# ---------------------------------------------------------------------------
# 高层异步 / 同步入口（自带独立事务 + 提交后广播）
# ---------------------------------------------------------------------------


async def run_write(
    fn: Callable[[sqlite3.Connection], dict[str, Any] | None],
    *,
    broadcast: bool = True,
    db_path: str | None = None,
) -> dict[str, Any] | None:
    with ledger_conn(db_path) as conn:
        result = fn(conn)
    # with 退出时已 commit，此时广播的数据一定可以被 REST 读到
    if broadcast and result is not None:
        await broadcast_serialized(result)
    return result


async def update_task_progress(
    task_id: str,
    progress: float,
    msg: str,
    task_type: str = "pipeline",
    result_summary: dict | None = None,
    subtasks: list | None = None,
    stage: str = "",
    pipeline_progress: dict | None = None,
) -> bool:
    from media_tools.scheduler.state import is_task_deleted

    if is_task_deleted(task_id):
        return False

    def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
        res = write_task_state_in_conn(
            conn,
            task_id,
            status="RUNNING",
            progress=progress,
            msg=msg,
            task_type=task_type,
            stage=stage or None,
            pipeline_progress=pipeline_progress,
            result_summary=result_summary,
            subtasks=subtasks,
            allowed_from_statuses=("PENDING", "RUNNING"),
            insert_if_missing=True,
        )
        # 仅本地/创作者转写类任务把 pipeline_progress.files 同步进 task_items；
        # 下载类任务的 task_items 只表达下载落盘结果，不能被转写文件状态覆盖。
        if (
            res is not None
            and str(res.get("task_type") or "") in LOCAL_TRANSCRIBE_TASK_TYPES
            and pipeline_progress
            and isinstance(pipeline_progress.get("files"), list)
        ):
            _sync_local_files_in_conn(conn, task_id, pipeline_progress["files"], stage)
            new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
            res = serialize_task(dict(new_row), items)
            conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (res["payload"], task_id))
        return res

    return (await run_write(_write)) is not None


def _sync_local_files_in_conn(conn: sqlite3.Connection, task_id: str, files: list, stage: str) -> None:
    existing = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
    by_key = {str(i.get("aweme_id")): i for i in existing}
    by_resolved: dict[str, str] = {}
    by_title: dict[str, dict] = {}
    for i in existing:
        k = str(i.get("aweme_id") or "")
        if k:
            with _suppress_sqlite():
                by_resolved.setdefault(str(Path(k).resolve()), k)
        t = str(i.get("title") or "")
        if t and t not in by_title:
            by_title[t] = i

    for f in files:
        if not isinstance(f, dict):
            continue
        vp = f.get("video_path") or f.get("local_path")
        title = str(f.get("title") or (Path(str(vp)).stem if vp else "") or "未知")
        key = str(vp) if vp else ""
        # 优先复用已存在的 item key（例如 seed 时的原始路径 vs 转写回调里的解析路径/stem）
        if key and key in by_key:
            pass
        elif key and str(Path(key).resolve()) in by_resolved:
            key = by_resolved[str(Path(key).resolve())]
        elif title in by_title:
            key = str(by_title[title]["aweme_id"])
        elif not key:
            key = title
        st = f.get("status") if f.get("status") in ITEM_STATUSES else ITEM_PENDING
        err = f.get("error") if st == ITEM_FAILED else None
        upsert_item_in_conn(
            conn,
            task_id,
            key,
            title=title,
            status=st,
            stage=stage or "transcribing",
            error_msg=str(err) if err else None,
            error_type=str(f.get("error_type")) if f.get("error_type") else None,
            local_path=str(vp) if vp else None,
            clear_error=st != ITEM_FAILED,
        )


async def mark_paused(task_id: str, task_type: str) -> bool:
    msg = "任务已暂停"

    def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
        res = write_task_state_in_conn(
            conn,
            task_id,
            status="PAUSED",
            msg=msg,
            task_type=task_type,
            allowed_from_statuses=("PENDING", "RUNNING"),
        )
        if res is not None:
            conn.execute(
                "UPDATE task_items SET status = ?, updated_at = ? WHERE task_id = ? AND status = ?",
                (ITEM_PENDING, _now_iso(), task_id, ITEM_RUNNING),
            )
            new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
            res = serialize_task(dict(new_row), items)
            conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (res["payload"], task_id))
        return res

    return (await run_write(_write)) is not None


async def mark_cancelled(task_id: str, task_type: str) -> bool:
    msg = "任务已取消"

    def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
        res = write_task_state_in_conn(
            conn,
            task_id,
            status="CANCELLED",
            msg=msg,
            task_type=task_type,
            stage="cancelled",
            allowed_from_statuses=("PENDING", "RUNNING", "PAUSED"),
        )
        if res is not None:
            # 取消不归为失败：未完成的条目回到 pending（五桶恒等式不变）
            conn.execute(
                "UPDATE task_items SET status = ?, stage = ?, error_msg = NULL, error_type = NULL, updated_at = ? "
                "WHERE task_id = ? AND status = ?",
                (ITEM_PENDING, "cancelled", _now_iso(), task_id, ITEM_RUNNING),
            )
            new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
            res = serialize_task(dict(new_row), items)
            conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (res["payload"], task_id))
        return res

    result = await run_write(_write)
    return result is not None


async def complete_task(
    task_id: str,
    task_type: str,
    msg: str,
    status: str = "COMPLETED",
    error_msg: str | None = None,
    result_summary: dict | None = None,
    subtasks: list | None = None,
) -> bool:
    from media_tools.scheduler.retry import schedule_auto_retry

    # 与旧逻辑一致：COMPLETED / CANCELLED / PARTIAL_FAILED / PAUSED 均为受保护终态
    protected = ("COMPLETED", "CANCELLED", "PARTIAL_FAILED", "PAUSED")

    def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
        row = conn.execute("SELECT status FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if row is not None and row["status"] in protected:
            return None
        res = write_task_state_in_conn(
            conn,
            task_id,
            status=status,
            msg=msg,
            task_type=task_type,
            result_summary=result_summary,
            subtasks=subtasks,
            error_msg=error_msg,
            set_error_msg=True,
            clear_error=(status == "COMPLETED" or not error_msg),
            allowed_from_statuses=("PENDING", "RUNNING"),
            insert_if_missing=False,
        )
        if res is None:
            return None
        # 终态未落定条目收口：失败任务的未完成项记失败，其余保持（取消归 pending）
        now = _now_iso()
        if status == "FAILED":
            conn.execute(
                "UPDATE task_items SET status = ?, stage = ?, error_msg = COALESCE(error_msg, ?), updated_at = ? "
                "WHERE task_id = ? AND status IN (?, ?)",
                (ITEM_FAILED, "failed", error_msg or msg or "任务失败", now, task_id, ITEM_RUNNING, ITEM_PENDING),
            )
        elif status in ("COMPLETED", "PARTIAL_FAILED"):
            # 仍在 running 的条目视为已随任务结束（成功落盘核对由下载层负责，这里仅清假进行中）
            conn.execute(
                "UPDATE task_items SET status = ?, updated_at = ? WHERE task_id = ? AND status = ?",
                (ITEM_PENDING, now, task_id, ITEM_RUNNING),
            )
        if task_type in LOCAL_TRANSCRIBE_TASK_TYPES and isinstance(subtasks, list) and subtasks:
            _sync_local_files_in_conn(conn, task_id, subtasks, "transcribing")
        new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        res = serialize_task(dict(new_row), items)
        conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (res["payload"], task_id))
        return res

    written = await run_write(_write)
    if written is not None and status == "FAILED":
        schedule_auto_retry(task_id)
    return written is not None


async def fail_task(task_id: str, task_type: str, error: str) -> bool:
    from media_tools.scheduler.retry import schedule_auto_retry

    def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
        row = conn.execute("SELECT status FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if row is not None and row["status"] in ("COMPLETED", "CANCELLED", "PARTIAL_FAILED", "PAUSED"):
            return None
        res = write_task_state_in_conn(
            conn,
            task_id,
            status="FAILED",
            msg=str(error),
            task_type=task_type,
            stage="failed",
            error_msg=str(error),
            set_error_msg=True,
            allowed_from_statuses=("PENDING", "RUNNING"),
            insert_if_missing=False,
        )
        if res is None:
            return None
        now = _now_iso()
        conn.execute(
            "UPDATE task_items SET status = ?, stage = ?, error_msg = COALESCE(error_msg, ?), updated_at = ? "
            "WHERE task_id = ? AND status IN (?, ?)",
            (ITEM_FAILED, "failed", str(error), now, task_id, ITEM_RUNNING, ITEM_PENDING),
        )
        new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        res = serialize_task(dict(new_row), items)
        conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (res["payload"], task_id))
        return res

    written = await run_write(_write)
    if written is not None:
        schedule_auto_retry(task_id)
    return written is not None


def upsert_items_sync(
    task_id: str,
    entries: Iterable[dict[str, Any]],
    *,
    progress: float | None = None,
    msg: str | None = None,
    stage: str | None = None,
    stage_extra: dict[str, Any] | None = None,
    list_complete: bool | None = None,
    progress_monotonic: bool = True,
) -> dict[str, Any] | None:
    """同步写一组 task_items 并 bump revision（供下载线程直接调用），返回序列化快照。

    不在本函数内做 WS 广播；调用方拿到快照后用 broadcast_snapshot_threadsafe 投递。
    """
    entries = list(entries)
    with ledger_conn() as conn:
        exists = conn.execute("SELECT 1 FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if exists is None:
            return None
        for e in entries:
            upsert_item_in_conn(
                conn,
                task_id,
                e["aweme_id"],
                title=e.get("title"),
                status=e.get("status"),
                stage=e.get("stage") or stage,
                error_msg=e.get("error_msg"),
                error_type=e.get("error_type"),
                local_path=e.get("local_path"),
                attempts_delta=int(e.get("attempts_delta") or 0),
                clear_error=bool(e.get("clear_error")) or (e.get("status") in (ITEM_COMPLETED, ITEM_RUNNING)),
                reset_local_path=bool(e.get("reset_local_path")),
                bytes_done=e.get("bytes_done"),
                bytes_total=e.get("bytes_total"),
            )
        bump_revision_in_conn(conn, task_id)
        if progress is not None or msg is not None or stage is not None or list_complete is not None or stage_extra is not None:
            # upsert 条目后不额外 bump 第二次 revision，统一在一次事务内 +1（上面已 bump）
            row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            if row is not None:
                merged = _merge_runtime_payload(row["payload"], msg, None, None, stage, None)
                if list_complete is not None:
                    merged["_list_complete"] = bool(list_complete)
                if stage_extra:
                    merged.update(stage_extra)
                cur_progress = float(row["progress"] or 0.0)
                if progress is None:
                    new_progress = cur_progress
                elif progress_monotonic:
                    new_progress = max(cur_progress, float(progress))
                else:
                    new_progress = float(progress)
                new_progress = min(1.0, max(0.0, new_progress))
                cur_stage = normalize_stage(
                    stage or (merged.get("pipeline_progress") or {}).get("stage"),
                    row["status"],
                )
                pp = merged.get("pipeline_progress") if isinstance(merged.get("pipeline_progress"), dict) else {}
                merged["pipeline_progress"] = {**pp, "stage": cur_stage}
                conn.execute(
                    "UPDATE task_queue SET progress = ?, payload = ?, update_time = ? WHERE task_id = ? AND status IN ('PENDING', 'RUNNING')",
                    (new_progress, json.dumps(merged, ensure_ascii=False), _now_iso(), task_id),
                )
        row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        serialized = serialize_task(dict(row), items)
        conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (serialized["payload"], task_id))
        return serialized


def broadcast_snapshot_threadsafe(serialized: dict[str, Any] | None) -> None:
    """从任意线程（含 to_thread 下载线程）安全投递账本快照广播到主事件循环。"""
    if not serialized:
        return
    try:
        from media_tools.core import background

        loop = background.get_main_loop()
        if loop is None or not loop.is_running():
            return
        asyncio.run_coroutine_threadsafe(broadcast_serialized(serialized), loop)
    except Exception as e:  # noqa: BLE001 - 线程侧广播绝不拖垮下载流程
        logger.debug(f"账本线程侧广播跳过: {e}")


def rekey_item_sync(task_id: str | None, old_key: str, new_key: str) -> None:
    """当预置条目用 URL 作 key、运行期解析出真实 aweme_id 时迁移主键，避免一行变两行。"""
    if not task_id or not old_key or not new_key or old_key == new_key or not is_ledger_enabled():
        return
    try:
        broadcast_snap = None
        with ledger_conn() as conn:
            old_row = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? AND aweme_id = ?", (task_id, old_key)
            ).fetchone()
            new_row = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? AND aweme_id = ?", (task_id, new_key)
            ).fetchone()
            if old_row is None:
                return
            if new_row is None:
                conn.execute(
                    "UPDATE task_items SET aweme_id = ?, updated_at = ? WHERE task_id = ? AND aweme_id = ?",
                    (new_key, _now_iso(), task_id, old_key),
                )
            else:
                if old_row["status"] in (ITEM_RUNNING, ITEM_COMPLETED, ITEM_SKIPPED) and new_row["status"] == ITEM_PENDING:
                    conn.execute(
                        "UPDATE task_items SET status = ?, title = COALESCE(NULLIF(?, ''), title), updated_at = ? "
                        "WHERE task_id = ? AND aweme_id = ?",
                        (old_row["status"], old_row["title"], _now_iso(), task_id, new_key),
                    )
                conn.execute(
                    "DELETE FROM task_items WHERE task_id = ? AND aweme_id = ?", (task_id, old_key)
                )
            bump_revision_in_conn(conn, task_id)
            row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            if row is not None and row["status"] in ("PENDING", "RUNNING"):
                items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
                serialized = serialize_task(dict(row), items)
                conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (serialized["payload"], task_id))
                broadcast_snap = serialized
        if broadcast_snap is not None:
            broadcast_snapshot_threadsafe(broadcast_snap)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"迁移账本条目 key 失败 task_id={task_id}: {e}")


def report_url_result_threadsafe(
    task_id: str | None,
    url: str,
    status: str,
    *,
    title: str | None = None,
    local_path: str | None = None,
    error: str | None = None,
    progress: float | None = None,
    msg: str | None = None,
) -> None:
    """run_download_only 按 URL 回报结果：若该 URL 已被底层 rekey 成真实 aweme_id，则只补充信息不新增重复行。"""
    if not task_id or not url or not is_ledger_enabled():
        return
    try:
        broadcast_snap = None
        with ledger_conn() as conn:
            rows = conn.execute("SELECT * FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
            keys = {str(r["aweme_id"]) for r in rows}
            target_key = url
            if url not in keys and len(rows) == 1:
                target_key = str(rows[0]["aweme_id"])
            cur = next((r for r in rows if str(r["aweme_id"]) == target_key), None)
            # 若底层已明确写了非 pending 状态，这里只在失败时覆盖为失败，成功时仅补 local_path
            eff_status = status
            if cur is not None and status == ITEM_COMPLETED and cur["status"] in (ITEM_COMPLETED, ITEM_SKIPPED):
                eff_status = cur["status"]
            upsert_item_in_conn(
                conn,
                task_id,
                target_key,
                title=title or (cur["title"] if cur else url),
                status=eff_status,
                stage="downloading" if eff_status == ITEM_RUNNING else "auditing",
                error_msg=error if eff_status == ITEM_FAILED else None,
                error_type="download_error" if eff_status == ITEM_FAILED else None,
                local_path=local_path,
                clear_error=eff_status in (ITEM_COMPLETED, ITEM_RUNNING),
            )
            bump_revision_in_conn(conn, task_id)
            row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            if row is not None and row["status"] in ("PENDING", "RUNNING"):
                merged = _merge_runtime_payload(row["payload"], msg, None, None, "downloading", None)
                cur_progress = float(row["progress"] or 0.0)
                new_progress = max(cur_progress, float(progress)) if progress is not None else cur_progress
                pp = merged.get("pipeline_progress") if isinstance(merged.get("pipeline_progress"), dict) else {}
                merged["pipeline_progress"] = {**pp, "stage": "downloading"}
                conn.execute(
                    "UPDATE task_queue SET progress = ?, payload = ?, update_time = ? WHERE task_id = ?",
                    (min(1.0, new_progress), json.dumps(merged, ensure_ascii=False), _now_iso(), task_id),
                )
                row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
                items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
                broadcast_snap = serialize_task(dict(row), items)
                conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (broadcast_snap["payload"], task_id))
        broadcast_snapshot_threadsafe(broadcast_snap)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"写入 URL 下载结果到账本失败 task_id={task_id}: {e}")


def report_items_threadsafe(
    task_id: str | None,
    entries: Iterable[dict[str, Any]],
    *,
    progress: float | None = None,
    msg: str | None = None,
    stage: str | None = None,
    list_complete: bool | None = None,
) -> dict[str, Any] | None:
    """供下载循环（同步上下文/子线程）安全调用的统一入口：开关关闭时零副作用。"""
    if not task_id or not is_ledger_enabled():
        return None
    entries = list(entries)
    if not entries and progress is None and msg is None and stage is None and list_complete is None:
        return None
    try:
        snap = upsert_items_sync(
            task_id,
            entries,
            progress=progress,
            msg=msg,
            stage=stage,
            list_complete=list_complete,
        )
        broadcast_snapshot_threadsafe(snap)
        return snap
    except Exception as e:  # noqa: BLE001 - 账本写入失败不阻断业务下载
        logger.warning(f"写入任务账本条目失败 task_id={task_id}: {e}")
        return None


# ---------------------------------------------------------------------------
# 重跑 / 恢复 / 自动重试支持
# ---------------------------------------------------------------------------


async def reset_for_rerun(
    task_id: str,
    task_type: str,
    params: dict[str, Any],
    msg: str = "任务已重新开始...",
    *,
    require_statuses: tuple[str, ...] | None = None,
    extra_runtime: dict[str, Any] | None = None,
    extra_columns: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """重跑/恢复/重试前重置运行态：保留 params 快照、清理脏 item 状态并 bump revision。"""
    runtime = dict(extra_runtime or {})
    extra_cols = dict(extra_columns or {})

    def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if require_statuses is not None and row["status"] not in require_statuses:
            return None
        payload = build_initial_payload(params, msg, runtime)
        now = _now_iso()
        extra_assign = "".join(f", {k} = ?" for k in extra_cols if k in ("auto_retry", "cancel_requested"))
        extra_vals = [extra_cols[k] for k in extra_cols if k in ("auto_retry", "cancel_requested")]
        conn.execute(
            f"""UPDATE task_queue
               SET task_type = ?, status = 'RUNNING', progress = 0.0, error_msg = NULL,
                   payload = ?, update_time = ?, start_time = ?, end_time = NULL,
                   revision = COALESCE(revision, 0) + 1{extra_assign}
               WHERE task_id = ?""",
            (task_type, json.dumps(payload, ensure_ascii=False), now, now, *extra_vals, task_id),
        )
        # 重置条目为待处理；已跳过且本地仍存在的跳过项保留 skipped（幂等跳过无需重下）
        conn.execute(
            "UPDATE task_items SET status = ?, stage = 'created', error_msg = NULL, error_type = NULL, updated_at = ? "
            "WHERE task_id = ? AND status != ?",
            (ITEM_PENDING, now, task_id, ITEM_SKIPPED),
        )
        new_row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        return serialize_task(dict(new_row), items)

    return await run_write(_write)


def seed_items_from_params_in_conn(conn: sqlite3.Connection, task_id: str, task_type: str, params: dict[str, Any]) -> None:
    """对已知列表的任务预置 pending 条目；未知列表（抖音主页）边发现边插入。"""
    del task_type
    video_urls = params.get("video_urls")
    if isinstance(video_urls, list) and video_urls:
        for u in video_urls:
            key = str(u or "").strip()
            if key:
                upsert_item_in_conn(conn, task_id, key, title=key, status=ITEM_PENDING, stage="created")
    file_paths = params.get("file_paths")
    if isinstance(file_paths, list) and file_paths:
        for fp in file_paths:
            sfp = str(fp or "").strip()
            if sfp:
                upsert_item_in_conn(
                    conn,
                    task_id,
                    sfp,
                    title=Path(sfp).stem or sfp,
                    status=ITEM_PENDING,
                    stage="created",
                )


async def create_task_with_ledger(
    task_id: str,
    task_type: str,
    request_params: dict[str, Any],
    msg: str = "任务已启动，准备执行...",
) -> dict[str, Any]:
    def _write(conn: sqlite3.Connection) -> dict[str, Any]:
        now = _now_iso()
        payload = build_initial_payload(request_params, msg)
        conn.execute(
            """INSERT INTO task_queue
               (task_id, task_type, payload, status, progress, create_time, update_time, revision, start_time)
               VALUES (?, ?, ?, 'RUNNING', 0.0, ?, ?, 1, ?)
               ON CONFLICT(task_id) DO UPDATE SET
                   status = 'RUNNING', progress = 0.0, error_msg = NULL,
                   payload = excluded.payload, update_time = excluded.update_time,
                   revision = COALESCE(task_queue.revision, 0) + 1""",
            (task_id, task_type, json.dumps(payload, ensure_ascii=False), now, now, now),
        )
        conn.execute("DELETE FROM task_items WHERE task_id = ?", (task_id,))
        seed_items_from_params_in_conn(conn, task_id, task_type, clean_request_params(request_params))
        row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
        serialized = serialize_task(dict(row), items)
        conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (serialized["payload"], task_id))
        row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
        return serialize_task(dict(row), items)

    result = await run_write(_write)
    assert result is not None
    return result


def refresh_serialized_in_conn(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """在事务内把当前 task_items 聚合重新合并进 payload 并写回，保持三处一致。"""
    row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    items = _load_items_map_in_conn(conn, [task_id]).get(task_id, [])
    serialized = serialize_task(dict(row), items)
    conn.execute("UPDATE task_queue SET payload = ? WHERE task_id = ?", (serialized["payload"], task_id))
    refreshed = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
    return serialize_task(dict(refreshed), items) if refreshed is not None else serialized


def delete_items_in_conn(conn: sqlite3.Connection, where_sql: str = "", params: tuple = ()) -> None:
    """安全删除 task_items（兼容未执行过 003 迁移的库）。"""
    sql = f"DELETE FROM task_items {where_sql}" if where_sql else "DELETE FROM task_items"
    try:
        conn.execute(sql, params)
    except sqlite3.OperationalError:
        pass


def delete_items_safe(task_ids: Iterable[str] | None = None) -> None:
    ids = [str(t) for t in (task_ids or []) if t]
    try:
        with ledger_conn() as conn:
            if ids:
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    placeholders = ",".join(["?"] * len(chunk))
                    delete_items_in_conn(conn, f"WHERE task_id IN ({placeholders})", tuple(chunk))
            else:
                delete_items_in_conn(conn)
    except sqlite3.Error:
        logger.debug("清理 task_items 跳过（表可能尚未创建）")
