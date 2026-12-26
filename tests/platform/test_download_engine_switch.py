from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from media_tools.api.app import app
from media_tools.core import config as core_config
from media_tools.store import db as store_db


@pytest.fixture()
def switch_db(tmp_path: Path):
    db_file = tmp_path / "switch.db"
    prev_path = store_db.get_db_path()
    store_db.set_db_path(str(db_file))
    store_db.close_db_connection()
    store_db.reset_db_cache()
    store_db.init_db(str(db_file))
    core_config._settings_cache.clear()
    try:
        yield
    finally:
        store_db.close_db_connection()
        store_db.set_db_path(prev_path)
        store_db.reset_db_cache()
        core_config._settings_cache.clear()


def test_download_engine_defaults_to_f2(switch_db):
    assert core_config.get_runtime_setting("download_engine") == "f2"
    assert core_config.get_download_engine() == "f2"


def test_download_engine_only_native_for_exact_value(switch_db):
    for raw, expected in (
        ("native", "native"),
        ("NATIVE", "native"),
        (" native ", "native"),
        ("f2", "f2"),
        ("bogus", "f2"),
        ("", "f2"),
        ("native2", "f2"),
    ):
        core_config.set_runtime_setting("download_engine", raw)
        assert core_config.get_download_engine() == expected


def test_global_settings_download_engine_validation_and_roundtrip(switch_db):
    client = TestClient(app)
    with patch("media_tools.api.routers.settings.AccountRepository.list_by_platform", return_value=[]), patch(
        "media_tools.api.routers.settings.get_config"
    ) as mock_cfg, patch("media_tools.api.routers.settings.get_cookie_manager"), patch(
        "media_tools.api.routers.settings.has_qwen_auth_state", return_value=False
    ):
        mock_cfg.return_value.has_cookie.return_value = False
        mock_cfg.return_value.has_api_key.return_value = False

        resp = client.post("/api/v1/settings/global", json={"download_engine": "native"})
        assert resp.status_code == 200
        assert core_config.get_download_engine() == "native"

        bad = client.post("/api/v1/settings/global", json={"download_engine": "unknown"})
        assert bad.status_code == 400
        # 非法值不得污染已生效配置
        assert core_config.get_download_engine() == "native"

        back = client.post("/api/v1/settings/global", json={"download_engine": "f2"})
        assert back.status_code == 200
        assert core_config.get_download_engine() == "f2"
