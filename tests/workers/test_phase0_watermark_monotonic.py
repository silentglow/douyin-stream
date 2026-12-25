from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


# ---------------------------------------------------------------------------
# CreatorSyncWorker：进度单调不倒退 + 仅对账无缺失时推进 last_fetch_time
# ---------------------------------------------------------------------------
def _make_sync_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE creators (
          uid TEXT PRIMARY KEY,
          sec_user_id TEXT,
          nickname TEXT,
          platform TEXT,
          sync_status TEXT,
          last_fetch_time DATETIME
        );
        CREATE TABLE task_queue (
          task_id TEXT PRIMARY KEY,
          task_type TEXT,
          status TEXT,
          progress REAL,
          payload TEXT,
          error_msg TEXT,
          create_time TEXT,
          update_time TEXT
        );
        CREATE TABLE video_metadata (
          aweme_id TEXT PRIMARY KEY,
          uid TEXT NOT NULL,
          desc TEXT
        );
        CREATE TABLE media_assets (
          asset_id TEXT PRIMARY KEY,
          creator_uid TEXT,
          title TEXT,
          video_path TEXT,
          video_status TEXT,
          transcript_status TEXT
        );
        """
    )
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected_status,expect_watermark_update",
    [
        ("partial_missing", "PARTIAL_FAILED", False),
        ("all_missing", "FAILED", False),
        ("all_present", "COMPLETED", True),
    ],
)
async def test_creator_sync_watermark_only_advances_when_reconcile_clean(
    monkeypatch, scenario, expected_status, expect_watermark_update
) -> None:
    from media_tools.creators.sync import CreatorSyncWorker

    conn = _make_sync_conn()

    @contextlib.contextmanager
    def _cm():
        yield conn

    uid = "u123"
    old_watermark = "2026-12-01 08:00:00"
    conn.execute(
        "INSERT INTO creators(uid, sec_user_id, nickname, platform, sync_status, last_fetch_time) VALUES(?,?,?,?, 'active', ?)",
        (uid, "MS4wabc", "测试博主", "douyin", old_watermark),
    )
    conn.execute(
        "INSERT INTO task_queue(task_id, task_type, status, progress, payload) VALUES('cs1', 'creator_sync_incremental', 'RUNNING', 0.0, '{}')"
    )
    if scenario == "partial_missing":
        conn.execute("INSERT INTO video_metadata(aweme_id, uid, desc) VALUES('aw_ok', ?, '已下载视频')", (uid,))
        conn.execute("INSERT INTO video_metadata(aweme_id, uid, desc) VALUES('aw_missing', ?, '缺失视频')", (uid,))
        conn.execute(
            "INSERT INTO media_assets(asset_id, creator_uid, title, video_path, video_status, transcript_status) "
            "VALUES('aw_ok', ?, '已下载视频', 'alice/aw_ok.mp4', 'downloaded', 'success')",
            (uid,),
        )
    elif scenario == "all_missing":
        conn.execute("INSERT INTO video_metadata(aweme_id, uid, desc) VALUES('aw_missing', ?, '缺失视频')", (uid,))
    else:
        conn.execute("INSERT INTO video_metadata(aweme_id, uid, desc) VALUES('aw_ok', ?, '已下载视频')", (uid,))
        conn.execute(
            "INSERT INTO media_assets(asset_id, creator_uid, title, video_path, video_status, transcript_status) "
            "VALUES('aw_ok', ?, '已下载视频', 'alice/aw_ok.mp4', 'downloaded', 'success')",
            (uid,),
        )
    conn.commit()

    monkeypatch.setattr("media_tools.creators.sync.get_db_connection", _cm)
    monkeypatch.setattr("media_tools.scheduler.ops.get_db_connection", _cm)
    monkeypatch.setattr("media_tools.scheduler.repository.get_db_connection", _cm)
    monkeypatch.setattr("media_tools.scheduler.state.get_db_connection", _cm)
    monkeypatch.setattr("media_tools.scheduler.base._task_heartbeat", AsyncMock())
    monkeypatch.setattr("media_tools.creators.sync.get_runtime_setting_bool", lambda *a, **kw: False)
    monkeypatch.setattr("media_tools.creators.sync.get_download_progress", lambda tid: None)
    monkeypatch.setattr("media_tools.scheduler.ops.schedule_auto_retry", lambda *a, **kw: None)

    async def _download_impl(self, *a, **kw):
        await self.report_progress(0.5, "下载中", stage="download")
        return []

    monkeypatch.setattr(CreatorSyncWorker, "_download_douyin", _download_impl)
    monkeypatch.setattr(CreatorSyncWorker, "_fetch_avatar", AsyncMock(return_value=""))

    # 模拟对账 0.72 之后 transcribe_files 报 0.6 造成的进度倒退（通过直接调用 report_progress 验证单调性）
    worker = CreatorSyncWorker()
    await worker.execute("cs1", uid=uid, mode="incremental")

    row = conn.execute("SELECT status, progress, task_type FROM task_queue WHERE task_id = 'cs1'").fetchone()
    assert row["status"] == expected_status
    # DB task_type 列保持不变
    assert row["task_type"] == "creator_sync_incremental"
    creator_row = conn.execute("SELECT last_fetch_time FROM creators WHERE uid = ?", (uid,)).fetchone()
    if expect_watermark_update:
        assert creator_row["last_fetch_time"] != old_watermark
    else:
        assert creator_row["last_fetch_time"] == old_watermark
    conn.close()


@pytest.mark.asyncio
async def test_creator_sync_report_progress_is_monotonic(monkeypatch) -> None:
    from media_tools.creators.sync import CreatorSyncWorker

    reported: list[float] = []

    async def _fake_update(task_id, progress, msg, *args, **kwargs):
        reported.append(progress)

    monkeypatch.setattr("media_tools.creators.sync.update_task_progress", _fake_update)
    worker = CreatorSyncWorker()
    worker._task_id = "t1"
    await worker.report_progress(0.72, "对账完成")
    await worker.report_progress(0.6, "准备转写", stage="transcribe")
    await worker.report_progress(0.9, "转写完成")
    assert reported == [0.72, 0.72, 0.9]


@pytest.mark.asyncio
async def test_poll_download_handles_unknown_total_without_subtask_overwrite(monkeypatch) -> None:
    import asyncio

    from media_tools.creators.sync import CreatorSyncWorker

    calls: list[dict] = []
    worker = CreatorSyncWorker()
    worker._mode = "incremental"

    async def _fake_report(progress, message, **kwargs):
        calls.append({"progress": progress, "message": message, **kwargs})

    monkeypatch.setattr(worker, "report_progress", _fake_report)
    monkeypatch.setattr(
        "media_tools.creators.sync.get_download_progress",
        lambda tid: {
            "stage": "downloading",
            "download_progress": {"downloaded": 2, "skipped": 1, "total": 0, "current_video": "v1.mp4"},
        },
    )

    real_sleep = asyncio.sleep

    async def _stop_after_first(_seconds):
        # 第一次 sleep(2) 正常返回让循环跑一次，第二次抛 CancelledError 结束循环
        if not calls:
            await real_sleep(0)
            return
        raise asyncio.CancelledError()

    monkeypatch.setattr("media_tools.creators.sync.asyncio.sleep", _stop_after_first)
    with contextlib.suppress(asyncio.CancelledError):
        await worker._poll_download("task-x")

    assert len(calls) == 1
    call = calls[0]
    assert "/0" not in call["message"]
    assert call["progress"] > 0.1
    assert call["pipeline_progress"]["download"]["current_video_progress"] == 0.0
    assert "subtasks" not in call or not call["subtasks"]


# ---------------------------------------------------------------------------
# platform.douyin._download_with_stats：有 fetch_error 时不推进水位
# ---------------------------------------------------------------------------
class _FakeAwemeList:
    def __init__(self, items: list[dict]) -> None:
        self._items = items

    def _to_list(self) -> list[dict]:
        return self._items

    def _to_raw(self) -> dict:
        return {"aweme_list": self._items}


class _FakeAsyncUserDB:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeDownloader:
    async def create_download_tasks(self, kwargs, videos, user_path):
        return None


class _FakeHandler:
    def __init__(self, kwargs, fetch_error: Exception | None = None, items: list[dict] | None = None) -> None:
        self.kwargs = kwargs
        self.downloader = _FakeDownloader()
        self._fetch_error = fetch_error
        self._items = items or []

    async def get_or_add_user_data(self, kwargs, sec_user_id, db):
        return kwargs.get("_user_path") or Path("/tmp/fake_f2_user")

    async def fetch_user_post_videos(self, sec_user_id, max_counts=float("inf")):
        if self._fetch_error is not None:
            raise self._fetch_error
            yield  # pragma: no cover
        if self._items:
            yield _FakeAwemeList(self._items)


async def _run_download_with_stats(monkeypatch, tmp_path: Path, fetch_error: Exception | None) -> tuple[dict | bool, list]:
    import media_tools.platform.douyin as dy

    watermark_calls: list[tuple] = []

    monkeypatch.setattr(dy, "_get_f2_kwargs", lambda: {"cookie": "fake-cookie-value"})
    monkeypatch.setattr(dy, "_find_active_douyin_account_id_by_cookie", lambda c: "acc1")
    monkeypatch.setattr(
        dy,
        "get_config",
        lambda: SimpleNamespace(get_download_path=lambda: tmp_path / "downloads", get_db_path=lambda: tmp_path / "f2.db"),
    )
    monkeypatch.setattr(dy, "_ensure_f2_download_root", lambda p: p)
    monkeypatch.setattr(dy, "_create_video_metadata_table", lambda: None)
    monkeypatch.setattr(dy, "_get_user_info_from_db", lambda sec: ("u123", "测试博主", 10))
    monkeypatch.setattr(dy, "_scan_local_aweme_files", lambda p: (set(), set(), {}))
    monkeypatch.setattr(dy, "_load_db_downloaded_aweme_ids", lambda uid: set())
    monkeypatch.setattr(dy, "_save_video_metadata_from_raw", lambda raw, nick="": 0)
    monkeypatch.setattr(dy, "_select_videos_to_download", lambda vids, existing, corrupt: ([], 0))
    monkeypatch.setattr(dy, "_reorganize_files", lambda nick, uid: "alice")
    monkeypatch.setattr(dy, "_rename_videos_in_downloads", lambda nick, uid, p: "alice")
    monkeypatch.setattr(dy, "_sync_media_assets", lambda uid, nick, folder: None)
    monkeypatch.setattr(dy, "_update_last_fetch_time", lambda uid, folder: watermark_calls.append((uid, folder)))
    monkeypatch.setattr(dy, "_confirm_and_mark_douyin_expired", AsyncMock(return_value=False))

    import f2.apps.douyin.db as f2_db
    import f2.apps.douyin.handler as f2_handler
    import f2.apps.douyin.utils as f2_utils

    monkeypatch.setattr(f2_db, "AsyncUserDB", _FakeAsyncUserDB)

    class _BoundHandler(_FakeHandler):
        def __init__(self, kwargs):
            super().__init__(kwargs, fetch_error=fetch_error)

    monkeypatch.setattr(f2_handler, "DouyinHandler", _BoundHandler)
    monkeypatch.setattr(f2_utils.SecUserIdFetcher, "get_sec_user_id", AsyncMock(return_value="MS4w_test_sec"))

    res = await dy._download_with_stats("https://www.douyin.com/user/MS4w_test_sec", max_counts=5)
    return res, watermark_calls


@pytest.mark.asyncio
async def test_douyin_fetch_error_does_not_advance_watermark(monkeypatch, tmp_path: Path) -> None:
    res, watermark_calls = await _run_download_with_stats(monkeypatch, tmp_path, RuntimeError("网络中断/风控"))
    assert isinstance(res, dict)
    assert res["success"] is False
    assert watermark_calls == []


@pytest.mark.asyncio
async def test_douyin_clean_fetch_advances_watermark(monkeypatch, tmp_path: Path) -> None:
    res, watermark_calls = await _run_download_with_stats(monkeypatch, tmp_path, None)
    assert isinstance(res, dict)
    assert res["success"] is True
    assert watermark_calls == [("u123", "测试博主")]
