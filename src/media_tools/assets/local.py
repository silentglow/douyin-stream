import sqlite3
from datetime import datetime
from pathlib import Path

from media_tools.common.paths import get_download_path
from media_tools.store.db import get_db_connection, local_asset_id

LOCAL_CREATOR_UID = "local:upload"
LOCAL_CREATOR_NAME = "本地上传"


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _compute_folder_path(file_path: Path, directory_root: str | None) -> str:
    try:
        p = file_path.resolve()
        parent_name = p.parent.name
        return parent_name if parent_name else "根目录"
    except (OSError, ValueError):
        return "(其他)"


def _owned_by_creator(conn: sqlite3.Connection, path: Path) -> bool:
    """该文件是否已经被某个创作者素材登记过（而不是本地：上传）。

    只按「路径真的指向这个文件」判断，避免同名文件被误判。
    """
    rows = conn.execute(
        """
        SELECT video_path FROM media_assets
        WHERE creator_uid != ?
          AND (video_path LIKE ? ESCAPE '\\' OR title = ?)
        """,
        (LOCAL_CREATOR_UID, f"%{_escape_like(path.name)}", path.stem),
    ).fetchall()
    target = path.resolve()
    downloads_dir = get_download_path()
    for row in rows:
        raw = str(row["video_path"] if isinstance(row, sqlite3.Row) else row[0] or "")
        if not raw:
            continue
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = downloads_dir / candidate
        try:
            if candidate.resolve() == target:
                return True
        except OSError:
            continue
    return False


def _register_local_assets(file_paths: list[str], delete_after: bool, directory_root: str | None = None) -> None:
    now = datetime.now().isoformat()
    with get_db_connection() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            INSERT OR IGNORE INTO creators (uid, sec_user_id, nickname, platform, sync_status, last_fetch_time)
            VALUES (?, ?, ?, ?, 'active', ?)
            """,
            (LOCAL_CREATOR_UID, "", LOCAL_CREATOR_NAME, "local", now),
        )
        for raw_path in file_paths:
            path = Path(raw_path)
            if not path.exists():
                continue
            # 重新转写创作者素材时，同一个视频已经属于某位创作者；这里再插入一条
            # local:upload 会制造重复记录，转写完成后的“按文件名回填”还可能优先
            # 命中这条更新时间更晚的副本，导致原素材一直停在未转写。
            if _owned_by_creator(conn, path):
                continue
            asset_id = local_asset_id(str(path))
            folder_path = _compute_folder_path(path, directory_root)
            conn.execute(
                """
                INSERT OR IGNORE INTO media_assets
                (asset_id, creator_uid, source_url, title, video_status, transcript_status, folder_path, create_time, update_time)
                VALUES (?, ?, ?, ?, 'downloaded', 'pending', ?, ?, ?)
                """,
                (asset_id, LOCAL_CREATOR_UID, str(path.resolve()), path.stem, folder_path, now, now),
            )
        conn.commit()
