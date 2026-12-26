from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from media_tools.api.app import app
from media_tools.core import background
from media_tools.core import config as core_config
from media_tools.creators.stream_pipeline import run_creator_stream_sync
from media_tools.creators.sync import CreatorSyncWorker
from media_tools.douyin.core.cancel_registry import set_cancel_event
from media_tools.scheduler import ledger as task_ledger
from media_tools.scheduler import pipeline_queue as pq
from media_tools.scheduler.state import clear_task_pause_request, request_task_pause
from media_tools.store import db as store_db
from media_tools.store.db import open_db_connection

UID = "700000000000000201"
SEC_UID = "MS4w" + "stream_pipeline_sec_uid_001"
NICK = "流式测试博主"

CK_A = "sessionid=cookieA_session_12345; uifid=uifid_cookie_A_01; ttwid=tt_a"
CK_B = "sessionid=cookieB_session_12345; uifid=uifid_cookie_B_02; ttwid=tt_b"
CK_C = "sessionid=cookieC_session_12345; uifid=uifid_cookie_C_03; ttwid=tt_c"


def _mp4_payload(size: int = 65536) -> bytes:
    header = b"\x00\x00\x00\x20ftypisom"
    body = header + b"\x11" * max(0, size - len(header))
    return body[:size]


MP4_BYTES = _mp4_payload()


def _aid(index: int) -> str:
    return f"{7300000000000000000 + index}"


def _raw_aweme(aid: str, create_ts: int, desc: str | None = None, port: int = 0) -> dict:
    url = f"http://127.0.0.1:{port}/media/{aid}" if port else f"http://127.0.0.1/media/{aid}"
    return {
        "aweme_id": aid,
        "desc": desc or f"作品{aid[-4:]}",
        "create_time": str(create_ts),
        "aweme_type": 0,
        "status": {"private_status": 0, "is_prohibited": False},
        "author": {"uid": UID, "nickname": NICK, "sec_uid": SEC_UID},
        "statistics": {"digg_count": 10},
        "video": {
            "duration": 8000,
            "play_addr": {"url_list": [url]},
        },
    }


class _ServerState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.awemes: list[dict] = []
        self.details: dict[str, dict] = {}
        self.cookie_states: dict[str, str] = {}  # sessionid value -> active/expired/blocked/expired_403
        self.always_500: set[str] = set()
        self.slow_ids: set[str] = set()
        self.expire_a_on_cursor: int | None = None
        self.expire_a_http_status: int = 200
        self.post_requests: list[dict] = []
        self.detail_requests: list[dict] = []
        self.media_counts: dict[str, int] = {}
        self.media_finish_times: list[float] = []

    def set_cookie_state(self, ck: str, state: str) -> None:
        sid = ck.split("sessionid=", 1)[1].split(";", 1)[0].strip()
        with self.lock:
            self.cookie_states[sid] = state

    def cookie_state_from_header(self, cookie_header: str) -> str:
        for part in (cookie_header or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sessionid":
                return self.cookie_states.get(v, "active")
        return "active"


class _LoopbackHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: _ServerState

    def log_message(self, format, *args):  # noqa: A002 - 基类签名
        pass

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - 基类接口
        parsed = urlsplit(self.path)
        qs = parse_qs(parsed.query)
        cookie_hdr = self.headers.get("Cookie", "")
        ck_state = self.state.cookie_state_from_header(cookie_hdr)

        if parsed.path == "/aweme/v1/web/user/profile/self/":
            if ck_state == "blocked":
                self._send_json(403, {"status_code": 8, "status_msg": "Blocked by ArgusSecurityPlugin argus 风控"})
            elif ck_state in ("expired", "expired_403"):
                self._send_json(200, {"status_code": 8, "status_msg": "用户未登录"})
            else:
                self._send_json(200, {"status_code": 0, "user": {"nickname": "mock", "sec_uid": SEC_UID}})
            return

        if parsed.path == "/aweme/v1/web/aweme/post/":
            cursor = int(qs.get("max_cursor", ["0"])[0])
            with self.state.lock:
                self.state.post_requests.append({"cursor": cursor, "cookie_state": ck_state, "time": time.time()})
                if (
                    self.state.expire_a_on_cursor is not None
                    and cursor == self.state.expire_a_on_cursor
                    and "cookieA_session_12345" in cookie_hdr
                    and ck_state == "active"
                ):
                    next_state = "expired_403" if self.state.expire_a_http_status == 403 else "expired"
                    self.state.cookie_states["cookieA_session_12345"] = next_state
                    ck_state = next_state
                outcome = "ok"
                if ck_state == "expired":
                    outcome = "status8"
                elif ck_state == "expired_403":
                    outcome = "http403"
                elif ck_state == "blocked":
                    outcome = "http403_blocked"
                self.state.post_requests[-1]["outcome"] = outcome
            if ck_state == "expired_403":
                self._send_json(403, {"status_code": 8, "status_msg": "登录态失效或风控拦截"})
                return
            if ck_state == "expired":
                self._send_json(200, {"status_code": 8, "status_msg": "用户未登录"})
                return
            if ck_state == "blocked":
                self._send_json(403, {"status_code": 8, "status_msg": "blocked"})
                return
            with self.state.lock:
                all_items = list(self.state.awemes)
            count = int(qs.get("count", ["20"])[0])
            start_idx = 0
            if cursor:
                for idx, aw in enumerate(all_items):
                    if int(aw["create_time"]) * 1000 <= cursor:
                        start_idx = idx
                        break
            page = all_items[start_idx : start_idx + count]
            has_more = (start_idx + count) < len(all_items)
            next_cursor = (
                int(page[-1]["create_time"]) * 1000 if page and has_more else 0
            )
            self._send_json(
                200,
                {
                    "status_code": 0,
                    "aweme_list": page,
                    "has_more": 1 if has_more else 0,
                    "max_cursor": next_cursor,
                },
            )
            return

        if parsed.path == "/aweme/v1/web/aweme/detail/":
            aid = qs.get("aweme_id", [""])[0]
            with self.state.lock:
                self.state.detail_requests.append({"aweme_id": aid, "cookie_state": ck_state, "time": time.time()})
            if ck_state != "active":
                self._send_json(200, {"status_code": 8, "status_msg": "用户未登录"})
                return
            detail = self.state.details.get(aid)
            self._send_json(200, {"status_code": 0, "aweme_detail": detail} if detail else {"status_code": 0})
            return

        if parsed.path.startswith("/media/"):
            aid = parsed.path.removeprefix("/media/")
            with self.state.lock:
                self.state.media_counts[aid] = self.state.media_counts.get(aid, 0) + 1
                fail = aid in self.state.always_500
                slow = aid in self.state.slow_ids
            if fail:
                body = b"server error"
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(MP4_BYTES)))
            self.end_headers()
            if slow:
                step = 8192
                for off in range(0, len(MP4_BYTES), step):
                    try:
                        self.wfile.write(MP4_BYTES[off : off + step])
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    time.sleep(0.03)
            else:
                # 分 8 块发送并留出间隔，确保下载与转写产生真实时间重叠
                step = max(1, len(MP4_BYTES) // 8)
                for off in range(0, len(MP4_BYTES), step):
                    try:
                        self.wfile.write(MP4_BYTES[off : off + step])
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    time.sleep(0.008)
            with self.state.lock:
                self.state.media_finish_times.append(time.time())
            return

        self._send_json(404, {"status_code": -1})


@pytest.fixture()
def sp_env(tmp_path: Path, monkeypatch):
    from f2.apps.douyin.utils import TokenManager

    monkeypatch.setattr(TokenManager, "gen_real_msToken", classmethod(lambda cls: cls.gen_false_msToken()))

    db_file = tmp_path / "stream.db"
    dl_dir = tmp_path / "downloads"
    tr_dir = tmp_path / "transcripts"
    dl_dir.mkdir()
    tr_dir.mkdir()
    prev_path = store_db.get_db_path()
    store_db.close_db_connection()
    store_db.set_db_path(str(db_file))
    store_db.reset_db_cache()
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()

    monkeypatch.setattr("media_tools.common.paths.get_transcripts_path", lambda: tr_dir)
    monkeypatch.setattr("media_tools.creators.stream_pipeline.get_transcripts_path", lambda: tr_dir)
    monkeypatch.setattr("media_tools.core.config.get_download_path", lambda: dl_dir)
    monkeypatch.setattr("media_tools.common.paths.get_download_path", lambda: dl_dir)
    monkeypatch.setattr("media_tools.creators.stream_pipeline.get_download_path", lambda: dl_dir)
    monkeypatch.setattr(background, "_main_loop", None, raising=False)
    monkeypatch.setattr(background, "_shutting_down", False, raising=False)

    state = _ServerState()
    handler_cls = type("BoundHandler", (_LoopbackHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("MEDIA_TOOLS_NATIVE_API_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MEDIA_TOOLS_PIPELINE_PAGE_INTERVAL", "0.01")
    monkeypatch.setenv("MEDIA_TOOLS_PIPELINE_RETRY_DELAYS", "0.02,0.03")

    def set_setting(key: str, value: str | bool | int) -> None:
        core_config.set_runtime_setting(key, value)
        core_config._settings_cache.clear()

    set_setting("auto_transcribe", True)
    set_setting("auto_delete", True)
    set_setting("download_engine", "native")
    set_setting("transcript_output_dir", str(tr_dir))

    conn = open_db_connection()
    try:
        conn.execute(
            "INSERT INTO creators (uid, sec_user_id, nickname, platform, sync_status) VALUES (?, ?, ?, 'douyin', 'active')",
            (UID, SEC_UID, NICK),
        )
        for acc_id, ck in (("acc-a", CK_A), ("acc-b", CK_B)):
            conn.execute(
                "INSERT INTO Accounts_Pool (account_id, platform, cookie_data, status, create_time) VALUES (?, 'douyin', ?, 'active', ?)",
                (acc_id, ck, datetime.now().isoformat()),
            )
        conn.commit()
    finally:
        conn.close()
    state.set_cookie_state(CK_A, "active")
    state.set_cookie_state(CK_B, "active")

    env = SimpleNamespace(
        db_file=db_file,
        dl_dir=dl_dir,
        tr_dir=tr_dir,
        state=state,
        port=port,
        set_setting=set_setting,
        client=TestClient(app),
    )
    try:
        yield env
    finally:
        server.shutdown()
        server.server_close()
        store_db.close_db_connection()
        store_db.set_db_path(prev_path)
        store_db.reset_db_cache()
        core_config._settings_cache.clear()
        from media_tools.scheduler import state as sched_state

        sched_state._pause_requested_tasks.clear()
        from media_tools.douyin.core.cancel_registry import clear_cancel_event

        for tid in list(getattr(env, "task_ids", [])):
            clear_cancel_event(tid)
            clear_task_pause_request(tid)


def _seed_task(env, task_id: str, status: str = "RUNNING", mode: str = "missing") -> None:
    with task_ledger.ledger_conn() as conn:
        task_ledger.write_task_state_in_conn(
            conn,
            task_id,
            status=status,
            task_type=f"creator_sync_{mode}",
            insert_if_missing=True,
            extra_payload={"managed_by": "auto_queue", "uid": UID, "creator_uid": UID, "mode": mode},
        )
        conn.execute(
            "UPDATE task_queue SET payload = json_set(payload, '$.uid', ?, '$.mode', ?) WHERE task_id = ?",
            (UID, mode, task_id),
        )
        task_ledger.seed_items_from_params_in_conn(
            conn, task_id, f"creator_sync_{mode}", {"uid": UID, "mode": mode}
        )
    if not hasattr(env, "task_ids"):
        env.task_ids = []
    env.task_ids.append(task_id)


def _fill_awemes(state: _ServerState, port: int, count: int, start_offset_hours: int = 3) -> list[str]:
    now_ts = int(datetime.now(UTC).timestamp()) - start_offset_hours * 3600
    aids = [_aid(i) for i in range(count)]
    state.awemes = [
        _raw_aweme(aid, now_ts - i * 60, desc=f"标题_{i}", port=port)
        for i, aid in enumerate(aids)
    ]
    state.details = {a: dict(aw) for a, aw in zip(aids, state.awemes, strict=True)}
    return aids


class _FakeOrch:
    def __init__(self, tr_dir: Path, *, delay: float = 0.08, fail_ids: set[str] | None = None, forbid_calls: bool = False):
        self.tr_dir = tr_dir
        self.delay = delay
        self.fail_ids = set(fail_ids or ())
        self.forbid_calls = forbid_calls
        self.calls: list[tuple[str, float, float]] = []

    async def transcribe_with_retry(self, video_path: Path):
        if self.forbid_calls:
            raise AssertionError(f"不应调用转写器: {video_path}")
        start = time.time()
        await asyncio.sleep(self.delay)
        tp = self.tr_dir / "博主目录" / f"{video_path.stem}.md"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(f"# {video_path.stem}\n\n这是一段真实的转写文本内容。", encoding="utf-8")
        end = time.time()
        self.calls.append((video_path.name, start, end))
        if video_path.name.split("_", 1)[0] in self.fail_ids:
            return SimpleNamespace(success=False, transcript_path=None, error="模拟转写失败", error_type="transcribe_error")
        return SimpleNamespace(success=True, transcript_path=str(tp), error="", error_type=None)


def _make_pool():
    from media_tools.core.cookie_manager import CookieManager
    from media_tools.download.native.cookie_pool import DouyinCookiePoolSession

    cm = CookieManager()
    return DouyinCookiePoolSession(
        account_lister=lambda: cm.list_accounts("douyin"),
        config_cookie="",
    )


def _get_row(db_file: Path, task_id: str) -> dict:
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone())
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_flag", [False, True])
async def test_stream_overlap_archive_and_consistency(sp_env, ledger_flag):
    sp_env.set_setting("task_ledger_enabled", ledger_flag)
    aids = _fill_awemes(sp_env.state, sp_env.port, 25)
    tid = "task-overlap-ledger" if ledger_flag else "task-overlap-legacy"
    _seed_task(sp_env, tid, mode="missing")

    orch = _FakeOrch(sp_env.tr_dir, delay=0.06)
    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w,
                tid,
                uid=UID,
                mode="missing",
                orchestrator_factory=lambda: orch,
                cookie_pool=pool,
                retry_delays=[0.02],
            ),
            timeout=30,
        )
    finally:
        await pool.aclose()

    assert len(sp_env.state.post_requests) >= 2
    # 边下边转重叠：第 0 个作品开始转写的时间，必须早于最后一个作品下载完成的时间
    assert len(orch.calls) == 25
    first_tr_start = min(c[1] for c in orch.calls)
    last_dl_end = max(sp_env.state.media_finish_times)
    assert first_tr_start < last_dl_end, f"未观察到边下边转重叠: first_tr={first_tr_start}, last_dl={last_dl_end}"

    row = _get_row(sp_env.db_file, tid)
    payload = json.loads(row["payload"])
    assert row["status"] == "COMPLETED"
    assert "manual_required" not in json.dumps(payload, ensure_ascii=False)
    rs = payload["result_summary"]
    ledger_sum = payload["pipeline_progress"]["ledger"]
    assert rs == {"success": 25, "skipped": 0, "failed": 0, "total": 25}
    assert ledger_sum["success"] == 25 and ledger_sum["failed"] == 0 and ledger_sum["skipped"] == 0
    assert (
        ledger_sum["success"] + ledger_sum["skipped"] + ledger_sum["failed"]
        + ledger_sum["running"] + ledger_sum["pending"]
        == ledger_sum["discovered"]
    )

    conn = sqlite3.connect(str(sp_env.db_file))
    try:
        assets = conn.execute(
            "SELECT asset_id, video_status, transcript_status, transcript_path FROM media_assets WHERE creator_uid = ?",
            (UID,),
        ).fetchall()
        assert len(assets) == 25
        for asset_id, vs, ts, tp in assets:
            assert vs == "archived" and ts == "completed"
            assert tp and not Path(tp).is_absolute()
            resolved = (sp_env.tr_dir / tp).resolve()
            assert resolved.is_file() and resolved.is_relative_to(sp_env.tr_dir.resolve())
            r = sp_env.client.get(f"/api/v1/assets/{asset_id}/transcript")
            assert r.status_code == 200
            assert "真实的转写文本内容" in r.json()["content"]

        lft = conn.execute("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,)).fetchone()[0]
        assert lft
    finally:
        conn.close()

    # 所有 mp4 已删除
    folder = next(sp_env.dl_dir.iterdir())
    assert list(folder.glob("*.mp4")) == []
    assert all(a not in {p.name for p in folder.glob("*.mp4")} for a in aids)


@pytest.mark.asyncio
async def test_auto_delete_false_keeps_mp4_and_auto_transcribe_false_only_downloads(sp_env):
    aids = _fill_awemes(sp_env.state, sp_env.port, 6)
    sp_env.set_setting("auto_delete", False)
    tid1 = "task-keep-mp4"
    _seed_task(sp_env, tid1, mode="missing")
    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid1
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w, tid1, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool.aclose()
    folder = next(sp_env.dl_dir.iterdir())
    mp4s = list(folder.glob("*.mp4"))
    assert len(mp4s) == 6
    row1 = _get_row(sp_env.db_file, tid1)
    assert row1["status"] == "COMPLETED"

    # 只下载模式：所有条目 completed 或 skipped，本地 mp4 保留且不触发转写
    sp_env.set_setting("auto_transcribe", False)
    sp_env.set_setting("auto_delete", False)
    tid2 = "task-only-download"
    _seed_task(sp_env, tid2, mode="missing")
    pool2 = _make_pool()
    w2 = CreatorSyncWorker()
    w2._task_id = tid2
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w2, tid2, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, forbid_calls=True),
                cookie_pool=pool2, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool2.aclose()
    row2 = _get_row(sp_env.db_file, tid2)
    assert row2["status"] == "COMPLETED"
    payload2 = json.loads(row2["payload"])
    assert payload2["result_summary"]["success"] + payload2["result_summary"]["skipped"] == 6
    counts_before = dict(sp_env.state.media_counts)

    # 同一任务模拟重启再跑：本地已有合法 mp4 且 prior completed，不重下 CDN
    with task_ledger.ledger_conn() as conn:
        conn.execute("UPDATE task_queue SET status = 'RUNNING', progress = 0.1 WHERE task_id = ?", (tid2,))
    pool3 = _make_pool()
    w3 = CreatorSyncWorker()
    w3._task_id = tid2
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w3, tid2, uid=UID, mode="missing",
                cookie_pool=pool3, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool3.aclose()
    assert sp_env.state.media_counts == counts_before
    assert _get_row(sp_env.db_file, tid2)["status"] == "COMPLETED"
    assert set(aids) == set(counts_before.keys())


@pytest.mark.asyncio
async def test_target_only_reconcile_debt_closure_and_last_fetch_time(sp_env):
    aids = _fill_awemes(sp_env.state, sp_env.port, 4)
    fail_aid = aids[2]
    sp_env.state.always_500.add(fail_aid)

    # 历史 video_metadata 遗留缺失 + 已归档资产：都不应进 missing_items
    archived_aid = _aid(777)
    tr_file = sp_env.tr_dir / "archived_ok.md"
    tr_file.write_text("已归档文稿", encoding="utf-8")
    conn = open_db_connection()
    try:
        conn.execute(
            "INSERT INTO video_metadata (aweme_id, uid, nickname, desc) VALUES ('9999999999999999999', ?, ?, '历史遗留')",
            (UID, NICK),
        )
        conn.execute(
            "INSERT INTO media_assets (asset_id, creator_uid, title, video_path, video_status, transcript_status, transcript_path) "
            "VALUES (?, ?, '已归档', '博主A/gone.mp4', 'archived', 'completed', 'archived_ok.md')",
            (archived_aid, UID),
        )
        conn.commit()
    finally:
        conn.close()

    tid1 = "task-debt-1"
    _seed_task(sp_env, tid1, mode="incremental")
    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid1
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w, tid1, uid=UID, mode="incremental",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool, retry_delays=[0.01, 0.01],
            ),
            timeout=20,
        )
    finally:
        await pool.aclose()

    row1 = _get_row(sp_env.db_file, tid1)
    assert row1["status"] == "PARTIAL_FAILED"
    p1 = json.loads(row1["payload"])
    missing_ids = {m["aweme_id"] for m in p1["missing_items"]}
    assert missing_ids == {fail_aid}
    assert "9999999999999999999" not in json.dumps(p1["missing_items"])
    assert archived_aid not in json.dumps(p1["missing_items"])
    assert "manual_required" not in json.dumps(p1, ensure_ascii=False)

    debt_raw = core_config.get_runtime_setting(f"sync_debt:{UID}", "[]")
    assert fail_aid in json.loads(debt_raw)

    conn = sqlite3.connect(str(sp_env.db_file))
    lft1 = conn.execute("SELECT last_fetch_time FROM creators WHERE uid = ?", (UID,)).fetchone()[0]
    conn.close()
    assert lft1

    # 推进水位到未来，使下一轮列表页不包含欠账作品，强制走 /detail/ 补拉欠账闭环
    future_iso = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    conn = open_db_connection()
    conn.execute("UPDATE creators SET last_fetch_time = ? WHERE uid = ?", (future_iso, UID))
    conn.commit()
    conn.close()

    sp_env.state.always_500.discard(fail_aid)
    tid2 = "task-debt-2"
    _seed_task(sp_env, tid2, mode="incremental")
    pool2 = _make_pool()
    w2 = CreatorSyncWorker()
    w2._task_id = tid2
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w2, tid2, uid=UID, mode="incremental",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool2, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool2.aclose()

    row2 = _get_row(sp_env.db_file, tid2)
    assert row2["status"] == "COMPLETED"
    assert json.loads(core_config.get_runtime_setting(f"sync_debt:{UID}", "[]")) == []
    assert any(r["aweme_id"] == fail_aid for r in sp_env.state.detail_requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_mode", ["status8", "http403"])
async def test_cookie_expires_on_second_page_rotates_and_preserves_cursor(sp_env, fail_mode):
    aids = _fill_awemes(sp_env.state, sp_env.port, 25)
    # 第 1 页第 20 条的 create_time(ms) 即第 2 页 cursor
    cursor2 = int(sp_env.state.awemes[19]["create_time"]) * 1000
    sp_env.state.expire_a_on_cursor = cursor2
    sp_env.state.expire_a_http_status = 403 if fail_mode == "http403" else 200

    tid = f"task-cookie-rotate-{fail_mode}"
    _seed_task(sp_env, tid, mode="missing")
    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w, tid, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool, retry_delays=[0.01],
            ),
            timeout=25,
        )
    finally:
        await pool.aclose()

    assert _get_row(sp_env.db_file, tid)["status"] == "COMPLETED"
    conn = sqlite3.connect(str(sp_env.db_file))
    acc_status = dict(
        conn.execute("SELECT account_id, status FROM Accounts_Pool WHERE platform = 'douyin'").fetchall()
    )
    conn.close()
    assert acc_status["acc-a"] == "expired"
    assert acc_status["acc-b"] == "active"

    # 第 2 页 cursor 失败重试前后保持一致
    c2_reqs = [r for r in sp_env.state.post_requests if r["cursor"] == cursor2]
    assert len(c2_reqs) >= 2
    assert all(r["cursor"] == cursor2 for r in c2_reqs)
    expected_outcome = "http403" if fail_mode == "http403" else "status8"
    assert c2_reqs[0]["outcome"] == expected_outcome
    assert any(r["cookie_state"] == "active" and i > 0 for i, r in enumerate(c2_reqs))
    assert len(aids) == 25


@pytest.mark.asyncio
async def test_blocked_cookie_rotates_without_marking_expired_and_does_not_pollute_lru(sp_env):
    _fill_awemes(sp_env.state, sp_env.port, 5)
    conn = sqlite3.connect(str(sp_env.db_file))
    before_last_used = conn.execute("SELECT last_used FROM Accounts_Pool WHERE account_id = 'acc-a'").fetchone()[0]
    conn.close()
    assert before_last_used is None

    # A 在自检接口被风控拦截（403 blocked），业务接口返回 403；B 正常
    sp_env.state.set_cookie_state(CK_A, "blocked")
    tid = "task-cookie-blocked"
    _seed_task(sp_env, tid, mode="missing")
    pool = _make_pool()
    await pool.start()
    # pool.start() 只标记选中的 acc-a 已使用，不能把未选中的 acc-b 的 last_used 也刷新
    conn = sqlite3.connect(str(sp_env.db_file))
    b_used = conn.execute("SELECT last_used FROM Accounts_Pool WHERE account_id = 'acc-b'").fetchone()[0]
    conn.close()
    assert b_used is None
    await pool.aclose()

    # 重置 A 的 last_used，保证流水线首次仍从 A 开始，先触发 blocked 再轮换到 B
    conn = sqlite3.connect(str(sp_env.db_file))
    conn.execute("UPDATE Accounts_Pool SET last_used = NULL WHERE account_id = 'acc-a'")
    conn.commit()
    conn.close()

    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w, tid, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool.aclose()

    assert _get_row(sp_env.db_file, tid)["status"] == "COMPLETED"
    conn = sqlite3.connect(str(sp_env.db_file))
    acc_status = dict(
        conn.execute("SELECT account_id, status FROM Accounts_Pool WHERE platform = 'douyin'").fetchall()
    )
    conn.close()
    # 防误标核心断言：被风控（blocked）≠ 登录过期（expired），acc-a 在库中必须保持 active
    assert acc_status["acc-a"] == "active"
    assert acc_status["acc-b"] == "active"
    assert any(r["outcome"] == "http403_blocked" for r in sp_env.state.post_requests)
    assert any(r["cookie_state"] == "active" and r["outcome"] == "ok" for r in sp_env.state.post_requests)

@pytest.mark.asyncio
async def test_all_cookies_unavailable_suspends_then_auto_recovers(sp_env):
    _fill_awemes(sp_env.state, sp_env.port, 5)
    sp_env.state.set_cookie_state(CK_A, "expired")
    sp_env.state.set_cookie_state(CK_B, "expired")

    tid = "task-cookie-suspend"
    _seed_task(sp_env, tid, mode="missing")
    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w, tid, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool, retry_delays=[0.01],
            ),
            timeout=10,
        )
    finally:
        await pool.aclose()

    row = _get_row(sp_env.db_file, tid)
    assert row["status"] == "PAUSED"
    detail = sp_env.client.get(f"/api/v1/tasks/{tid}").json()
    assert detail["status"] == "PAUSED"
    assert detail.get("suspend_reason") == pq.SUSPEND_COOKIE_REASON

    # 自检一直 invalid 时不恢复；新增有效 Cookie C 后自动恢复为 PENDING（无需手动 resume）
    d = pq.PersistentQueueDispatcher()
    d._checker_override = lambda cookie, timeout=6.0: asyncio.sleep(0, result=SimpleNamespace(valid=False))
    assert await d._maybe_resume_cookie_suspended() == 0
    assert _get_row(sp_env.db_file, tid)["status"] == "PAUSED"

    # 通过真实设置接口添加 Cookie C（服务端自检 C 为 valid）
    resp = sp_env.client.post(
        "/api/v1/settings/douyin",
        json={"cookie_string": CK_C, "remark": "新Cookie C"},
    )
    assert resp.status_code == 200, resp.text
    sp_env.state.set_cookie_state(CK_C, "active")

    from media_tools.douyin.core.cookie_check import check_douyin_cookie

    d._checker_override = check_douyin_cookie
    d._cookie_check_requested = True
    resumed = await d._maybe_resume_cookie_suspended()
    assert resumed == 1
    assert _get_row(sp_env.db_file, tid)["status"] == "PENDING"
    assert "suspend_reason" not in json.loads(_get_row(sp_env.db_file, tid)["payload"])

    # 续跑至 COMPLETED
    pool2 = _make_pool()
    w2 = CreatorSyncWorker()
    w2._task_id = tid
    with task_ledger.ledger_conn() as conn:
        conn.execute("UPDATE task_queue SET status = 'RUNNING' WHERE task_id = ?", (tid,))
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w2, tid, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool2, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool2.aclose()
    assert _get_row(sp_env.db_file, tid)["status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_pause_cancellation_cleans_part_files(sp_env):
    _fill_awemes(sp_env.state, sp_env.port, 6)
    for aid in list(sp_env.state.details.keys()):
        sp_env.state.slow_ids.add(aid)

    sp_env.set_setting("auto_pipeline_enabled", True)
    tid = "task-pause-stream"
    _seed_task(sp_env, tid, mode="missing")

    import media_tools.download.native.cookie_pool as cp_mod

    real_pool_cls = cp_mod.DouyinCookiePoolSession
    pools = []

    def pool_factory(**kwargs):
        kwargs["config_cookie"] = ""
        p = real_pool_cls(**kwargs)
        pools.append(p)
        return p

    # run_creator_stream_sync 内部以默认构造器创建 pool 时，通过替换 stream_pipeline 的引用注入 config_cookie=""
    from media_tools.creators import stream_pipeline as sp_mod

    orig_ctor = sp_mod.DouyinCookiePoolSession
    sp_mod.DouyinCookiePoolSession = pool_factory
    try:
        w = CreatorSyncWorker()
        worker_task = asyncio.create_task(w.execute(tid, uid=UID, mode="missing"))
        # 等至少一个 .part 文件出现（下载已开始）
        folder = sp_env.dl_dir / NICK
        deadline = time.time() + 8
        while time.time() < deadline and not list(folder.glob("*.part")):
            await asyncio.sleep(0.05)
        assert list(folder.glob("*.part")), "预期下载中已产生 .part 临时文件"

        request_task_pause(tid)
        set_cancel_event(tid)
        worker_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker_task
    finally:
        sp_mod.DouyinCookiePoolSession = orig_ctor
        _ = pools
        clear_task_pause_request(tid)
        from media_tools.douyin.core.cancel_registry import clear_cancel_event

        clear_cancel_event(tid)

    assert _get_row(sp_env.db_file, tid)["status"] == "PAUSED"
    assert list(sp_env.dl_dir.rglob("*.part")) == []


async def _run_pages(env, task_id, pages, detail=None):
    _seed_task(env, task_id, mode="incremental")
    worker = CreatorSyncWorker()
    worker._task_id = task_id
    gateway = SimpleNamespace(
        fetch_user_post_page=AsyncMock(side_effect=pages), fetch_aweme_detail=AsyncMock(side_effect=detail),
    )
    pool = SimpleNamespace(start=AsyncMock(), headers={}, gateway=gateway)
    await run_creator_stream_sync(
        worker, task_id, uid=UID, mode="incremental", cookie_pool=pool, retry_delays=[],
        orchestrator_factory=lambda: _FakeOrch(env.tr_dir, delay=0),
    )
    return gateway


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_page", [False, True])
async def test_old_pinned_post_does_not_hide_newer_videos_or_advance_incomplete_sync(sp_env, broken_page):
    previous = datetime.now(UTC) - timedelta(days=7)
    with sqlite3.connect(sp_env.db_file) as conn:
        conn.execute("UPDATE creators SET last_fetch_time=? WHERE uid=?", (previous.isoformat(), UID))
    recent = int(previous.timestamp()) + 3 * 86400
    old = _raw_aweme(_aid(1), recent - 30 * 86400, port=sp_env.port)
    first = _raw_aweme(_aid(2), recent, port=sp_env.port)
    second = _raw_aweme(_aid(3), recent - 3600, port=sp_env.port)
    pages = [
        {"aweme_list": [old, first], "has_more": 1, "max_cursor": recent * 1000},
        RuntimeError("第二页中断") if broken_page else {"aweme_list": [second], "has_more": 0},
    ]
    task_id = "task-old-pin"
    gateway = await _run_pages(sp_env, task_id, pages)
    assert gateway.fetch_user_post_page.await_count == 2
    row = _get_row(sp_env.db_file, task_id)
    assert row["status"] == ("PARTIAL_FAILED" if broken_page else "COMPLETED")
    assert json.loads(row["payload"])["_list_complete"] is not broken_page
    items = task_ledger.load_items_map_sync([task_id])[task_id]
    assert {item["aweme_id"] for item in items} == ({_aid(2)} if broken_page else {_aid(2), _aid(3)})
    with sqlite3.connect(sp_env.db_file) as conn:
        watermark = conn.execute("SELECT last_fetch_time FROM creators WHERE uid=?", (UID,)).fetchone()[0]
    if broken_page:
        assert watermark == previous.isoformat()
        assert "第二页中断" in row["error_msg"]
    else:
        assert watermark != previous.isoformat()


@pytest.mark.asyncio
async def test_debt_batch_limit_preserves_all_failures_and_rotates_retries(sp_env):
    ids = [_aid(index) for index in range(51)]
    timestamp = int(time.time()) - 86400
    posts = [{**_raw_aweme(aid, timestamp), "video": {}} for aid in ids]
    await _run_pages(sp_env, "debt-initial", [{"aweme_list": posts, "has_more": 0}])
    key = f"sync_debt:{UID}"
    initial = json.loads(core_config.get_runtime_setting(key))
    assert set(initial) == set(ids)

    async def fail_detail(aid, **kwargs):
        return {**_raw_aweme(aid, timestamp + 3600), "video": {}}

    gateway = await _run_pages(sp_env, "debt-retry", [{"aweme_list": [], "has_more": 0}], fail_detail)
    assert gateway.fetch_aweme_detail.await_count == 50
    remaining = json.loads(core_config.get_runtime_setting(key))
    assert remaining[0] == initial[-1]
    assert set(remaining) == set(ids)
    with sqlite3.connect(sp_env.db_file) as conn:
        watermark = conn.execute("SELECT last_fetch_time FROM creators WHERE uid=?", (UID,)).fetchone()[0]
    assert int(datetime.fromisoformat(watermark).replace(tzinfo=UTC).timestamp()) == timestamp


@pytest.mark.asyncio
@pytest.mark.parametrize("detail_error", ["exception", "wrong_id"])
async def test_debt_detail_failure_is_reported_and_retained(sp_env, detail_error):
    debt_id = _aid(1)
    key = f"sync_debt:{UID}"
    core_config.set_runtime_setting(key, json.dumps([debt_id]))

    async def fail_detail(aid, **kwargs):
        if detail_error == "exception":
            raise RuntimeError("详情服务异常")
        return _raw_aweme(_aid(2), int(time.time()), port=sp_env.port)

    task_id = "debt-detail-failed"
    await _run_pages(sp_env, task_id, [{"aweme_list": [], "has_more": 0}], fail_detail)
    row = _get_row(sp_env.db_file, task_id)
    assert row["status"] == "PARTIAL_FAILED"
    payload = json.loads(row["payload"])
    assert payload["_list_complete"] is True
    assert [item["aweme_id"] for item in payload["missing_items"]] == [debt_id]
    assert payload["missing_items"][0]["error_type"] == "detail_error"
    assert json.loads(core_config.get_runtime_setting(key)) == [debt_id]
    assert not list(sp_env.dl_dir.rglob("*.mp4"))


@pytest.mark.asyncio
async def test_archive_failure_keeps_source_mp4_and_marks_archive_error(sp_env, monkeypatch):
    aids = _fill_awemes(sp_env.state, sp_env.port, 3)
    tid = "task-archive-fail"
    _seed_task(sp_env, tid, mode="missing")

    from media_tools.assets.service import MediaAssetService

    monkeypatch.setattr(MediaAssetService, "archive_completed_transcript", staticmethod(lambda *a, **kw: 0))

    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w, tid, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, delay=0.01),
                cookie_pool=pool, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool.aclose()

    row = _get_row(sp_env.db_file, tid)
    assert row["status"] == "PARTIAL_FAILED"
    mp4s = list(sp_env.dl_dir.rglob("*.mp4"))
    assert len(mp4s) == 3
    items = task_ledger.load_items_map_sync([tid])[tid]
    assert all(it["status"] == "failed" and it["error_type"] == "archive_error" for it in items)
    assert set(aids)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "archive_error", "cleanup_error"])
async def test_existing_local_mp4_with_existing_transcript_archives_without_retranscribe(sp_env, monkeypatch, failure):
    from media_tools.assets.service import MediaAssetService

    if failure == "archive_error":
        monkeypatch.setattr(MediaAssetService, "archive_completed_transcript", lambda *args, **kwargs: 0)
    if failure == "cleanup_error":
        original_unlink = Path.unlink

        def refuse_video_delete(path, **kwargs):
            if path.suffix == ".mp4":
                raise PermissionError("无法删除源文件")
            return original_unlink(path, **kwargs)

        monkeypatch.setattr(Path, "unlink", refuse_video_delete)
    aids = _fill_awemes(sp_env.state, sp_env.port, 2)
    folder = sp_env.dl_dir / NICK
    folder.mkdir(parents=True, exist_ok=True)
    for aid in aids:
        vp = folder / f"{aid}_已有.mp4"
        vp.write_bytes(MP4_BYTES)
        tp = sp_env.tr_dir / f"{aid}_已有.md"
        tp.write_text("已有文稿正文", encoding="utf-8")
        rel_vp = f"{NICK}/{vp.name}"
        conn = open_db_connection()
        conn.execute(
            "INSERT INTO media_assets (asset_id, creator_uid, title, video_path, video_status, transcript_status, transcript_path) "
            "VALUES (?, ?, '已有', ?, 'downloaded', 'completed', ?)",
            (aid, UID, rel_vp, tp.name),
        )
        conn.commit()
        conn.close()

    tid = "task-existing-tp"
    _seed_task(sp_env, tid, mode="missing")
    pool = _make_pool()
    w = CreatorSyncWorker()
    w._task_id = tid
    try:
        await asyncio.wait_for(
            run_creator_stream_sync(
                w, tid, uid=UID, mode="missing",
                orchestrator_factory=lambda: _FakeOrch(sp_env.tr_dir, forbid_calls=True),
                cookie_pool=pool, retry_delays=[0.01],
            ),
            timeout=20,
        )
    finally:
        await pool.aclose()

    row = _get_row(sp_env.db_file, tid)
    assert sp_env.state.media_counts == {}
    if failure:
        assert row["status"] == "PARTIAL_FAILED"
        items = task_ledger.load_items_map_sync([tid])[tid]
        assert all(item["error_type"] == failure and Path(item["local_path"]).is_file() for item in items)
        assert set(json.loads(core_config.get_runtime_setting(f"sync_debt:{UID}"))) == set(aids)
        with sqlite3.connect(sp_env.db_file) as conn:
            assert conn.execute("SELECT count(*) FROM media_assets WHERE video_status='downloaded'").fetchone()[0] == 2
    else:
        assert row["status"] == "COMPLETED"
        assert list(sp_env.dl_dir.rglob("*.mp4")) == []
