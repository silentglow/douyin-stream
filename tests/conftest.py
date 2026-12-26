"""在测试模块导入前隔离默认数据库，包括没有显式 DB fixture 的用例。"""

import tempfile
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    directory = tempfile.TemporaryDirectory(prefix="media-tools-tests-")
    config.add_cleanup(directory.cleanup)
    path = str(Path(directory.name) / "test.db")
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setenv("MEDIA_TOOLS_DB_PATH", path)

    from media_tools.store import db

    patch.setattr(db, "_db_path", path)
    config.add_cleanup(db.close_db_connection)
    db.init_db(path)

    from f2.apps.douyin.utils import TokenManager

    patch.setattr(TokenManager, "gen_real_msToken", classmethod(lambda cls: cls.gen_false_msToken()))
