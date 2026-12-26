from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from media_tools.api.app import app
from media_tools.core import background
from media_tools.core import config as core_config
from media_tools.scheduler import ledger
from media_tools.store import db as store_db

client = TestClient(app)


@pytest.fixture()
def ledger_db(tmp_path: Path, monkeypatch):
    """每个测试使用独立临时 SQLite 库，绝不影响正式 data/media_tools.db。"""
    db_file = tmp_path / "test.db"
    prev_path = store_db.get_db_path()
    store_db.set_db_path(str(db_file))
    store_db.reset_db_cache()
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    monkeypatch.setattr(background, "_main_loop", None, raising=False)

    def _set_flag(enabled: bool) -> None:
        core_config._set_system_setting("task_ledger_enabled", "true" if enabled else "false")

    def _items(task_id: str) -> list[dict]:
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM task_items WHERE task_id = ? ORDER BY aweme_id", (task_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    try:
        yield SimpleNamespace(
            path=str(db_file),
            set_flag=_set_flag,
            items=_items,
        )
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev_path)
        store_db.reset_db_cache()
        core_config._settings_cache.clear()


def _assert_identity(ledger_summary: dict) -> None:
    assert set(ledger_summary) == {
        "success",
        "skipped",
        "failed",
        "running",
        "pending",
        "discovered",
        "list_growing",
    }
    assert (
        ledger_summary["success"]
        + ledger_summary["skipped"]
        + ledger_summary["failed"]
        + ledger_summary["running"]
        + ledger_summary["pending"]
        == ledger_summary["discovered"]
    )


# ---------------------------------------------------------------------------
# 1. 迁移只增不改 + 幂等
# ---------------------------------------------------------------------------


def test_migration_is_additive_and_idempotent(tmp_path: Path):
    db_file = tmp_path / "m.db"
    prev = store_db.get_db_path()
    store_db.set_db_path(str(db_file))
    store_db.reset_db_cache()
    try:
        store_db.init_db(str(db_file))
        store_db.init_db(str(db_file))
        conn = sqlite3.connect(str(db_file))
        try:
            tq_cols = {r[1] for r in conn.execute("PRAGMA table_info(task_queue)").fetchall()}
            ti_cols = {r[1] for r in conn.execute("PRAGMA table_info(task_items)").fetchall()}
            versions = [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version").fetchall()]
        finally:
            conn.close()
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev)
        store_db.reset_db_cache()

    assert "revision" in tq_cols
    for col in ("task_id", "task_type", "payload", "status", "progress", "cancel_requested", "auto_retry"):
        assert col in tq_cols
    assert ti_cols == {
        "task_id",
        "aweme_id",
        "title",
        "stage",
        "status",
        "bytes_done",
        "bytes_total",
        "attempts",
        "error_type",
        "error_msg",
        "local_path",
        "updated_at",
    }
    assert versions == [1, 2, 3, 4]
    assert {"priority", "next_run_at"} <= tq_cols


def test_migration_on_legacy_db_only_adds(tmp_path: Path):
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE task_queue (
            task_id TEXT PRIMARY KEY, task_type TEXT, payload JSON,
            status TEXT DEFAULT 'PENDING', progress REAL DEFAULT 0.0, error_msg TEXT,
            create_time DATETIME, update_time DATETIME, start_time DATETIME, end_time DATETIME,
            cancel_requested INTEGER DEFAULT 0, auto_retry INTEGER DEFAULT 0
        );
        INSERT INTO task_queue (task_id, task_type, status, progress, payload)
            VALUES ('old1', 'download', 'COMPLETED', 1.0, '{"url":"u"}');
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO schema_version (version) VALUES (1), (2);
        """
    )
    conn.commit()

    from media_tools.store.migrations.runner import run_migrations

    run_migrations(conn)
    run_migrations(conn)
    row = conn.execute("SELECT status, progress, payload, revision FROM task_queue WHERE task_id='old1'").fetchone()
    assert row == ("COMPLETED", 1.0, '{"url":"u"}', 0)
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='task_items'").fetchone() is not None
    assert {"priority", "next_run_at"} <= {
        r[1] for r in conn.execute("PRAGMA table_info(task_queue)").fetchall()
    }
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='user_info_web'").fetchone() is not None
    versions = [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version").fetchall()]
    assert versions == [1, 2, 3, 4]
    conn.close()


# ---------------------------------------------------------------------------
# 2. 开关 OFF：完全走老路
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_switch_off_preserves_legacy_paths(ledger_db, monkeypatch):
    from media_tools.api import websocket_manager
    from media_tools.scheduler import dispatcher, ops

    ledger_db.set_flag(False)
    assert ledger.is_ledger_enabled() is False

    frames: list[dict] = []

    async def _capture(message: dict) -> None:
        frames.append(message)

    monkeypatch.setattr(websocket_manager.manager, "broadcast", _capture)

    tid = "off-task-1"
    await dispatcher._create_task(tid, "download", {"url": "https://example.com/u/1"})
    await ops.update_task_progress(tid, 0.4, "下载中", "download", stage="download")

    r_active = client.get("/api/v1/tasks/active")
    assert r_active.status_code == 200
    assert r_active.json()[0]["task_id"] == tid
    assert "revision" not in r_active.json()[0]
    assert "ledger" not in json.loads(r_active.json()[0]["payload"]).get("pipeline_progress", {})

    assert "revision" not in client.get(f"/api/v1/tasks/{tid}").json()
    assert all("revision" not in t for t in client.get("/api/v1/tasks/history").json())
    assert ledger_db.items(tid) == []
    assert ledger.report_items_threadsafe(tid, [{"aweme_id": "x", "status": "completed"}]) is None
    assert ledger_db.items(tid) == []

    for f in frames:
        assert f.get("type") != "task_update" or "revision" not in f["payload"]


@pytest.mark.asyncio
async def test_switch_off_ops_on_table_without_revision_column(ledger_db):
    """开关关闭时即使表没有 revision 列也不报错。"""
    from media_tools.scheduler import ops
    from media_tools.scheduler.repository import TaskRepository

    ledger_db.set_flag(False)
    store_db.close_db_connection()
    conn = sqlite3.connect(ledger_db.path)
    conn.executescript(
        """
        DROP TABLE IF EXISTS task_items;
        DROP TABLE task_queue;
        CREATE TABLE task_queue (
            task_id TEXT PRIMARY KEY, task_type TEXT, status TEXT, progress REAL,
            payload TEXT, error_msg TEXT, create_time TEXT, update_time TEXT,
            start_time TEXT, end_time TEXT, cancel_requested INTEGER DEFAULT 0, auto_retry INTEGER DEFAULT 0
        );
        """
    )
    conn.commit()
    conn.close()

    await ops.update_task_progress("no-rev", 0.5, "进行中", "download", stage="download")
    TaskRepository.patch_payload("no-rev", {"foo": "bar"})
    await ops._mark_task_cancelled("no-rev", "download")


# ---------------------------------------------------------------------------
# 3. 开关 ON：REST/WS 一致、revision 单调、提交后才广播、五桶恒等式
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_switch_on_rest_ws_identical_and_committed_before_broadcast(ledger_db, monkeypatch):
    from media_tools.api import websocket_manager
    from media_tools.scheduler import dispatcher, ops

    ledger_db.set_flag(True)
    frames: list[dict] = []
    visibility_ok: list[bool] = []

    async def _capture(message: dict) -> None:
        frames.append(message)
        if message.get("type") == "task_update":
            p = message["payload"]
            # 广播发出时，REST 必须立刻能读到 >= 该 revision 的数据（证明已 commit）
            r = client.get(f"/api/v1/tasks/{p['task_id']}")
            visibility_ok.append(r.status_code == 200 and r.json().get("revision", -1) >= p["revision"])

    monkeypatch.setattr(websocket_manager.manager, "broadcast", _capture)

    tid = "on-task-1"
    params = {"uid": "sec_uid_1", "mode": "incremental"}
    await dispatcher._create_task(tid, "creator_sync_incremental", params)
    assert frames and frames[-1]["payload"]["revision"] == 1

    ledger.report_items_threadsafe(
        tid,
        [
            {"aweme_id": "a1", "title": "视频1", "status": ledger.ITEM_SKIPPED},
            {"aweme_id": "a2", "title": "视频2", "status": ledger.ITEM_PENDING},
            {"aweme_id": "a3", "title": "视频3", "status": ledger.ITEM_PENDING},
            {"aweme_id": "a4", "title": "视频4", "status": ledger.ITEM_PENDING},
            {"aweme_id": "a5", "title": "视频5", "status": ledger.ITEM_PENDING},
        ],
        msg="已发现 5 个视频（跳过 1 个已有）",
        stage="downloading",
        list_complete=False,
    )
    snap_running = ledger.report_items_threadsafe(
        tid,
        [{"aweme_id": "a2", "status": ledger.ITEM_RUNNING, "attempts_delta": 1}],
        progress=0.05,
        msg="正在下载第 2 个：视频2",
        stage="downloading",
        list_complete=False,
    )
    assert snap_running is not None
    p_running = json.loads(client.get(f"/api/v1/tasks/{tid}").json()["payload"])
    s_running = p_running["pipeline_progress"]["ledger"]
    _assert_identity(s_running)
    assert (s_running["success"], s_running["skipped"], s_running["running"], s_running["pending"]) == (0, 1, 1, 3)
    assert s_running["list_growing"] is True
    assert p_running["msg"] == "正在下载第 2 个：视频2"
    files_running = p_running["pipeline_progress"]["files"]
    assert sum(1 for f in files_running if f["status"] == "running") == 1

    for aid in ("a2", "a3", "a4"):
        f = Path(ledger_db.path).parent / f"{aid}.mp4"
        f.write_bytes(b"video-bytes")
        ledger.report_items_threadsafe(
            tid,
            [{"aweme_id": aid, "status": ledger.ITEM_COMPLETED, "local_path": str(f), "stage": "auditing"}],
            progress=0.4,
            stage="downloading",
        )
    ledger.report_items_threadsafe(
        tid,
        [{"aweme_id": "a5", "status": ledger.ITEM_FAILED, "error_msg": "下载超时", "error_type": "download_error"}],
        stage="auditing",
        list_complete=True,
    )
    # 中途先把其中一条置失败核对 failed 桶，再补下成功
    body_mid = client.get(f"/api/v1/tasks/{tid}").json()
    s_mid = json.loads(body_mid["payload"])["pipeline_progress"]["ledger"]
    _assert_identity(s_mid)
    assert s_mid == {
        "success": 3,
        "skipped": 1,
        "failed": 1,
        "running": 0,
        "pending": 0,
        "discovered": 5,
        "list_growing": False,
    }
    f5 = Path(ledger_db.path).parent / "a5.mp4"
    f5.write_bytes(b"video-bytes")
    ledger.report_items_threadsafe(
        tid,
        [{"aweme_id": "a5", "status": ledger.ITEM_COMPLETED, "local_path": str(f5), "clear_error": True}],
        stage="auditing",
        list_complete=True,
    )
    await ops._complete_task(tid, "creator_sync_incremental", "下载完成")

    task_frames = [f for f in frames if f.get("type") == "task_update"]
    assert task_frames
    assert all("revision" in f["payload"] and "task" in f["payload"] for f in task_frames)
    assert all(visibility_ok)
    revs = [f["payload"]["revision"] for f in task_frames]
    # 线程侧广播通过 background 投递不在当前 loop（_main_loop 为 None 时不投递），
    # 其余异步路径 revision 严格递增且每次与 REST 同源
    assert revs == sorted(set(revs))

    rest_task = client.get(f"/api/v1/tasks/{tid}").json()
    # 同步线程侧写的最后一次广播不在 frames 内时，至少 REST 当前 revision >= 最后一帧
    assert rest_task["revision"] >= task_frames[-1]["payload"]["revision"]
    # 手动用最后一次异步序列化验证 WS 帧体 == REST 响应
    items_now = ledger.load_items_map_sync([tid])[tid]
    raw_conn = sqlite3.connect(ledger_db.path)
    raw_conn.row_factory = sqlite3.Row
    row_dict = dict(raw_conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (tid,)).fetchone())
    raw_conn.close()
    assert ledger.build_ws_payload(ledger.serialize_task(row_dict, items_now))["task"] == rest_task

    assert rest_task["status"] == "COMPLETED"
    assert rest_task["progress"] == 1.0

    rest_payload = json.loads(rest_task["payload"])
    ls = rest_payload["pipeline_progress"]["ledger"]
    _assert_identity(ls)
    assert ls == {
        "success": 4,
        "skipped": 1,
        "failed": 0,
        "running": 0,
        "pending": 0,
        "discovered": 5,
        "list_growing": False,
    }
    assert rest_payload["pipeline_progress"]["download"]["done"] == 5
    assert rest_payload["pipeline_progress"]["download"]["total"] == 5

    items = ledger_db.items(tid)
    completed = [i for i in items if i["status"] == "completed"]
    assert len(completed) == 4
    assert all(i["local_path"] and Path(i["local_path"]).exists() for i in completed)
    skipped = [i for i in items if i["status"] == "skipped"]
    assert skipped[0]["local_path"] is None

    hist = [t for t in client.get("/api/v1/tasks/history").json() if t["task_id"] == tid]
    assert hist == [rest_task]

    before_rev = rest_task["revision"]
    await ops.update_task_progress(tid, 0.5, "迟到的进度", "creator_sync_incremental")
    after = client.get(f"/api/v1/tasks/{tid}").json()
    assert after["status"] == "COMPLETED"
    assert after["revision"] == before_rev

    with pytest.raises(ValueError):
        ledger.upsert_items_sync(tid, [{"aweme_id": "x", "status": "weird_state"}])


@pytest.mark.asyncio
async def test_switch_on_list_growing_during_fetch(ledger_db):
    ledger_db.set_flag(True)
    await ledger.create_task_with_ledger("grow-task", "download", {"url": "https://example.com"})
    ledger.report_items_threadsafe("grow-task", [], stage="fetching", list_complete=False)
    p = json.loads(client.get("/api/v1/tasks/grow-task").json()["payload"])
    assert p["pipeline_progress"]["ledger"]["list_growing"] is True

    ledger.report_items_threadsafe(
        "grow-task",
        [{"aweme_id": "v1", "title": "v1", "status": ledger.ITEM_PENDING}],
        stage="fetching",
        list_complete=False,
    )
    p = json.loads(client.get("/api/v1/tasks/grow-task").json()["payload"])
    assert p["pipeline_progress"]["ledger"]["list_growing"] is True
    assert p["pipeline_progress"]["ledger"]["discovered"] == 1

    ledger.report_items_threadsafe("grow-task", [], list_complete=True, stage="auditing")
    p2 = json.loads(client.get("/api/v1/tasks/grow-task").json()["payload"])
    assert p2["pipeline_progress"]["ledger"]["list_growing"] is False


@pytest.mark.asyncio
async def test_cancel_cleanup_stage_and_params_isolation(ledger_db, monkeypatch):
    ledger_db.set_flag(True)
    from media_tools.scheduler import ops
    from media_tools.scheduler.repository import TaskRepository

    params = {"url": "https://www.douyin.com/user/abc", "mode": "incremental"}
    await ledger.create_task_with_ledger("c-task", "creator_sync_incremental", params)
    ledger.report_items_threadsafe(
        "c-task",
        [
            {"aweme_id": "1", "status": ledger.ITEM_COMPLETED, "local_path": "/tmp/x"},
            {"aweme_id": "2", "status": ledger.ITEM_RUNNING},
            {"aweme_id": "3", "status": ledger.ITEM_PENDING},
        ],
        stage="downloading",
    )
    await ops.update_task_progress("c-task", 0.7, "清理临时文件", "creator_sync_incremental", stage="cleanup")
    payload = json.loads(client.get("/api/v1/tasks/c-task").json()["payload"])
    assert payload["pipeline_progress"]["stage"] == "cleanup"
    assert payload["params"] == params

    await ops._mark_task_cancelled("c-task", "creator_sync_incremental")
    body = client.get("/api/v1/tasks/c-task").json()
    assert body["status"] == "CANCELLED"
    payload = json.loads(body["payload"])
    assert payload["pipeline_progress"]["stage"] == "cancelled"
    assert payload["pipeline_progress"]["ledger"]["failed"] == 0
    assert payload["pipeline_progress"]["ledger"]["pending"] == 2
    assert payload["pipeline_progress"]["ledger"]["success"] == 1
    _assert_identity(payload["pipeline_progress"]["ledger"])

    TaskRepository.patch_payload("c-task", {"params": {"url": "hacked"}, "batch_size": 2, "export_file": "/tmp/a.xlsx"})
    payload = json.loads(client.get("/api/v1/tasks/c-task").json()["payload"])
    assert payload["params"] == params
    assert payload["batch_size"] == 2
    _assert_identity(payload["pipeline_progress"]["ledger"])
    assert payload["pipeline_progress"]["ledger"]["discovered"] == 3

    captured: dict = {}

    async def _fake_start(task_id, task_type, original_params):
        captured["params"] = original_params
        return {"task_id": task_id, "status": "started"}

    monkeypatch.setattr("media_tools.api.routers.tasks._start_task_worker", _fake_start)
    resp = client.post("/api/v1/tasks/c-task/rerun")
    assert resp.status_code == 200
    assert captured["params"] == params
    body = client.get("/api/v1/tasks/c-task").json()
    assert body["status"] == "RUNNING"
    assert json.loads(body["payload"])["params"] == params


@pytest.mark.asyncio
async def test_local_transcribe_items_track_transcription(ledger_db):
    ledger_db.set_flag(True)
    from media_tools.scheduler import ops

    f1 = "/tmp/a_sample.mp4"
    f2 = "/tmp/b_sample.mp4"
    await ledger.create_task_with_ledger("lt-1", "local_transcribe", {"file_paths": [f1, f2]})
    items = ledger_db.items("lt-1")
    assert len(items) == 2
    assert all(i["status"] == "pending" and i["local_path"] is None for i in items)

    await ops.update_task_progress(
        "lt-1",
        0.3,
        "转写中",
        "local_transcribe",
        stage="transcribing",
        pipeline_progress={
            "transcribe": {"done": 1, "total": 2},
            "files": [
                {"title": "a_sample", "status": "completed", "video_path": f1},
                {"title": "b_sample", "status": "running", "video_path": f2},
            ],
        },
    )
    items = ledger_db.items("lt-1")
    by_key = {i["aweme_id"]: i for i in items}
    assert len(items) == 2
    assert by_key[f1]["status"] == "completed"
    assert by_key[f2]["status"] == "running"


# ---------------------------------------------------------------------------
# 4. 自动重试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_retry_uses_clean_params_and_respects_limit(ledger_db, monkeypatch):
    from media_tools.scheduler import retry as retry_mod
    from media_tools.scheduler.repository import TaskRepository

    ledger_db.set_flag(True)
    params = {"url": "https://www.douyin.com/user/xyz", "mode": "incremental"}
    await ledger.create_task_with_ledger("ar-task", "download", params, msg="启动")
    TaskRepository.set_auto_retry("ar-task", True)

    await ledger.update_task_progress(
        "ar-task",
        0.5,
        "下载中",
        "download",
        result_summary={"success": 1, "failed": 1, "total": 2},
        subtasks=[{"title": "s1", "status": "completed"}],
        stage="downloading",
    )
    monkeypatch.setattr(retry_mod, "_backoff_sleep", lambda *a, **kw: asyncio.sleep(0))
    # 关掉 fail_task 内部 fire-and-forget 的后台自动重试，只保留手动 await 的确定性调用
    monkeypatch.setattr(retry_mod, "schedule_auto_retry", lambda task_id: None)

    started_calls: list[dict] = []

    async def _fake_start(task_id, task_type, original_params):
        started_calls.append(dict(original_params))

    monkeypatch.setattr("media_tools.scheduler.dispatcher._start_task_worker", _fake_start)

    for expected in (1, 2):
        await ledger.fail_task("ar-task", "download", f"第 {expected} 次失败")
        await retry_mod.handle_auto_retry("ar-task")
        assert len(started_calls) == expected
        assert started_calls[-1]["_retry_count"] == expected
        for k in ("msg", "subtasks", "pipeline_progress", "result_summary", "params"):
            assert k not in started_calls[-1]
        assert started_calls[-1]["url"] == params["url"]
        assert started_calls[-1]["mode"] == "incremental"

    await ledger.fail_task("ar-task", "download", "第 3 次失败")
    for _ in range(3):
        await retry_mod.handle_auto_retry("ar-task")
    assert len(started_calls) == retry_mod.MAX_AUTO_RETRY
    payload = json.loads(client.get("/api/v1/tasks/ar-task").json()["payload"])
    assert payload["params"] == params
    assert payload["_retry_count"] == retry_mod.MAX_AUTO_RETRY


# ---------------------------------------------------------------------------
# 5. transcribe_files / _build_progress_callback 进度真实单调
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transcribe_files_monotonic_and_reconcile_via_real_ledger(ledger_db, monkeypatch, tmp_path: Path):
    ledger_db.set_flag(True)
    from media_tools.scheduler import ops
    from media_tools.workers.transcribe import transcribe_files

    tid = "tr-task"
    await ledger.create_task_with_ledger(tid, "creator_sync_incremental", {"uid": "u1"})
    await ops.update_task_progress(tid, 0.72, "下载完成，对账中", "creator_sync_incremental", stage="auditing")

    files = [tmp_path / f"v{i}.mp4" for i in range(1, 5)]
    for f in files:
        f.write_bytes(b"x")

    class _FakeOrchestrator:
        on_progress = None

        async def transcribe_batch(self, paths, resume=False):
            cb = self.on_progress
            assert cb is not None, "账本开启时必须接上 orchestrator.on_progress"
            cb(0, 1, paths[0], "处理中 (尝试 1/3)", account_id="acc1")
            cb(1, 1, paths[0], "成功", account_id="acc1")
            cb(0, 1, paths[1], "失败，5s 后重试 (1/3)")
            await asyncio.sleep(0)
            cb(1, 1, paths[1], "成功")
            cb(0, 1, paths[2], "失败 [api] (已达最大尝试次数)")
            await asyncio.sleep(0)
            # paths[3] 漏发 on_progress，仅在 report.results 体现失败，用于验证终态对账兜底
            return SimpleNamespace(
                success=2,
                failed=2,
                results=[
                    {"video_path": str(paths[0]), "success": True},
                    {"video_path": str(paths[1]), "success": True},
                    {"video_path": str(paths[2]), "success": False, "error": "api quota", "error_type": "api"},
                    {"video_path": str(paths[3]), "success": False, "error": "crashed", "error_type": "unknown"},
                ],
            )

    monkeypatch.setattr("media_tools.core.config.load_pipeline_config", lambda: SimpleNamespace())
    monkeypatch.setattr("media_tools.transcribe.service.create_orchestrator", lambda *a, **kw: _FakeOrchestrator())

    snapshots: list[tuple[float, str, dict]] = []

    async def _progress_fn(p, m, stage="", pipeline_progress=None, result_summary=None, subtasks=None):
        await ops.update_task_progress(
            tid,
            p,
            m,
            "creator_sync_incremental",
            stage=stage,
            pipeline_progress=pipeline_progress,
            result_summary=result_summary,
            subtasks=subtasks,
        )
        body = client.get(f"/api/v1/tasks/{tid}").json()
        pl = json.loads(body["payload"])
        snapshots.append((body["progress"], pl["msg"], pl.get("pipeline_progress", {})))

    res = await transcribe_files(tid, _progress_fn, [str(f) for f in files], "测试博主")
    assert res["success_count"] == 2
    assert res["failed_count"] == 2
    assert res["total"] == 4
    assert len(res["subtasks"]) == 4
    assert sum(1 for s in res["subtasks"] if s["status"] == "failed") == 2

    progresses = [s[0] for s in snapshots]
    assert progresses[0] == pytest.approx(0.72)
    assert all(p >= 0.72 - 1e-9 for p in progresses), f"转写进度不得出现 0.72→0.6 倒退: {progresses}"
    assert all(b >= a - 1e-9 for a, b in zip(progresses, progresses[1:], strict=False)), f"进度必须单调: {progresses}"
    assert len(progresses) >= 5, f"转写期进度不应静止: {progresses}"
    assert len({round(p, 4) for p in progresses[:-1]}) >= 3, "转写中间过程必须有多次真实推进"

    for _, _, pp in snapshots:
        if "transcribe" in pp:
            assert pp["transcribe"]["total"] == 4
    assert snapshots[-1][1].startswith("转写完成")
    final_body = client.get(f"/api/v1/tasks/{tid}").json()
    final_payload = json.loads(final_body["payload"])
    assert final_payload["result_summary"] == {"success": 2, "failed": 2, "skipped": 0, "total": 4}


@pytest.mark.asyncio
async def test_transcribe_files_legacy_when_switch_off(ledger_db, monkeypatch, tmp_path: Path):
    ledger_db.set_flag(False)
    from media_tools.workers.transcribe import transcribe_files

    calls: list[tuple] = []

    class _FakeOrchestrator:
        on_progress = None

        async def transcribe_batch(self, paths, resume=False):
            assert self.on_progress is None, "开关关闭时不应注入 on_progress"
            return SimpleNamespace(
                success=1,
                failed=0,
                results=[{"video_path": str(paths[0]), "success": True}],
            )

    monkeypatch.setattr("media_tools.core.config.load_pipeline_config", lambda: SimpleNamespace())
    monkeypatch.setattr("media_tools.transcribe.service.create_orchestrator", lambda *a, **kw: _FakeOrchestrator())

    async def _fn(*args, **kwargs):
        calls.append((args, kwargs))

    res = await transcribe_files("legacy-tr", _fn, [str(tmp_path / "a.mp4")], "博主")
    assert res["success_count"] == 1
    assert calls[0][0][0] == 0.6
    assert calls[-1][0][0] == 0.9
    assert calls[-1][1]["stage"] == "transcribe"


def test_build_progress_callback_does_not_overflow_or_jump_to_one():
    from media_tools.transcribe.worker import _build_progress_callback

    calls: list[tuple] = []

    def _fn(p, m, stage="", pipeline_progress=None):
        calls.append((p, m, stage, pipeline_progress))

    cb = _build_progress_callback(_fn, 0.4, total_files=5)
    cb(1, 1, Path("/tmp/a.mp4"), "成功")
    assert calls[-1][0] == pytest.approx(0.4 + 0.55 * (1 / 5))
    assert calls[-1][3]["transcribe"]["total"] == 5
    assert calls[-1][3]["transcribe"]["done"] == 1

    cb(1, 1, Path("/tmp/a.mp4"), "成功")
    assert calls[-1][0] == pytest.approx(0.4 + 0.55 * (1 / 5))
    assert calls[-1][3]["transcribe"]["done"] == 1

    cb(0, 1, Path("/tmp/b.mp4"), "失败 [network] (已达最大尝试次数)")
    assert calls[-1][0] == pytest.approx(0.4 + 0.55 * (2 / 5))
    assert calls[-1][3]["transcribe"]["done"] == 1
    assert calls[-1][3]["transcribe"]["failed"] == 1

    simple_calls = []

    def _legacy_fn(p, m):
        simple_calls.append((p, m))

    cb2 = _build_progress_callback(_legacy_fn, 0.4, total_files=2)
    cb2(1, 1, Path("/tmp/x.mp4"), "成功")
    assert len(simple_calls) == 1


# ---------------------------------------------------------------------------
# 6. 抖音落盘核对、URL 单视频 rekey、run_download_only
# ---------------------------------------------------------------------------


def _write_media_asset(db_path: str, asset_id: str, rel_path: str | None):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM media_assets WHERE asset_id = ?", (asset_id,))
        if rel_path is not None:
            now = "2026-12-26T00:00:00"
            conn.execute(
                "INSERT INTO media_assets (asset_id, title, video_path, video_status, create_time, update_time) "
                "VALUES (?, ?, ?, 'downloaded', ?, ?)",
                (asset_id, f"title-{asset_id}", rel_path, now, now),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_download_aweme_by_url_rekeys_url_and_checks_disk(ledger_db, monkeypatch, tmp_path: Path):
    ledger_db.set_flag(True)
    url = "https://www.douyin.com/video/75001"
    tid = "single-dy"
    await ledger.create_task_with_ledger(tid, "download", {"video_urls": [url]})
    assert [i["aweme_id"] for i in ledger_db.items(tid)] == [url]

    dl_root = tmp_path / "dl_root"
    dl_root.mkdir()
    monkeypatch.setattr(
        "media_tools.platform.douyin.get_config",
        lambda: SimpleNamespace(get_download_path=lambda: dl_root, get_db_path=lambda: str(tmp_path / "f2.db")),
    )
    monkeypatch.setattr("media_tools.platform.douyin._get_f2_kwargs", lambda: {})
    monkeypatch.setattr("media_tools.platform.douyin._ensure_f2_download_root", lambda p: p)
    monkeypatch.setattr("media_tools.platform.douyin._create_video_metadata_table", lambda: None)
    monkeypatch.setattr("media_tools.platform.douyin.print_header", lambda *a, **kw: None)

    import f2.apps.douyin.db
    import f2.apps.douyin.handler
    import f2.apps.douyin.utils

    async def _fake_get_aweme_id(u):
        return "75001"

    monkeypatch.setattr(f2.apps.douyin.utils.AwemeIdFetcher, "get_aweme_id", _fake_get_aweme_id)

    landed_rel = "landed.mp4"

    class _FakeDownloader:
        async def create_download_tasks(self, kwargs, aweme_dict, user_path):
            f = dl_root / landed_rel
            f.write_bytes(b"video-data")
            _write_media_asset(ledger_db.path, "75001", landed_rel)

    class _FakeData:
        sec_user_id = "sec-u"

        def _to_dict(self):
            return {"aweme_id": "75001", "uid": "u-75001", "desc": "测试单视频", "author": {}}

    class _FakeHandler:
        downloader = _FakeDownloader()

        def __init__(self, kwargs):
            pass

        async def fetch_one_video(self, aweme_id):
            return _FakeData()

        async def get_or_add_user_data(self, kwargs, sec_uid, db):
            return tmp_path / "user_dir"

    monkeypatch.setattr(f2.apps.douyin.handler, "DouyinHandler", _FakeHandler)

    class _FakeAsyncUserDB:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(f2.apps.douyin.db, "AsyncUserDB", _FakeAsyncUserDB)
    monkeypatch.setattr("media_tools.platform.douyin._save_single_video_metadata", lambda *a, **kw: None)
    monkeypatch.setattr("media_tools.platform.douyin._reorganize_files", lambda *a, **kw: "")
    monkeypatch.setattr("media_tools.platform.douyin._rename_videos_in_downloads", lambda *a, **kw: "")
    monkeypatch.setattr("media_tools.platform.douyin._sync_media_assets", lambda *a, **kw: None)
    monkeypatch.setattr("media_tools.platform.douyin._update_last_fetch_time", lambda *a, **kw: None)

    from media_tools.platform.douyin import download_aweme_by_url

    ret = await download_aweme_by_url(url, task_id=tid)
    assert ret["success"] is True
    items = ledger_db.items(tid)
    assert len(items) == 1
    assert items[0]["aweme_id"] == "75001"
    assert items[0]["status"] == "completed"
    assert items[0]["local_path"] and Path(items[0]["local_path"]).exists()

    # 场景 2：文件被删（未在磁盘核实到文件）→ 账本标 failed + silent_fail，返回值 success=False
    Path(items[0]["local_path"]).unlink()
    await ledger.create_task_with_ledger(tid, "download", {"video_urls": [url]})
    monkeypatch.setattr(
        _FakeDownloader,
        "create_download_tasks",
        lambda self, kwargs, aweme_dict, user_path: asyncio.sleep(0),
    )
    ret2 = await download_aweme_by_url(url, task_id=tid)
    assert ret2["success"] is False
    items2 = ledger_db.items(tid)
    assert len(items2) == 1
    assert items2[0]["aweme_id"] == "75001"
    assert items2[0]["status"] == "failed"
    assert items2[0]["error_type"] == "silent_fail"


@pytest.mark.asyncio
async def test_download_only_non_douyin_ledger_and_cancel_return_to_pending(ledger_db, monkeypatch, tmp_path: Path):
    ledger_db.set_flag(True)
    from media_tools.download.service import DownloadResult
    from media_tools.transcribe.worker import run_download_only

    tid = "dl-mixed"
    urls = [
        "https://www.bilibili.com/video/BV1",
        "https://www.bilibili.com/video/BV2",
        "https://www.bilibili.com/video/BV3",
    ]
    await ledger.create_task_with_ledger(tid, "local_transcribe", {"video_urls": urls})

    f_ok = tmp_path / "ok.mp4"
    f_ok.write_bytes(b"data")

    def _fake_router(url, max_counts, disable_auto, skip_existing, task_id=None):
        if url.endswith("BV1"):
            return DownloadResult(success=True, new_files=[str(f_ok)], raw={"new_files": [str(f_ok)]})
        if url.endswith("BV3"):
            return DownloadResult(
                success=True, new_files=[str(tmp_path / "ghost.mp4")], raw={"new_files": [str(tmp_path / "ghost.mp4")]}
            )
        # 空 new_files 表示本地已有跳过
        return DownloadResult(success=True, new_files=[], raw={"new_files": []})

    monkeypatch.setattr("media_tools.download.service.download_by_url", _fake_router)

    async def _prog(p, m, **kw):
        return None

    res = await run_download_only(urls, _prog, task_id=tid)
    assert res["success_count"] == 3
    items = {i["aweme_id"]: i for i in ledger_db.items(tid)}
    assert items[urls[0]]["status"] == "completed"
    assert items[urls[1]]["status"] == "skipped"
    assert items[urls[2]]["status"] == "failed"

    tid2 = "cancel-ledger"
    await ledger.create_task_with_ledger(tid2, "download", {"video_urls": ["u1", "u2"]})
    ledger.report_items_threadsafe(tid2, [{"aweme_id": "u1", "status": ledger.ITEM_RUNNING}], stage="downloading")
    from media_tools.scheduler import ops

    await ops._mark_task_cancelled(tid2, "download")
    body = client.get(f"/api/v1/tasks/{tid2}").json()
    pl = json.loads(body["payload"])
    assert body["status"] == "CANCELLED"
    assert pl["pipeline_progress"]["stage"] == "cancelled"
    assert pl["pipeline_progress"]["ledger"]["failed"] == 0
    assert pl["pipeline_progress"]["ledger"]["pending"] == 2


# ---------------------------------------------------------------------------
# 7. 跨线程投递广播（模拟下载线程）与 serialize_task 禁估算验证
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cross_thread_broadcast_reaches_ws_with_identical_snapshot(ledger_db, monkeypatch):
    import threading

    from media_tools.api import websocket_manager

    ledger_db.set_flag(True)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(background, "_main_loop", loop, raising=False)

    received: list[dict] = []

    async def _capture(message: dict) -> None:
        received.append(message)

    monkeypatch.setattr(websocket_manager.manager, "broadcast", _capture)

    tid = "thread-task"
    await ledger.create_task_with_ledger(tid, "download", {"url": "https://www.douyin.com/user/t"})
    ledger.report_items_threadsafe(
        tid,
        [{"aweme_id": "t1", "title": "标题1", "status": ledger.ITEM_PENDING}],
        msg="正在下载第 1 个：标题1",
        stage="downloading",
        list_complete=False,
    )

    def _worker():
        # 在工作线程内（无 running loop）触发线程安全写入与投递
        ledger.report_items_threadsafe(
            tid,
            [{"aweme_id": "t1", "status": ledger.ITEM_RUNNING, "attempts_delta": 1}],
            msg="正在下载第 1 个：标题1",
            stage="downloading",
        )

    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    # 给主循环投递的协程执行时间
    for _ in range(20):
        await asyncio.sleep(0.01)
        if any(m.get("type") == "task_update" and m["payload"]["msg"] == "正在下载第 1 个：标题1" for m in received):
            break

    task_frames = [m for m in received if m.get("type") == "task_update"]
    assert task_frames, "跨线程写入后必须把快照广播投递回主循环"
    last_task = task_frames[-1]["payload"]["task"]
    rest_now = client.get(f"/api/v1/tasks/{tid}").json()
    # 线程侧广播后无更新写入，因此 WS 的 task 必须与 REST 完全一致
    assert last_task == rest_now


@pytest.mark.asyncio
async def test_transcribe_stage_files_do_not_pollute_download_ledger(ledger_db):
    """主页下载后进入转写阶段：task_items 保持下载落盘口径，前端文件行展示实时转写状态。"""
    ledger_db.set_flag(True)
    from media_tools.scheduler import ops

    tid = "dl-then-tr"
    await ledger.create_task_with_ledger(tid, "creator_sync_incremental", {"uid": "u1"})
    ledger.report_items_threadsafe(
        tid,
        [
            {"aweme_id": "a1", "title": "视频甲", "status": ledger.ITEM_COMPLETED, "local_path": "/tmp/a1.mp4"},
            {"aweme_id": "a2", "title": "视频乙", "status": ledger.ITEM_COMPLETED, "local_path": "/tmp/a2.mp4"},
        ],
        list_complete=True,
        stage="auditing",
    )
    await ops.update_task_progress(
        tid,
        0.8,
        "正在转写 视频甲",
        "creator_sync_incremental",
        stage="transcribing",
        pipeline_progress={
            "transcribe": {"done": 0, "failed": 0, "total": 2},
            "files": [
                {"title": "视频甲", "status": "running", "stage": "云端转写中…"},
                {"title": "视频乙", "status": "pending"},
            ],
        },
    )
    body = client.get(f"/api/v1/tasks/{tid}").json()
    pl = json.loads(body["payload"])
    # 计数仍是落盘口径（2 成功、0 失败），不被转写中的 running 覆盖
    assert pl["pipeline_progress"]["ledger"]["success"] == 2
    assert pl["pipeline_progress"]["ledger"]["running"] == 0
    assert pl["pipeline_progress"]["ledger"]["discovered"] == 2
    # 文件行展示 worker 实时转写状态
    fmap = {f["title"]: f["status"] for f in pl["pipeline_progress"]["files"]}
    assert fmap["视频甲"] == "running"
    # task_items 表内仍是 completed（落盘事实）
    assert all(i["status"] == "completed" for i in ledger_db.items(tid))


def test_serializer_never_uses_build_pipeline_progress(ledger_db, monkeypatch):
    ledger_db.set_flag(True)
    from media_tools.scheduler import progress as progress_mod

    def _boom(*a, **kw):
        raise AssertionError("账本序列化器严禁调用 build_pipeline_progress 比例估算")

    monkeypatch.setattr(progress_mod, "build_pipeline_progress", _boom)
    asyncio.run(ledger.create_task_with_ledger("no-est", "download", {"url": "u"}))
    ledger.report_items_threadsafe(
        "no-est",
        [
            {"aweme_id": "1", "status": ledger.ITEM_COMPLETED, "local_path": "/tmp/1"},
            {"aweme_id": "2", "status": ledger.ITEM_PENDING},
            {"aweme_id": "3", "status": ledger.ITEM_SKIPPED},
        ],
        stage="downloading",
    )
    # 直接查 DB 中存的 payload：download.done = success + skipped = 2，total = 3，而非比例估算
    import sqlite3 as _s

    c = _s.connect(ledger_db.path)
    raw = c.execute("SELECT payload FROM task_queue WHERE task_id = 'no-est'").fetchone()[0]
    c.close()
    pp = json.loads(raw)["pipeline_progress"]
    assert pp["download"] == {"done": 2, "total": 3, "skipped": 1}
    # GET 接口响应 key 全 snake_case（架构约束）
    body = client.get("/api/v1/tasks/no-est").json()
    assert "revision" in body and "task_id" in body
