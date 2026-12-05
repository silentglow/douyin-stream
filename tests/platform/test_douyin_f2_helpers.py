from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from f2.apps.bark.utils import ClientConfManager as BarkClientConfManager

from media_tools.douyin.core.f2_helper import get_f2_kwargs
from media_tools.platform.douyin import _ensure_f2_download_root, _reset_f2_download_tasks


class F2HelperTests(unittest.TestCase):
    def _get_kwargs_with_cookie(
        self,
        cookie: str,
        headers: dict[str, str] | None = None,
    ) -> dict:
        class FakeConfig:
            def __init__(self, downloads_path: Path) -> None:
                self._downloads_path = downloads_path
                self.project_root = downloads_path.parent

            def get_cookie(self) -> str:
                return cookie

            def get_download_path(self) -> Path:
                return self._downloads_path

        with tempfile.TemporaryDirectory() as tmp_dir:
            downloads_path = Path(tmp_dir) / "downloads"
            fake_config = FakeConfig(downloads_path)

            with (
                patch("media_tools.douyin.core.f2_helper.get_config", return_value=fake_config),
                patch("media_tools.douyin.core.f2_helper.ConfigManager") as mock_config_manager,
                patch("media_tools.core.cookie_manager.CookieManager.get_cookie", return_value=None),
            ):
                mock_config_manager.return_value.config = {
                    "douyin": {
                        "headers": headers or {},
                        "max_tasks": 10,
                    }
                }

                return get_f2_kwargs()

    def test_get_f2_kwargs_adds_douyin_gateway_headers_from_cookie(self) -> None:
        cookie = "sessionid=abc; UIFID=uifid-value; ttwid=ttw"

        kwargs = self._get_kwargs_with_cookie(cookie)

        self.assertEqual(kwargs["headers"]["uifid"], "uifid-value")
        self.assertEqual(kwargs["headers"]["x-tt-argus"], "1")

    def test_get_f2_kwargs_preserves_explicit_gateway_headers(self) -> None:
        cookie = "UIFID=cookie-uifid; sessionid=abc"
        headers = {"uifid": "configured-uifid", "X-TT-Argus": "0"}

        kwargs = self._get_kwargs_with_cookie(cookie, headers)

        self.assertEqual(kwargs["headers"]["uifid"], "configured-uifid")
        self.assertEqual(kwargs["headers"]["X-TT-Argus"], "0")

    def test_get_f2_kwargs_uses_short_temp_naming_and_all_interval(self) -> None:
        class FakeConfig:
            def __init__(self, downloads_path: Path) -> None:
                self._downloads_path = downloads_path
                self.project_root = downloads_path.parent

            def get_cookie(self) -> str:
                return "cookie-value"

            def get_download_path(self) -> Path:
                return self._downloads_path

        with tempfile.TemporaryDirectory() as tmp_dir:
            downloads_path = Path(tmp_dir) / "downloads"
            fake_config = FakeConfig(downloads_path)

            with (
                patch("media_tools.douyin.core.f2_helper.get_config", return_value=fake_config),
                patch("media_tools.douyin.core.f2_helper.ConfigManager") as mock_config_manager,
                patch("media_tools.core.cookie_manager.CookieManager.get_cookie", return_value=None),
            ):
                mock_config_manager.return_value.config = {
                    "douyin": {
                        "headers": {"X-F2": "1"},
                        "max_tasks": 10,
                    }
                }

                kwargs = get_f2_kwargs()

        self.assertEqual(kwargs["app_name"], "douyin")
        self.assertEqual(kwargs["mode"], "post")
        self.assertEqual(kwargs["path"], str(downloads_path))
        self.assertEqual(kwargs["cookie"], "cookie-value")
        self.assertEqual(kwargs["interval"], "all")
        self.assertEqual(kwargs["naming"], "{aweme_id}")
        self.assertEqual(kwargs["headers"]["X-F2"], "1")
        self.assertFalse(BarkClientConfManager.enable_bark())

    def test_ensure_f2_download_root_preserves_in_progress_downloads(self) -> None:
        """并发同步时不能清空共享下载根目录，否则会删掉别人的 .tmp。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            downloads_path = Path(tmp_dir) / "downloads"
            root = downloads_path / "douyin"
            (root / "post" / "creator").mkdir(parents=True)
            in_progress = root / "post" / "creator" / "123_video.tmp"
            in_progress.write_text("partial", encoding="utf-8")

            prepared = _ensure_f2_download_root(downloads_path)

            self.assertEqual(prepared, root)
            self.assertTrue(prepared.exists())
            self.assertTrue(in_progress.exists())

    def test_reset_f2_download_tasks_cancels_pending_and_clears(self) -> None:
        """F2 失败后残留的任务必须清掉，否则后续 gather 会重抛旧异常。"""

        class FakeDownloader:
            def __init__(self, tasks: list[asyncio.Future]) -> None:
                self.download_tasks = tasks

        class FakeHandler:
            def __init__(self, tasks: list[asyncio.Future]) -> None:
                self.downloader = FakeDownloader(tasks)

        async def scenario() -> tuple[FakeHandler, asyncio.Task]:
            async def pending() -> None:
                await asyncio.sleep(60)

            task = asyncio.create_task(pending())
            done = asyncio.get_running_loop().create_future()
            done.set_result(None)
            handler = FakeHandler([task, done])

            await _reset_f2_download_tasks(handler)
            return handler, task

        handler, task = asyncio.run(scenario())

        self.assertEqual(handler.downloader.download_tasks, [])
        self.assertTrue(task.cancelled())


if __name__ == "__main__":
    unittest.main()
