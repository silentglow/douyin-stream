from __future__ import annotations

"""Common path utilities — 委托给统一配置系统。"""

from pathlib import Path


def get_project_root() -> Path:
    """Return the project root directory."""
    from media_tools.core.config import get_project_root as _get_project_root

    return _get_project_root()


def get_download_path() -> Path:
    """Return the downloads directory path."""
    from media_tools.core.config import get_download_path as _get_download_path

    return _get_download_path()


def get_db_path() -> Path:
    """Return the SQLite database file path."""
    from media_tools.core.config import get_db_path as _get_db_path

    return _get_db_path()


def get_transcripts_path() -> Path:
    """Return the transcripts directory path (configurable via SystemSettings)."""
    from media_tools.core.config import get_project_root as _get_project_root
    from media_tools.core.config import get_runtime_setting

    custom_dir = get_runtime_setting("transcript_output_dir", "").strip()
    if custom_dir:
        custom = Path(custom_dir)
        root = _get_project_root()
        # 旧配置可能把项目根目录本身当成输出目录，而实际文稿一直写在
        # <root>/transcripts 下。此时继续按根目录扫描会得到“0 个文稿”，
        # 因此统一归一到真实目录；其他自定义目录保持原样。
        try:
            if custom.resolve() == root.resolve() and (root / "transcripts").is_dir():
                return root / "transcripts"
        except OSError:
            pass
        return custom
    return _get_project_root() / "transcripts"
