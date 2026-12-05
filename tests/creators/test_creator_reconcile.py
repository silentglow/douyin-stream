from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest


def _make_conn(rows: list[tuple]) -> sqlite3.Connection:
    """rows: (asset_id, title, video_path, video_status, transcript_status, transcript_path)"""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE creators (
          uid TEXT PRIMARY KEY,
          nickname TEXT,
          sec_user_id TEXT,
          platform TEXT,
          sync_status TEXT,
          avatar TEXT,
          bio TEXT,
          homepage_url TEXT,
          last_fetch_time TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE media_assets (
          asset_id TEXT PRIMARY KEY,
          creator_uid TEXT,
          source_url TEXT,
          title TEXT,
          duration INTEGER,
          video_path TEXT,
          video_status TEXT DEFAULT 'pending',
          transcript_path TEXT,
          transcript_status TEXT DEFAULT 'none',
          create_time TEXT,
          update_time TEXT,
          is_read INTEGER DEFAULT 0,
          is_starred INTEGER DEFAULT 0,
          folder_path TEXT,
          transcript_preview TEXT,
          transcript_text TEXT,
          transcript_last_error TEXT,
          transcript_error_type TEXT,
          transcript_retry_count INTEGER DEFAULT 0,
          transcript_failed_at TEXT,
          last_task_id TEXT,
          source_platform TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO creators(uid, nickname, sec_user_id, platform, sync_status) "
        "VALUES('c1', 'alice', 's1', 'douyin', 'active')"
    )
    for asset_id, title, video_path, video_status, transcript_status, transcript_path in rows:
        conn.execute(
            """INSERT INTO media_assets
               (asset_id, creator_uid, title, video_path, video_status,
                transcript_status, transcript_path)
               VALUES(?, 'c1', ?, ?, ?, ?, ?)""",
            (asset_id, title, video_path, video_status, transcript_status, transcript_path),
        )
    conn.commit()
    return conn


@pytest.fixture()
def env(tmp_path, monkeypatch):
    downloads = tmp_path / "downloads"
    transcripts = tmp_path / "transcripts"
    (downloads / "alice").mkdir(parents=True)
    (transcripts / "alice").mkdir(parents=True)

    state: dict[str, object] = {}

    def _install(conn):  # noqa: ANN001
        state["conn"] = conn

        @contextmanager
        def _get_conn():  # noqa: ANN001
            yield conn

        monkeypatch.setattr("media_tools.creators.reconcile.get_db_connection", _get_conn)
        monkeypatch.setattr("media_tools.creators.folders.get_download_path", lambda: downloads)
        monkeypatch.setattr("media_tools.creators.folders.get_transcripts_path", lambda: transcripts)
        monkeypatch.setattr("media_tools.creators.reconcile.get_download_path", lambda: downloads)
        monkeypatch.setattr("media_tools.creators.reconcile.get_transcripts_path", lambda: transcripts)
        return conn

    return downloads, transcripts, _install, state


def _write_video(downloads: Path, name: str, sub: str = "alice") -> Path:
    p = downloads / sub / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"fake-video")
    return p


def test_reconcile_marks_record_without_disk_file_as_missing(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    conn = _make_conn(
        [
            ("a1", "gone", "alice/gone.mp4", "downloaded", "pending", None),
        ]
    )
    install(conn)

    report = reconcile_creator("c1", apply=True)

    assert report["missing_marked"] == 1
    assert report["missing_total"] == 1
    assert conn.execute("SELECT video_status FROM media_assets WHERE asset_id='a1'").fetchone()[0] == "missing"


def test_reconcile_keeps_present_file_and_repairs_stale_path(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    _write_video(downloads, "kept.mp4", sub="alice/nested")
    conn = _make_conn(
        [
            # 文件还在原路径：完全不动
            ("a1", "kept", "alice/nested/kept.mp4", "downloaded", "pending", None),
            # 记录路径过期，但同目录下能按文件名找回
            ("a2", "moved", "alice/old/moved.mp4", "downloaded", "pending", None),
        ]
    )
    _write_video(downloads, "moved.mp4", sub="alice/new")
    install(conn)

    report = reconcile_creator("c1", apply=True)

    assert report["present"] == 2
    assert report["missing_marked"] == 0
    assert report["repaired_paths"] == 1
    row = conn.execute("SELECT video_path, video_status FROM media_assets WHERE asset_id='a2'").fetchone()
    assert row["video_status"] == "downloaded"
    assert row["video_path"] == str(Path("alice/new/moved.mp4"))


def test_reconcile_normalizes_to_archived_when_transcript_remains(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    (transcripts / "alice" / "done.md").write_text("ok", encoding="utf-8")
    conn = _make_conn(
        [
            ("a1", "done", "alice/done.mp4", "downloaded", "completed", "alice/done.md"),
        ]
    )
    install(conn)

    report = reconcile_creator("c1", apply=True)

    assert report["missing_marked"] == 0
    assert report["archived_normalized"] == 1
    assert conn.execute("SELECT video_status FROM media_assets WHERE asset_id='a1'").fetchone()[0] == "archived"


def test_reconcile_marks_pending_as_downloaded_when_file_exists(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    # 旧任务下载完成但状态没回写：video_path 为空，文件按标题落盘。
    _write_video(downloads, "already-here.mp4")
    conn = _make_conn(
        [
            ("a1", "already-here", None, "pending", "none", None),
        ]
    )
    install(conn)

    report = reconcile_creator("c1", apply=True)

    assert report["adopted"] == 1
    assert report["imported"] == 0
    row = conn.execute("SELECT video_status, video_path FROM media_assets WHERE asset_id='a1'").fetchone()
    assert row["video_status"] == "downloaded"
    assert row["video_path"] == str(Path("alice/already-here.mp4"))


def test_reconcile_restores_missing_asset_when_file_returns(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    _write_video(downloads, "back.mp4")
    conn = _make_conn(
        [
            ("a1", "back", "alice/back.mp4", "missing", "pending", None),
        ]
    )
    install(conn)

    report = reconcile_creator("c1", apply=True)

    assert report["restored"] == 1
    assert report["missing_marked"] == 0
    assert conn.execute("SELECT video_status FROM media_assets WHERE asset_id='a1'").fetchone()[0] == "downloaded"


def test_reconcile_imports_unregistered_disk_files(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    _write_video(downloads, "unregistered.mp4")
    (transcripts / "alice" / "unregistered.docx").write_text("ok", encoding="utf-8")
    _write_video(downloads, "no_transcript.mp4")
    conn = _make_conn([])
    install(conn)

    report = reconcile_creator("c1", apply=True)

    assert report["imported"] == 2
    rows = {
        row["title"]: row
        for row in conn.execute(
            "SELECT title, video_status, transcript_status, transcript_path, video_path "
            "FROM media_assets WHERE creator_uid='c1'"
        )
    }
    assert rows["unregistered"]["video_status"] == "downloaded"
    assert rows["unregistered"]["transcript_status"] == "completed"
    assert rows["unregistered"]["transcript_path"] == str(Path("alice/unregistered.docx"))
    assert rows["unregistered"]["video_path"] == str(Path("alice/unregistered.mp4"))
    assert rows["no_transcript"]["transcript_status"] == "pending"
    assert rows["no_transcript"]["transcript_path"] is None


def test_reconcile_keeps_relative_video_path_when_config_is_relative(tmp_path, monkeypatch) -> None:
    """配置里的 downloads 是相对路径时，不能把相对 video_path 误改成绝对路径。"""
    from media_tools.creators.reconcile import reconcile_creator

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data/downloads/alice").mkdir(parents=True)
    (tmp_path / "data/downloads/alice/a.mp4").write_bytes(b"x")
    (tmp_path / "transcripts/alice").mkdir(parents=True)

    conn = _make_conn([("a1", "a", "alice/a.mp4", "downloaded", "pending", None)])

    @contextmanager
    def _get_conn():  # noqa: ANN001
        yield conn

    monkeypatch.setattr("media_tools.creators.reconcile.get_db_connection", _get_conn)
    monkeypatch.setattr("media_tools.creators.reconcile.get_download_path", lambda: Path("data/downloads"))
    monkeypatch.setattr("media_tools.creators.reconcile.get_transcripts_path", lambda: Path("transcripts"))
    monkeypatch.setattr("media_tools.creators.folders.get_download_path", lambda: Path("data/downloads"))
    monkeypatch.setattr("media_tools.creators.folders.get_transcripts_path", lambda: Path("transcripts"))

    report = reconcile_creator("c1", apply=True)

    assert report["repaired_paths"] == 0
    assert report["changes"] == 0
    assert conn.execute("SELECT video_path FROM media_assets WHERE asset_id='a1'").fetchone()[0] == "alice/a.mp4"


def test_reconcile_archives_pending_record_that_already_has_transcript(env) -> None:
    """历史转写留下“没下载但文稿已完成”的记录，应归为已归档，不再算未下载。"""
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    (transcripts / "alice" / "legacy.md").write_text("ok", encoding="utf-8")
    conn = _make_conn(
        [
            ("a1", "legacy", None, "pending", "completed", "alice/legacy.md"),
            # 文稿缺失的 pending 记录保持原样，仍应算未下载
            ("a2", "still-pending", None, "pending", "completed", "alice/nope.md"),
        ]
    )
    install(conn)

    report = reconcile_creator("c1", apply=True)

    assert report["pending_archived"] == 1
    assert report["changes"] == 1
    rows = {
        row["asset_id"]: row["video_status"] for row in conn.execute("SELECT asset_id, video_status FROM media_assets")
    }
    assert rows["a1"] == "archived"
    assert rows["a2"] == "pending"


def test_reconcile_preview_does_not_write(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    _write_video(downloads, "unregistered.mp4")
    conn = _make_conn(
        [
            ("a1", "gone", "alice/gone.mp4", "downloaded", "pending", None),
        ]
    )
    install(conn)

    preview = reconcile_creator("c1", apply=False)

    assert preview["missing_marked"] == 1
    assert preview["imported"] == 1
    assert preview["applied"] is False
    # 预览不落库
    assert conn.execute("SELECT video_status FROM media_assets WHERE asset_id='a1'").fetchone()[0] == "downloaded"
    count = conn.execute("SELECT COUNT(1) FROM media_assets").fetchone()[0]
    assert count == 1


def test_reconcile_import_is_idempotent(env) -> None:
    from media_tools.creators.reconcile import reconcile_creator

    downloads, transcripts, install, _ = env
    _write_video(downloads, "unregistered.mp4")
    conn = _make_conn([])
    install(conn)

    assert reconcile_creator("c1", apply=True)["imported"] == 1
    second = reconcile_creator("c1", apply=True)

    assert second["imported"] == 0
    assert second["changes"] == 0
    assert conn.execute("SELECT COUNT(1) FROM media_assets").fetchone()[0] == 1
