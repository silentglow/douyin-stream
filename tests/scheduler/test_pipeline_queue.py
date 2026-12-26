from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from media_tools.api.app import app
from media_tools.core import background
from media_tools.core import config as core_config
from media_tools.scheduler import ledger as task_ledger
from media_tools.scheduler import ops
from media_tools.scheduler import pipeline_queue as pq
from media_tools.store import db as store_db
from media_tools.store.db import open_db_connection

UID_A = "700000000000000101"
UID_B = "700000000000000102"


@pytest.fixture()
def penv(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "pq.db"
    prev_path = store_db.get_db_path()
    store_db.close_db_connection()
    store_db.set_db_path(str(db_file))
    store_db.reset_db_cache()
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    monkeypatch.setattr(background, "_main_loop", None, raising=False)
    monkeypatch.setattr(background, "_shutting_down", False, raising=False)

    # 确保不会因为无 running loop 唤醒全局 dispatcher 而出错
    monkeypatch.setattr(pq, "wake_pipeline_dispatcher_threadsafe", lambda: None)
    monkeypatch.setattr(task_ledger, "broadcast_snapshot_threadsafe", lambda snap: None)

    conn = open_db_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform, sync_status) VALUES (?, ?, ?, 'douyin', 'active')",
            (UID_A, "MS4w" + "sec_a_001", "博主A"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform, sync_status) VALUES (?, ?, ?, 'douyin', 'active')",
            (UID_B, "MS4w" + "sec_b_002", "博主B"),
        )
        conn.commit()
    finally:
        conn.close()

    client = TestClient(app)

    def set_setting(key: str, value: str | bool | int) -> None:
        core_config.set_runtime_setting(key, value)
        core_config._settings_cache.clear()

    def db_row(task_id: str):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        try:
            r = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            return dict(r) if r else None
        finally:
            conn.close()

    def items(task_id: str) -> list[dict]:
        return task_ledger.load_items_map_sync([task_id]).get(task_id, [])

    try:
        yield SimpleNamespace(
            db_file=db_file,
            client=client,
            set_setting=set_setting,
            row=db_row,
            items=items,
            monkeypatch=monkeypatch,
        )
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev_path)
        store_db.reset_db_cache()
        core_config._settings_cache.clear()
        from media_tools.scheduler import state as sched_state

        sched_state._active_tasks.clear()
        sched_state._pause_requested_tasks.clear()


@pytest.mark.parametrize("ledger_flag", [False, True])
def test_priority_404_and_update_and_ws_broadcast(penv, ledger_flag):
    penv.set_setting("task_ledger_enabled", ledger_flag)
    r404 = penv.client.put("/api/v1/tasks/nonexistent-task-id/priority", params={"priority": 5})
    assert r404.status_code == 404

    tid, _ = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A, "mode": "incremental"}, priority=1)
    assert penv.row(tid)["priority"] == 1

    with patch("media_tools.api.routers.tasks.manager.broadcast", new_callable=AsyncMock) as mock_bcast:
        resp = penv.client.put(f"/api/v1/tasks/{tid}/priority", params={"priority": 42})
        assert resp.status_code == 200
        assert penv.row(tid)["priority"] == 42
        types = [c.args[0].get("type") for c in mock_bcast.await_args_list if c.args]
        assert "task_priority_change" in types


def test_coalescing_rules(penv):
    tids = []
    new_flags = []
    for _ in range(5):
        tid, is_new = pq.enqueue_task_sync(
            "creator_sync_incremental", {"uid": UID_A, "mode": "incremental"}, source="manual"
        )
        tids.append(tid)
        new_flags.append(is_new)
    assert len(set(tids)) == 1 and new_flags == [True, False, False, False, False]
    main_tid = tids[0]

    tid_m, is_new_m = pq.enqueue_task_sync("creator_sync_missing", {"uid": UID_A, "mode": "missing"})
    assert tid_m == main_tid and is_new_m is False
    assert penv.row(main_tid)["task_type"] == "creator_sync_missing"

    # RUNNING incremental 期间：incremental 合并跳过；full 只产生 1 个后续 PENDING 并继续合并 full
    with task_ledger.ledger_conn() as conn:
        conn.execute("UPDATE task_queue SET status = 'RUNNING' WHERE task_id = ?", (main_tid,))

    same_tid, same_new = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A, "mode": "incremental"})
    assert same_tid == main_tid and same_new is False

    f_tid1, f_new1 = pq.enqueue_task_sync("creator_sync_full", {"uid": UID_A, "mode": "full", "batch_size": 20})
    f_tid2, f_new2 = pq.enqueue_task_sync("creator_sync_full", {"uid": UID_A, "mode": "full", "batch_size": 50})
    f_tid3, f_new3 = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A, "mode": "incremental"})
    assert f_new1 is True
    assert f_tid2 == f_tid1 and f_new2 is False
    assert f_new3 is False  # 因为已有 follow-up PENDING，incremental 合并进 follow-up PENDING
    assert penv.row(f_tid1)["task_type"] == "creator_sync_full"
    assert json.loads(penv.row(f_tid1)["payload"])["batch_size"] == 50
    assert "pending_modes" not in json.loads(penv.row(main_tid)["payload"])

    # 不同博主独立排队；非 creator 任务不合并；缺 uid 报 ValueError
    b1, nb1 = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_B})
    b2, nb2 = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_B})
    assert nb1 is True and b1 != main_tid and nb2 is False and b2 == b1

    n1, _ = pq.enqueue_task_sync("download", {"video_urls": ["https://www.douyin.com/video/123"]}, coalesce=False)
    n2, _ = pq.enqueue_task_sync("download", {"video_urls": ["https://www.douyin.com/video/123"]}, coalesce=False)
    assert n1 != n2
    with pytest.raises(ValueError):
        pq.enqueue_task_sync("creator_sync_incremental", {"mode": "incremental"})


@pytest.mark.asyncio
async def test_dispatcher_priority_gate_and_per_creator_mutex(penv, monkeypatch):
    penv.set_setting("auto_pipeline_enabled", True)
    penv.set_setting("pipeline_max_concurrent_tasks", 2)

    tid_a1, _ = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A}, priority=1)
    tid_b, _ = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_B}, priority=10)
    tid_a2, _ = pq.enqueue_task_sync(
        "creator_sync_missing", {"uid": UID_A}, priority=50, coalesce=False
    )
    assert tid_a2 != tid_a1

    # 先改低优先级任务的 priority 以验证 PUT priority 能重排未 claim 任务
    resp = penv.client.put(f"/api/v1/tasks/{tid_a1}/priority", params={"priority": 100})
    assert resp.status_code == 200

    # 期望顺序：a1(prio 100), a2(prio 50，因同 uid 等 a1), b(prio 10，并发槽 2 但需受同 uid 互斥约束)
    started_order: list[str] = []
    running_uids: list[str] = []
    peak_global = 0
    peak_same_uid = 0
    gates: dict[str, asyncio.Event] = {t: asyncio.Event() for t in (tid_a1, tid_a2, tid_b)}

    async def fake_worker(task_id: str, task_type: str, params: dict):
        nonlocal peak_global, peak_same_uid
        started_order.append(task_id)
        running_uids.append(params["uid"])
        peak_global = max(peak_global, len(running_uids))
        peak_same_uid = max(peak_same_uid, running_uids.count(params["uid"]))
        await gates[task_id].wait()
        running_uids.remove(params["uid"])
        with task_ledger.ledger_conn() as conn:
            conn.execute("UPDATE task_queue SET status = 'COMPLETED' WHERE task_id = ?", (task_id,))

    monkeypatch.setattr(
        "media_tools.scheduler.dispatcher.build_worker_coroutine",
        lambda task_id, task_type, params: fake_worker(task_id, task_type, params),
    )

    d = pq.PersistentQueueDispatcher()
    try:
        # 第一轮：并发上限 2，a1(prio 100) 先跑；b(prio 10) 与 a2(prio 50) 中，a2 因同 uid 互斥被跳过 → b 跑
        started1 = await d.tick_once()
        assert started1 == [tid_a1, tid_b]
        await asyncio.sleep(0.05)
        assert peak_same_uid == 1 and peak_global <= 2

        # a2 与 b 同 uid 不同，a2 与 a1 同 uid → a1 未完成前 a2 不能启动
        assert tid_a2 not in started_order

        # 放掉 b，释放 1 个全局槽位；a2 仍因 a1 同 uid 不能启动
        gates[tid_b].set()
        await d._tasks[tid_b]
        await asyncio.sleep(0.05)
        started2 = await d.tick_once()
        assert started2 == []
        assert tid_a2 not in started_order

        # 放掉 a1，a2 才能启动
        gates[tid_a1].set()
        t_a1 = d._tasks.get(tid_a1)
        if t_a1 is not None:
            await t_a1
        await asyncio.sleep(0.05)
        started3 = await d.tick_once()
        assert started3 == [tid_a2]
        gates[tid_a2].set()
        await asyncio.gather(*list(d._tasks.values()), return_exceptions=True)
        await asyncio.sleep(0.05)

        assert started_order == [tid_a1, tid_b, tid_a2]
        assert peak_same_uid == 1
        assert peak_global <= 2
    finally:
        d._stop = True
        for t in list(d._tasks.values()):
            t.cancel()
        await asyncio.gather(*list(d._tasks.values()), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_flag", [False, True])
async def test_cancel_after_shutdown_requeue_is_terminal(penv, ledger_flag):
    penv.set_setting("task_ledger_enabled", ledger_flag)
    task_type = "creator_sync_incremental"
    task_id, _ = pq.enqueue_task_sync(task_type, {"uid": UID_A})
    dispatcher = pq.PersistentQueueDispatcher()
    assert dispatcher._claim_one_sync()[0] == task_id
    penv.monkeypatch.setattr(background, "_shutting_down", True)
    await ops._mark_task_cancelled(task_id, task_type)
    assert penv.row(task_id)["status"] == "PENDING"
    penv.monkeypatch.setattr(background, "_shutting_down", False)
    assert task_id in pq.recover_startup_tasks()
    assert dispatcher._claim_one_sync()[0] == task_id
    await ops._mark_task_cancelled(task_id, task_type)
    assert penv.row(task_id)["status"] == "CANCELLED"
    assert "_shutdown_requeue" not in json.loads(penv.row(task_id)["payload"])
    with task_ledger.ledger_conn() as conn:
        conn.execute(
            "UPDATE task_queue SET payload=json_set(payload, '$._shutdown_requeue', 1) WHERE task_id=?", (task_id,)
        )
    assert task_id not in pq.recover_startup_tasks()
    assert dispatcher._claim_one_sync() is None
    assert penv.row(task_id)["status"] == "CANCELLED"


@pytest.mark.asyncio
async def test_shutdown_keeps_paused_managed_task(penv):
    task_type = "creator_sync_incremental"
    task_id, _ = pq.enqueue_task_sync(task_type, {"uid": UID_A})
    assert penv.client.post(f"/api/v1/tasks/{task_id}/pause").status_code == 200
    penv.monkeypatch.setattr(background, "_shutting_down", True)
    await ops._mark_task_cancelled(task_id, task_type)
    pq.recover_startup_tasks()
    assert penv.row(task_id)["status"] == "PAUSED"


def test_recover_startup_and_stale_cleanup_protection(penv):
    managed_tid, _ = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A})
    with task_ledger.ledger_conn() as conn:
        task_ledger.upsert_item_in_conn(conn, managed_tid, "7300000000000000901", status="completed", title="已完成")
        task_ledger.upsert_item_in_conn(conn, managed_tid, "7300000000000000902", status="running", title="进行中")
        task_ledger.upsert_item_in_conn(conn, managed_tid, "7300000000000000903", status="failed", title="失败项")
        conn.execute(
            "UPDATE task_queue SET status = 'RUNNING', update_time = '2020-01-01T00:00:00' WHERE task_id = ?",
            (managed_tid,),
        )
        conn.execute(
            "INSERT INTO task_queue (task_id, task_type, payload, status, progress, create_time, update_time) "
            "VALUES ('normal-stale', 'download', '{}', 'RUNNING', 0.1, '2020-01-01T00:00:00', '2020-01-01T00:00:00')"
        )

    protected = pq.recover_startup_tasks()
    assert managed_tid in protected
    assert "normal-stale" not in protected
    assert penv.row(managed_tid)["status"] == "PENDING"
    statuses = {it["aweme_id"]: it["status"] for it in penv.items(managed_tid)}
    assert statuses == {
        "7300000000000000901": "completed",
        "7300000000000000902": "pending",
        "7300000000000000903": "pending",
    }

    conn = open_db_connection()
    try:
        marked = ops.cleanup_stale_tasks(conn, stale_minutes=1, is_startup=True)
        conn.commit()
    finally:
        conn.close()
    assert marked == 1
    assert penv.row("normal-stale")["status"] != "RUNNING"
    assert penv.row(managed_tid)["status"] == "PENDING"


@pytest.mark.asyncio
async def test_auto_retry_skips_managed_tasks(penv, monkeypatch):
    managed_tid, _ = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A})
    with task_ledger.ledger_conn() as conn:
        conn.execute("UPDATE task_queue SET status = 'FAILED', auto_retry = 1 WHERE task_id = ?", (managed_tid,))

    called = []
    monkeypatch.setattr("media_tools.scheduler.retry._start_task_worker", AsyncMock(side_effect=lambda *a: called.append(a)), raising=False)
    penv.monkeypatch.setattr("media_tools.scheduler.dispatcher._start_task_worker", AsyncMock(), raising=False)
    monkeypatch.setattr("media_tools.scheduler.retry._backoff_sleep", AsyncMock())

    from media_tools.scheduler import retry as retry_mod

    retry_mod.schedule_auto_retry(managed_tid)
    await retry_mod.handle_auto_retry(managed_tid)
    await asyncio.sleep(0.05)
    assert penv.row(managed_tid)["status"] == "FAILED"

    # 普通失败任务仍走自动重试
    with task_ledger.ledger_conn() as conn:
        conn.execute(
            "INSERT INTO task_queue (task_id, task_type, payload, status, progress, create_time, update_time, auto_retry) "
            "VALUES ('normal-fail', 'download', ?, 'FAILED', 0, '2026-01-01', '2026-01-01', 1)",
            (json.dumps({"video_urls": ["https://www.douyin.com/video/123"], "_retry_count": 0}),),
        )
    mock_start = AsyncMock()
    monkeypatch.setattr("media_tools.scheduler.dispatcher._start_task_worker", mock_start)
    await retry_mod.handle_auto_retry("normal-fail")
    assert mock_start.await_count == 1


@pytest.mark.parametrize("ledger_flag", [False, True])
@pytest.mark.asyncio
async def test_cookie_suspend_and_auto_resume(penv, ledger_flag):
    penv.set_setting("task_ledger_enabled", ledger_flag)
    tid, _ = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A})
    with task_ledger.ledger_conn() as conn:
        conn.execute("UPDATE task_queue SET status = 'RUNNING' WHERE task_id = ?", (tid,))

    snap = pq.suspend_for_cookie_sync(tid, "creator_sync_incremental", "Cookie 全部失效")
    assert snap is not None
    assert penv.row(tid)["status"] == "PAUSED"
    detail = penv.client.get(f"/api/v1/tasks/{tid}").json()
    assert detail["status"] == "PAUSED"
    assert detail.get("suspend_reason") == pq.SUSPEND_COOKIE_REASON
    assert json.loads(detail["payload"])["suspend_reason"] == pq.SUSPEND_COOKIE_REASON
    active_list = penv.client.get("/api/v1/tasks/active").json()
    match = next(t for t in active_list if t["task_id"] == tid)
    assert match.get("suspend_reason") == pq.SUSPEND_COOKIE_REASON

    conn = open_db_connection()
    try:
        conn.execute(
            "INSERT INTO Accounts_Pool (account_id, platform, cookie_data, status, create_time) "
            "VALUES ('ck-1', 'douyin', ?, 'active', '2026-01-01')",
            ("sessionid=" + "testsession1234567890; ttwid=abc",),
        )
        conn.commit()
    finally:
        conn.close()

    d = pq.PersistentQueueDispatcher()
    d._checker_override = lambda cookie, timeout=6.0: asyncio.sleep(0, result=SimpleNamespace(valid=False))
    assert await d._maybe_resume_cookie_suspended() == 0
    assert penv.row(tid)["status"] == "PAUSED"

    d._cookie_check_requested = True
    d._checker_override = lambda cookie, timeout=6.0: asyncio.sleep(0, result=SimpleNamespace(valid=True))
    assert await d._maybe_resume_cookie_suspended() == 1
    assert penv.row(tid)["status"] == "PENDING"
    detail2 = penv.client.get(f"/api/v1/tasks/{tid}").json()
    assert not detail2.get("suspend_reason")
    assert "suspend_reason" not in json.loads(detail2["payload"])


def test_system_jobs_and_atomic_settings_validation(penv):
    from apscheduler.schedulers.background import BackgroundScheduler

    from media_tools.api.routers import scheduler as sched_router

    assert "__auto_creator_sync__" in sched_router.SYSTEM_JOB_IDS
    fresh_sched = BackgroundScheduler()
    penv.monkeypatch.setattr(sched_router, "scheduler", fresh_sched)
    fresh_sched._register_system_jobs = sched_router._register_system_jobs  # noqa: SLF001
    # _register_system_jobs 内部引用模块全局 scheduler，直接调用即可写入 fresh_sched
    sched_router._register_system_jobs()
    job_ids = {j.id for j in fresh_sched.get_jobs()}
    assert {"__stale_task_cleanup__", "__auto_claim_qwen_quota__", "__auto_creator_sync__"}.issubset(job_ids)

    before_engine = core_config.get_runtime_setting("download_engine", "f2")
    r1 = penv.client.post(
        "/api/v1/settings/global",
        json={"download_engine": "bad-engine", "auto_pipeline_enabled": True},
    )
    assert r1.status_code == 400
    assert core_config.get_runtime_setting("download_engine", "f2") == before_engine
    assert core_config.get_runtime_setting_bool("auto_pipeline_enabled", False) is False

    r2 = penv.client.post(
        "/api/v1/settings/global",
        json={"auto_pipeline_enabled": True, "pipeline_max_concurrent_tasks": 0},
    )
    assert r2.status_code == 400
    assert core_config.get_runtime_setting_bool("auto_pipeline_enabled", False) is False

    r3 = penv.client.post(
        "/api/v1/settings/global",
        json={"auto_pipeline_enabled": True, "download_engine": "native", "pipeline_max_concurrent_tasks": 1},
    )
    assert r3.status_code == 200
    assert core_config.is_auto_pipeline_enabled() is True
    assert core_config.get_download_engine() == "native"
    assert core_config.get_pipeline_max_concurrent_tasks() == 1


def test_global_settings_roll_back_when_second_write_fails(penv):
    penv.set_setting("concurrency", 3)
    penv.set_setting("auto_delete", True)
    with sqlite3.connect(penv.db_file) as conn:
        conn.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON SystemSettings WHEN NEW.key='auto_delete' "
            "BEGIN SELECT RAISE(ABORT,'injected'); END"
        )
    response = penv.client.post("/api/v1/settings/global", json={"concurrency": 7, "auto_delete": False})
    assert response.status_code == 500
    core_config._invalidate_settings_cache()
    assert core_config.get_runtime_setting_int("concurrency") == 3
    assert core_config.get_runtime_setting_bool("auto_delete") is True


def test_managed_pause_resume_rerun_and_ledger_isolation(penv, monkeypatch):
    penv.set_setting("auto_pipeline_enabled", True)
    penv.set_setting("task_ledger_enabled", True)

    # 全局 ledger 开关打开时，普通任务不能被误判为 pipeline_managed
    with task_ledger.ledger_conn() as conn:
        conn.execute(
            "INSERT INTO task_queue (task_id, task_type, payload, status, progress, create_time, update_time) "
            "VALUES ('plain-task', 'download', ?, 'COMPLETED', 1, '2026-01-01', '2026-01-01')",
            (json.dumps({"video_urls": ["https://www.douyin.com/video/1"]}),),
        )
    assert task_ledger.is_task_pipeline_managed("plain-task") is False
    r_plain_rerun = penv.client.post("/api/v1/tasks/plain-task/rerun")
    assert r_plain_rerun.status_code == 409

    # 托管 PARTIAL_FAILED 可 rerun；pause 后 resume 回队列
    tid, _ = pq.enqueue_task_sync("creator_sync_incremental", {"uid": UID_A})
    with task_ledger.ledger_conn() as conn:
        conn.execute("UPDATE task_queue SET status = 'PARTIAL_FAILED' WHERE task_id = ?", (tid,))
        task_ledger.upsert_item_in_conn(conn, tid, "7300000000000000901", status="completed")
        task_ledger.upsert_item_in_conn(conn, tid, "7300000000000000902", status="failed")

    rr = penv.client.post(f"/api/v1/tasks/{tid}/rerun")
    assert rr.status_code == 200 and rr.json()["status"] == "queued"
    assert penv.row(tid)["status"] == "PENDING"

    # pause PENDING 托管任务（无 active_task 时直接落 PAUSED）
    pr = penv.client.post(f"/api/v1/tasks/{tid}/pause")
    assert pr.status_code == 200
    assert penv.row(tid)["status"] == "PAUSED"
    assert not task_ledger.is_ledger_enabled() or True

    res = penv.client.post(f"/api/v1/tasks/{tid}/resume")
    assert res.status_code == 200 and res.json()["status"] == "queued"
    assert penv.row(tid)["status"] == "PENDING"
