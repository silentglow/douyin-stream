from __future__ import annotations

import pytest


def _patch(monkeypatch, *, root, setting):  # noqa: ANN001
    monkeypatch.setattr("media_tools.core.config.get_project_root", lambda: root)
    monkeypatch.setattr("media_tools.core.config.get_runtime_setting", lambda key, default="": setting)


def test_transcripts_path_defaults_to_project_transcripts(tmp_path, monkeypatch) -> None:
    from media_tools.common.paths import get_transcripts_path

    _patch(monkeypatch, root=tmp_path, setting="")

    assert get_transcripts_path() == tmp_path / "transcripts"


def test_transcripts_path_uses_custom_dir(tmp_path, monkeypatch) -> None:
    from media_tools.common.paths import get_transcripts_path
    from media_tools.core.config import load_pipeline_config

    custom = tmp_path / "custom-docs"
    custom.mkdir()
    _patch(monkeypatch, root=tmp_path, setting=str(custom))

    assert get_transcripts_path() == custom
    monkeypatch.delenv("PIPELINE_OUTPUT_DIR", raising=False)
    assert load_pipeline_config().output_dir == str(custom)
    monkeypatch.setenv("PIPELINE_OUTPUT_DIR", str(tmp_path / "override"))
    assert load_pipeline_config().output_dir == str(tmp_path / "override")


def test_transcripts_path_normalizes_project_root_setting(tmp_path, monkeypatch) -> None:
    """旧配置把项目根目录当输出目录时，实际文稿在 <root>/transcripts。"""
    from media_tools.common.paths import get_transcripts_path

    (tmp_path / "transcripts").mkdir()
    _patch(monkeypatch, root=tmp_path, setting=str(tmp_path))

    assert get_transcripts_path() == tmp_path / "transcripts"


def test_transcripts_path_keeps_root_setting_without_transcripts_dir(tmp_path, monkeypatch) -> None:
    from media_tools.common.paths import get_transcripts_path

    _patch(monkeypatch, root=tmp_path, setting=str(tmp_path))

    assert get_transcripts_path() == tmp_path
