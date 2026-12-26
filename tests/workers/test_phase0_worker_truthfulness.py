from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def _make_db(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE task_queue (
          task_id TEXT PRIMARY KEY,
          task_type TEXT,
          payload TEXT,
          status TEXT,
          progress REAL,
          error_msg TEXT,
          create_time TEXT,
          update_time TEXT,
          auto_retry INTEGER DEFAULT 0
        );
        CREATE TABLE media_assets (
          asset_id TEXT PRIMARY KEY,
          creator_uid TEXT,
          source_url TEXT,
          title TEXT,
          video_path TEXT,
          video_status TEXT,
          transcript_status TEXT,
          transcript_path TEXT,
          transcript_last_error TEXT,
          folder_path TEXT,
          create_time TEXT,
          update_time TEXT
        );
        CREATE TABLE creators (
          uid TEXT PRIMARY KEY,
          sec_user_id TEXT,
          nickname TEXT,
          platform TEXT,
          sync_status TEXT,
          last_fetch_time DATETIME
        );
        CREATE TABLE video_metadata (
          aweme_id TEXT PRIMARY KEY,
          uid TEXT NOT NULL,
          desc TEXT
        );
        """
    )
    return conn


def _wire_db(monkeypatch, conn: sqlite3.Connection) -> None:
    @contextlib.contextmanager
    def _cm():
        with conn:
            yield conn

    for mod in (
        "media_tools.scheduler.ops",
        "media_tools.scheduler.repository",
        "media_tools.scheduler.state",
        "media_tools.creators.sync",
        "media_tools.workers.creator_transcribe_worker",
        "media_tools.assets.service",
        "media_tools.store.db",
    ):
        monkeypatch.setattr(f"{mod}.get_db_connection", _cm)
    monkeypatch.setattr("media_tools.scheduler.base._task_heartbeat", AsyncMock())


def _insert_task(conn: sqlite3.Connection, task_id: str, task_type: str) -> None:
    conn.execute(
        "INSERT INTO task_queue(task_id, task_type, status, progress, payload, create_time, update_time) "
        "VALUES(?,?, 'RUNNING', 0.05, '{}', '2026-12-26T00:00:00', '2026-12-26T00:00:00')",
        (task_id, task_type),
    )
    conn.commit()


def _get_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
    assert row is not None
    return row


# ---------------------------------------------------------------------------
# PipelineWorker：下载失败不再当“未找到新视频”成功完成，取消走 CANCELLED
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,expected_status,expect_cancel",
    [
        ({"success_count": 0, "failed_count": 0, "error": "cookie 失效"}, "FAILED", False),
        ({"success_count": 0, "failed_count": 0, "cancelled": True}, "CANCELLED", True),
        ({"success_count": 0, "failed_count": 0}, "COMPLETED", False),
    ],
)
async def test_pipeline_worker_single_truthful_outcomes(monkeypatch, result, expected_status, expect_cancel) -> None:
    from media_tools.workers.pipeline_worker import PipelineWorker

    conn = _make_db()
    _wire_db(monkeypatch, conn)
    monkeypatch.setattr("media_tools.scheduler.ops.schedule_auto_retry", lambda *a, **kw: None)
    monkeypatch.setattr("media_tools.workers.pipeline_worker.run_pipeline_for_user", AsyncMock(return_value=result))

    _insert_task(conn, "p1", "pipeline")
    req = SimpleNamespace(url="https://www.douyin.com/user/123", max_counts=5, auto_delete=False)
    worker = PipelineWorker()
    if expect_cancel:
        with pytest.raises(asyncio.CancelledError):
            await worker.execute("p1", req=req)
    else:
        await worker.execute("p1", req=req)

    row = _get_task(conn, "p1")
    assert row["status"] == expected_status
    if expected_status == "FAILED":
        assert row["error_msg"] == "cookie 失效"
    conn.close()


# ---------------------------------------------------------------------------
# DownloadWorker：按子任务成功/失败三态收尾
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dl_ret,expected_status",
    [
        (
            {
                "success_count": 2,
                "failed_count": 0,
                "total": 2,
                "subtasks": [
                    {"title": "u1", "status": "completed"},
                    {"title": "u2", "status": "completed"},
                ],
            },
            "COMPLETED",
        ),
        (
            {
                "success_count": 1,
                "failed_count": 1,
                "total": 2,
                "subtasks": [
                    {"title": "u1", "status": "completed"},
                    {"title": "u2", "status": "failed", "error": "403"},
                ],
            },
            "PARTIAL_FAILED",
        ),
        (
            {
                "success_count": 0,
                "failed_count": 2,
                "total": 2,
                "subtasks": [
                    {"title": "u1", "status": "failed", "error": "403"},
                    {"title": "u2", "status": "failed", "error": "403"},
                ],
            },
            "FAILED",
        ),
    ],
)
async def test_download_worker_three_way_finalize(monkeypatch, dl_ret, expected_status) -> None:
    from media_tools.download.worker import DownloadWorker

    conn = _make_db()
    _wire_db(monkeypatch, conn)
    monkeypatch.setattr("media_tools.scheduler.ops.schedule_auto_retry", lambda *a, **kw: None)
    monkeypatch.setattr("media_tools.download.worker.run_download_only", AsyncMock(return_value=dl_ret))

    _insert_task(conn, "d1", "download")
    req = SimpleNamespace(video_urls=["u1", "u2"])
    await DownloadWorker().execute("d1", req=req)

    row = _get_task(conn, "d1")
    assert row["status"] == expected_status
    payload = json.loads(row["payload"])
    assert payload["result_summary"]["success"] == dl_ret["success_count"]
    assert payload["result_summary"]["failed"] == dl_ret["failed_count"]
    assert payload["subtasks"] == dl_ret["subtasks"]
    conn.close()


# ---------------------------------------------------------------------------
# CreatorTranscribeWorker：先归档后删除；无法确认归档时保留源文件
# ---------------------------------------------------------------------------
def _setup_creator_transcribe(monkeypatch, tmp_path: Path, video_status: str | None) -> tuple[sqlite3.Connection, Path]:
    downloads = tmp_path / "downloads"
    transcripts = tmp_path / "transcripts"
    (downloads / "alice").mkdir(parents=True)
    video = downloads / "alice" / "a.mp4"
    video.write_bytes(b"video-data")
    wav = downloads / "alice" / "a.wav"
    wav.write_bytes(b"audio-data")
    transcripts.mkdir()
    transcript = transcripts / "a.md"
    transcript.write_text("正文", encoding="utf-8")
    db_file = str(tmp_path / "creator.db")
    monkeypatch.setattr("media_tools.store.db._db_path", db_file)
    monkeypatch.setattr("media_tools.common.paths.get_transcripts_path", lambda: transcripts)
    conn = _make_db(db_file)
    if video_status is not None:
        conn.execute(
            "INSERT INTO media_assets(asset_id, creator_uid, source_url, title, video_path, video_status, transcript_status, folder_path) "
            "VALUES('a1', 'u1', '', 'a', 'alice/a.mp4', ?, 'pending', 'alice')",
            (video_status,),
        )
    _insert_task(conn, "ct1", "creator_transcribe")
    conn.commit()

    _wire_db(monkeypatch, conn)
    monkeypatch.setattr("media_tools.scheduler.ops.schedule_auto_retry", lambda *a, **kw: None)
    monkeypatch.setattr("media_tools.workers.creator_transcribe_worker.get_download_path", lambda: downloads)
    monkeypatch.setattr("media_tools.workers.creator_transcribe_worker.get_transcripts_path", lambda: transcripts)
    monkeypatch.setattr("media_tools.core.config.get_download_path", lambda: downloads)
    monkeypatch.setenv("MEDIA_TOOLS_CLEANUP_RETRY_DELAY", "0")

    async def _fake_transcribe(file_paths, update_progress_fn=None, delete_after=False, task_id=None):
        return {
            "success_count": 1,
            "failed_count": 0,
            "total": 1,
            "success_paths": [str(video)],
            "transcript_files": {str(video): str(transcript)},
            "failed_paths": [],
            "subtasks": [],
        }

    monkeypatch.setattr("media_tools.workers.creator_transcribe_worker.run_local_transcribe", _fake_transcribe)
    monkeypatch.setattr(
        "media_tools.workers.creator_transcribe_worker._discover_creator_files",
        lambda uid: ([str(video)], []),
    )
    return conn, video


@pytest.mark.asyncio
async def test_creator_transcribe_archives_db_before_deleting_source(monkeypatch, tmp_path: Path) -> None:
    conn, video = _setup_creator_transcribe(monkeypatch, tmp_path, "downloaded")
    observed_status_at_delete: list[str | None] = []
    real_unlink = Path.unlink

    def _spy_unlink(self: Path, missing_ok: bool = False):
        if self == video:
            row = conn.execute("SELECT video_status FROM media_assets WHERE asset_id = 'a1'").fetchone()
            observed_status_at_delete.append(row["video_status"] if row else None)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _spy_unlink)
    from media_tools.workers.creator_transcribe_worker import CreatorTranscribeWorker

    await CreatorTranscribeWorker().execute("ct1", uid="u1", delete_after=True)

    assert observed_status_at_delete == ["archived"]
    assert not video.exists()
    row = _get_task(conn, "ct1")
    assert row["status"] == "COMPLETED"
    assert json.loads(row["payload"])["cleanup_skipped_unarchived_count"] == 0
    conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("video_status", ["missing", None, "downloaded"])
async def test_creator_transcribe_keeps_source_when_archive_cannot_be_confirmed(
    monkeypatch, tmp_path: Path, video_status
) -> None:
    conn, video = _setup_creator_transcribe(monkeypatch, tmp_path, video_status)
    if video_status == "downloaded":
        (tmp_path / "transcripts" / "a.md").unlink()
    from media_tools.workers.creator_transcribe_worker import CreatorTranscribeWorker

    await CreatorTranscribeWorker().execute("ct1", uid="u1", delete_after=True)

    assert video.exists(), "未确认归档的源文件不应被删除"
    assert (video.parent / "a.wav").exists(), "伴生临时文件也不应被删除"
    row = _get_task(conn, "ct1")
    payload = json.loads(row["payload"])
    assert payload["cleanup_skipped_unarchived_count"] == 1
    assert "未确认归档" in payload["msg"]
    conn.close()


@pytest.mark.asyncio
async def test_creator_transcribe_partial_failure_does_not_report_full_progress(monkeypatch, tmp_path: Path) -> None:
    conn, video = _setup_creator_transcribe(monkeypatch, tmp_path, "downloaded")

    async def _partial_transcribe(file_paths, update_progress_fn=None, delete_after=False, task_id=None):
        return {
            "success_count": 1,
            "failed_count": 1,
            "total": 2,
            "success_paths": [str(video)],
            "failed_paths": [str(video) + ".2"],
            "subtasks": [],
        }

    monkeypatch.setattr("media_tools.workers.creator_transcribe_worker.run_local_transcribe", _partial_transcribe)
    from media_tools.workers.creator_transcribe_worker import CreatorTranscribeWorker

    await CreatorTranscribeWorker().execute("ct1", uid="u1", delete_after=False)

    row = _get_task(conn, "ct1")
    assert row["status"] == "PARTIAL_FAILED"
    assert row["progress"] == pytest.approx(0.5)
    payload = json.loads(row["payload"])
    assert payload["pipeline_progress"]["transcribe"] == {"done": 1, "total": 2}
    assert video.exists()
    conn.close()


# ---------------------------------------------------------------------------
# run_pipeline_for_user / run_download_only：超时、取消、下载失败不预上报 1.0 done
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dl_return",
    [
        {"success": False, "error": "cookie 失效", "new_files": []},
        False,
    ],
)
async def test_run_pipeline_download_error_does_not_report_done(monkeypatch, dl_return) -> None:
    from media_tools.transcribe.worker import run_pipeline_for_user

    progress_calls: list[tuple] = []

    async def _track(*args, **kwargs):
        progress_calls.append(args)

    async def _fake_to_thread(fn, *args, **kwargs):
        return dl_return

    monkeypatch.setattr("asyncio.to_thread", _fake_to_thread)
    monkeypatch.setattr("media_tools.download.service.resolve_platform", lambda u: "douyin")
    monkeypatch.setattr("media_tools.transcribe.worker._find_existing_videos_for_pipeline", lambda u, p: [])

    ret = await run_pipeline_for_user("https://www.douyin.com/user/1", 5, _track)
    assert ret.get("error")
    assert not any(len(c) >= 3 and c[0] == 1.0 and c[2] == "done" for c in progress_calls)


@pytest.mark.asyncio
async def test_run_pipeline_timeout_does_not_report_progress_one(monkeypatch) -> None:
    from media_tools.transcribe.worker import run_pipeline_for_user

    progress_calls: list[tuple] = []

    async def _track(*args, **kwargs):
        progress_calls.append(args)

    async def _fake_to_thread(fn, *args, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr("asyncio.to_thread", _fake_to_thread)
    monkeypatch.setattr("media_tools.download.service.resolve_platform", lambda u: "douyin")

    ret = await run_pipeline_for_user("https://www.douyin.com/user/1", 5, _track)
    assert ret["error"] == "下载超时"
    assert not any(len(c) >= 1 and c[0] == 1.0 for c in progress_calls)


@pytest.mark.asyncio
async def test_run_pipeline_cancelled_does_not_report_progress_one(monkeypatch) -> None:
    from media_tools.download.service import DownloadResult
    from media_tools.transcribe.worker import run_pipeline_for_user

    progress_calls: list[tuple] = []

    async def _track(*args, **kwargs):
        progress_calls.append(args)

    async def _fake_to_thread(fn, *args, **kwargs):
        return DownloadResult(success=False, raw={"cancelled": True})

    monkeypatch.setattr("asyncio.to_thread", _fake_to_thread)
    monkeypatch.setattr("media_tools.download.service.resolve_platform", lambda u: "douyin")

    ret = await run_pipeline_for_user("https://www.douyin.com/user/1", 5, _track)
    assert ret.get("cancelled") is True
    assert not any(len(c) >= 1 and c[0] == 1.0 for c in progress_calls)


@pytest.mark.asyncio
async def test_run_download_only_collects_subtasks_without_premature_one(monkeypatch) -> None:
    from media_tools.download.service import DownloadResult
    from media_tools.transcribe.worker import run_download_only

    progress_calls: list[tuple] = []
    returns = [
        DownloadResult(success=True, error=""),
        DownloadResult(success=False, error="403 Forbidden"),
    ]

    async def _track(*args, **kwargs):
        progress_calls.append(args)

    async def _fake_to_thread(fn, *args, **kwargs):
        return returns.pop(0)

    monkeypatch.setattr("asyncio.to_thread", _fake_to_thread)

    ret = await run_download_only(["https://v/1", "https://v/2"], _track)
    assert ret["success_count"] == 1
    assert ret["failed_count"] == 1
    assert ret["total"] == 2
    assert ret["subtasks"][0]["status"] == "completed"
    assert ret["subtasks"][1]["status"] == "failed"
    assert ret["subtasks"][1]["error"] == "403 Forbidden"
    # 不再由 worker 内部提前报 1.0 done（终态由 DownloadWorker 的三态 finalize_* 决定）
    assert not any(len(c) >= 1 and c[0] == 1.0 for c in progress_calls)


@pytest.mark.asyncio
async def test_run_local_transcribe_reports_actual_success_count(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from media_tools.transcribe.worker import run_local_transcribe

    v1 = tmp_path / "v1.mp4"
    v2 = tmp_path / "v2.mp4"
    v1.write_bytes(b"1")
    v2.write_bytes(b"2")

    progress_calls: list[tuple] = []

    async def _track(*args, **kwargs):
        progress_calls.append((args, kwargs))

    class _FakeOrchestrator:
        on_progress = None

        async def transcribe_batch(self, paths, resume=False):
            return SimpleNamespace(
                success=1,
                failed=1,
                results=[
                    {"video_path": str(v1), "success": True, "transcript_path": ""},
                    {"video_path": str(v2), "success": False, "error": "boom", "error_type": "api"},
                ],
            )

    monkeypatch.setattr(
        "media_tools.transcribe.worker.filter_supported_media_paths",
        lambda paths: [Path(p) for p in paths],
    )
    monkeypatch.setattr(
        "media_tools.core.config.load_pipeline_config",
        lambda: SimpleNamespace(output_dir=str(tmp_path), concurrency=2),
    )
    monkeypatch.setattr("media_tools.transcribe.service.create_orchestrator", lambda *a, **kw: _FakeOrchestrator())

    ret = await run_local_transcribe([str(v1), str(v2)], _track, delete_after=False)
    assert ret["success_count"] == 1 and ret["failed_count"] == 1
    pp_calls = [
        (kw.get("pipeline_progress") if kw.get("pipeline_progress") is not None else (args[3] if len(args) >= 4 else None))
        for args, kw in progress_calls
    ]
    pp_calls = [p for p in pp_calls if p]
    assert pp_calls, "应上报 pipeline_progress"
    last = pp_calls[-1]["transcribe"]
    assert last == {"done": 1, "total": 2}
