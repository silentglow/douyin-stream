from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from unittest.mock import patch


def _make_conn() -> sqlite3.Connection:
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
          last_fetch_time TEXT,
          auto_sync INTEGER DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE media_assets (
          asset_id TEXT PRIMARY KEY,
          creator_uid TEXT,
          video_status TEXT,
          transcript_status TEXT,
          is_read BOOLEAN DEFAULT 0
        )
        """
    )
    conn.execute(
        "INSERT INTO creators(uid, nickname, sec_user_id, platform, sync_status) "
        "VALUES('c1', 'alice', 's1', 'douyin', 'active')"
    )
    conn.execute(
        "INSERT INTO creators(uid, nickname, sec_user_id, platform, sync_status) "
        "VALUES('c2', 'empty', 's2', 'douyin', 'active')"
    )
    assets = [
        # asset_id, creator, video_status, transcript_status
        ("a1", "c1", "downloaded", "pending"),
        ("a2", "c1", "downloaded", "completed"),
        ("a3", "c1", "downloaded", "failed"),
        ("a4", "c1", "pending", "none"),
        ("a5", "c1", "corrupt_file", "pending"),
        ("a6", "c1", "archived", "completed"),
    ]
    conn.executemany(
        "INSERT INTO media_assets(asset_id, creator_uid, video_status, transcript_status) VALUES(?,?,?,?)",
        assets,
    )
    conn.commit()
    return conn


def test_creator_stats_distinguish_downloaded_pending_and_not_downloaded() -> None:
    from media_tools.creators.repository import CreatorRepository

    conn = _make_conn()

    @contextmanager
    def _get_conn():  # noqa: ANN001
        yield conn

    with patch("media_tools.creators.repository.get_db_connection", _get_conn):
        rows = {row["uid"]: row for row in CreatorRepository.list_with_stats()}

    alice = rows["c1"]
    assert alice["asset_count"] == 6
    assert alice["downloaded_videos_count"] == 4
    assert alice["transcript_completed_count"] == 2
    # 只有“已下载但未完成”的才算待转写
    assert alice["transcript_pending_count"] == 1
    assert alice["transcript_failed_count"] == 1
    # 只有元数据、视频没下载的单独统计
    assert alice["not_downloaded_count"] == 2

    empty = rows["c2"]
    assert empty["asset_count"] == 0
    assert empty["not_downloaded_count"] == 0


def test_count_pending_transcribe_excludes_never_downloaded() -> None:
    from media_tools.assets.repository import AssetRepository

    conn = _make_conn()

    @contextmanager
    def _get_conn():  # noqa: ANN001
        yield conn

    with patch("media_tools.assets.repository.get_db_connection", _get_conn):
        # a1(pending) + a3(failed) 已下载；a4/a5 只有元数据，不能算待转写
        assert AssetRepository.count_pending_transcribe_by_creator("c1") == 2
