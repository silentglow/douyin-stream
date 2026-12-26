from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from media_tools.scheduler.ops import cleanup_stale_tasks
from media_tools.scheduler.repository import TaskRepository
from media_tools.store import db as store_db


@pytest.fixture()
def _isolated_task_history_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "history.db"
    monkeypatch.setattr(store_db, "_db_path", str(db_path))
    store_db.close_db_connection()
    store_db.init_db(str(db_path))
    yield db_path
    store_db.close_db_connection()


def test_cleanup_stale_tasks_does_not_delete_media_assets(_isolated_task_history_db: Path) -> None:
    db_path = _isolated_task_history_db
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    now = "2026-04-27T00:00:00"
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO media_assets
            (asset_id, creator_uid, source_url, title, video_path, video_status, transcript_path, transcript_status, create_time, update_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "asset-1",
                "creator-1",
                "https://example.invalid",
                "t",
                "v.mp4",
                "deleted",
                "",
                "none",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT OR REPLACE INTO assets_fts(asset_id, title, transcript_text) VALUES (?, ?, ?)",
            ("asset-1", "t", ""),
        )
        conn.commit()

        cleanup_stale_tasks(conn)
        conn.commit()
        TaskRepository.clear_all_history()

        remaining_assets = conn.execute(
            "SELECT COUNT(1) AS c FROM media_assets WHERE asset_id = ?",
            ("asset-1",),
        ).fetchone()["c"]
        remaining_fts = conn.execute(
            "SELECT COUNT(1) AS c FROM assets_fts WHERE asset_id = ?",
            ("asset-1",),
        ).fetchone()["c"]

        assert remaining_assets == 1
        assert remaining_fts == 1
    finally:
        conn.close()
