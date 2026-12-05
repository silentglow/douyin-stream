from __future__ import annotations

"""创作者磁盘目录名解析。

下载器和转写器都把文件放在 ``downloads/<folder>`` / ``transcripts/<folder>``。
旧数据里 folder 可能是昵称、清洗后的昵称或 uid，这里按“实际存在优先”的顺序
挑一个，供对账、磁盘统计和扫描共用。
"""

import re
from typing import Any

from media_tools.common.paths import get_download_path, get_transcripts_path


def get_creator_folder_name(creator: dict[str, Any] | Any) -> str:
    def _get(key: str) -> str:
        if isinstance(creator, dict):
            return str(creator.get(key) or "").strip()
        return str(getattr(creator, key, "") or "").strip()

    nickname = _get("nickname")
    uid = _get("uid")

    candidates: list[str] = []
    if nickname:
        candidates.append(nickname)
        try:
            from media_tools.douyin.utils.config import sanitize_folder_name

            candidates.append(sanitize_folder_name(nickname))
        except ImportError:
            pass
        value = re.sub(r'[<>"/\\|?*]', "", nickname).strip()
        value = re.sub(r"\.+", "_", value).strip()
        if value:
            candidates.append(value)

    if uid:
        candidates.append(uid)

    seen: set[str] = set()
    deduped: list[str] = []
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            deduped.append(c)

    download_base = get_download_path()
    transcripts_base = get_transcripts_path()
    for c in deduped:
        if (download_base / c).exists() or (transcripts_base / c).exists():
            return c

    return deduped[0] if deduped else uid
