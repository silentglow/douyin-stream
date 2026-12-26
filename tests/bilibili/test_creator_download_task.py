from __future__ import annotations

import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, patch


class BilibiliCreatorDownloadTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_creator_download_triggers_transcribe_and_deletes_video_when_enabled(self) -> None:
        from media_tools.creators.sync import CreatorSyncWorker

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE creators (
              uid TEXT PRIMARY KEY,
              sec_user_id TEXT,
              nickname TEXT,
              platform TEXT,
              sync_status TEXT,
              last_fetch_time DATETIME
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE task_queue (
              task_id TEXT PRIMARY KEY,
              status TEXT,
              progress REAL,
              payload TEXT,
              error_msg TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE SystemSettings (
              key TEXT PRIMARY KEY,
              value TEXT
            )
            """
        )
        from media_tools.store.schema.assets import create_table as create_assets_table

        create_assets_table(conn)
        conn.execute("INSERT INTO SystemSettings (key, value) VALUES (?, ?)", ("auto_transcribe", "true"))
        conn.execute("INSERT INTO SystemSettings (key, value) VALUES (?, ?)", ("auto_delete", "true"))

        creator_uid = "bilibili:596133959"
        conn.execute(
            "INSERT INTO creators (uid, sec_user_id, nickname, platform, sync_status) VALUES (?, ?, ?, ?, 'active')",
            (creator_uid, "596133959", "TestUP", "bilibili"),
        )
        task_id = "task-1"
        conn.execute(
            "INSERT INTO task_queue (task_id, status, progress, payload) VALUES (?, 'RUNNING', 0.0, '{}')",
            (task_id,),
        )
        conn.commit()

        import tempfile

        tmp_dir = tempfile.TemporaryDirectory(prefix="mt_bili_test_")
        self.addCleanup(tmp_dir.cleanup)
        tmp_root = Path(tmp_dir.name)
        transcripts_root = tmp_root / "transcripts"
        transcripts_root.mkdir(parents=True, exist_ok=True)
        tmp_video = tmp_root / "123456789012345678.mp4"
        tmp_video.write_bytes(b"ok")
        (transcripts_root / "bili_test.md").write_text("# ok", encoding="utf-8")
        conn.execute(
            "INSERT INTO media_assets (asset_id, creator_uid, title, video_path, video_status, transcript_status) "
            "VALUES (?, ?, ?, ?, 'downloaded', 'completed')",
            ("123456789012345678", creator_uid, "bili_test", tmp_video.name),
        )
        conn.commit()

        SimpleNamespace(is_auto_transcribe=lambda: True, is_auto_delete_video=lambda: True)
        from media_tools.transcribe.models import BatchReport

        report = BatchReport(total=1, success=1, failed=0)
        report.results.append({"video_path": str(tmp_video), "success": True, "error": None, "error_type": "none"})
        orchestrator = SimpleNamespace(transcribe_batch=AsyncMock(return_value=report))

        target_conn = conn

        class _NonClosingConn:
            def __getattr__(self, name):
                return getattr(target_conn, name)

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    target_conn.commit()
                else:
                    target_conn.rollback()
                return False

        @contextmanager
        def _open_test_db(*_a, **_kw):
            yield target_conn

        non_closing = _NonClosingConn()
        with (
            patch("media_tools.creators.sync.get_db_connection", return_value=conn),
            patch("media_tools.core.config.get_db_connection", return_value=conn),
            patch("media_tools.scheduler.ops.get_db_connection", return_value=conn),
            patch("media_tools.assets.service.get_db_connection", return_value=non_closing),
            patch("media_tools.assets.service.open_db_connection", side_effect=_open_test_db),
            patch("media_tools.core.config.get_download_path", return_value=tmp_root),
            patch("media_tools.common.paths.get_transcripts_path", return_value=transcripts_root),
            patch(
                "media_tools.creators.sync.update_task_progress",
                new=AsyncMock(),
            ),
            patch(
                "media_tools.scheduler.base._task_heartbeat",
                new=AsyncMock(),
            ),
            patch(
                "media_tools.creators.sync.asyncio.to_thread",
                new=AsyncMock(return_value={"success": True, "new_files": [str(tmp_video)]}),
            ),
            patch(
                "media_tools.transcribe.service.create_orchestrator",
                return_value=orchestrator,
            ),
        ):
            await CreatorSyncWorker().execute(task_id, uid=creator_uid, mode="incremental")

        orchestrator.transcribe_batch.assert_awaited_once()
        self.assertFalse(tmp_video.exists())

        # 第二段：mark_archived 返回 0（未命中记录）时源视频必须保留
        tmp_video2 = tmp_root / "223456789012345678.mp4"
        tmp_video2.write_bytes(b"ok")
        conn.execute("DELETE FROM media_assets")
        conn.commit()
        report2 = BatchReport(total=1, success=1, failed=0)
        report2.results.append({"video_path": str(tmp_video2), "success": True, "error": None, "error_type": "none"})
        orch2 = SimpleNamespace(transcribe_batch=AsyncMock(return_value=report2))
        with (
            patch("media_tools.creators.sync.get_db_connection", return_value=conn),
            patch("media_tools.core.config.get_db_connection", return_value=conn),
            patch("media_tools.scheduler.ops.get_db_connection", return_value=conn),
            patch("media_tools.assets.service.get_db_connection", return_value=non_closing),
            patch("media_tools.assets.service.open_db_connection", side_effect=_open_test_db),
            patch("media_tools.creators.sync.update_task_progress", new=AsyncMock()),
            patch("media_tools.scheduler.base._task_heartbeat", new=AsyncMock()),
            patch(
                "media_tools.creators.sync.asyncio.to_thread",
                new=AsyncMock(return_value={"success": True, "new_files": [str(tmp_video2)]}),
            ),
            patch("media_tools.transcribe.service.create_orchestrator", return_value=orch2),
            patch(
                "media_tools.assets.service.MediaAssetService.mark_archived",
                return_value=0,
            ),
            patch("media_tools.core.config.is_auto_pipeline_enabled", return_value=False),
        ):
            await CreatorSyncWorker().execute(task_id, uid=creator_uid, mode="incremental")

        self.assertTrue(tmp_video2.exists())


if __name__ == "__main__":
    unittest.main()
