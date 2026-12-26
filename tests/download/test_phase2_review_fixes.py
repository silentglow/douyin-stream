from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from media_tools.api.app import app
from media_tools.core import background
from media_tools.core import config as core_config
from media_tools.creators.sync import CreatorSyncWorker
from media_tools.download import service as dl_service
from media_tools.download.native import service as native_service
from media_tools.download.native import singleflight
from media_tools.download.native.gateway import DouyinMetadataGateway, TaskCancelledError, parse_interval_ms
from media_tools.download.native.service import (
    _DownloadContext,
    native_download_aweme,
    native_download_by_url,
    native_download_user,
)
from media_tools.download.worker import DownloadWorker
from media_tools.scheduler import ledger, ops
from media_tools.scheduler.state import clear_task_pause_request, request_task_pause
from media_tools.store import db as store_db
from media_tools.transcribe import worker as tw
from media_tools.workers import full_sync_worker as fsw_mod
from media_tools.workers.full_sync_worker import FullSyncWorker
from media_tools.workers.pipeline_worker import PipelineWorker

UID = "700000000000000001"
SEC_UID = "MS4w" + "LjABAAAA_reviewsecuid001"
NICK = "评审博主"
COOKIE_KEY = "Cookie"


def _mp4_bytes(total: int = 65536) -> bytes:
    seed = b"\x00\x00\x00\x20ftypisom"
    body = bytearray(seed.ljust(total, b"\x5a"))
    body.extend(b"mdat")
    return bytes(body[:total])


def _raw_aweme(aid: str, create_ms: int, *, desc: str | None = None, url: str | None = None) -> dict:
    return {
        "aweme_id": aid,
        "desc": desc if desc is not None else f"作品 {aid[-4:]}",
        "create_time": str(int(create_ms // 1000)),
        "aweme_type": 0,
        "author": {"uid": UID, "nickname": NICK, "sec_uid": SEC_UID},
        "statistics": {"digg_count": 1},
        "video": {
            "duration": 8000,
            "play_addr": {"url_list": [url or f"https://cdn.mock.test/{aid}.mp4"]},
        },
    }


def _ts_ms(y: int, m: int, d: int, h: int = 12) -> int:
    return int(datetime(y, m, d, h, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)


def _media_ok_client() -> httpx.AsyncClient:
    mp4 = _mp4_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if urlsplit(str(request.url)).path.endswith(".mp4"):
            return httpx.Response(200, content=mp4, headers={"Content-Type": "video/mp4"})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture()
def review_env(tmp_path: Path, monkeypatch):
    from media_tools.douyin.core.cancel_registry import clear_cancel_event

    db_file = tmp_path / "review.db"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    prev_path = store_db.get_db_path()
    store_db.close_db_connection()
    store_db.set_db_path(str(db_file))
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    monkeypatch.setattr(background, "_main_loop", None, raising=False)
    monkeypatch.setattr(
        "media_tools.douyin.core.config_mgr.ConfigManager.get_download_path",
        lambda self: str(dl_dir),
    )
    monkeypatch.setattr("media_tools.scheduler.retry.schedule_auto_retry", lambda *a, **kw: None)
    from f2.apps.douyin.utils import TokenManager

    monkeypatch.setattr(TokenManager, "gen_real_msToken", classmethod(lambda cls: "0" * 126 + "=="))
    singleflight.reset_singleflight_metrics()

    tids: list[str] = []

    def set_engine(value: str) -> None:
        core_config.set_runtime_setting("download_engine", value)
        core_config._settings_cache.clear()

    def set_ledger(enabled: bool) -> None:
        core_config.set_runtime_setting("task_ledger_enabled", "true" if enabled else "false")
        core_config._settings_cache.clear()

    def set_auto_transcribe(enabled: bool) -> None:
        core_config.set_runtime_setting("auto_transcribe", "true" if enabled else "false")
        core_config._settings_cache.clear()

    set_engine("native")
    set_ledger(False)
    set_auto_transcribe(False)

    def insert_task(
        task_id: str,
        task_type: str = "download",
        payload: dict | None = None,
        seed_urls: list[str] | None = None,
    ) -> str:
        tids.append(task_id)
        conn = store_db.open_db_connection(str(db_file))
        try:
            now = datetime.now().isoformat()
            conn.execute(
                "INSERT INTO task_queue (task_id, task_type, payload, status, progress, create_time, update_time, revision) "
                "VALUES (?, ?, ?, 'RUNNING', 0.0, ?, ?, 1)",
                (task_id, task_type, json.dumps(payload or {}, ensure_ascii=False), now, now),
            )
            if seed_urls:
                ledger.seed_items_from_params_in_conn(conn, task_id, task_type, {"video_urls": seed_urls})
            conn.commit()
        finally:
            conn.close()
        return task_id

    def query(sql: str, params: tuple = ()) -> list[dict]:
        import sqlite3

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

    def task_pp(task_id: str) -> dict:
        payload = json.loads(task_row(task_id)["payload"] or "{}")
        return payload.get("pipeline_progress") or {}

    def task_summary(task_id: str) -> dict:
        payload = json.loads(task_row(task_id)["payload"] or "{}")
        return payload.get("result_summary") or {}

    def install_transport(handler, *, include_cookie: bool = True) -> list[httpx.Request]:
        captured: list[httpx.Request] = []

        def wrapped(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return handler(request)

        def fake_build_client(connect_timeout: float, read_timeout: float) -> httpx.AsyncClient:
            headers = {"User-Agent": "UA-review", "Referer": "https://www.douyin.com/"}
            if include_cookie:
                headers[COOKIE_KEY] = "sessionid" + "=SECRET_COOKIE_VALUE"
            return httpx.AsyncClient(
                transport=httpx.MockTransport(wrapped),
                headers=headers,
                timeout=httpx.Timeout(10.0),
                follow_redirects=True,
            )

        monkeypatch.setattr("media_tools.download.native.service._build_default_client", fake_build_client)
        return captured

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
        task_pp=task_pp,
        task_summary=task_summary,
        install_transport=install_transport,
    )

    for tid in tids:
        clear_cancel_event(tid)
        clear_task_pause_request(tid)
    store_db.close_db_connection()
    store_db.set_db_path(prev_path)
    core_config._settings_cache.clear()


def _make_gateway_for_pages(pages: dict[int, dict], requested: list[int]) -> DouyinMetadataGateway:
    async def fake_fetch(endpoint: str) -> dict:
        q = parse_qs(urlsplit(endpoint).query)
        mc = int(q["max_cursor"][0])
        requested.append(mc)
        if mc not in pages:
            raise AssertionError(f"unexpected cursor {mc}")
        return pages[mc]

    return DouyinMetadataGateway(kwargs={}, page_interval=0.0, page_size=20, page_fetcher=fake_fetch)


def parse_interval_end_ms(interval: str) -> int:
    return parse_interval_ms(interval)[1]


# ---------------------------------------------------------------------------
# 1. Ledger OFF 进度截断与重名 current_index、本地跳过进度
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_off_over_100_items_full_done_and_total(review_env, monkeypatch):
    monkeypatch.setattr("media_tools.platform.douyin._load_db_downloaded_aweme_ids", lambda uid: set())
    count = 105
    items = [_raw_aweme(f"730000000000{idx:04d}", _ts_ms(2026, 3, 20) - idx * 60_000) for idx in range(count)]
    target_dir = review_env.dl_dir / NICK
    target_dir.mkdir(parents=True, exist_ok=True)
    mp4 = _mp4_bytes()
    for it in items:
        (target_dir / f"{it['aweme_id']}.mp4").write_bytes(mp4)

    gw = _make_gateway_for_pages({0: {"status_code": 0, "has_more": 0, "max_cursor": 0, "aweme_list": items}}, [])

    async def fake_profile(sec_user_id, *, task_id=None):
        return {"uid": UID, "nickname": NICK, "sec_uid": SEC_UID}

    monkeypatch.setattr(gw, "fetch_user_profile", fake_profile)
    tid = review_env.insert_task("t-105", "download")
    out = await native_download_user(
        f"https://www.douyin.com/user/{SEC_UID}",
        task_id=tid,
        gateway=gw,
        http_client=_media_ok_client(),
        page_interval=0.0,
        min_video_bytes=1024,
    )
    assert out["success"] is True and len(out["skipped_files"]) == count
    pp = review_env.task_pp(tid)
    assert pp.get("native") is True
    assert pp["download"]["done"] == count
    assert pp["download"]["total"] == count
    assert len(pp["files"]) == 100


@pytest.mark.asyncio
async def test_report_progress_current_index_uses_key_not_duplicate_title(monkeypatch):
    calls: list[dict] = []

    async def fake_update(task_id, value, msg, task_type, **kwargs):
        calls.append(kwargs.get("pipeline_progress") or {})

    monkeypatch.setattr(ops, "update_task_progress", fake_update)
    ctx = _DownloadContext(
        task_id="t-dup",
        downloads_path=Path("/tmp"),
        progress_start=0.0,
        progress_end=1.0,
        progress_callback=None,
        ledger_on=False,
    )
    for aid, st in (("k1", "completed"), ("k2", "completed"), ("k3", "running"), ("k4", "pending")):
        native_service._set_file_row(ctx, aid, title="同名标题", status=st, stage="下载中")
    await native_service._report_progress(ctx, 0.5, "进行中", force=True)
    assert calls, "progress callback not invoked"
    dl = calls[-1]["download"]
    assert dl["current_index"] == 3
    assert dl["done"] == 2 and dl["total"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_aweme_skip_existing_reports_progress_both_modes(review_env, ledger_enabled):
    review_env.set_ledger(ledger_enabled)
    aid = "7300000000000099001"
    target_dir = review_env.dl_dir / NICK
    target_dir.mkdir(parents=True, exist_ok=True)
    existing = target_dir / f"{aid}.mp4"
    existing.write_bytes(_mp4_bytes())

    raw = _raw_aweme(aid, _ts_ms(2026, 3, 20), url=f"https://cdn.mock.test/{aid}.mp4")

    def handler(request: httpx.Request) -> httpx.Response:
        path = urlsplit(str(request.url)).path
        if "/aweme/detail/" in path:
            return httpx.Response(200, json={"status_code": 0, "aweme_detail": raw})
        return httpx.Response(500, content=b"should not download")

    review_env.install_transport(handler)
    tid = review_env.insert_task("t-skip-aweme", "download", seed_urls=[f"https://www.douyin.com/video/{aid}"])
    out = await native_download_aweme(
        f"https://www.douyin.com/video/{aid}",
        task_id=tid,
        min_video_bytes=1024,
    )
    assert out["success"] is True and out["skipped_files"] == [str(existing)]
    if ledger_enabled:
        rows = review_env.query("SELECT aweme_id, status FROM task_items WHERE task_id = ?", (tid,))
        assert {r["aweme_id"]: r["status"] for r in rows} == {aid: "skipped"}
    else:
        pp = review_env.task_pp(tid)
        assert pp.get("native") is True and pp["download"]["done"] == 1


# ---------------------------------------------------------------------------
# 2. 网关游标/空页异常完整性与 max_counts 水位
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_missing_create_time_does_not_stop_pagination(monkeypatch):
    async def no_sleep(*a, **kw):
        await asyncio.sleep(0)

    monkeypatch.setattr("media_tools.download.native.gateway._sleep_cancel_aware", no_sleep)
    missing_ct = _raw_aweme("7300000000000010001", 0)
    missing_ct["create_time"] = "0"
    cursor1 = _ts_ms(2026, 3, 18)
    interval_end = parse_interval_end_ms("2026-03-01|2026-03-21")
    pages = {
        interval_end: {"status_code": 0, "has_more": 1, "max_cursor": cursor1, "aweme_list": [missing_ct]},
        cursor1: {
            "status_code": 0,
            "has_more": 0,
            "max_cursor": 0,
            "aweme_list": [_raw_aweme("7300000000000010002", _ts_ms(2026, 3, 17))],
        },
    }
    requested: list[int] = []
    gw = _make_gateway_for_pages(pages, requested)
    res = await gw.fetch_user_post_pages(SEC_UID, interval="2026-03-01|2026-03-21")
    assert requested == [interval_end, cursor1]
    assert {a.aweme_id for a in res.items} == {"7300000000000010001", "7300000000000010002"}
    assert res.list_complete is True and res.fetch_error == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page,expected_cursors",
    [
        ({"status_code": 0, "has_more": 1, "max_cursor": 12345, "aweme_list": []}, [0]),
        (
            {
                "status_code": 0,
                "has_more": 1,
                "max_cursor": 0,
                "aweme_list": [_raw_aweme("7300000000000011001", _ts_ms(2026, 3, 20))],
            },
            [0],
        ),
        (
            {
                "status_code": 0,
                "has_more": 1,
                "max_cursor": 12345,
                "aweme_list": [_raw_aweme("7300000000000011002", _ts_ms(2026, 3, 20))],
            },
            [0, 12345],
        ),
    ],
)
async def test_gateway_abnormal_has_more_marks_list_incomplete(monkeypatch, page, expected_cursors):
    async def no_sleep(*a, **kw):
        await asyncio.sleep(0)

    monkeypatch.setattr("media_tools.download.native.gateway._sleep_cancel_aware", no_sleep)
    pages = {0: page, 12345: {**page, "max_cursor": 12345}}
    requested: list[int] = []
    gw = _make_gateway_for_pages(pages, requested)
    res = await gw.fetch_user_post_pages(SEC_UID)
    assert requested == expected_cursors
    assert res.list_complete is False
    assert "作品列表" in res.fetch_error


@pytest.mark.asyncio
async def test_native_download_user_max_counts_does_not_advance_watermark(review_env, monkeypatch):
    review_env.exec_sql(
        "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, last_fetch_time) VALUES (?, ?, ?, ?)",
        (UID, SEC_UID, NICK, "2026-03-01 00:00:00"),
    )
    t0 = _ts_ms(2026, 3, 20)
    items = [_raw_aweme(f"7300000000000020{idx:03d}", t0 - idx * 60_000) for idx in range(3)]
    gw = _make_gateway_for_pages(
        {0: {"status_code": 0, "has_more": 1, "max_cursor": t0 - 120_000, "aweme_list": items[:2]}},
        [],
    )

    async def fake_profile(sec_user_id, *, task_id=None):
        return {"uid": UID, "nickname": NICK}

    monkeypatch.setattr(gw, "fetch_user_profile", fake_profile)
    out = await native_download_user(
        f"https://www.douyin.com/user/{SEC_UID}",
        max_counts=2,
        skip_existing=False,
        min_video_bytes=1024,
        http_client=_media_ok_client(),
        gateway=gw,
        page_interval=0.0,
    )
    assert out["success"] is True and len(out["new_files"]) == 2
    assert out["list_complete"] is False
    wm = review_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]["last_fetch_time"]
    assert wm == "2026-03-01 00:00:00"


# ---------------------------------------------------------------------------
# 3. 水位唯一推进者与部分 fetch_error 的终态归属（CreatorSyncWorker）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reconcile_missing,tr_failed,expect_status",
    [
        (1, 0, "PARTIAL_FAILED"),
        (0, 1, "PARTIAL_FAILED"),
    ],
)
async def test_creator_sync_native_watermark_only_after_reconcile_and_transcribe(
    review_env, monkeypatch, reconcile_missing, tr_failed, expect_status
):
    review_env.set_auto_transcribe(tr_failed > 0)
    wm_before = "2026-03-01 00:00:00"
    review_env.exec_sql(
        "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform, last_fetch_time) VALUES (?, ?, ?, 'douyin', ?)",
        (UID, SEC_UID, NICK, wm_before),
    )
    t0 = _ts_ms(2026, 3, 20)
    items = [_raw_aweme("7300000000000030001", t0)]

    def handler(request: httpx.Request) -> httpx.Response:
        path = urlsplit(str(request.url)).path
        if "/aweme/post/" in path:
            return httpx.Response(200, json={"status_code": 0, "has_more": 0, "max_cursor": 0, "aweme_list": items})
        if "/user/profile/other/" in path:
            return httpx.Response(200, json={"status_code": 0, "user": {"uid": UID, "nickname": NICK, "sec_uid": SEC_UID}})
        if path.endswith(".mp4"):
            return httpx.Response(200, content=_mp4_bytes(), headers={"Content-Type": "video/mp4"})
        return httpx.Response(200, json={"status_code": 0})

    review_env.install_transport(handler)

    async def noop_async(*a, **kw):
        return None

    monkeypatch.setattr(CreatorSyncWorker, "_refresh_avatar", noop_async)
    monkeypatch.setattr(CreatorSyncWorker, "_update_creator_info", noop_async)

    async def fake_reconcile(self, uid):
        return [], [], 1, reconcile_missing

    async def fake_tr(task_id, progress_fn, new_files, display_name, auto_delete):
        return {
            "success_count": 0 if tr_failed else len(new_files),
            "failed_count": tr_failed,
            "total": len(new_files),
            "subtasks": [],
        }

    monkeypatch.setattr(CreatorSyncWorker, "_reconcile", fake_reconcile)
    monkeypatch.setattr("media_tools.creators.sync.transcribe_files", fake_tr)

    tid = review_env.insert_task("t-cs-wm", "creator_sync")
    await CreatorSyncWorker().execute(tid, uid=UID, mode="missing")
    assert review_env.task_row(tid)["status"] == expect_status
    wm = review_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]["last_fetch_time"]
    assert wm == wm_before


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_enabled", [False, True])
async def test_creator_sync_native_partial_page_fetch_error_keeps_partial_landing(review_env, monkeypatch, ledger_enabled):
    review_env.set_ledger(ledger_enabled)
    review_env.set_auto_transcribe(True)
    wm_before = "2026-03-01 00:00:00"
    review_env.exec_sql(
        "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform, last_fetch_time) VALUES (?, ?, ?, 'douyin', ?)",
        (UID, SEC_UID, NICK, wm_before),
    )
    t0 = _ts_ms(2026, 3, 20)
    cursor1 = _ts_ms(2026, 3, 18)
    items_p1 = [_raw_aweme("7300000000000031001", t0)]
    tr_called: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = parse_qs(urlsplit(str(request.url)).query)
        mc = int(q.get("max_cursor", ["0"])[0])
        path = urlsplit(str(request.url)).path
        if "/aweme/post/" in path:
            if mc == 0:
                return httpx.Response(
                    200, json={"status_code": 0, "has_more": 1, "max_cursor": cursor1, "aweme_list": items_p1}
                )
            return httpx.Response(200, json={"status_code": 2154, "status_msg": "risk control"})
        if "/user/profile/other/" in path:
            return httpx.Response(200, json={"status_code": 0, "user": {"uid": UID, "nickname": NICK}})
        if path.endswith(".mp4"):
            return httpx.Response(200, content=_mp4_bytes(), headers={"Content-Type": "video/mp4"})
        return httpx.Response(200, json={"status_code": 0})

    review_env.install_transport(handler)

    async def noop_async(*a, **kw):
        return None

    monkeypatch.setattr(CreatorSyncWorker, "_refresh_avatar", noop_async)
    monkeypatch.setattr(CreatorSyncWorker, "_update_creator_info", noop_async)
    monkeypatch.setattr(CreatorSyncWorker, "_reconcile", lambda self, uid: asyncio.sleep(0, result=([], [], 0, 0)))

    async def fake_tr(task_id, progress_fn, new_files, display_name, auto_delete):
        tr_called.append(list(new_files))
        return {"success_count": len(new_files), "failed_count": 0, "total": len(new_files), "subtasks": []}

    monkeypatch.setattr("media_tools.creators.sync.transcribe_files", fake_tr)
    monkeypatch.setattr("media_tools.download.native.gateway._sleep_cancel_aware", lambda *a, **kw: asyncio.sleep(0))

    tid = review_env.insert_task("t-cs-page-err", "creator_sync")
    await CreatorSyncWorker().execute(tid, uid=UID, mode="missing")
    row = review_env.task_row(tid)
    assert row["status"] == "PARTIAL_FAILED", row
    assert tr_called and len(tr_called[0]) == 1, "部分拉取已落盘的新文件仍应进入自动转写"
    if ledger_enabled:
        assert json.loads(row["payload"])["_list_complete"] is False
    assert row["error_msg"]
    wm = review_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]["last_fetch_time"]
    assert wm == wm_before


@pytest.mark.asyncio
async def test_creator_sync_native_fatal_fetch_error_failed_summary_consistent(review_env, monkeypatch):
    wm_before = "2026-03-01 00:00:00"
    review_env.exec_sql(
        "INSERT OR REPLACE INTO creators (uid, sec_user_id, nickname, platform, last_fetch_time) VALUES (?, ?, ?, 'douyin', ?)",
        (UID, SEC_UID, NICK, wm_before),
    )
    review_env.install_transport(
        lambda request: httpx.Response(200, json={"status_code": 2154, "status_msg": "login required"})
    )
    monkeypatch.setattr(CreatorSyncWorker, "_refresh_avatar", lambda *a, **kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(CreatorSyncWorker, "_update_creator_info", lambda *a, **kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(CreatorSyncWorker, "_reconcile", lambda self, uid: asyncio.sleep(0, result=([], [], 0, 0)))

    tid = review_env.insert_task("t-cs-fatal-sum", "creator_sync")
    await CreatorSyncWorker().execute(tid, uid=UID, mode="missing")
    row = review_env.task_row(tid)
    assert row["status"] == "FAILED"
    summary = review_env.task_summary(tid)
    assert summary["failed"] >= 1 and summary["total"] == summary["success"] + summary["failed"] + summary["skipped"]
    wm = review_env.query("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,))[0]["last_fetch_time"]
    assert wm == wm_before


# ---------------------------------------------------------------------------
# 4. Ledger ON 预置 URL 种子行不残留孤儿 pending
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_on_short_link_video_rekeys_seed_url_row(review_env):
    review_env.set_ledger(True)
    aid = "7300000000000040001"
    short_url = "https://v.douyin.com/reviewshort1/"
    final_url = f"https://www.douyin.com/video/{aid}"
    raw = _raw_aweme(aid, _ts_ms(2026, 3, 20))

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = urlsplit(url).path
        if url.startswith("https://v.douyin.com/"):
            return httpx.Response(302, headers={"Location": final_url})
        if "/aweme/detail/" in path:
            return httpx.Response(200, json={"status_code": 0, "aweme_detail": raw})
        if path.endswith(".mp4"):
            return httpx.Response(200, content=_mp4_bytes(), headers={"Content-Type": "video/mp4"})
        return httpx.Response(404)

    review_env.install_transport(handler)
    tid = review_env.insert_task("t-short-ok", "download", seed_urls=[short_url])
    out = await native_download_by_url(short_url, task_id=tid, min_video_bytes=1024)
    assert out["success"] is True
    rows = review_env.query("SELECT aweme_id, status FROM task_items WHERE task_id = ?", (tid,))
    assert len(rows) == 1 and rows[0]["aweme_id"] == aid and rows[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_ledger_on_short_link_video_failure_leaves_no_orphan_seed(review_env):
    review_env.set_ledger(True)
    aid = "7300000000000040002"
    short_url = "https://v.douyin.com/reviewshort2/"
    final_url = f"https://www.douyin.com/video/{aid}"
    raw = _raw_aweme(aid, _ts_ms(2026, 3, 20))

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = urlsplit(url).path
        if url.startswith("https://v.douyin.com/"):
            return httpx.Response(302, headers={"Location": final_url})
        if "/aweme/detail/" in path:
            return httpx.Response(200, json={"status_code": 0, "aweme_detail": raw})
        return httpx.Response(403, content=b"forbidden")

    review_env.install_transport(handler)
    tid = review_env.insert_task("t-short-fail", "download", seed_urls=[short_url])
    out = await native_download_by_url(short_url, task_id=tid, min_video_bytes=1024, max_attempts=1, retry_backoff=0.0)
    assert out["success"] is False
    rows = review_env.query("SELECT aweme_id, status FROM task_items WHERE task_id = ?", (tid,))
    assert len(rows) == 1 and rows[0]["aweme_id"] == aid and rows[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_ledger_on_short_link_http_error_marks_seed_failed(review_env):
    review_env.set_ledger(True)
    short_url = "https://v.douyin.com/reviewdead/"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    review_env.install_transport(handler)
    tid = review_env.insert_task("t-short-http-err", "download", seed_urls=[short_url])
    out = await native_download_by_url(short_url, task_id=tid)
    assert out["success"] is False
    rows = review_env.query("SELECT aweme_id, status FROM task_items WHERE task_id = ?", (tid,))
    assert len(rows) == 1 and rows[0]["aweme_id"] == short_url and rows[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_ledger_on_fatal_profile_fetch_marks_seed_url_failed(review_env):
    review_env.set_ledger(True)
    profile_url = f"https://www.douyin.com/user/{SEC_UID}"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status_code": 2154, "status_msg": "blocked by risk control"})

    review_env.install_transport(handler)
    tid = review_env.insert_task("t-user-fatal", "download", seed_urls=[profile_url])
    out = await native_download_user(profile_url, task_id=tid, page_interval=0.0)
    assert out["success"] is False and out["fetch_error"]
    rows = review_env.query("SELECT aweme_id, status FROM task_items WHERE task_id = ?", (tid,))
    assert len(rows) == 1 and rows[0]["aweme_id"] == profile_url and rows[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_non_douyin_short_link_does_not_leak_cookie(review_env):
    external = "https://external-share.example.com/s/abc"
    captured = review_env.install_transport(
        lambda request: httpx.Response(200, content="<html>no sec uid here</html>", headers={"Content-Type": "text/html"})
    )
    with pytest.raises((RuntimeError, TaskCancelledError)):
        await native_download_by_url(external, task_id=None)
    first = next(r for r in captured if str(r.url) == external)
    cookie_hdr = first.headers.get(COOKIE_KEY, "")
    assert "SECRET_COOKIE" not in cookie_hdr, f"Douyin cookie leaked to external host: {cookie_hdr}"
    assert all("SECRET_COOKIE" not in r.headers.get(COOKIE_KEY, "") for r in captured)


# ---------------------------------------------------------------------------
# 5. run_download_only / DownloadWorker 与 PipelineWorker 的失败不吞没
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_download_only_and_worker_multi_work_partial_counts_consistent(review_env, monkeypatch):
    t0 = _ts_ms(2026, 3, 20)
    items = [
        _raw_aweme("7300000000000050001", t0),
        _raw_aweme("7300000000000050002", t0 - 60_000),
        _raw_aweme("7300000000000050003", t0 - 120_000),
    ]
    skipped_local = str(review_env.dl_dir / "already.mp4")

    async def fake_dl(u, **kwargs):
        files = [str(review_env.dl_dir / "a1.mp4"), str(review_env.dl_dir / "a3.mp4")]
        return dl_service.DownloadResult(
            success=True,
            new_files=files,
            skipped_files=[skipped_local],
            raw={
                "success": True,
                "new_files": files,
                "skipped_files": [skipped_local],
                "failed_count": 1,
                "failed_files": ["7300000000000050002: HTTP 403"],
            },
        )

    monkeypatch.setattr("media_tools.download.service.download_by_url_async", fake_dl)
    assert items
    profile_url = f"https://www.douyin.com/user/{SEC_UID}"
    ret = await tw.run_download_only([profile_url], lambda *a, **kw: None, task_id=None)
    assert ret["success_count"] == 2 and ret["failed_count"] == 1 and ret["skipped_count"] == 1
    assert ret["total"] == 4 == ret["success_count"] + ret["failed_count"] + ret["skipped_count"]

    tid = review_env.insert_task("t-dl-prof", "download", {"video_urls": [profile_url]})
    await DownloadWorker().execute(tid, req=SimpleNamespace(video_urls=[profile_url]))
    row = review_env.task_row(tid)
    summary = review_env.task_summary(tid)
    assert row["status"] == "PARTIAL_FAILED", row
    assert summary["success"] == 2 and summary["failed"] == 1 and summary["skipped"] == 1
    assert summary["total"] == summary["success"] + summary["failed"] + summary["skipped"] == 4


@pytest.mark.asyncio
async def test_pipeline_worker_native_partial_download_failure_not_fake_success(review_env, monkeypatch):
    ok_file = review_env.dl_dir / "ok_review.mp4"
    ok_file.write_bytes(_mp4_bytes())
    url = f"https://www.douyin.com/user/{SEC_UID}"

    async def fake_dl(u, **kwargs):
        return dl_service.DownloadResult(
            success=False,
            new_files=[str(ok_file)],
            error="部分失败",
            raw={
                "success": False,
                "new_files": [str(ok_file)],
                "failed_count": 1,
                "failed_files": ["7300000000000060002: HTTP 403"],
                "error": "",
            },
        )

    class FakeOrch:
        on_progress = None

        async def transcribe_batch(self, paths, resume=False):
            return SimpleNamespace(
                success=len(paths),
                failed=0,
                results=[{"video_path": str(p), "success": True} for p in paths],
            )

    monkeypatch.setattr("media_tools.download.service.download_by_url_async", fake_dl)
    monkeypatch.setattr("media_tools.transcribe.service.create_orchestrator", lambda *a, **kw: FakeOrch())

    tid = review_env.insert_task("t-pipe-partial", "pipeline", {"url": url, "max_counts": 5})
    await PipelineWorker().execute(tid, req=SimpleNamespace(url=url, max_counts=5, auto_delete=False))
    row = review_env.task_row(tid)
    assert row["status"] == "PARTIAL_FAILED", row
    summary = review_env.task_summary(tid)
    assert summary["success"] == 1 and summary["failed"] == 1 and summary["total"] == 2


@pytest.mark.asyncio
async def test_batch_pipeline_native_runtime_error_does_not_abort_whole_batch(review_env, monkeypatch):
    u1 = "https://www.douyin.com/video/7300000000000061001"
    u2 = "https://www.douyin.com/video/7300000000000061002"
    ok_file = review_env.dl_dir / "batch_ok.mp4"
    ok_file.write_bytes(_mp4_bytes())
    calls: list[str] = []

    async def fake_dl(u, **kwargs):
        calls.append(u)
        if u == u1:
            raise RuntimeError("resolve boom")
        return dl_service.DownloadResult(
            success=True,
            new_files=[str(ok_file)],
            raw={"new_files": [str(ok_file)], "success": True},
        )

    class FakeOrch:
        on_progress = None

        async def transcribe_batch(self, paths, resume=False):
            return SimpleNamespace(
                success=len(paths),
                failed=0,
                results=[{"video_path": str(p), "success": True} for p in paths],
            )

    monkeypatch.setattr("media_tools.download.service.download_by_url_async", fake_dl)
    monkeypatch.setattr("media_tools.transcribe.service.create_orchestrator", lambda *a, **kw: FakeOrch())

    out = await tw.run_batch_pipeline([u1, u2], lambda *a, **kw: None, delete_after=False, task_id=None)
    assert calls == [u1, u2]
    assert out["success_count"] == 1 and out["failed_count"] == 1 and out["total"] == 2


@pytest.mark.asyncio
async def test_full_sync_worker_native_partial_item_success_counts_creator_success(review_env, monkeypatch):
    review_env.set_ledger(False)
    monkeypatch.setattr(fsw_mod, "list_users", lambda: [{"uid": UID, "sec_user_id": SEC_UID, "nickname": NICK}])
    monkeypatch.setattr(FullSyncWorker, "_fetch_interval_for_uid", lambda self, uid: asyncio.sleep(0, result=None))

    async def fake_dl(*a, **kw):
        return {"success": True, "failed_count": 1, "new_files": ["/tmp/a.mp4"]}

    monkeypatch.setattr("media_tools.download.native.service.native_download_by_url", fake_dl)
    tid = review_env.insert_task("t-fs-partial", "full_sync")
    await FullSyncWorker().execute(tid, mode="full", batch_size=5)
    row = review_env.task_row(tid)
    assert row["status"] == "COMPLETED", row


# ---------------------------------------------------------------------------
# 6. Settings 原子校验与单飞取消安全
# ---------------------------------------------------------------------------


def test_settings_invalid_download_engine_does_not_partially_write(review_env):
    core_config.set_runtime_setting("concurrency", 10)
    core_config.set_runtime_setting("download_engine", "native")
    assert str(core_config.get_runtime_setting("concurrency")) == "10"
    assert core_config.get_runtime_setting("download_engine") == "native"
    client = TestClient(app)
    resp = client.post("/api/v1/settings/global", json={"concurrency": 50, "download_engine": "bogus"})
    assert resp.status_code == 400
    assert str(core_config.get_runtime_setting("concurrency")) == "10"
    assert core_config.get_runtime_setting("download_engine") == "native"


@pytest.mark.asyncio
async def test_singleflight_lock_survives_task_cancel_and_pause_event(review_env):
    key = "sec:review-lock"
    entered_a = asyncio.Event()
    release_a = asyncio.Event()
    order: list[str] = []

    async def worker_a():
        async with singleflight.creator_singleflight(key, task_id="sf-a"):
            order.append("a-in")
            entered_a.set()
            await release_a.wait()
            order.append("a-out")

    ta = asyncio.create_task(worker_a())
    await asyncio.wait_for(entered_a.wait(), timeout=2.0)

    async def queued_enter(tid: str):
        async with singleflight.creator_singleflight(key, task_id=tid):
            raise AssertionError(f"cancelled queued task {tid} must never enter critical section")

    tb = asyncio.create_task(queued_enter("sf-b"))
    tc = asyncio.create_task(queued_enter("sf-c"))
    await asyncio.sleep(0.05)
    tb.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tb
    request_task_pause("sf-c")
    release_a.set()
    await asyncio.wait_for(ta, timeout=2.0)
    with pytest.raises(TaskCancelledError):
        await asyncio.wait_for(tc, timeout=2.0)

    async with asyncio.timeout(2.0):
        async with singleflight.creator_singleflight(key, task_id="sf-d"):
            order.append("d-in")
    assert order == ["a-in", "a-out", "d-in"]
    metrics = singleflight.get_singleflight_metrics()
    assert metrics["active_total"] == 0
    assert all(v == 0 for v in metrics["active_by_key"].values())
