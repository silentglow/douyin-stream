#!/usr/bin/env python3
"""
视频下载模块 - 单个/批量/交互下载（直接调用 F2 API）
"""

import asyncio
import re
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from media_tools.core.task_progress import Stage
from media_tools.douyin.core.f2_helper import get_f2_kwargs as _build_f2_kwargs
from media_tools.douyin.core.file_ops import _clean_video_title, _reorganize_files, _update_last_fetch_time
from media_tools.logger import get_logger
from media_tools.store.db import resolve_safe_path

logger = get_logger("downloader")

import contextlib

from media_tools.douyin.core.config_mgr import get_config
from media_tools.douyin.core.following_mgr import list_users
from media_tools.douyin.core.ui import (
    error,
    info,
    print_header,
    success,
    warning,
)

MIN_VIDEO_BYTES = 10240  # 10KB（与 pipeline/task_helpers.py 保持一致）


def _short_title(text: str, limit: int = 50) -> str:
    """日志用标题截断：去换行、合并空白，只有真被截断时才加省略号。"""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _is_probably_valid_mp4(file_path: Path) -> bool:
    try:
        if not file_path.exists() or not file_path.is_file():
            return False
        if file_path.stat().st_size < MIN_VIDEO_BYTES:
            return False
        with file_path.open("rb") as f:
            header = f.read(16)
        return len(header) >= 12 and header[4:8] == b"ftyp"
    except OSError:
        return False


def _extract_aweme_id_from_filename(stem: str) -> str | None:
    m = re.search(r"\d{15,}", stem)
    return m.group(0) if m else None


def _scan_local_aweme_files(user_path: Path) -> tuple[set[str], set[str], dict[str, list[Path]]]:
    existing: set[str] = set()
    corrupt: set[str] = set()
    corrupt_files: dict[str, list[Path]] = {}

    if not user_path.exists():
        return existing, corrupt, corrupt_files

    for f in user_path.glob("*.mp4"):
        aweme_id = _extract_aweme_id_from_filename(f.stem)
        if not aweme_id:
            continue
        existing.add(aweme_id)
        if not _is_probably_valid_mp4(f):
            corrupt.add(aweme_id)
            corrupt_files.setdefault(aweme_id, []).append(f)

    return existing, corrupt, corrupt_files


def _select_videos_to_download(
    video_list: list,
    existing_aweme_ids: set[str],
    corrupt_files: dict[str, list[Path]],
) -> tuple[list, int]:
    new_videos: list = []
    skipped = 0

    for video in video_list:
        aweme_id = video.get("aweme_id", "") if isinstance(video, dict) else getattr(video, "aweme_id", "")
        aweme_id = str(aweme_id or "")

        if aweme_id and aweme_id in corrupt_files:
            for p in corrupt_files.get(aweme_id) or []:
                with contextlib.suppress(OSError):
                    p.unlink()
            new_videos.append(video)
            existing_aweme_ids.add(aweme_id)
            continue

        if aweme_id and aweme_id not in existing_aweme_ids:
            new_videos.append(video)
            existing_aweme_ids.add(aweme_id)
        else:
            skipped += 1

    return new_videos, skipped


def _get_f2_kwargs() -> dict:
    """获取 F2 所需的配置参数"""
    return _build_f2_kwargs()


def _find_active_douyin_account_id_by_cookie(cookie: str) -> str:
    """按 Cookie 字符串匹配池内 active 抖音账号 ID（找不到返回空串）。"""
    if not cookie:
        return ""
    try:
        from media_tools.core.cookie_manager import get_cookie_manager

        for account in get_cookie_manager().list_accounts("douyin"):
            if account.status == "active" and account.cookie_data and account.cookie_data == cookie:
                return account.account_id
    except Exception:  # noqa: BLE001 - 查询失败不影响下载主流程
        logger.debug("匹配抖音 Cookie 所属账号失败", exc_info=True)
    return ""


async def _confirm_and_mark_douyin_expired(cookie: str, account_id: str) -> bool:
    """下载异常后复检 Cookie：仅当自检明确返回 expired 时写回过期状态。

    风控（blocked）、网络超时（error）等一律不改状态，避免误标。
    """
    if not cookie or not account_id:
        return False
    try:
        from media_tools.douyin.core.cookie_check import check_douyin_cookie

        result = await check_douyin_cookie(cookie)
    except Exception:  # noqa: BLE001 - 自检失败不误标
        logger.debug("抖音运行期 Cookie 复检异常", exc_info=True)
        return False
    if result.status == "expired":
        try:
            from media_tools.core.cookie_manager import get_cookie_manager

            get_cookie_manager().mark_account_status("douyin", account_id, "expired")
            logger.warning(f"抖音账号 {account_id} Cookie 已确认失效，已标记为过期")
            return True
        except Exception:  # noqa: BLE001
            logger.debug("抖音过期状态写回失败", exc_info=True)
    return False


def _ensure_f2_download_root(downloads_path: Path) -> Path:
    """确保 F2 下载根目录存在。

    F2 会把视频直接写入 ``<downloads>/douyin/<mode>/<昵称>/``，并没有独立的
    临时目录。这里只负责建目录，绝不能删除已有内容：多个博主同时同步时，
    清空整个 ``douyin`` 目录会连带删掉其他任务正在下载的 ``.tmp`` 文件，
    导致后续 ``.tmp -> .mp4`` 重命名报 FileNotFoundError。
    """
    f2_root = downloads_path / "douyin"
    f2_root.mkdir(parents=True, exist_ok=True)
    return f2_root


async def _reset_f2_download_tasks(handler: object) -> None:
    """清理 F2 下载器中残留的下载任务，避免一次失败污染后续视频。

    F2 的 ``execute_tasks`` 只在 ``asyncio.gather`` 正常返回后才清空
    ``download_tasks``；任一文件下载抛错时，失败任务会留在列表里，下一次
    gather 会立刻把同一个旧异常重新抛出，表现为“一个视频失败后，同批剩余
    视频全部失败，且错误路径都指向第一个失败的视频”。
    """
    downloader = getattr(handler, "downloader", None)
    tasks = getattr(downloader, "download_tasks", None)
    if not tasks:
        return
    pending = [task for task in list(tasks) if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    tasks.clear()


def _create_video_metadata_table():
    """确保视频元数据表存在"""
    from media_tools.store.db import get_db_connection

    with get_db_connection() as conn:
        cursor = conn.cursor()

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS video_metadata (
                aweme_id TEXT PRIMARY KEY,
                uid TEXT NOT NULL,
                nickname TEXT,
                desc TEXT,
                create_time INTEGER,
                duration INTEGER,
                digg_count INTEGER DEFAULT 0,
                comment_count INTEGER DEFAULT 0,
                collect_count INTEGER DEFAULT 0,
                share_count INTEGER DEFAULT 0,
                play_count INTEGER DEFAULT 0,
                local_filename TEXT,
                file_size INTEGER,
                fetch_time INTEGER
            )
        """
        )

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_video_uid ON video_metadata(uid)")

        with contextlib.suppress(sqlite3.OperationalError):
            cursor.execute("ALTER TABLE video_metadata ADD COLUMN nickname TEXT")

        conn.commit()


def _save_video_metadata_from_raw(raw_data: dict, nickname: str = ""):
    """从原始 API 响应中提取并保存视频统计数据"""
    aweme_list = raw_data.get("aweme_list", [])
    if not aweme_list:
        return 0

    from media_tools.store.db import get_db_connection

    with get_db_connection() as conn:
        cursor = conn.cursor()

        fetch_time = int(datetime.now().timestamp())
        saved_count = 0

        for video in aweme_list:
            aweme_id = video.get("aweme_id", "")
            if not aweme_id:
                continue

            stats = video.get("statistics", {}) or {}
            author = video.get("author", {}) or {}
            video_nickname = author.get("nickname", nickname)

            cursor.execute(
                """
                INSERT OR REPLACE INTO video_metadata
                (aweme_id, uid, nickname, desc, create_time, duration,
                 digg_count, comment_count, collect_count, share_count, play_count,
                 fetch_time)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    aweme_id,
                    author.get("uid", ""),
                    video_nickname,
                    video.get("desc", ""),
                    video.get("create_time", 0),
                    video.get("video", {}).get("duration", 0) if video.get("video") else 0,
                    stats.get("digg_count", 0),
                    stats.get("comment_count", 0),
                    stats.get("collect_count", 0),
                    stats.get("share_count", 0),
                    stats.get("play_count", 0),
                    fetch_time,
                ),
            )
            saved_count += 1

        conn.commit()
        return saved_count


def _save_single_video_metadata(video: dict, nickname: str = "") -> int:
    """保存单个视频的元数据"""
    if not video:
        return 0

    aweme_id = video.get("aweme_id", "")
    if not aweme_id:
        return 0

    from media_tools.store.db import get_db_connection

    with get_db_connection() as conn:
        cursor = conn.cursor()

        stats = video.get("statistics", {}) or {}
        author = video.get("author", {}) or {}
        video_nickname = video.get("nickname") or author.get("nickname") or nickname
        uid = video.get("uid") or author.get("uid") or video.get("sec_user_id", "")

        cursor.execute(
            """
            INSERT OR REPLACE INTO video_metadata
            (aweme_id, uid, nickname, desc, create_time, duration,
             digg_count, comment_count, collect_count, share_count, play_count,
             fetch_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                aweme_id,
                uid,
                video_nickname,
                video.get("desc", ""),
                video.get("create_time", 0),
                video.get("video", {}).get("duration", 0) if video.get("video") else 0,
                stats.get("digg_count", 0),
                stats.get("comment_count", 0),
                stats.get("collect_count", 0),
                stats.get("share_count", 0),
                stats.get("play_count", 0),
                int(datetime.now().timestamp()),
            ),
        )

        conn.commit()
        return 1


def _get_user_info_from_db(sec_user_id: str) -> tuple[str, str, int]:
    """Return uid, nickname and Douyin-reported aweme_count when available."""
    try:
        from media_tools.store.db import get_db_connection

        def _fetch_user_info(cursor, select_columns: str):
            cursor.execute(
                f"SELECT {select_columns} FROM user_info_web WHERE sec_user_id = ? LIMIT 1",
                (sec_user_id,),
            )
            row = cursor.fetchone()
            if row:
                return row
            cursor.execute(f"SELECT {select_columns} FROM user_info_web ORDER BY ROWID DESC LIMIT 1")
            return cursor.fetchone()

        with get_db_connection() as conn:
            cursor = conn.cursor()
            has_aweme_count = True
            try:
                row = _fetch_user_info(cursor, "uid, nickname, aweme_count")
            except sqlite3.OperationalError:
                has_aweme_count = False
                row = _fetch_user_info(cursor, "uid, nickname")

            if not row:
                return "", "", 0

            uid = str(row[0] or "")
            nickname = str(row[1] or "")
            expected_count = int(row[2] or 0) if has_aweme_count and len(row) > 2 else 0
            return uid, nickname, expected_count
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return "", "", 0


def _detect_incomplete_creator_fetch(
    *,
    expected_aweme_count: int,
    fetched_aweme_count: int,
    max_counts: int | None,
) -> str:
    if max_counts or expected_aweme_count < 50:
        return ""
    if fetched_aweme_count >= expected_aweme_count:
        return ""
    if fetched_aweme_count >= int(expected_aweme_count * 0.8):
        return ""
    return (
        f"作品列表抓取不完整：主页显示约 {expected_aweme_count} 个作品，本次只获取到 {fetched_aweme_count} 个。"
        "请先检查 Douyin Cookie 是否过期或安全会话失效，更新 Cookie 后重试全量重拉。"
    )


def _rename_videos_in_downloads(nickname: str, uid: str, downloads_path: Path) -> str | None:
    """重命名下载目录下的视频文件（包括已在目标子目录的情况）"""
    import re
    import sqlite3

    config = get_config()
    config.get_db_path()

    # 博主文件夹
    folder_name = nickname or uid
    user_dir = resolve_safe_path(downloads_path, folder_name)
    if not user_dir:
        logger.warning(f"Path traversal blocked for folder: {folder_name}")
        user_dir = resolve_safe_path(downloads_path, uid) or downloads_path
    user_dir.mkdir(parents=True, exist_ok=True)

    # 连接数据库获取该博主最近的视频标题
    try:
        from media_tools.store.db import get_db_connection

        with get_db_connection() as conn:
            cursor = conn.cursor()

            # 查询该博主所有视频标题（不限数量，确保批量下载时全部能匹配）
            cursor.execute("SELECT aweme_id, desc FROM video_metadata WHERE uid = ? ORDER BY fetch_time DESC", (uid,))
            recent_videos = cursor.fetchall()

            if not recent_videos:
                return None

            # 构建 aweme_id -> 标题 映射
            title_map = {row[0]: row[1] for row in recent_videos}

            renamed_count = 0
            processed_count = 0

            # 只扫描当前博主的目录和 F2 临时目录（douyin/post/），
            # 绝不 rglob 整个 downloads_path，避免把其他博主的文件移过来
            scan_dirs = [user_dir]
            # F2 临时目录（下载后尚未整理的文件）
            f2_temp = downloads_path / "douyin" / "post"
            if f2_temp.is_dir():
                scan_dirs.append(f2_temp)
            # downloads_path 根目录（旧版 F2 可能直接下载到这里）
            for f_in_root in downloads_path.glob("*.mp4"):
                scan_dirs.append(f_in_root)

            files_to_process: list[Path] = []
            for scan_dir in scan_dirs:
                if scan_dir.is_file():
                    files_to_process.append(scan_dir)
                elif scan_dir.is_dir():
                    for f in scan_dir.rglob("*.mp4"):
                        files_to_process.append(f)

            for f in files_to_process:
                if f.stat().st_size < MIN_VIDEO_BYTES:
                    continue

                stem = f.stem

                # 方法0：直接从文件名提取 aweme_id（处理 F2 原始格式如 7620767195682364133_video.mp4）
                aweme_id = None
                aweme_match = re.match(r"^(\d{15,})(?:_video)?$", stem)
                if aweme_match:
                    candidate = aweme_match.group(1)
                    if candidate in title_map:
                        aweme_id = candidate
                    else:
                        # 不在 title_map 里，直接查 DB
                        cursor.execute("SELECT desc FROM video_metadata WHERE aweme_id = ?", (candidate,))
                        row = cursor.fetchone()
                        if row and row[0]:
                            title_map[candidate] = row[0]
                            aweme_id = candidate

                # 方法1：尝试从文件名匹配 title_map 中的 aweme_id
                if not aweme_id:
                    for vid in title_map:
                        if vid in stem:
                            aweme_id = vid
                            break

                # 方法2：如果文件名不包含 aweme_id，使用标题关键词匹配
                if not aweme_id:
                    for vid, title in title_map.items():
                        # 提取标题中的中文关键词
                        clean_title = _clean_video_title(title)
                        # 检查标题中的连续中文是否出现在文件名中
                        chinese_words = re.findall(r"[\u4e00-\u9fa5]{2,}", clean_title)
                        for word in chinese_words[:3]:  # 取前3个关键词
                            if word in stem:
                                aweme_id = vid
                                break
                        if aweme_id:
                            break

                if aweme_id and aweme_id in title_map:
                    title = title_map[aweme_id]
                    clean_title = _clean_video_title(title)
                    clean_title = re.sub(r'[<>:"/\\|?*]', "", clean_title).strip()
                    if len(clean_title) > 60:
                        clean_title = clean_title[:60]

                    new_name = f"{clean_title}{f.suffix}"
                    dest = user_dir / new_name

                    # 如果文件名已经是清洗后的（与新名相同），跳过
                    if f.name == new_name and f.parent == user_dir:
                        # 更新数据库中的 local_filename
                        cursor.execute(
                            "UPDATE video_metadata SET local_filename = ? WHERE aweme_id = ?", (new_name, aweme_id)
                        )
                        continue

                    if not dest.exists():
                        shutil.move(str(f), str(dest))
                        processed_count += 1
                        renamed_count += 1
                        logger.info(info(f"  [重命名] {f.name[:40]}... -> {new_name[:40]}..."))
                    else:
                        counter = 1
                        while dest.exists():
                            new_name = f"{clean_title}_{counter}{f.suffix}"
                            dest = user_dir / new_name
                            counter += 1
                        shutil.move(str(f), str(dest))
                        processed_count += 1
                        renamed_count += 1

                    # 更新数据库中的 local_filename
                    cursor.execute(
                        "UPDATE video_metadata SET local_filename = ? WHERE aweme_id = ?", (new_name, aweme_id)
                    )
                else:
                    # 无法匹配 aweme_id，跳过——绝不移动无法确认归属的文件
                    # 之前的逻辑会把所有未匹配 mp4 移入当前博主目录，造成跨博主污染
                    pass

            if processed_count > 0:
                logger.info(
                    info(f"  [整理] 已处理 {processed_count} 个文件到 {folder_name}/（{renamed_count} 个已重命名）")
                )
    except (sqlite3.Error, OSError) as e:
        logger.warning(f"整理下载文件失败: {e}")

    return folder_name


def _sync_media_assets(uid: str, nickname: str, folder_name: str):
    """将 video_metadata 中的数据同步到全新的 V2 media_assets 表"""
    import re

    config = get_config()
    config.get_db_path()
    downloads_path = config.get_download_path()

    try:
        from media_tools.store.db import get_db_connection

        with get_db_connection() as conn:
            cursor = conn.cursor()

            # 获取该用户的所有视频元数据
            cursor.execute("SELECT aweme_id, desc, duration FROM video_metadata WHERE uid = ?", (uid,))
            videos = cursor.fetchall()

            # 修复：优化文件查找算法，从O(N*M)降到O(N+M)
            # 先扫描一次所有文件，构建查找表
            user_dir = resolve_safe_path(downloads_path, folder_name)
            if not user_dir:
                logger.warning(f"Path traversal blocked for folder: {folder_name}")
                user_dir = resolve_safe_path(downloads_path, uid) or downloads_path
            file_lookup = {}  # {aweme_id: filename}
            keyword_lookup = {}  # {keyword: [filename, ...]}

            if user_dir and user_dir.exists():
                # 一次性获取所有mp4文件，过滤掉下载失败的垃圾文件
                all_files = [f for f in user_dir.glob("*.mp4") if f.stat().st_size >= MIN_VIDEO_BYTES]

                # 构建aweme_id查找表
                for f in all_files:
                    # 尝试从文件名提取aweme_id（15位及以上数字）
                    aweme_matches = re.findall(r"\d{15,}", f.stem)
                    for aweme_id in aweme_matches:
                        file_lookup[aweme_id] = f"{folder_name}/{f.name}"

                    # 构建关键词查找表（同一关键词对应多个文件时用列表保留）
                    clean_stem = f.stem.lower()
                    chinese_words = re.findall(r"[\u4e00-\u9fa5]{2,}", clean_stem)
                    for word in chinese_words:
                        keyword_lookup.setdefault(word, []).append(f"{folder_name}/{f.name}")

            # 方法0：先构建 aweme_id -> local_filename 的精确映射
            # _rename_videos_in_downloads 已在重命名时写入此字段
            local_filename_map: dict[str, str] = {}
            cursor.execute(
                "SELECT aweme_id, local_filename FROM video_metadata WHERE uid = ? AND local_filename IS NOT NULL AND local_filename != ''",
                (uid,),
            )
            for row in cursor.fetchall():
                local_filename_map[row[0]] = row[1]

            for aweme_id, desc, duration in videos:
                # 尝试在查找表中寻找该视频文件
                video_path = ""
                video_status = "pending"

                # 方法0：通过 video_metadata.local_filename 精确匹配（最可靠）
                if aweme_id in local_filename_map:
                    candidate = f"{folder_name}/{local_filename_map[aweme_id]}"
                    abs_path = downloads_path / candidate
                    if abs_path.exists():
                        video_path = candidate
                        video_status = "downloaded" if _is_probably_valid_mp4(abs_path) else "corrupt_file"

                # 方法1：通过aweme_id匹配 + 校验文件存在
                if not video_path and aweme_id in file_lookup:
                    candidate = file_lookup[aweme_id]
                    abs_path = downloads_path / candidate
                    if abs_path.exists():
                        video_path = candidate
                        video_status = "downloaded" if _is_probably_valid_mp4(abs_path) else "corrupt_file"

                # 方法2：通过中文关键词匹配 + 校验文件存在（兜底，加防误匹配校验）
                if not video_path:
                    clean_title = _clean_video_title(desc)
                    chinese_words = re.findall(r"[一-龥]{2,}", clean_title)
                    for word in chinese_words[:3]:
                        if word in keyword_lookup:
                            for candidate in keyword_lookup[word]:
                                abs_path = downloads_path / candidate
                                if abs_path.exists():
                                    # 防误匹配：候选文件名必须包含标题前8个汉字中的至少2个关键词
                                    candidate_stem = Path(candidate).stem.lower()
                                    title_prefix = "".join(chinese_words)[:8]
                                    match_count = sum(
                                        1 for w in re.findall(r"[一-龥]{2,}", title_prefix) if w in candidate_stem
                                    )
                                    if match_count >= 2 or len(title_prefix) <= 4:
                                        video_path = candidate
                                        video_status = (
                                            "downloaded" if _is_probably_valid_mp4(abs_path) else "corrupt_file"
                                        )
                                        break
                            if video_path:
                                break

                # 统一使用 MediaAssetService 入库，与 Bilibili 保持一致
                from media_tools.assets.service import MediaAssetService

                MediaAssetService.mark_downloaded(
                    asset_id=aweme_id,
                    creator_uid=uid,
                    title=desc,
                    video_path=video_path,
                    source_platform="douyin",
                    folder_path=folder_name,
                    duration=duration,
                    video_status=video_status,
                )
    except (sqlite3.Error, OSError) as e:
        logger.error(f"同步 media_assets 失败: {e}")


def _load_db_downloaded_aweme_ids(uid: str) -> set[str]:
    """从数据库读取“确实下载过”的视频 ID。

    不能把 uid 下的所有元数据都当成已下载：拉取列表时就会写入全部视频，
    只有真正落盘后才应跳过。若把全部元数据都跳过，从未下载成功的视频在
    增量同步里永远不会被补下，用户只能全量重拉。

    - ``media_assets.video_status`` 是下载状态的真相源，元数据刷新不会覆盖它；
    - 兼容旧数据：``video_metadata.local_filename`` 非空也说明曾经落盘。
    """
    from media_tools.store.db import get_db_connection

    ids: set[str] = set()
    try:
        with get_db_connection() as conn:
            try:
                cursor = conn.execute(
                    "SELECT asset_id FROM media_assets "
                    "WHERE creator_uid = ? AND video_status IN ('downloaded', 'archived')",
                    (uid,),
                )
                ids.update(str(row[0]) for row in cursor.fetchall() if row[0])
            except sqlite3.Error:
                # 旧库可能还没有 media_assets，继续用 video_metadata 兜底
                pass

            try:
                cursor = conn.execute(
                    "SELECT aweme_id FROM video_metadata "
                    "WHERE uid = ? AND aweme_id != '' "
                    "AND local_filename IS NOT NULL AND local_filename != ''",
                    (uid,),
                )
                ids.update(str(row[0]) for row in cursor.fetchall() if row[0])
            except sqlite3.Error:
                pass
    except (sqlite3.Error, OSError) as e:
        logger.warning(f"查询数据库失败: {e}")
        return set()
    return ids


def _ledger_download_progress(done: int, total_discovered: int, list_complete: bool, fetch_done: bool) -> float | None:
    """账本模式下的下载阶段进度（区间 0.05→0.68，绝不虚构单文件字节百分比）。"""
    if not fetch_done:
        # 列表抓取阶段固定低水位缓慢提示（真实条目数由 ledger 汇总给出）
        return None
    span = 0.68 - 0.05
    if total_discovered <= 0:
        return 0.68 if list_complete else 0.05
    ratio = min(1.0, max(0.0, done / total_discovered))
    value = 0.05 + span * ratio
    if list_complete:
        value = max(value, 0.68)
    return round(value, 4)


def _lookup_ledger_downloaded_path(aweme_id: str, downloads_path: Path) -> str | None:
    """落盘核对：仅当 media_assets 记录且磁盘文件真实存在（且非空）时返回绝对路径。"""
    if not aweme_id:
        return None
    try:
        from media_tools.store.db import get_db_connection

        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT video_path FROM media_assets WHERE asset_id = ?", (str(aweme_id),))
            row = cursor.fetchone()
            rel = (row[0] if isinstance(row, tuple) else row["video_path"]) if row else None
            if not rel:
                return None
            full_path = downloads_path / str(rel)
            if full_path.exists() and full_path.is_file() and full_path.stat().st_size > 0:
                return str(full_path)
    except (sqlite3.Error, OSError, TypeError, KeyError):
        return None
    return None


async def _download_with_stats(
    url: str,
    max_counts: int | None = None,
    skip_existing: bool = True,
    interval: str | None = None,
    existing_source: str = "file+db",
    task_id: str | None = None,
):
    """
    使用 F2 API 下载视频并保存统计数据

    Args:
        url: 用户主页 URL
        max_counts: 最大下载数量
        skip_existing: 跳过已下载视频
        interval: 时间范围，格式 "2026-01-01|2026-04-26"，F2 按此范围翻页拉取
        task_id: 关联任务 ID，用于向 cancel_registry 推送下载进度
    """
    from f2.apps.douyin.db import AsyncUserDB
    from f2.apps.douyin.handler import DouyinHandler

    # 导入进度追踪函数
    from media_tools.douyin.core.cancel_registry import (
        add_download_error,
        increment_downloaded,
        increment_skipped,
        init_download_progress,
        set_total_count,
        update_current_video,
        update_stage,
    )
    from media_tools.scheduler import ledger as task_ledger

    ledger_on = bool(task_id) and task_ledger.is_ledger_enabled()

    logger.info(f"开始下载: {url}")
    kwargs = _get_f2_kwargs()
    cookie_account_id = _find_active_douyin_account_id_by_cookie(str(kwargs.get("cookie") or ""))
    kwargs["url"] = url

    if max_counts:
        kwargs["max_counts"] = max_counts
        logger.info(f"限制下载数量: {max_counts}")

    if interval:
        kwargs["interval"] = interval
        logger.info(f"时间范围: {interval}")

    config = get_config()
    downloads_path = config.get_download_path()

    # 确保下载根目录存在（不清理已有文件，避免误删并发任务的下载）
    _ensure_f2_download_root(downloads_path)

    logger.info(info("[下载] 开始下载..."))
    logger.info(info(f"[路径] {downloads_path}"))
    logger.info(f"下载路径: {downloads_path}")

    # 创建元数据表
    _create_video_metadata_table()

    # 初始化进度追踪
    if task_id:
        init_download_progress(task_id, total=max_counts or 0)
        update_stage(task_id, Stage.FETCHING)
    if ledger_on:
        task_ledger.report_items_threadsafe(
            task_id, [], msg="正在获取视频列表...", stage="fetching", list_complete=False
        )

    # 初始化 Handler
    handler = DouyinHandler(kwargs)

    # 解析 sec_user_id
    from f2.apps.douyin.utils import SecUserIdFetcher

    try:
        sec_user_id = await SecUserIdFetcher.get_sec_user_id(url)
    except (RuntimeError, OSError, ValueError) as e:
        logger.error(f"解析 sec_user_id 失败: {e}")
        logger.info(error("[错误] 无法解析用户 ID"))
        marked = await _confirm_and_mark_douyin_expired(str(kwargs.get("cookie") or ""), cookie_account_id)
        hint = "（抖音 Cookie 已确认过期并已标记为过期，请在设置中更新）" if marked else ""
        if task_id:
            add_download_error(task_id, url, f"解析用户ID失败: {e}{hint}")
            update_stage(task_id, Stage.FAILED)
        return False

    if not sec_user_id:
        logger.error("无法解析用户 ID")
        logger.info(error("[错误] 无法解析用户 ID"))
        if task_id:
            add_download_error(task_id, url, "无法解析用户ID")
            update_stage(task_id, Stage.FAILED)
        return False

    logger.info(f"sec_user_id: {sec_user_id[:30]}...")
    logger.info(info(f"[信息] sec_user_id: {sec_user_id[:30]}..."))

    # 获取用户信息并保存
    async with AsyncUserDB(str(config.get_db_path())) as db:
        user_path = await handler.get_or_add_user_data(kwargs, sec_user_id, db)

    uid, nickname, expected_aweme_count = _get_user_info_from_db(sec_user_id)

    if nickname:
        logger.info(f"博主: {nickname} (UID: {uid})")
        logger.info(info(f"[博主] {nickname} (UID: {uid})"))
    if expected_aweme_count:
        logger.info(info(f"[主页] 作品数约 {expected_aweme_count} 个"))

    # 统计本地已有视频（增量下载）
    existing_videos = set()
    corrupt_videos: set[str] = set()
    corrupt_files: dict[str, list[Path]] = {}
    if skip_existing:
        existing_videos, corrupt_videos, corrupt_files = _scan_local_aweme_files(user_path)
        if corrupt_videos:
            existing_videos -= corrupt_videos
        if existing_videos:
            logger.info(info(f"[本地] 已有 {len(existing_videos)} 个视频文件，将跳过已下载的"))

        # 同时从数据库获取已下载的视频 ID（防止文件被删除后重复下载）
        if existing_source != "file":
            db_videos = _load_db_downloaded_aweme_ids(uid)
            if db_videos:
                new_from_db = db_videos - existing_videos
                if new_from_db:
                    logger.info(info(f"[数据库] 发现 {len(new_from_db)} 条已下载历史记录（文件可能已删除）"))
                existing_videos.update(db_videos)
    else:
        logger.info(info("[模式] 全量重拉：不跳过已存在视频"))

    # 收集所有视频数据
    total_downloaded = 0
    total_skipped = 0
    total_failed = 0
    total_stats_saved = 0
    new_aweme_ids = []
    progress_details: list[dict] = []
    all_videos_count = 0
    page_idx = 0
    failed_aweme_ids: set[str] = set()
    download_started = time.monotonic()

    logger.info(info("[下载] 正在获取视频列表..."))
    logger.info("正在获取视频列表...")

    fetch_error: str | None = None
    try:
        async for aweme_data_list in handler.fetch_user_post_videos(sec_user_id, max_counts=max_counts or float("inf")):
            video_list = aweme_data_list._to_list()
            all_videos_count += len(video_list)
            page_idx += 1
            page_started = time.monotonic()
            page_failed = 0

            if video_list:
                # 保存统计数据
                raw_data = aweme_data_list._to_raw()
                stats_saved = _save_video_metadata_from_raw(raw_data, nickname)
                total_stats_saved += stats_saved

                # 增量/全量：过滤或全量重拉
                skipped_videos: list = []
                if skip_existing:
                    new_videos, skipped = _select_videos_to_download(video_list, existing_videos, corrupt_files)
                    total_skipped += skipped
                    # 更新跳过的视频进度
                    for video in video_list:
                        if video not in new_videos:
                            skipped_videos.append(video)
                            title = video.get("desc", "") if isinstance(video, dict) else getattr(video, "desc", "")
                            aweme_id = (
                                video.get("aweme_id", "") if isinstance(video, dict) else getattr(video, "aweme_id", "")
                            )
                            if task_id:
                                increment_skipped(task_id, str(title or aweme_id or "未知"))
                else:
                    new_videos = list(video_list)

                if ledger_on:
                    skip_entries = []
                    for v in skipped_videos:
                        t = v.get("desc", "") if isinstance(v, dict) else getattr(v, "desc", "")
                        aid = v.get("aweme_id", "") if isinstance(v, dict) else getattr(v, "aweme_id", "")
                        if aid:
                            skip_entries.append(
                                {
                                    "aweme_id": str(aid),
                                    "title": str(t or aid),
                                    "status": task_ledger.ITEM_SKIPPED,
                                    "stage": "downloading",
                                    "clear_error": True,
                                    "reset_local_path": True,
                                }
                            )
                    task_ledger.report_items_threadsafe(
                        task_id,
                        skip_entries,
                        msg=f"已发现 {all_videos_count} 个视频（跳过 {total_skipped} 个已有）",
                        stage="downloading" if new_videos else "fetching",
                        list_complete=False,
                    )

                if new_videos:
                    # 更新状态为下载中
                    if task_id:
                        update_stage(task_id, Stage.DOWNLOADING)

                    # 逐个下载视频，追踪进度
                    new_videos_total = len(new_videos)
                    for video_idx, video in enumerate(new_videos, 1):
                        aweme_id = (
                            video.get("aweme_id", "") if isinstance(video, dict) else getattr(video, "aweme_id", "")
                        )
                        title = video.get("desc", "") if isinstance(video, dict) else getattr(video, "desc", "")
                        video_title = str(title or aweme_id or "未知")

                        # 更新当前下载的视频
                        if task_id:
                            update_current_video(task_id, video_title)
                        if ledger_on and aweme_id:
                            # 阶段 1 旧下载器拿不到单文件字节进度，如实展示「正在下载第 X 个：标题」
                            task_ledger.report_items_threadsafe(
                                task_id,
                                [
                                    {
                                        "aweme_id": str(aweme_id),
                                        "title": video_title,
                                        "status": task_ledger.ITEM_RUNNING,
                                        "stage": "downloading",
                                        "attempts_delta": 1,
                                        "clear_error": True,
                                        "reset_local_path": True,
                                    }
                                ],
                                progress=_ledger_download_progress(
                                    total_downloaded + total_skipped, all_videos_count, False, True
                                ),
                                msg=f"正在下载第 {all_videos_count - len(new_videos) + video_idx} 个：{video_title}",
                                stage="downloading",
                            )

                        error_msg: str | None = None
                        succeeded_on_retry = False
                        for attempt in range(2):
                            try:
                                # 单视频下载
                                await handler.downloader.create_download_tasks(kwargs, [video], user_path)
                                error_msg = None
                                succeeded_on_retry = attempt > 0
                                break
                            except (RuntimeError, OSError, ValueError) as e:
                                error_msg = str(e)
                                # F2 失败后不会清理 download_tasks，残留任务会让后续
                                # gather 直接重抛旧异常；这里立即清理，避免连锁失败。
                                await _reset_f2_download_tasks(handler)
                                if attempt == 0:
                                    logger.warning(f"下载失败，重试一次 {_short_title(video_title)}: {e}")

                        if error_msg is None:
                            if aweme_id:
                                new_aweme_ids.append(aweme_id)
                            total_downloaded += 1
                            progress_details.append({"title": video_title, "status": "downloaded"})

                            # 更新进度
                            if task_id:
                                increment_downloaded(task_id, video_title)

                            retried = "（重试成功）" if succeeded_on_retry else ""
                            failed_aweme_ids.discard(aweme_id)
                            logger.info(
                                info(f"✓ ({video_idx}/{new_videos_total}) {_short_title(video_title)}{retried}")
                            )
                            # 注意：此处只表示下载器声明成功；completed 必须等整理后核对落盘文件再写
                            if ledger_on and aweme_id:
                                task_ledger.report_items_threadsafe(
                                    task_id,
                                    [
                                        {
                                            "aweme_id": str(aweme_id),
                                            "title": video_title,
                                            "status": task_ledger.ITEM_PENDING,
                                            "stage": "auditing",
                                        }
                                    ],
                                    progress=_ledger_download_progress(
                                        total_downloaded + total_skipped, all_videos_count, False, True
                                    ),
                                    msg=f"已下载 {total_downloaded} 个，待落盘核对：{_short_title(video_title)}",
                                    stage="downloading",
                                )
                        else:
                            total_failed += 1
                            page_failed += 1
                            if aweme_id:
                                failed_aweme_ids.add(aweme_id)
                            logger.error(f"下载视频失败 {video_title}: {error_msg}")
                            logger.info(
                                error(f"✗ ({video_idx}/{new_videos_total}) {_short_title(video_title)} — {error_msg}")
                            )
                            if task_id:
                                add_download_error(task_id, video_title, error_msg)
                            if ledger_on and aweme_id:
                                task_ledger.report_items_threadsafe(
                                    task_id,
                                    [
                                        {
                                            "aweme_id": str(aweme_id),
                                            "title": video_title,
                                            "status": task_ledger.ITEM_FAILED,
                                            "stage": "downloading",
                                            "error_msg": str(error_msg),
                                            "error_type": "download_error",
                                        }
                                    ],
                                    progress=_ledger_download_progress(
                                        total_downloaded + total_skipped + total_failed, all_videos_count, False, True
                                    ),
                                    msg=f"下载失败：{_short_title(video_title)}",
                                    stage="downloading",
                                )

                    page_skipped = len(video_list) - len(new_videos) if skip_existing else 0
                    page_seconds = time.monotonic() - page_started
                    mode = "全量重拉" if not skip_existing else f"跳过 {page_skipped} 个已有"
                    logger.info(
                        info(
                            f"📄 第 {page_idx} 页：新增 {len(new_videos)} / {mode} / 失败 {page_failed}"
                            f" ｜ 累计新增 {total_downloaded} ｜ 用时 {page_seconds:.0f}s"
                        )
                    )
                else:
                    logger.info(info(f"[跳过] 本页 {len(video_list)} 个视频均为本地已有"))

                # 如果指定了 max_counts，检查是否已达到上限
                if max_counts and total_downloaded >= max_counts:
                    logger.info(info(f"[限制] 已达到下载上限 ({max_counts} 个)"))
                    break

                logger.info(info(f"[下载] 累计新增 {total_downloaded} 个，跳过 {total_skipped} 个已有"))
    except (RuntimeError, OSError, ValueError) as e:
        fetch_error = str(e)
        logger.error(f"下载过程中出错: {e}")
        logger.info(error(f"下载过程中出错: {e}"))
        if task_id:
            add_download_error(task_id, url, str(e))
        # 继续处理已下载的视频，但末尾返回 success=False

    # 更新总数量
    if task_id:
        set_total_count(task_id, all_videos_count)

    total_seconds = time.monotonic() - download_started
    avg_seconds = total_seconds / total_downloaded if total_downloaded else 0
    logger.info(f"保存了 {total_stats_saved} 条视频元数据")
    logger.info(
        success(
            f"[统计] 新增 {total_downloaded} / 跳过 {total_skipped} / 失败 {total_failed}"
            f" ｜ 总用时 {total_seconds:.0f}s" + (f" ｜ 平均 {avg_seconds:.1f}s/个" if total_downloaded else "")
        )
    )

    incomplete_fetch_error = _detect_incomplete_creator_fetch(
        expected_aweme_count=expected_aweme_count,
        fetched_aweme_count=all_videos_count,
        max_counts=max_counts,
    )
    if incomplete_fetch_error:
        logger.error(incomplete_fetch_error)
        logger.info(error(f"[Cookie] {incomplete_fetch_error}"))
        if task_id:
            add_download_error(task_id, url, incomplete_fetch_error)

    # 更新状态为整理中
    if task_id:
        update_stage(task_id, Stage.AUDITING)
    if ledger_on:
        # 列表抓取结束：若达到 max_counts 提前 break 或抓取异常中断，均标记当前快照已停止增长
        task_ledger.report_items_threadsafe(
            task_id,
            [],
            msg=f"列表结束，共发现 {all_videos_count} 个，正在整理核对落盘文件...",
            stage="auditing",
            list_complete=True,
        )

    # 整理文件
    logger.info(info("[整理] 重新组织文件..."))
    # 只整理当前博主的目录：遍历 douyin/post 下所有目录会把其他并发同步任务
    # 正在下载的 .tmp 一起移走/删除，导致它们的下载失败。
    folder_name = _reorganize_files(nickname or uid, uid)

    # 处理直接在下载目录或子目录下的文件（兼容不同 F2 版本的下载路径）
    folder_name = _rename_videos_in_downloads(nickname, uid, downloads_path) or folder_name

    # 更新状态为同步资产库
    if task_id:
        update_stage(task_id, Stage.TRANSCRIBING)

    # 同步 V2 资产库
    if folder_name:
        logger.info(info("[资产] 同步至媒体资产库..."))
        _sync_media_assets(uid, nickname, folder_name)

    new_files = []
    if new_aweme_ids and folder_name:
        try:
            from media_tools.store.db import get_db_connection

            with get_db_connection() as conn:
                cursor = conn.cursor()
                placeholders = ",".join(["?"] * len(new_aweme_ids))
                cursor.execute(f"SELECT video_path FROM media_assets WHERE asset_id IN ({placeholders})", new_aweme_ids)
                for row in cursor.fetchall():
                    if row[0]:
                        full_path = downloads_path / row[0]
                        if full_path.exists():
                            new_files.append(str(full_path))
        except (sqlite3.Error, OSError) as e:
            logger.error(f"查询新文件路径失败: {e}")
    # 去重：同一个物理文件不应被转写多次
    new_files = list(dict.fromkeys(new_files))

    if ledger_on and new_aweme_ids:
        # 逐个 aweme_id 落盘核对：只有磁盘真实存在的文件才标 completed 并写 local_path；
        # F2 声明成功但未落盘的静默失败如实标 failed，保证 completed 数与落盘文件数严格一致。
        audit_entries = []
        landed_count = 0
        failed_lookup = 0
        for aid in dict.fromkeys(str(a) for a in new_aweme_ids if a):
            local_file = _lookup_ledger_downloaded_path(aid, downloads_path)
            if local_file:
                landed_count += 1
                audit_entries.append(
                    {
                        "aweme_id": aid,
                        "status": task_ledger.ITEM_COMPLETED,
                        "stage": "auditing",
                        "local_path": local_file,
                        "clear_error": True,
                    }
                )
            else:
                failed_lookup += 1
                audit_entries.append(
                    {
                        "aweme_id": aid,
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "auditing",
                        "error_msg": "下载器声明完成但未找到落盘文件（静默失败）",
                        "error_type": "silent_fail",
                    }
                )
        task_ledger.report_items_threadsafe(
            task_id,
            audit_entries,
            progress=0.68,
            msg=f"落盘核对完成：落盘 {landed_count} 个，未落盘 {failed_lookup} 个",
            stage="auditing",
            list_complete=True,
        )

    # 静默失败检测：F2 可能在 create_download_tasks 阶段静默失败
    # （cookie 过期、风控、网络等），声明下载了 N 个但实际 0 个落盘
    silent_fail_error = ""
    if new_aweme_ids and not new_files:
        silent_fail_error = f"声明下载 {len(new_aweme_ids)} 个但实际 0 个落盘（cookie 可能过期或被风控）"
        logger.error(silent_fail_error)
        logger.info(error(f"[失败] {silent_fail_error}"))
        if task_id:
            add_download_error(task_id, url, silent_fail_error)

    final_error = fetch_error or incomplete_fetch_error or silent_fail_error

    # 仅在列表抓取完整且无下载/落盘错误时推进水位，避免漏抓后增量区间永久跳过
    if folder_name and not final_error:
        _update_last_fetch_time(uid, nickname or folder_name)
    if final_error and await _confirm_and_mark_douyin_expired(str(kwargs.get("cookie") or ""), cookie_account_id):
        final_error = f"{final_error}（抖音 Cookie 已确认过期并已标记为过期，请在设置中更新）"
    if task_id:
        update_stage(task_id, Stage.FAILED if final_error else Stage.COMPLETED)

    logger.info(f"下载完成: 共 {total_downloaded} 个视频")
    if final_error:
        logger.info(error(f"\n[失败] {final_error}"))
    else:
        logger.info(success(f"\n[完成] 共下载 {total_downloaded} 个视频"))
    if folder_name:
        logger.info(info(f"[位置] {downloads_path / folder_name}"))

    return {
        "success": not final_error,
        "error": final_error,
        "uid": uid,
        "nickname": nickname,
        "new_files": new_files,
    }


def download_by_url_sync(
    url,
    max_counts=None,
    skip_existing: bool = True,
    interval: str | None = None,
    existing_source: str = "file+db",
    task_id: str | None = None,
):
    """同步包装器：通过 URL 下载单个博主的视频"""
    from media_tools.core.config import get_download_engine

    if get_download_engine() == "native":
        import concurrent.futures

        from media_tools.download.native.bridge import run_native_on_main_loop
        from media_tools.download.native.service import native_download_by_url

        try:
            return run_native_on_main_loop(
                native_download_by_url(
                    url,
                    max_counts=max_counts,
                    skip_existing=skip_existing,
                    interval=interval,
                    existing_source=existing_source,
                    task_id=task_id,
                    progress_end=0.68,
                ),
                timeout=None,
            )
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            raise asyncio.CancelledError from None
        except Exception as e:  # noqa: BLE001 - 同步入口对外契约统一返回结果字典
            logger.info(error(f"下载出错: {e}"))
            return {"success": False, "new_files": [], "error": str(e)}

    try:
        # 检查是否已有运行中的事件循环
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            # 如果已有事件循环，创建任务并等待
            import warnings

            warnings.warn(
                "download_by_url_sync called from running event loop. Consider using the async version directly.",
                RuntimeWarning,
                stacklevel=2,
            )
            # 在已有循环中，我们需要用 run_until_complete 的替代方案
            # 但由于无法在同步函数中等待异步，只能抛出异常
            raise RuntimeError("Cannot call sync wrapper from async context. Use _download_with_stats directly.")
        else:
            # 没有运行中的循环，可以安全使用 asyncio.run()
            return asyncio.run(
                _download_with_stats(
                    url,
                    max_counts,
                    skip_existing=skip_existing,
                    interval=interval,
                    existing_source=existing_source,
                    task_id=task_id,
                )
            )
    except (RuntimeError, OSError, ValueError) as e:
        logger.info(error(f"下载出错: {e}"))
        return {"success": False, "new_files": [], "error": str(e)}


def download_by_url(
    url,
    max_counts: int | None = None,
    disable_auto_transcribe=False,
    skip_existing: bool = True,
    task_id: str | None = None,
    interval: str | None = None,
    existing_source: str = "file+db",
):
    """
    通过 URL 下载单个博主的视频

    Args:
        url: 博主主页 URL
        max_counts: 最大下载数量
        disable_auto_transcribe: 是否禁用自动转写
        task_id: 关联的任务 ID（用于取消检测与进度推送）
        interval: 时间范围，格式 "2026-01-01|2026-04-26"

    Returns:
        dict: 包含 success, uid, nickname, new_files 的字典，或 False
    """
    from media_tools.core.config import get_download_engine

    if get_download_engine() == "native":
        return download_by_url_sync(
            url,
            max_counts,
            skip_existing=skip_existing,
            interval=interval,
            existing_source=existing_source,
            task_id=task_id,
        )

    print_header("下载博主视频")
    logger.info(info(f"博主 URL: {url}"))
    if max_counts:
        logger.info(info(f"最大下载数量: {max_counts}"))
    if interval:
        logger.info(info(f"时间范围: {interval}"))
    logger.info("")

    logger.info(info("开始下载..."))
    logger.info("")

    result = download_by_url_sync(
        url,
        max_counts,
        skip_existing=skip_existing,
        interval=interval,
        existing_source=existing_source,
        task_id=task_id,
    )

    if result:
        logger.info(success("下载完成！"))
        return result
    else:
        logger.info(error("下载失败，请检查日志"))
        return False


async def download_aweme_by_url(url: str, task_id: str | None = None):
    """按单个视频 URL 精确下载一个视频"""
    from media_tools.core.config import get_download_engine

    if get_download_engine() == "native":
        from media_tools.download.native.service import native_download_aweme

        # 与 legacy download_aweme_by_url 一致：单作品精确下载/补齐不跳过本地已有文件
        return await native_download_aweme(url, task_id=task_id, skip_existing=False, progress_end=0.68)

    from f2.apps.douyin.db import AsyncUserDB
    from f2.apps.douyin.handler import DouyinHandler
    from f2.apps.douyin.utils import AwemeIdFetcher

    from media_tools.scheduler import ledger as task_ledger

    ledger_on = bool(task_id) and task_ledger.is_ledger_enabled()

    print_header("下载单个视频")
    logger.info(info(f"视频 URL: {url}"))
    logger.info("")

    config = get_config()
    downloads_path = config.get_download_path()
    kwargs = _get_f2_kwargs()
    kwargs["url"] = url

    _ensure_f2_download_root(downloads_path)

    _create_video_metadata_table()

    try:
        aweme_id = await AwemeIdFetcher.get_aweme_id(url)
    except (RuntimeError, OSError, ValueError) as e:
        logger.info(error(f"解析视频 ID 失败: {e}"))
        if ledger_on:
            task_ledger.report_items_threadsafe(
                task_id,
                [
                    {
                        "aweme_id": url,
                        "title": url,
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "failed",
                        "error_msg": f"解析视频 ID 失败: {e}",
                        "error_type": "resolve_error",
                    }
                ],
                msg=f"解析视频 ID 失败: {e}",
                stage="downloading",
                list_complete=True,
            )
        return False

    if not aweme_id:
        logger.info(error("无法解析视频 ID"))
        if ledger_on:
            task_ledger.report_items_threadsafe(
                task_id,
                [
                    {
                        "aweme_id": url,
                        "title": url,
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "failed",
                        "error_msg": "无法解析视频 ID",
                        "error_type": "resolve_error",
                    }
                ],
                msg="无法解析视频 ID",
                stage="downloading",
                list_complete=True,
            )
        return False

    # 用真实 aweme_id 替换可能用 URL 预置的条目 key（合并后删除临时键）
    if ledger_on:
        task_ledger.rekey_item_sync(task_id, url, str(aweme_id))
        task_ledger.report_items_threadsafe(
            task_id,
            [
                {
                    "aweme_id": str(aweme_id),
                    "title": str(aweme_id),
                    "status": task_ledger.ITEM_RUNNING,
                    "stage": "downloading",
                    "clear_error": True,
                }
            ],
            msg="正在下载单个视频...",
            stage="downloading",
            list_complete=True,
        )

    handler = DouyinHandler(kwargs)

    try:
        aweme_data = await handler.fetch_one_video(aweme_id)
    except (RuntimeError, OSError, ValueError) as e:
        logger.info(error(f"获取视频详情失败: {e}"))
        if ledger_on:
            task_ledger.report_items_threadsafe(
                task_id,
                [
                    {
                        "aweme_id": str(aweme_id),
                        "title": str(aweme_id),
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "failed",
                        "error_msg": f"获取视频详情失败: {e}",
                        "error_type": "fetch_error",
                    }
                ],
                msg=f"获取视频详情失败: {e}",
                stage="downloading",
                list_complete=True,
            )
        return False

    aweme_dict = aweme_data._to_dict()
    uid = str(
        aweme_dict.get("uid")
        or aweme_dict.get("author", {}).get("uid")
        or aweme_dict.get("sec_user_id")
        or aweme_dict.get("author", {}).get("sec_user_id")
        or ""
    )
    nickname = str(aweme_dict.get("nickname") or aweme_dict.get("author", {}).get("nickname") or "")

    async with AsyncUserDB(str(config.get_db_path())) as db:
        user_path = await handler.get_or_add_user_data(kwargs, aweme_data.sec_user_id, db)

    before_files = {p.resolve() for p in user_path.glob("*.mp4")} if user_path.exists() else set()

    _save_single_video_metadata(aweme_dict, nickname=nickname)

    try:
        await handler.downloader.create_download_tasks(kwargs, aweme_dict, user_path)
    except Exception as exc:
        if ledger_on:
            task_ledger.report_items_threadsafe(
                task_id,
                [
                    {
                        "aweme_id": str(aweme_id),
                        "title": str(aweme_dict.get("desc") or aweme_id),
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "failed",
                        "error_msg": str(exc),
                        "error_type": "download_error",
                    }
                ],
                msg=f"下载失败：{exc}",
                stage="downloading",
                list_complete=True,
            )
        raise

    # 只整理当前博主的目录，避免动到其他并发同步任务的下载文件。
    folder_name = _reorganize_files(nickname or uid, uid)

    folder_name = _rename_videos_in_downloads(nickname, uid, downloads_path) or folder_name or user_path.name

    if uid:
        _sync_media_assets(uid, nickname, folder_name)
        _update_last_fetch_time(uid, nickname or folder_name)

    new_files: list[str] = []
    target_dir = downloads_path / folder_name if folder_name else user_path
    if target_dir.exists():
        for file_path in target_dir.glob("*.mp4"):
            if file_path.resolve() not in before_files:
                new_files.append(str(file_path))

    try:
        from media_tools.store.db import get_db_connection

        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT video_path FROM media_assets WHERE asset_id = ?",
                (aweme_id,),
            )
            row = cursor.fetchone()
            if row and row[0]:
                full_path = downloads_path / row[0]
                if full_path.exists() and str(full_path) not in new_files:
                    new_files.append(str(full_path))
    except (sqlite3.Error, OSError, RuntimeError) as e:
        logger.warning(f"查询单视频文件路径失败: {e}")

    if ledger_on:
        landed_path = _lookup_ledger_downloaded_path(str(aweme_id), downloads_path)
        title_str = str(aweme_dict.get("desc") or aweme_id)
        if landed_path:
            task_ledger.report_items_threadsafe(
                task_id,
                [
                    {
                        "aweme_id": str(aweme_id),
                        "title": title_str,
                        "status": task_ledger.ITEM_COMPLETED,
                        "stage": "completed",
                        "local_path": landed_path,
                        "clear_error": True,
                    }
                ],
                msg=f"下载完成：{title_str}",
                stage="completed",
                list_complete=True,
            )
        else:
            task_ledger.report_items_threadsafe(
                task_id,
                [
                    {
                        "aweme_id": str(aweme_id),
                        "title": title_str,
                        "status": task_ledger.ITEM_FAILED,
                        "stage": "failed",
                        "error_msg": "下载器声明完成但未找到落盘文件（静默失败）",
                        "error_type": "silent_fail",
                    }
                ],
                msg="下载声明完成但未找到落盘文件",
                stage="auditing",
                list_complete=True,
            )
            # 落盘口径纯净：未在磁盘核实到文件时不向上层谎报成功
            return {
                "success": False,
                "error": "下载器声明完成但未找到落盘文件（静默失败）",
                "uid": uid,
                "nickname": nickname,
                "aweme_id": aweme_id,
                "new_files": [],
            }

    logger.info(success(f"[完成] 单个视频下载成功: {aweme_id}"))
    return {
        "success": True,
        "uid": uid,
        "nickname": nickname,
        "aweme_id": aweme_id,
        "new_files": new_files,
    }


def download_by_uid(
    uid,
    max_counts=None,
    skip_existing: bool = True,
    task_id: str | None = None,
    interval: str | None = None,
    existing_source: str = "file+db",
):
    """
    通过 UID 下载博主视频

    Args:
        uid: 用户 UID
        max_counts: 最大下载数量
        task_id: 关联的任务 ID（用于取消检测）
        interval: 时间范围，格式 "2026-01-01|2026-04-26"

    Returns:
        是否成功
    """
    from media_tools.douyin.core.following_mgr import get_user

    user = get_user(uid)
    if not user:
        from media_tools.core.config import get_download_engine

        if get_download_engine() == "native":
            from media_tools.store.db import get_db_connection

            with get_db_connection() as conn:
                row = conn.execute(
                    "SELECT uid, sec_user_id, nickname FROM creators WHERE uid = ? OR sec_user_id = ? LIMIT 1",
                    (str(uid), str(uid)),
                ).fetchone()
            if row:
                user = {
                    "uid": row["uid"] if isinstance(row, sqlite3.Row) else row[0],
                    "sec_user_id": row["sec_user_id"] if isinstance(row, sqlite3.Row) else row[1],
                    "nickname": row["nickname"] if isinstance(row, sqlite3.Row) else row[2],
                }
        if not user:
            logger.info(error(f"用户 {uid} 不在关注列表中"))
            return False

    # 构建 URL
    sec_user_id = user.get("sec_user_id", "")
    if sec_user_id and sec_user_id.startswith("MS4w"):
        url = f"https://www.douyin.com/user/{sec_user_id}"
    else:
        url = f"https://www.douyin.com/user/{uid}"

    name = user.get("nickname", user.get("name", "未知"))
    logger.info(info(f"博主: {name} (UID: {uid})"))

    result = download_by_url(
        url,
        max_counts,
        skip_existing=skip_existing,
        task_id=task_id,
        interval=interval,
        existing_source=existing_source,
    )

    return result


def download_all(auto_confirm=False):
    """
    下载所有关注的博主

    Args:
        auto_confirm: 是否跳过确认

    Returns:
        (success_count, failed_count) 元组
    """
    print_header("全量下载")

    users = list_users()
    if not users:
        logger.info(info("关注列表为空"))
        logger.info(info("请先使用 '添加博主' 功能添加关注"))
        return 0, 0

    logger.info(info(f"共 {len(users)} 位博主"))
    logger.info("")

    if not auto_confirm:
        confirm = input("确认开始下载？(y/N): ").strip().lower()
        if confirm != "y":
            logger.info(info("已取消"))
            return 0, 0

    success_count = 0
    failed_count = 0

    for i, user in enumerate(users, 1):
        uid = user.get("uid")
        name = user.get("nickname", user.get("name", "未知"))

        logger.info("")
        logger.info(info(f"[{i}/{len(users)}] 下载: {name}"))

        ok = download_by_uid(uid, existing_source="file")
        if ok:
            success_count += 1
        else:
            failed_count += 1

    logger.info("")
    print_header("下载完成")
    logger.info(success(f"成功: {success_count}"))
    logger.info(error(f"失败: {failed_count}"))

    return success_count, failed_count


def interactive_select():
    """
    交互式选择博主下载

    Returns:
        (success_count, failed_count) 元组
    """
    print_header("选择下载")

    users = list_users()
    if not users:
        logger.info(info("关注列表为空"))
        logger.info(info("请先使用 '添加博主' 功能添加关注"))
        return 0, 0

    config = get_config()
    downloads_path = config.get_download_path()

    # 显示用户列表
    logger.info(info("选择要下载的博主（输入序号，逗号分隔，all=全部，q=返回）"))
    logger.info("")

    for i, user in enumerate(users, 1):
        uid = user.get("uid", "未知")
        name = user.get("nickname", user.get("name", "未知"))
        folder = user.get("folder", name or uid)
        user_dir = downloads_path / folder
        local_count = len(list(user_dir.glob("*.mp4"))) if user_dir.exists() else 0

        status = f"已下载 {local_count} 个" if local_count > 0 else "未下载"
        logger.info(f"  {i:2}. {name} ({status})")

    logger.info("")
    choice = input("请选择: ").strip().lower()

    if choice == "q" or not choice:
        logger.info(info("已取消"))
        return 0, 0

    if choice == "all":
        return download_all(auto_confirm=True)

    # 解析选择
    try:
        indices = [int(x.strip()) for x in choice.split(",") if x.strip()]
        selected = []
        for idx in indices:
            if 1 <= idx <= len(users):
                selected.append(users[idx - 1])
            else:
                logger.info(warning(f"无效的序号: {idx}"))

        if not selected:
            logger.info(error("没有有效的选择"))
            return 0, 0

        logger.info("")
        logger.info(info(f"已选择 {len(selected)} 个博主"))

        success_count = 0
        failed_count = 0

        for i, user in enumerate(selected, 1):
            uid = user.get("uid")
            name = user.get("nickname", user.get("name", "未知"))

            logger.info("")
            logger.info(info(f"[{i}/{len(selected)}] 下载: {name}"))

            ok = download_by_uid(uid)
            if ok:
                success_count += 1
            else:
                failed_count += 1

        logger.info("")
        logger.info(success(f"下载完成: 成功 {success_count}，失败 {failed_count}"))
        return success_count, failed_count

    except ValueError:
        logger.info(error("无效的输入，请输入数字"))
        return 0, 0


def download_sample(auto_confirm=False):
    """
    采样下载：每个博主只下载1个视频，用于快速更新统计数据

    Args:
        auto_confirm: 是否跳过确认

    Returns:
        (success_count, failed_count) 元组
    """
    print_header("采样下载")

    users = list_users()
    if not users:
        logger.info(info("关注列表为空"))
        return 0, 0

    logger.info(info("每个博主只下载 1 个视频"))
    logger.info(info(f"共 {len(users)} 位博主"))
    logger.info("")

    if not auto_confirm:
        confirm = input("确认开始？(y/N): ").strip().lower()
        if confirm != "y":
            logger.info(info("已取消"))
            return 0, 0

    success_count = 0
    failed_count = 0

    for i, user in enumerate(users, 1):
        uid = user.get("uid")
        name = user.get("nickname", user.get("name", "未知"))

        logger.info(info(f"[{i}/{len(users)}] 采样: {name}"))

        ok = download_by_uid(uid, max_counts=1)
        if ok:
            success_count += 1
        else:
            failed_count += 1

    logger.info("")
    logger.info(success(f"采样完成: 成功 {success_count}，失败 {failed_count}"))
    return success_count, failed_count
