from __future__ import annotations

"""assets 域服务：media_assets 表的统一访问与状态更新。"""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from media_tools.logger import get_logger
from media_tools.store.db import get_db_connection, get_table_columns, open_db_connection, update_fts_for_asset

logger = get_logger(__name__)


class MediaAssetService:
    """media_assets 表的写入与发现层"""

    @staticmethod
    def find_asset_id_for_video_path(video_path: Path) -> str | None:
        """缓存读取和状态回写只使用唯一、精确的素材路径。"""
        try:
            with get_db_connection() as conn:
                row = MediaAssetService._match_video(conn, video_path)
                return row["asset_id"] if row else None
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("find_asset_id_for_video_path(%s) 失败: %s", video_path, exc)
            return None

    @staticmethod
    def mark_downloaded(
        *,
        asset_id: str,
        creator_uid: str,
        title: str,
        video_path: str,
        source_platform: str,
        source_url: str = "",
        folder_path: str = "",
        duration: int | None = None,
        video_status: str = "downloaded",
    ) -> None:
        """新视频下载完成后入库。"""
        now = datetime.now().isoformat()
        try:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO media_assets
                        (asset_id, creator_uid, source_url, title, duration,
                         video_path, video_status,
                         transcript_status, source_platform, folder_path,
                         create_time, update_time)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        asset_id,
                        creator_uid,
                        source_url,
                        title,
                        duration,
                        video_path,
                        video_status,
                        source_platform,
                        folder_path,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    UPDATE media_assets
                    SET video_path = ?,
                        video_status = ?,
                        source_platform = COALESCE(NULLIF(?, ''), source_platform),
                        update_time = ?
                    WHERE asset_id = ?
                      AND (COALESCE(video_path, '') != ? OR COALESCE(video_status, '') != ?)
                      AND NOT (video_status = 'archived' AND ? = 'pending')
                    """,
                    (video_path, video_status, source_platform, now, asset_id, video_path, video_status, video_status),
                )
        except sqlite3.Error as e:
            logger.warning(f"mark_downloaded({asset_id}) 失败: {e}")

    @staticmethod
    def _match_video(conn: sqlite3.Connection, video_path: Path) -> sqlite3.Row | None:
        from media_tools.core.config import get_download_path

        resolved = video_path.resolve()
        downloads_root = Path(get_download_path()).resolve()
        paths = {str(resolved), str(video_path)}
        if resolved.is_relative_to(downloads_root):
            paths.add(str(resolved.relative_to(downloads_root)))
        params = sorted(paths)
        conditions = ["video_path IN (" + ",".join("?" for _ in params) + ")"]
        if "source_url" in get_table_columns(conn, "media_assets"):
            conditions.append("source_url = ?")
            params.append(str(resolved))
        rows = conn.execute(
            "SELECT asset_id, video_status FROM media_assets WHERE " + " OR ".join(conditions) + " LIMIT 2", params
        ).fetchall()
        return rows[0] if len(rows) == 1 else None

    @staticmethod
    def mark_archived(video_path: Path) -> int:
        """按确切路径归档唯一素材，分段转写时由调用方校验全部文稿。"""
        try:
            with get_db_connection() as conn:
                row = MediaAssetService._match_video(conn, video_path)
                if not row:
                    return 0
                return conn.execute(
                    "UPDATE media_assets SET video_status = 'archived', update_time = ? "
                    "WHERE asset_id = ? AND video_status IN ('downloaded', 'pending')",
                    (datetime.now().isoformat(), row["asset_id"]),
                ).rowcount
        except (sqlite3.Error, OSError) as exc:
            logger.warning("归档 %s 失败: %s", video_path, exc)
            return 0

    @staticmethod
    def restore_downloaded(video_path: Path) -> None:
        """删除源文件失败后撤销仅由分段清理设置的归档状态。"""
        try:
            with get_db_connection() as conn:
                row = MediaAssetService._match_video(conn, video_path)
                if row and row["video_status"] == "archived":
                    conn.execute(
                        "UPDATE media_assets SET video_status = 'downloaded', update_time = ? WHERE asset_id = ?",
                        (datetime.now().isoformat(), row["asset_id"]),
                    )
        except (sqlite3.Error, OSError) as exc:
            logger.warning("撤销归档 %s 失败: %s", video_path, exc)

    @staticmethod
    def archive_completed_transcript(
        video_path: Path,
        *,
        asset_id: str | None = None,
        transcript_path: Path | None = None,
        delete_source: bool = False,
    ) -> int:
        """仅归档唯一精确匹配且有实际文稿的素材。删除失败时还原视频状态并抛出 OSError。"""
        from media_tools.common.paths import get_transcripts_path

        if not transcript_path or not video_path.is_file() or video_path.is_symlink():
            return 0
        try:
            resolved = video_path.resolve()
            transcript = Path(transcript_path).resolve()
            transcript_name = str(transcript.relative_to(get_transcripts_path().resolve()))
            if not transcript.is_file() or not transcript.stat().st_size or transcript.samefile(resolved):
                return 0
            source_stat = resolved.stat()
            now = datetime.now().isoformat()
            with closing(open_db_connection()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                row = MediaAssetService._match_video(conn, resolved)
                if not row or (asset_id and row["asset_id"] != asset_id):
                    return 0
                matched_id = row["asset_id"]
                if row["video_status"] not in ("downloaded", "pending", "archived"):
                    return 0
                conn.execute(
                    "UPDATE media_assets SET transcript_status = 'completed', transcript_path = ?, "
                    "transcript_last_error = NULL, video_status = 'archived', update_time = ? WHERE asset_id = ?",
                    (transcript_name, now, matched_id),
                )
                verified = conn.execute(
                    "SELECT 1 FROM media_assets WHERE asset_id = ? AND video_status = 'archived' "
                    "AND transcript_status = 'completed' AND transcript_path = ?",
                    (matched_id, transcript_name),
                ).fetchone()
                if not verified:
                    conn.rollback()
                    return 0
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("归档 %s 失败: %s", video_path, exc)
            return 0

        if delete_source:
            try:
                if resolved.stat() != source_stat or not transcript.is_file() or not transcript.stat().st_size:
                    raise OSError("归档后源文件或文稿发生变化")
                resolved.unlink()
            except OSError:
                try:
                    with closing(open_db_connection()) as conn, conn:
                        conn.execute(
                            "UPDATE media_assets SET video_status = 'downloaded', update_time = ? "
                            "WHERE asset_id = ? AND video_status = 'archived' AND update_time = ?",
                            (datetime.now().isoformat(), matched_id, now),
                        )
                except (sqlite3.Error, OSError):
                    logger.exception("删除失败后无法恢复视频状态: %s", video_path)
                raise
        return 1

    @staticmethod
    def archive_and_delete(
        video_path: Path, transcript_path: Path | None, *, asset_id: str | None = None
    ) -> tuple[str, str] | None:
        try:
            archived = MediaAssetService.archive_completed_transcript(
                video_path, asset_id=asset_id, transcript_path=transcript_path, delete_source=True
            )
        except OSError as exc:
            return "cleanup_error", f"文稿已保存，删除源视频失败：{exc}"
        if archived != 1:
            return "archive_error", "无法确认文稿或归档记录，已保留源视频"
        return None

    @staticmethod
    def mark_transcribe_running(asset_id: str, task_id: str | None = None) -> None:
        if not asset_id:
            return
        try:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE media_assets
                    SET last_task_id = COALESCE(?, last_task_id),
                        transcript_status = CASE WHEN transcript_status = 'completed' THEN transcript_status ELSE 'pending' END,
                        update_time = CURRENT_TIMESTAMP
                    WHERE asset_id = ?
                    """,
                    (task_id, asset_id),
                )
        except sqlite3.Error as e:
            logger.warning(f"mark_transcribe_running({asset_id}) 失败: {e}")

    @staticmethod
    def mark_transcribe_completed(
        *,
        video_path: Path,
        transcript_path: Path | None,
        output_dir: Path,
        preview: str = "",
        full_text: str = "",
    ) -> None:
        """转写成功：写入 transcript_path / preview / text，清除任何旧错误。"""
        if transcript_path:
            try:
                transcript_name = str(transcript_path.relative_to(output_dir.resolve()))
            except ValueError:
                transcript_name = transcript_path.name
        else:
            transcript_name = ""

        asset_id = MediaAssetService.find_asset_id_for_video_path(video_path)
        if not asset_id:
            logger.warning("mark_transcribe_completed: 无法唯一定位素材，跳过更新: %s", video_path)
            return
        try:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE media_assets
                    SET transcript_path = ?, transcript_status = 'completed',
                        transcript_preview = ?, transcript_text = ?,
                        transcript_last_error = NULL, transcript_error_type = NULL,
                        transcript_failed_at = NULL,
                        update_time = CURRENT_TIMESTAMP
                    WHERE asset_id = ?
                    """,
                    (transcript_name, preview, full_text, asset_id),
                )
                try:
                    title_row = conn.execute(
                        "SELECT title FROM media_assets WHERE asset_id = ?", (asset_id,)
                    ).fetchone()
                    title = title_row[0] if title_row else ""
                    update_fts_for_asset(asset_id, title, full_text)
                except sqlite3.Error as fts_err:
                    logger.warning(f"FTS 索引更新失败 ({asset_id}): {fts_err}")
        except sqlite3.Error as e:
            logger.warning(f"mark_transcribe_completed({video_path}) 失败: {e}")

    @staticmethod
    def mark_transcribe_failed(
        *,
        video_path: Path,
        error_type: str,
        error_message: str,
        task_id: str | None = None,
    ) -> None:
        """转写失败：写入错误类型/信息，retry_count +1，failed_at 戳为当前时间。"""
        err_text = (error_message or "")[:500]
        asset_id = MediaAssetService.find_asset_id_for_video_path(video_path)
        if not asset_id:
            logger.warning("mark_transcribe_failed: 无法唯一定位素材，跳过更新: %s", video_path)
            return
        try:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    UPDATE media_assets
                    SET transcript_status = 'failed',
                        transcript_last_error = ?,
                        transcript_error_type = ?,
                        transcript_retry_count = COALESCE(transcript_retry_count, 0) + 1,
                        transcript_failed_at = CURRENT_TIMESTAMP,
                        last_task_id = COALESCE(?, last_task_id),
                        update_time = CURRENT_TIMESTAMP
                    WHERE asset_id = ?
                    """,
                    (err_text, error_type, task_id, asset_id),
                )
        except sqlite3.Error as e:
            logger.warning(f"mark_transcribe_failed({video_path}) 失败: {e}")

    @staticmethod
    def find_pending_to_transcribe(
        *,
        creator_uid: str | None = None,
        platform: str | None = None,
        error_types: list[str] | None = None,
        only_failed: bool = False,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["video_status IN ('downloaded', 'pending', 'archived')"]
        params: list[Any] = []

        if only_failed:
            clauses.append("transcript_status = 'failed'")
            if error_types:
                placeholders = ",".join(["?"] * len(error_types))
                clauses.append(f"transcript_error_type IN ({placeholders})")
                params.extend(error_types)
        else:
            clauses.append("transcript_status IN ('failed', 'pending', 'none')")

        if creator_uid:
            clauses.append("creator_uid = ?")
            params.append(creator_uid)
        if platform:
            clauses.append("source_platform = ?")
            params.append(platform)

        sql = f"""
            SELECT asset_id, creator_uid, title, video_path, video_status,
                   transcript_status, transcript_error_type, transcript_last_error,
                   transcript_retry_count, transcript_failed_at,
                   source_platform, folder_path, last_task_id
            FROM media_assets
            WHERE {" AND ".join(clauses)}
            ORDER BY transcript_failed_at DESC, update_time DESC
            LIMIT ?
        """
        params.append(limit)

        try:
            with get_db_connection() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as e:
            logger.warning(f"find_pending_to_transcribe 失败: {e}")
            return []


class AssetUpdateService:
    """media_assets 转写状态的统一更新入口（含 preview 提取）。"""

    @staticmethod
    def mark_transcribe_completed(
        video_path: Path,
        transcript_path: Path | None,
        output_dir: Path,
    ) -> None:
        try:
            from media_tools.transcribe.preview import extract_transcript_preview, extract_transcript_text

            preview = extract_transcript_preview(transcript_path) if transcript_path else ""
            full_text = extract_transcript_text(transcript_path) if transcript_path else ""
            MediaAssetService.mark_transcribe_completed(
                video_path=video_path,
                transcript_path=transcript_path,
                output_dir=output_dir,
                preview=preview,
                full_text=full_text,
            )
        except (OSError, ValueError) as e:
            logger.warning(f"更新 media_assets 转写状态失败: {e}")

    @staticmethod
    def mark_transcribe_failed(
        video_path: Path,
        error_type: str,
        error_message: str,
    ) -> None:
        try:
            MediaAssetService.mark_transcribe_failed(
                video_path=video_path,
                error_type=error_type,
                error_message=error_message,
            )
        except (OSError, ValueError) as e:
            logger.warning(f"写回 media_assets 失败状态失败: {e}")
