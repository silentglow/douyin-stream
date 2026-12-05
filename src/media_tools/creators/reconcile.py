from __future__ import annotations

"""创作者本地文件对账。

数据库记录的是“曾经下载/转写过”，磁盘记录的是“现在真的有什么”。
手动移动、删除文件，或历史任务部分失败后，两者会长期不一致。本模块以创建
者的目录为准做一次可预览、可回滚（只改状态、不删文件）的对账：

- 有记录、没文件：``downloaded`` → ``missing``（如果文稿还在则规范为 ``archived``）
- 有文件、路径过期：把 ``video_path`` 修回实际位置
- 之前标记为 ``missing``、现在文件又回来了：恢复为 ``downloaded``
- 磁盘上有、数据库没登记：回填为一条 ``downloaded`` 素材

只处理创作者自己的目录，不扫描下载根目录，也不会删除任何文件。
"""

import logging
import re
import sqlite3
import uuid as _uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from media_tools.assets.file_ops import _resolve_asset_video_file, get_source_url_column
from media_tools.common.paths import get_download_path, get_transcripts_path
from media_tools.creators.folders import get_creator_folder_name
from media_tools.store.db import get_db_connection, resolve_safe_path
from media_tools.transcribe.media_extensions import MEDIA_EXTENSIONS

logger = logging.getLogger(__name__)

_SUFFIX_RE = re.compile(r"_\d+$")
_TRANSCRIPT_SUFFIXES = {".md", ".docx"}
_LOCAL_CREATOR_PREFIX = "local:"


def _normalize_stem(value: str) -> str:
    return _SUFFIX_RE.sub("", (value or "").strip()).lower()


def _scan_media_files(folder: Path) -> dict[str, Path]:
    """扫描创作者目录下的视频文件，key 为归一化后的文件名（去掉 _1 后缀）。"""
    files: dict[str, Path] = {}
    if not folder.is_dir():
        return files
    exts = {e.lower() for e in MEDIA_EXTENSIONS}
    try:
        for p in folder.rglob("*"):
            if not p.is_file() or ".split_cache" in p.parts:
                continue
            if p.suffix.lower() not in exts:
                continue
            files.setdefault(_normalize_stem(p.stem), p)
    except OSError as e:
        logger.warning(f"扫描下载目录失败: {folder}: {e}")
    return files


def _scan_transcripts(folder: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    if not folder.is_dir():
        return files
    try:
        for p in folder.rglob("*"):
            if not p.is_file() or ".cache" in p.parts:
                continue
            if p.suffix.lower() in _TRANSCRIPT_SUFFIXES:
                files.setdefault(_normalize_stem(p.stem), p)
    except OSError as e:
        logger.warning(f"扫描文稿目录失败: {folder}: {e}")
    return files


def _transcript_exists(path_str: str | None, transcripts_dir: Path) -> bool:
    if not path_str:
        return False
    raw = Path(path_str)
    if raw.is_absolute():
        return raw.exists()
    resolved = resolve_safe_path(transcripts_dir, path_str)
    return bool(resolved and resolved.exists())


def _relative_or_original(path: Path, downloads_dir: Path) -> str:
    try:
        return str(path.relative_to(downloads_dir))
    except ValueError:
        return str(path)


def _creator_row(conn: sqlite3.Connection, uid: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT uid, nickname, platform, sec_user_id FROM creators WHERE uid = ? LIMIT 1",
        (uid,),
    ).fetchone()
    if not row:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    columns = [d[0] for d in conn.execute("SELECT * FROM creators LIMIT 0").description]
    return dict(zip(columns, row, strict=False))


def reconcile_creator(uid: str, *, apply: bool = False) -> dict[str, Any]:
    """对账单个创作者。

    ``apply=False`` 只返回将要发生的变更（预览）；``apply=True`` 在同一事务里
    落库。无论哪种模式都不会创建、移动或删除磁盘文件。
    """
    # 配置里可能是相对路径（如 data/downloads）；落库前必须用绝对路径比较，
    # 否则会把手里的相对 video_path 误判成“过期路径”并改成绝对路径。
    downloads_dir = get_download_path().resolve()
    transcripts_dir = get_transcripts_path().resolve()
    now = datetime.now().isoformat()

    report: dict[str, Any] = {
        "creator_uid": uid,
        "folder": "",
        "skipped": False,
        "checked": 0,
        "present": 0,
        "repaired_paths": 0,
        "missing_marked": 0,
        "restored": 0,
        "adopted": 0,
        "pending_archived": 0,
        "archived_normalized": 0,
        "imported": 0,
        "missing_total": 0,
        "orphan_archived": 0,
        "missing_items": [],
        "imported_items": [],
        "changes": 0,
        "applied": bool(apply),
    }

    if uid.startswith(_LOCAL_CREATOR_PREFIX):
        report["skipped"] = True
        report["skipped_reason"] = "本地上传目录不参与创作者对账"
        return report

    with get_db_connection() as conn:
        if isinstance(conn, sqlite3.Connection):
            conn.row_factory = sqlite3.Row
        creator = _creator_row(conn, uid)
        if not creator:
            report["skipped"] = True
            report["skipped_reason"] = "创作者不存在"
            return report

        folder_name = get_creator_folder_name(creator)
        report["folder"] = folder_name
        disk_files = _scan_media_files(downloads_dir / folder_name)
        disk_transcripts = _scan_transcripts(transcripts_dir / folder_name)

        source_url_select = get_source_url_column(conn)
        rows = conn.execute(
            f"""SELECT asset_id, creator_uid, title, video_path, video_status,
                       transcript_status, transcript_path, {source_url_select} folder_path
                FROM media_assets WHERE creator_uid = ?""",
            (uid,),
        ).fetchall()

        claimed: set[str] = set()

        def _update(asset_id: str, sql: str, params: tuple[Any, ...]) -> None:
            if apply:
                conn.execute(sql, params)

        for row in rows:
            report["checked"] += 1
            asset_id = str(row["asset_id"])
            video_path = row["video_path"] or ""
            video_status = str(row["video_status"] or "")
            transcript_status = str(row["transcript_status"] or "")
            title = str(row["title"] or "")

            if video_path:
                claimed.add(_normalize_stem(Path(video_path).stem))
            claimed.add(_normalize_stem(title))

            resolved = _resolve_asset_video_file(
                creator_uid=uid,
                source_url=row["source_url"],
                video_path=video_path,
                download_dir=downloads_dir,
            )
            found = resolved if resolved and resolved.exists() else None

            if found is None:
                # 旧记录的 video_path 可能为空或过期；文件名/标题通常就是落盘名。
                for key in (Path(video_path).stem if video_path else "", title):
                    if not key:
                        continue
                    found = disk_files.get(_normalize_stem(key))
                    if found is not None:
                        break

            if found is not None:
                report["present"] += 1
                claimed.add(_normalize_stem(found.stem))
                new_rel = _relative_or_original(found, downloads_dir)
                if new_rel != video_path and apply:
                    conn.execute(
                        "UPDATE media_assets SET video_path = ?, update_time = ? WHERE asset_id = ?",
                        (new_rel, now, asset_id),
                    )
                status_changed = False
                if video_status == "missing":
                    _update(
                        asset_id,
                        "UPDATE media_assets SET video_status = 'downloaded', video_path = ?, update_time = ? WHERE asset_id = ?",
                        (new_rel, now, asset_id),
                    )
                    report["restored"] += 1
                    status_changed = True
                elif video_status == "pending":
                    # 下载其实已经完成，只是状态没回写（旧任务中断的典型残留）。
                    _update(
                        asset_id,
                        "UPDATE media_assets SET video_status = 'downloaded', video_path = ?, update_time = ? WHERE asset_id = ?",
                        (new_rel, now, asset_id),
                    )
                    report["adopted"] += 1
                    status_changed = True
                # 同一行已经按状态变更计过一次，就不再重复算路径修复。
                if new_rel != video_path and not status_changed:
                    report["repaired_paths"] += 1
                continue

            # 文件确实不在磁盘上。
            if video_status in ("downloaded", "archived"):
                transcript_ok = transcript_status == "completed" and _transcript_exists(
                    row["transcript_path"], transcripts_dir
                )
                if transcript_ok and video_status == "downloaded":
                    _update(
                        asset_id,
                        "UPDATE media_assets SET video_status = 'archived', update_time = ? WHERE asset_id = ?",
                        (now, asset_id),
                    )
                    report["archived_normalized"] += 1
                elif transcript_ok:
                    # archived 且文稿在 = 正常的“转写后归档”，只做统计。
                    claimed.add(_normalize_stem(title))
                elif video_status == "archived":
                    report["orphan_archived"] += 1
                    claimed.add(_normalize_stem(title))
                else:
                    _update(
                        asset_id,
                        "UPDATE media_assets SET video_status = 'missing', update_time = ? WHERE asset_id = ?",
                        (now, asset_id),
                    )
                    report["missing_marked"] += 1
                    if len(report["missing_items"]) < 50:
                        report["missing_items"].append(
                            {"asset_id": asset_id, "title": title, "reason": "本地视频文件不存在"}
                        )
            elif video_status == "pending":
                # 视频从未下载（video_path 为空），但文稿其实已经存在：历史转写
                # 留下的“已完成但没有视频”记录，应归为 archived，而不是继续算未下载。
                if transcript_status == "completed" and _transcript_exists(row["transcript_path"], transcripts_dir):
                    _update(
                        asset_id,
                        "UPDATE media_assets SET video_status = 'archived', update_time = ? WHERE asset_id = ?",
                        (now, asset_id),
                    )
                    report["pending_archived"] += 1
            elif video_status == "missing":
                claimed.add(_normalize_stem(title))

        # 回填磁盘上未登记的视频。只有确认没被任何 asset 认领的文件才会插入。
        for stem, path in sorted(disk_files.items(), key=lambda kv: kv[1].name):
            if stem in claimed:
                continue
            rel = _relative_or_original(path, downloads_dir)
            asset_id = str(_uuid.uuid5(_uuid.NAMESPACE_URL, str(path.resolve())))
            transcript_file = disk_transcripts.get(stem)
            transcript_rel = _relative_or_original(transcript_file, transcripts_dir) if transcript_file else None
            if apply:
                conn.execute(
                    """INSERT OR IGNORE INTO media_assets
                       (asset_id, creator_uid, title, video_path, video_status,
                        transcript_status, transcript_path, folder_path, create_time, update_time)
                       VALUES (?, ?, ?, ?, 'downloaded', ?, ?, ?, ?, ?)""",
                    (
                        asset_id,
                        uid,
                        path.stem,
                        rel,
                        "completed" if transcript_file else "pending",
                        transcript_rel,
                        folder_name,
                        now,
                        now,
                    ),
                )
            report["imported"] += 1
            if len(report["imported_items"]) < 50:
                report["imported_items"].append({"title": path.stem, "path": rel})
            claimed.add(stem)

        # 统计当前仍处于 missing 的总数（包含本次之前就标记的）。
        report["missing_total"] = int(
            conn.execute(
                "SELECT COUNT(1) FROM media_assets WHERE creator_uid = ? AND video_status = 'missing'",
                (uid,),
            ).fetchone()[0]
            or 0
        )

        if apply:
            conn.commit()

    report["changes"] = (
        report["missing_marked"]
        + report["restored"]
        + report["adopted"]
        + report["pending_archived"]
        + report["archived_normalized"]
        + report["repaired_paths"]
        + report["imported"]
    )
    return report
