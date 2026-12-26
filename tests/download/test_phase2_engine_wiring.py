from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest

from media_tools.core import background
from media_tools.core import config as core_config
from media_tools.creators.sync import CreatorSyncWorker
from media_tools.douyin.core.cancel_registry import clear_cancel_event, set_cancel_event
from media_tools.download import service as dl_service
from media_tools.download.native import singleflight
from media_tools.download.worker import DownloadWorker
from media_tools.platform import douyin as douyin_platform
from media_tools.scheduler import ledger
from media_tools.scheduler.ops import update_task_progress
from media_tools.scheduler.progress import build_pipeline_progress
from media_tools.scheduler.state import _active_tasks, clear_task_pause_request
from media_tools.store import db as store_db
from media_tools.transcribe import worker as tw
from media_tools.workers import full_sync_worker as fsw_mod
from media_tools.workers.full_sync_worker import FullSyncWorker

TZ = ZoneInfo("Asia/Shanghai")
UID = "700000000000000001"
SEC_UID = "MS4wLjABAAAA_test_sec_uid_001"
NICK = "接线博主"


def _ms(y: int, m: int, d: int, hour: int = 12) -> int:
    return int(datetime(y, m, d, hour, 0, tzinfo=TZ).timestamp() * 1000)


def _mp4_bytes(total: int = 65536, seed: bytes = b"\x00\x00\x00\x20ftypisom") -> bytes:
    body = bytearray(seed.ljust(total, b"\x5a"))
    return bytes(body[:total])


def _raw_aweme(aid: str, create_ms: int, media_url: str) -> dict:
    return {
        "aweme_id": aid,
        "desc": f"作品 {aid[-4:]}",
        "create_time": str(int(create_ms // 1000)),
        "aweme_type": 0,
        "author": {"uid": UID, "nickname": NICK, "sec_uid": SEC_UID},
        "statistics": {"digg_count": 1},
        "video": {"duration": 8000, "play_addr": {"url_list": [media_url]}},
    }


@pytest.fixture()
def wiring_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "wiring.db"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    prev_path = store_db.get_db_path()
    store_db.close_db_connection()
    store_db.set_db_path(str(db_file))
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    monkeypatch.setattr(background, "_main_loop", None, raising=False)
    try:
        background.set_main_loop(asyncio.get_running_loop())
    except RuntimeError:
        background.set_main_loop(None)
    monkeypatch.setattr(
        "media_tools.douyin.core.config_mgr.ConfigManager.get_download_path",
        lambda self: str(dl_dir),
    )
    monkeypatch.setattr("media_tools.scheduler.retry.schedule_auto_retry", lambda *a, **kw: None)
    singleflight.reset_singleflight_metrics()

    tids: list[str] = []

    def set_engine(value: str) -> None:
        core_config._set_system_setting("download_engine", value)
        core_config._settings_cache.clear()

    def set_ledger(enabled: bool) -> None:
        core_config._set_system_setting("task_ledger_enabled", "true" if enabled else "false")
        core_config._settings_cache.clear()

    def set_auto_transcribe(enabled: bool) -> None:
        core_config._set_system_setting("auto_transcribe", "true" if enabled else "false")
        core_config._settings_cache.clear()

    def insert_task(task_id: str, task_type: str = "download", payload: dict | None = None) -> str:
        tids.append(task_id)
        conn = store_db.open_db_connection(str(db_file))
        try:
            now = datetime.now().isoformat()
            conn.execute(
                "INSERT INTO task_queue (task_id, task_type, payload, status, progress, create_time, update_time, revision) "
                "VALUES (?, ?, ?, 'RUNNING', 0.0, ?, ?, 1)",
                (task_id, task_type, json.dumps(payload or {}, ensure_ascii=False), now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return task_id

    def query(sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def exec_sql(sql: str, params: tuple = ()) -> None:
        conn = store_db.open_db_connection(str(db_file))
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def task_row(task_id: str) -> dict:
        rows = query("SELECT * FROM task_queue WHERE task_id = ?", (task_id,))
        assert rows
        return rows[0]

    yield SimpleNamespace(
        db_file=str(db_file),
        dl_dir=dl_dir,
        set_engine=set_engine,
        set_ledger=set_ledger,
        set_auto_transcribe=set_auto_transcribe,
        insert_task=insert_task,
        query=query,
        exec_sql=exec_sql,
        task_row=task_row,
    )

    for tid in tids:
        clear_cancel_event(tid)
        clear_task_pause_request(tid)
    _active_tasks.clear()
    store_db.close_db_connection()
    store_db.set_db_path(prev_path)
    core_config._settings_cache.clear()


def _install_mock_media_client(
    monkeypatch,
    aweme_ids: list[str],
    *,
    fail_ids: set[str] | None = None,
    drip_hold: asyncio.Event | None = None,
    fail_api: bool = False,
):
    """把 native 默认 client 指向 MockTransport；API 接口返回指定作品列表，媒体流按 fail_ids 注入故障。"""
    fail_ids = fail_ids or set()
    raw_items = [
        _raw_aweme(aid, _ms(2026, 3, 20, 12) - idx * 3600_000, f"https://cdn.mock.test/{aid}.mp4")
        for idx, aid in enumerate(aweme_ids)
    ]
    good = _mp4_bytes()
    state = {"stream_calls": 0, "api_calls": 0, "loops": set()}

    class DripStream(httpx.AsyncByteStream):
        def __init__(self, size: int):
            self.size = size
            self.sent = 0

        async def __aiter__(self):
            pos = 0
            while pos < self.size:
                if drip_hold is not None and self.sent >= 2:
                    await drip_hold.wait()
                chunk = good[pos : pos + 8192]
                pos += len(chunk)
                self.sent += 1
                yield chunk
                await asyncio.sleep(0.01)

    def handler(request: httpx.Request) -> httpx.Response:
        state["loops"].add(asyncio.get_running_loop())
        path = urlsplit(str(request.url)).path
        if "/aweme/post/" in path:
            state["api_calls"] += 1
            if fail_api:
                return httpx.Response(200, json={"status_code": 2154, "status_msg": "login required"})
            return httpx.Response(
                200,
                json={
                    "status_code": 0,
                    "has_more": 0,
                    "max_cursor": 0,
                    "aweme_list": raw_items,
                    "sec_user_id": SEC_UID,
                },
            )
        if "/user/profile/other/" in path:
            if fail_api:
                return httpx.Response(200, json={"status_code": 2154, "status_msg": "login required"})
            return httpx.Response(200, json={"status_code": 0, "user": {"nickname": NICK, "uid": UID, "sec_uid": SEC_UID}})
        if "/aweme/detail/" in path:
            aid = (parse_qs(urlsplit(str(request.url)).query).get("aweme_id") or [""])[0]
            matched = next((a for a in raw_items if a["aweme_id"] == aid), raw_items[0])
            return httpx.Response(200, json={"status_code": 0, "aweme_detail": matched})
        if path.endswith(".mp4"):
            state["stream_calls"] += 1
            aid = Path(path).stem
            if aid in fail_ids:
                return httpx.Response(403, content=b"forbidden")
            if drip_hold is not None:
                return httpx.Response(
                    200,
                    stream=DripStream(len(good)),
                    headers={"Content-Type": "video/mp4", "Content-Length": str(len(good))},
                )
            return httpx.Response(200, content=good, headers={"Content-Type": "video/mp4"})
        return httpx.Response(404, content=b"not found")

    real_build_client = __import__(
        "media_tools.download.native.service", fromlist=["_build_default_client"]
    )._build_default_client

    def fake_build_client(connect_timeout: float, read_timeout: float) -> httpx.AsyncClient:
        c = real_build_client(connect_timeout, read_timeout)
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers=dict(c.headers),
            timeout=c.timeout,
            follow_redirects=True,
        )

    monkeypatch.setattr("media_tools.download.native.service._build_default_client", fake_build_client)
    return state


# ---------------------------------------------------------------------------
# 1. 开关默认 / f2 / 非法值走 legacy；native 走自研内核；切回 f2 立即恢复
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_value", [None, "f2", "F2", "bogus", ""])
async def test_router_defaults_to_legacy_unless_explicit_native(wiring_env, monkeypatch, engine_value):
    if engine_value is None:
        wiring_env.exec_sql("DELETE FROM SystemSettings WHERE key = 'download_engine'")
        core_config._settings_cache.clear()
    else:
        wiring_env.set_engine(engine_value)

    native_calls: list = []
    legacy_calls: list = []

    async def fake_native(*args, **kwargs):
        native_calls.append((args, kwargs))
        return {"success": True, "new_files": ["/tmp/n.mp4"]}

    def fake_legacy(url, max_counts, disable_auto_transcribe, skip_existing, task_id=None):
        legacy_calls.append((url, max_counts, disable_auto_transcribe, skip_existing, task_id))
        return dl_service.DownloadResult(success=True, new_files=["/tmp/l.mp4"])

    monkeypatch.setattr("media_tools.download.native.service.native_download_by_url", fake_native)
    monkeypatch.setattr(dl_service, "download_by_url", fake_legacy)

    res = await dl_service.download_by_url_async("https://www.douyin.com/user/MS4wLjABAAAA_x", max_counts=5)
    assert res.new_files == ["/tmp/l.mp4"]
    assert len(legacy_calls) == 1 and not native_calls

    # 非抖音链接即便 native 开关也走 legacy
    wiring_env.set_engine("native")
    legacy_calls.clear()
    await dl_service.download_by_url_async("https://www.bilibili.com/video/BV1xx411c7mD")
    assert len(legacy_calls) == 1 and not native_calls

    # 切到 native → 立即走 native
    await dl_service.download_by_url_async("https://www.douyin.com/user/MS4wLjABAAAA_x", max_counts=5)
    assert len(native_calls) == 1 and len(legacy_calls) == 1

    # 再切回 f2 → 立即恢复 legacy
    wiring_env.set_engine("f2")
    await dl_service.download_by_url_async("https://www.douyin.com/user/MS4wLjABAAAA_x", max_counts=5)
    assert len(legacy_calls) == 2 and len(native_calls) == 1


@pytest.mark.asyncio
async def test_platform_douyin_entrypoints_switch_between_native_and_legacy(wiring_env, monkeypatch):
    orig_aweme = douyin_platform.download_aweme_by_url
    legacy_user = {"called": 0}
    legacy_aweme = {"called": 0}
    native_user = {"called": 0, "loops": set()}
    native_aweme = {"called": 0, "skip_existing": None}

    async def fake_async_stats(*args, **kwargs):
        legacy_user["called"] += 1
        return {"success": True, "new_files": ["legacy.mp4"]}

    async def legacy_aweme_fn(url, task_id=None):
        legacy_aweme["called"] += 1
        return {"success": True, "new_files": ["legacy_aweme.mp4"]}

    async def native_by_url_fn(url, **kwargs):
        native_user["called"] += 1
        native_user["loops"].add(asyncio.get_running_loop())
        return {"success": True, "new_files": ["/dl/n1.mp4"], "failed_count": 0}

    async def native_aweme_fn(url, **kwargs):
        native_aweme["called"] += 1
        native_aweme["skip_existing"] = kwargs.get("skip_existing")
        return {"success": True, "new_files": ["/dl/a1.mp4"]}

    monkeypatch.setattr(douyin_platform, "_download_with_stats", fake_async_stats)
    monkeypatch.setattr("media_tools.download.native.service.native_download_by_url", native_by_url_fn)
    monkeypatch.setattr("media_tools.download.native.service.native_download_aweme", native_aweme_fn)
    monkeypatch.setattr(douyin_platform, "print_header", lambda *a, **kw: None)
    monkeypatch.setattr(douyin_platform, "_ensure_f2_download_root", lambda *a, **kw: None)

    # legacy 分支：download_by_url 走 download_by_url_sync → asyncio.run(_download_with_stats)
    wiring_env.set_engine("f2")
    r_f2 = await asyncio.to_thread(douyin_platform.download_by_url, "https://www.douyin.com/user/MS4wLjABAAAA_x", 5)
    assert isinstance(r_f2, dict) and r_f2["new_files"] == ["legacy.mp4"]
    assert legacy_user["called"] == 1 and native_user["called"] == 0

    monkeypatch.setattr(douyin_platform, "download_aweme_by_url", legacy_aweme_fn)
    await douyin_platform.download_aweme_by_url("https://www.douyin.com/video/7300000000000000001", task_id=None)
    assert legacy_aweme["called"] == 1

    # download_by_uid：legacy 下不在关注列表直接返回 False，不走 native
    monkeypatch.setattr("media_tools.douyin.core.following_mgr.get_user", lambda uid: None)
    assert await asyncio.to_thread(douyin_platform.download_by_uid, UID, 3) is False
    assert native_user["called"] == 0

    # native 分支
    background.set_main_loop(asyncio.get_running_loop())
    monkeypatch.setattr(douyin_platform, "download_aweme_by_url", orig_aweme)
    wiring_env.set_engine("native")
    r_nat = await asyncio.to_thread(douyin_platform.download_by_url, "https://www.douyin.com/user/MS4wLjABAAAA_x", 5)
    assert r_nat["new_files"] == ["/dl/n1.mp4"]
    assert legacy_user["called"] == 1 and native_user["called"] == 1
    assert native_user["loops"] == {asyncio.get_running_loop()}  # bridge 投递回测试所在主 loop

    r_aw = await douyin_platform.download_aweme_by_url("https://www.douyin.com/video/7300000000000000001", task_id=None)
    assert r_aw["new_files"] == ["/dl/a1.mp4"] and native_aweme["called"] == 1
    assert native_aweme["skip_existing"] is False
    assert legacy_aweme["called"] == 1

    # download_by_uid：不在关注列表但在 creators 表 → native 下可解析并下载
    wiring_env.exec_sql(
        "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname) VALUES (?, ?, ?)",
        (UID, SEC_UID, NICK),
    )
    r_uid = await asyncio.to_thread(douyin_platform.download_by_uid, UID, 3)
    assert r_uid["new_files"] == ["/dl/n1.mp4"] and native_user["called"] == 2

    # 再切回 f2 → 立即恢复 legacy
    wiring_env.set_engine("f2")
    r_back = await asyncio.to_thread(douyin_platform.download_by_url, "https://www.douyin.com/user/MS4wLjABAAAA_x", 5)
    assert r_back["new_files"] == ["legacy.mp4"] and legacy_user["called"] == 2 and native_user["called"] == 2


def test_sync_router_bridge_runs_native_on_main_loop(wiring_env, monkeypatch):
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run_loop():
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=run_loop, daemon=True)
    t.start()
    assert ready.wait(timeout=5)
    background.set_main_loop(loop)
    native_loops: list[asyncio.AbstractEventLoop] = []

    async def fake_native(url, **kwargs):
        native_loops.append(asyncio.get_running_loop())
        return {"success": True, "new_files": ["/dl/bridged.mp4"]}

    monkeypatch.setattr("media_tools.download.native.service.native_download_by_url", fake_native)
    wiring_env.set_engine("native")
    try:
        res = dl_service.download_by_url("https://www.douyin.com/user/MS4wLjABAAAA_x", 5, True, True)
        assert res.new_files == ["/dl/bridged.mp4"] and native_loops == [loop]
    finally:
        background.set_main_loop(None)
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=5)
        loop.close()


def test_sync_router_without_service_main_loop_falls_back_to_asyncio_run(wiring_env, monkeypatch):
    background.set_main_loop(None)
    native_loops: list[asyncio.AbstractEventLoop] = []

    async def fake_native(url, **kwargs):
        native_loops.append(asyncio.get_running_loop())
        return {"success": True, "new_files": ["/dl/cli.mp4"]}

    monkeypatch.setattr("media_tools.download.native.service.native_download_by_url", fake_native)
    wiring_env.set_engine("native")
    res = douyin_platform.download_by_url_sync("https://www.douyin.com/user/MS4wLjABAAAA_x", 5)
    assert res["new_files"] == ["/dl/cli.mp4"] and len(native_loops) == 1


# ---------------------------------------------------------------------------
# 2. build_pipeline_progress 与 REST 轮询保留 native 真实进度，legacy 不变
# ---------------------------------------------------------------------------


def test_build_pipeline_progress_preserves_native_real_counts_and_leaves_legacy_unchanged():
    native_pp = {
        "native": True,
        "stage": "downloading",
        "download": {"done": 1, "total": 5, "current_progress": 37, "bytes_done": 100, "bytes_total": 300},
        "files": [{"title": "a", "status": "completed"}, {"title": "b", "status": "running", "stage": "下载中 37%"}],
    }
    out = build_pipeline_progress("download", "RUNNING", 0.08, {"pipeline_progress": native_pp})
    assert out is not None
    assert out["download"]["done"] == 1 and out["download"]["total"] == 5
    assert out["download"]["current_progress"] == 37
    assert out["files"] == native_pp["files"]

    # pipeline 类型且进度 > 0.4 时，native 下载阶段不得用比例估算出虚假的转写完成数
    out_pipe = build_pipeline_progress(
        "pipeline",
        "RUNNING",
        0.5,
        {"batch_size": 10, "pipeline_progress": {**native_pp, "download": {"done": 2, "total": 5}}},
    )
    assert out_pipe["transcribe"]["done"] == 0

    # legacy payload：保持原有比例估算，绝不带 files / native 标记
    legacy_out = build_pipeline_progress("download", "RUNNING", 0.5, {"max_counts": 10})
    assert legacy_out["download"]["done"] == 5 and legacy_out["download"]["total"] == 10
    assert "files" not in legacy_out and "native" not in legacy_out


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_rest_task_status_keeps_native_files_and_counts(wiring_env, ledger_enabled):
    from media_tools.api.routers.tasks import get_active_tasks, get_task_status

    wiring_env.set_ledger(ledger_enabled)
    wiring_env.set_engine("native")
    tid = f"t-rest-{int(ledger_enabled)}"
    wiring_env.insert_task(tid, "download")

    if ledger_enabled:
        snap = ledger.upsert_items_sync(
            tid,
            [
                {"aweme_id": "a1", "title": "作品甲", "status": "completed"},
                {
                    "aweme_id": "a2",
                    "title": "作品乙",
                    "status": "running",
                    "stage": "downloading",
                    "bytes_done": 50,
                    "bytes_total": 200,
                },
            ],
            progress=0.3,
            msg="下载中",
            stage="downloading",
            list_complete=True,
        )
        assert snap is not None
    else:
        await update_task_progress(
            tid,
            0.3,
            "下载中",
            "download",
            stage="download",
            pipeline_progress={
                "native": True,
                "stage": "downloading",
                "download": {"done": 1, "total": 2, "current_progress": 25},
                "files": [
                    {"title": "作品甲", "status": "completed"},
                    {"title": "作品乙", "status": "running", "stage": "下载中 25%"},
                ],
            },
        )

    resp = get_task_status(tid)
    payload = json.loads(resp["payload"])
    pp = payload["pipeline_progress"]
    if ledger_enabled:
        assert pp["ledger"]["success"] == 1 and pp["ledger"]["discovered"] == 2
        assert pp["download"]["done"] == 1 and pp["download"]["total"] == 2
        active = get_active_tasks()
        assert active and json.loads(active[0]["payload"])["pipeline_progress"]["download"]["done"] == 1
    else:
        assert pp["native"] is True
        assert pp["download"]["done"] == 1 and pp["download"]["total"] == 2
        assert len(pp["files"]) == 2 and "下载中 25%" in str(pp["files"][1].get("stage"))


# ---------------------------------------------------------------------------
# 3. DownloadWorker / run_download_only / run_pipeline_* 在 native 下不经过 to_thread+legacy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_download_worker_native_end_to_end_partial_failure(wiring_env, monkeypatch, ledger_enabled):
    wiring_env.set_ledger(ledger_enabled)
    wiring_env.set_engine("native")
    wiring_env.set_auto_transcribe(False)
    good_id, bad_id = "7300000000000001001", "7300000000000001002"
    state = _install_mock_media_client(monkeypatch, [good_id, bad_id], fail_ids={bad_id})

    to_thread_calls: list = []
    orig_to_thread = asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        to_thread_calls.append(fn)
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(tw.asyncio, "to_thread", spy_to_thread)

    u_good = f"https://www.douyin.com/video/{good_id}"
    u_bad = f"https://www.douyin.com/video/{bad_id}"
    tid = "t-dl-native-1"
    wiring_env.insert_task(tid, "download", {"video_urls": [u_good, u_bad]})

    seen_loops = set()

    async def progress_spy(*args, **kwargs):
        seen_loops.add(asyncio.get_running_loop())

    ret = await tw.run_download_only([u_good, u_bad], progress_spy, task_id=tid)
    assert state["loops"] == {asyncio.get_running_loop()}
    assert dl_service.download_by_url not in to_thread_calls, "native 下载不得通过 asyncio.to_thread 调旧同步路由"
    assert state["stream_calls"] >= 2  # 坏作品 item 级重试会产生多次请求
    assert ret["success_count"] == 1 and ret["failed_count"] == 1

    # 新建任务跑完整 DownloadWorker，验证 worker 三态收尾
    tid2 = "t-dl-native-worker"
    wiring_env.insert_task(tid2, "download", {"video_urls": [u_good, u_bad]})
    await DownloadWorker().execute(tid2, req=SimpleNamespace(video_urls=[u_good, u_bad]))
    row = wiring_env.task_row(tid2)
    assert row["status"] == "PARTIAL_FAILED", row
    mp4s = list(wiring_env.dl_dir.rglob("*.mp4"))
    parts = list(wiring_env.dl_dir.rglob("*.part"))
    assert len(mp4s) == 1 and not parts
    assets = wiring_env.query("SELECT asset_id, video_status FROM media_assets")
    assert len(assets) == 1 and assets[0]["asset_id"] == good_id and assets[0]["video_status"] == "downloaded"
    if ledger_enabled:
        titems = wiring_env.query("SELECT * FROM task_items WHERE task_id = ?", (tid2,))
        by_id = {i["aweme_id"]: i for i in titems}
        assert good_id in by_id and by_id[good_id]["status"] in ("completed", "skipped")
        assert bad_id in by_id and by_id[bad_id]["status"] == "failed" and by_id[bad_id]["error_msg"]
        assert u_good not in by_id and u_bad not in by_id, "不应残留 URL 预置占位行"


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_after", [False, True])
async def test_run_pipeline_and_batch_use_native_async_without_legacy_thread_router(wiring_env, monkeypatch, delete_after):
    wiring_env.set_engine("native")
    calls: list[dict] = []

    async def fake_native_router(url, **kwargs):
        calls.append({"url": url, "kwargs": kwargs, "loop": asyncio.get_running_loop()})
        p = str(wiring_env.dl_dir / f"v{len(calls)}.mp4")
        Path(p).write_bytes(b"mp4")
        return dl_service.DownloadResult(success=True, new_files=[p], raw={"new_files": [p]})

    def forbidden_sync_router(*args, **kwargs):
        raise AssertionError("native 不应调用同步 download_router")

    monkeypatch.setattr("media_tools.download.service.download_by_url_async", fake_native_router)
    monkeypatch.setattr("media_tools.download.service.download_by_url", forbidden_sync_router)

    class FakeOrch:
        on_progress = None

        async def transcribe_batch(self, paths, resume=False):
            return SimpleNamespace(success=len(paths), failed=0)

    monkeypatch.setattr("media_tools.transcribe.service.create_orchestrator", lambda *a, **kw: FakeOrch())

    progresses = []

    async def _prog(*args, **kwargs):
        progresses.append((args, kwargs))

    u_profile = "https://www.douyin.com/user/MS4wLjABAAAA_x"
    out = await tw.run_pipeline_for_user(u_profile, 5, _prog, task_id=None, delete_after=delete_after)
    assert len(calls) == 1
    assert out["success_count"] == (0 if delete_after else 1)
    assert out["failed_count"] == int(delete_after)
    assert (wiring_env.dl_dir / "v1.mp4").is_file()
    assert calls[0]["loop"] is asyncio.get_running_loop()
    assert calls[0]["kwargs"]["progress_end"] == 0.4
    assert calls[0]["kwargs"]["task_type"] == "pipeline"

    calls.clear()
    u2 = "https://www.douyin.com/video/7300000000000000001"
    out_b = await tw.run_batch_pipeline([u2, u2], _prog, task_id=None, delete_after=delete_after)
    assert len(calls) == 2
    assert out_b["success_count"] == (0 if delete_after else 2)
    assert out_b["failed_count"] == (2 if delete_after else 0)
    assert len(list(wiring_env.dl_dir.glob("*.mp4"))) == 2
    assert all(c["kwargs"]["task_type"] == "pipeline" for c in calls)


@pytest.mark.asyncio
async def test_native_run_download_only_cancel_propagates_without_failed_progress(wiring_env, monkeypatch):
    wiring_env.set_engine("native")
    stages: list[str] = []

    async def fake_cancelled(url, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr("media_tools.download.service.download_by_url_async", fake_cancelled)

    async def prog(p, msg, stage="", pipeline_progress=None):
        stages.append(stage)

    with pytest.raises(asyncio.CancelledError):
        await tw.run_download_only(["https://www.douyin.com/user/MS4wLjABAAAA_x"], prog, task_id=None)
    assert "failed" not in stages


@pytest.mark.asyncio
async def test_run_pipeline_for_user_cancel_propagates_without_failed_stage(wiring_env, monkeypatch):
    wiring_env.set_engine("native")
    stages: list[str] = []

    async def fake_cancelled(url, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr("media_tools.download.service.download_by_url_async", fake_cancelled)

    async def prog(p, msg, stage="", pipeline_progress=None):
        stages.append(stage)

    with pytest.raises(asyncio.CancelledError):
        await tw.run_pipeline_for_user(
            "https://www.douyin.com/user/MS4wLjABAAAA_x", 5, prog, task_id=None
        )
    assert "failed" not in stages


# ---------------------------------------------------------------------------
# 4. CreatorSyncWorker / FullSyncWorker native 分支：部分失败不推水位、取消不写进度
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_creator_sync_worker_native_partial_failure_and_full_success_watermark(
    wiring_env, monkeypatch, ledger_enabled
):
    wiring_env.set_ledger(ledger_enabled)
    wiring_env.set_engine("native")
    wiring_env.set_auto_transcribe(False)

    async def _no_avatar(self, *a, **kw):
        return None

    async def _no_reconcile(self, uid):
        return [], [], 0, 0

    monkeypatch.setattr(CreatorSyncWorker, "_refresh_avatar", _no_avatar)
    monkeypatch.setattr(CreatorSyncWorker, "_update_creator_info", _no_avatar)
    monkeypatch.setattr(CreatorSyncWorker, "_reconcile", _no_reconcile)

    wm_before = "2026-03-01 00:00:00"
    wiring_env.exec_sql(
        "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform, last_fetch_time) VALUES (?, ?, ?, 'douyin', ?)",
        (UID, SEC_UID, NICK, wm_before),
    )

    good_id, bad_id = "7300000000000002001", "7300000000000002002"
    # 1) 部分失败（1 成功 1 失败）：终态 PARTIAL_FAILED，水位不推进
    _install_mock_media_client(monkeypatch, [good_id, bad_id], fail_ids={bad_id})
    tid1 = "t-cs-partial"
    wiring_env.insert_task(tid1, "creator_sync")
    await CreatorSyncWorker().execute(tid1, uid=UID, mode="full", batch_size=10)
    row1 = wiring_env.task_row(tid1)
    assert row1["status"] == "PARTIAL_FAILED", row1
    creator_row = wiring_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]
    assert creator_row["last_fetch_time"] == wm_before

    # 2) 全部成功：终态 COMPLETED，水位推进
    _install_mock_media_client(monkeypatch, [good_id, "7300000000000002003"], fail_ids=set())
    tid2 = "t-cs-ok"
    wiring_env.insert_task(tid2, "creator_sync")
    await CreatorSyncWorker().execute(tid2, uid=UID, mode="full", batch_size=10)
    row2 = wiring_env.task_row(tid2)
    assert row2["status"] == "COMPLETED", row2
    creator_row2 = wiring_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]
    assert creator_row2["last_fetch_time"] != wm_before

    # 3) 列表接口全失败（fetch_error）：终态 FAILED，水位不变
    wm_after_ok = creator_row2["last_fetch_time"]
    _install_mock_media_client(monkeypatch, [good_id], fail_api=True)
    tid3 = "t-cs-fatal"
    wiring_env.insert_task(tid3, "creator_sync")
    await CreatorSyncWorker().execute(tid3, uid=UID, mode="full", batch_size=10)
    row3 = wiring_env.task_row(tid3)
    assert row3["status"] == "FAILED", row3
    creator_row3 = wiring_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]
    assert creator_row3["last_fetch_time"] == wm_after_ok


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_full_sync_worker_native_cancel_stops_progress_writes(wiring_env, monkeypatch, ledger_enabled):
    wiring_env.set_ledger(ledger_enabled)
    wiring_env.set_engine("native")
    hold = asyncio.Event()
    _install_mock_media_client(monkeypatch, ["7300000000000003001"], drip_hold=hold)
    monkeypatch.setattr(
        fsw_mod,
        "list_users",
        lambda: [
            {"uid": UID, "sec_user_id": SEC_UID, "nickname": NICK},
            {"uid": "7000000000000000099", "sec_user_id": "MS4wLjABAAAA_other", "nickname": "第二位"},
        ],
    )

    async def _no_interval(self, uid):
        return None

    monkeypatch.setattr(FullSyncWorker, "_fetch_interval_for_uid", _no_interval)
    wiring_env.exec_sql(
        "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform) VALUES (?, ?, ?, 'douyin')",
        (UID, SEC_UID, NICK),
    )

    tid = "t-fs-cancel"
    wiring_env.insert_task(tid, "full_sync")
    worker = FullSyncWorker()
    orig_report = worker.report_progress
    report_calls_after_stop: list[float] = []
    stopped_flag = {"stopped": False}

    async def tracked_report(progress, message, **kwargs):
        if stopped_flag["stopped"]:
            report_calls_after_stop.append(progress)
        await orig_report(progress, message, **kwargs)

    monkeypatch.setattr(worker, "report_progress", tracked_report)

    task = asyncio.create_task(worker.execute(tid, mode="full", batch_size=5))
    _active_tasks[tid] = task
    try:
        for _ in range(200):
            if list(wiring_env.dl_dir.rglob("*.part")):
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("native 流式下载未开始")

        t0 = time.monotonic()
        stopped_flag["stopped"] = True
        set_cancel_event(tid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=4.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0

        row = wiring_env.task_row(tid)
        assert row["status"] == "CANCELLED", row
        assert report_calls_after_stop == [], f"取消后仍写进度: {report_calls_after_stop}"
        assert not list(wiring_env.dl_dir.rglob("*.part"))
        assert wiring_env.query("SELECT * FROM media_assets") == []
        creator_row = wiring_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))
        assert not creator_row or creator_row[0]["last_fetch_time"] is None

        payload_before = wiring_env.task_row(tid)["payload"]
        await asyncio.sleep(0.4)
        assert wiring_env.task_row(tid)["status"] == "CANCELLED"
        assert wiring_env.task_row(tid)["payload"] == payload_before
        assert report_calls_after_stop == []
    finally:
        hold.set()
        _active_tasks.pop(tid, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_download_cancel_via_real_cancel_endpoint(wiring_env, monkeypatch, ledger_enabled):
    from media_tools.api.routers import tasks as task_router

    wiring_env.set_ledger(ledger_enabled)
    wiring_env.set_engine("native")
    hold = asyncio.Event()
    _install_mock_media_client(monkeypatch, ["7300000000000004001"], drip_hold=hold)
    tid = "t-dl-cancel-api"
    url = f"https://www.douyin.com/user/{SEC_UID}"
    wiring_env.insert_task(tid, "download")
    # 模拟创建任务时 URL 预置行（验证取消不残留假 running / URL 行被清理）
    if ledger_enabled:
        ledger.upsert_items_sync(
            tid,
            [{"aweme_id": url, "title": url, "status": ledger.ITEM_PENDING}],
            progress=0.05,
            msg="排队中",
            stage="created",
            list_complete=False,
        )

    exec_task = asyncio.create_task(DownloadWorker().execute(tid, req=SimpleNamespace(video_urls=[url])))
    _active_tasks[tid] = exec_task
    try:
        for _ in range(200):
            if list(wiring_env.dl_dir.rglob("*.part")):
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("未进入流式下载")

        t0 = time.monotonic()
        resp = await task_router.cancel_task(tid)
        elapsed = time.monotonic() - t0
        assert resp["status"] == "success"
        assert elapsed < 5.0

        row = wiring_env.task_row(tid)
        assert row["status"] == "CANCELLED"
        assert not list(wiring_env.dl_dir.rglob("*.part"))
        assert wiring_env.query("SELECT * FROM media_assets") == []
        creator_rows = wiring_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))
        assert not creator_rows or creator_rows[0]["last_fetch_time"] is None

        items = wiring_env.query("SELECT * FROM task_items WHERE task_id = ?", (tid,))
        assert all(i["status"] != "running" for i in items), f"取消后残留 running item: {items}"

        payload_before = row["payload"]
        revision_before = row["revision"]
        await asyncio.sleep(0.5)
        row2 = wiring_env.task_row(tid)
        assert row2["status"] == "CANCELLED" and row2["payload"] == payload_before
        assert row2["revision"] == revision_before
        assert wiring_env.query("SELECT * FROM media_assets") == []
        assert tid not in _active_tasks
    finally:
        hold.set()
        _active_tasks.pop(tid, None)
