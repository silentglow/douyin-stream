from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from media_tools.scheduler import ops


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE task_queue (
            task_id TEXT PRIMARY KEY,
            task_type TEXT,
            status TEXT,
            progress REAL,
            payload TEXT,
            error_msg TEXT,
            create_time TEXT,
            update_time TEXT,
            auto_retry INTEGER DEFAULT 0
        )
        """
    )
    return conn


def _insert_task(
    conn: sqlite3.Connection,
    task_id: str = "t1",
    task_type: str = "creator_sync_incremental",
    status: str = "RUNNING",
    progress: float = 0.1,
    payload: str = '{"uid": "u1"}',
) -> None:
    now = datetime.now().isoformat()
    conn.execute(
        "INSERT INTO task_queue(task_id, task_type, status, progress, payload, error_msg, create_time, update_time) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (task_id, task_type, status, progress, payload, "", now, now),
    )
    conn.commit()


def _db_row(conn: sqlite3.Connection, task_id: str = "t1") -> sqlite3.Row:
    row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
    assert row is not None
    return row


@pytest.fixture
def isolated_env(monkeypatch):
    conn = _make_conn()
    broadcast = AsyncMock()
    retry = MagicMock()
    monkeypatch.setattr(ops, "get_db_connection", lambda: conn)
    monkeypatch.setattr(ops.manager, "broadcast", broadcast)
    monkeypatch.setattr(ops, "schedule_auto_retry", retry)
    yield conn, broadcast, retry
    conn.close()


def _assert_ws_matches_db(payload: dict, row: sqlite3.Row, *, check_update_time: bool = True) -> None:
    assert payload["task_id"] == row["task_id"]
    assert payload["status"] == row["status"]
    assert payload["task_type"] == row["task_type"]
    assert payload["progress"] == pytest.approx(float(row["progress"]))
    if check_update_time:
        assert payload["update_time"] == row["update_time"]
    # 顶层不再出现 DB 里不存在的 stage 字段，stage 统一放在 pipeline_progress.stage
    assert "stage" not in payload
    db_payload = json.loads(row["payload"])
    if "pipeline_progress" in payload:
        assert payload["pipeline_progress"] == db_payload.get("pipeline_progress")


@pytest.mark.asyncio
async def test_progress_broadcast_uses_db_task_type_and_merged_pipeline_progress(isolated_env) -> None:
    conn, broadcast, _ = isolated_env
    _insert_task(
        conn,
        task_type="creator_sync_incremental",
        progress=0.1,
        payload=json.dumps({"pipeline_progress": {"download": {"done": 0, "total": 5, "skipped": 2}}}),
    )

    # 故意传 'unknown' 和子集 pipeline_progress，广播应与合并后的 DB 完全一致
    await ops.update_task_progress(
        "t1",
        0.4,
        "正在下载第 2 个",
        task_type="unknown",
        stage="download",
        pipeline_progress={"download": {"done": 1, "total": 5, "current_progress": 20}},
    )

    broadcast.assert_awaited_once()
    msg = broadcast.await_args.args[0]
    assert msg["type"] == "task_update"
    p = msg["payload"]
    row = _db_row(conn)
    _assert_ws_matches_db(p, row)
    assert p["task_type"] == "creator_sync_incremental"
    assert p["pipeline_progress"]["stage"] == "download"
    # 合并后的完整 pipeline_progress（DB 中同级的 download 子对象与广播一致）
    db_pp = json.loads(row["payload"])["pipeline_progress"]
    assert p["pipeline_progress"] == db_pp

    # 再模拟 CreatorSyncWorker 传 creator_sync_incremental / full 等前缀情况与异常兜底 'unknown'
    broadcast.reset_mock()
    await ops.update_task_progress("t1", 0.72, "对账完成", task_type="creator_sync", stage="auditing")
    p2 = broadcast.await_args.args[0]["payload"]
    _assert_ws_matches_db(p2, _db_row(conn))
    assert p2["task_type"] == "creator_sync_incremental"
    assert p2["pipeline_progress"]["stage"] == "auditing"


@pytest.mark.asyncio
async def test_cancel_preserves_progress_and_uses_local_iso_timestamp(isolated_env) -> None:
    conn, broadcast, _ = isolated_env
    _insert_task(conn, task_type="creator_sync_full", progress=0.42, payload='{"pipeline_progress":{"stage":"download"}}')

    await ops._mark_task_cancelled("t1", "unknown")

    row = _db_row(conn)
    assert row["status"] == "CANCELLED"
    assert float(row["progress"]) == pytest.approx(0.42)
    # update_time 必须是本地 ISO 格式（含 'T'），避免浏览器把 UTC 空格格式按本地解析差 8 小时
    assert "T" in row["update_time"]
    parsed = datetime.fromisoformat(row["update_time"])
    assert abs((datetime.now() - parsed).total_seconds()) < 10

    p = broadcast.await_args.args[0]["payload"]
    _assert_ws_matches_db(p, row)
    assert p["progress"] == pytest.approx(0.42)
    assert p["msg"] == "任务已取消"


@pytest.mark.asyncio
async def test_fail_task_preserves_progress_writes_payload_msg_and_error_msg(isolated_env) -> None:
    conn, broadcast, retry = isolated_env
    _insert_task(conn, task_type="pipeline", progress=0.65)

    await ops._fail_task("t1", "pipeline", "Cookie 已失效")

    row = _db_row(conn)
    assert row["status"] == "FAILED"
    assert float(row["progress"]) == pytest.approx(0.65)
    assert row["error_msg"] == "Cookie 已失效"
    assert json.loads(row["payload"])["msg"] == "Cookie 已失效"

    p = broadcast.await_args.args[0]["payload"]
    _assert_ws_matches_db(p, row)
    assert p["progress"] == pytest.approx(0.65)
    assert p["error_msg"] == "Cookie 已失效"
    retry.assert_called_once_with("t1")


@pytest.mark.asyncio
async def test_complete_failed_and_partial_failed_carry_error_msg_without_resetting_progress(isolated_env) -> None:
    conn, broadcast, retry = isolated_env
    _insert_task(conn, task_type="download", progress=0.5)

    await ops._complete_task("t1", "download", "部分完成", status="PARTIAL_FAILED", error_msg="2 个视频下载失败")
    row = _db_row(conn)
    assert row["status"] == "PARTIAL_FAILED"
    assert float(row["progress"]) == pytest.approx(0.5)
    p = broadcast.await_args.args[0]["payload"]
    _assert_ws_matches_db(p, row)
    assert p["error_msg"] == "2 个视频下载失败"
    assert p["progress"] == pytest.approx(0.5)
    retry.assert_not_called()

    _insert_task(conn, task_id="t2", task_type="download", progress=0.3)
    await ops._complete_task("t2", "download", "全部失败", status="FAILED", error_msg="网络错误")
    row2 = _db_row(conn, "t2")
    assert float(row2["progress"]) == pytest.approx(0.3)
    p2 = broadcast.await_args.args[0]["payload"]
    _assert_ws_matches_db(p2, row2)
    assert p2["error_msg"] == "网络错误"
    retry.assert_called_once_with("t2")


@pytest.mark.asyncio
async def test_subtasks_truncation_matches_db_and_pause_keeps_progress(isolated_env) -> None:
    conn, broadcast, _ = isolated_env
    _insert_task(conn, task_type="download", progress=0.37)
    many = [{"title": f"v{i}", "status": "completed"} for i in range(130)]

    await ops.update_task_progress("t1", 0.5, "下载中", subtasks=many)
    row = _db_row(conn)
    p = broadcast.await_args.args[0]["payload"]
    db_subtasks = json.loads(row["payload"])["subtasks"]
    assert len(db_subtasks) == 100
    assert p["subtasks"] == db_subtasks

    broadcast.reset_mock()
    assert await ops._mark_task_paused("t1", "unknown") is True
    row = _db_row(conn)
    assert float(row["progress"]) == pytest.approx(0.5)
    p = broadcast.await_args.args[0]["payload"]
    _assert_ws_matches_db(p, row, check_update_time=False)
