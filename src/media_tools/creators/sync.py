from __future__ import annotations

"""创作者同步工作者"""

import asyncio
import contextlib
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from media_tools.common.paths import get_download_path
from media_tools.core.config import get_runtime_setting_bool
from media_tools.core.task_progress import Stage
from media_tools.douyin.core.cancel_registry import (
    clear_download_progress,
    get_download_progress,
    increment_downloaded,
    init_download_progress,
    set_current_video,
    set_total_count,
    update_video_progress,
)
from media_tools.scheduler.base import BaseWorker, register_worker
from media_tools.scheduler.ops import update_task_progress
from media_tools.store.db import get_db_connection, get_table_columns
from media_tools.workers.transcribe import transcribe_files

logger = logging.getLogger(__name__)


def _build_interval_from_last_fetch(last_fetch_time: str | None) -> str | None:
    """根据 last_fetch_time 构建 F2 interval 参数

    F2 interval 格式: "2026-01-15|2026-04-26"
    - last_fetch_time 为 None → 返回 None（退化全量）
    - last_fetch_time 距今超过 180 天 → 返回 None（时间太久，直接全量更高效）
    - 否则 → 返回 "last_fetch_date|today"
    """
    if not last_fetch_time:
        return None

    try:
        # 兼容多种日期格式
        fetch_dt = datetime.fromisoformat(last_fetch_time.replace("Z", "+00:00"))
        if fetch_dt.tzinfo is None:
            fetch_dt = fetch_dt.replace(tzinfo=UTC)
        now = datetime.now(UTC)

        if (now - fetch_dt) > timedelta(days=180):
            logger.info("last_fetch_time 距今超过 180 天，退化为全量模式")
            return None

        start_date = fetch_dt.strftime("%Y-%m-%d")
        end_date = now.strftime("%Y-%m-%d")
        return f"{start_date}|{end_date}"
    except (ValueError, OSError) as e:
        logger.warning(f"解析 last_fetch_time 失败: {e}")
        return None


def _make_ytdlp_progress_cb(task_id: str, total_hint: int = 0):
    """把 yt-dlp 进度回调写入共享进度表，供 ``_poll_download`` 轮询展示。

    yt-dlp 在下载线程里高频调用这个回调，因此这里只做加锁内存写入；
    真正面向任务系统的进度上报由 ``_poll_download`` 在事件循环里完成。
    ``total_hint`` 用于限制 max_counts 场景下的总数（playlist_count 是完整数量）。
    """
    finished_ids: set[str] = set()

    def cb(percent: float, message: str, extra: dict[str, Any] | None = None) -> None:
        extra = extra or {}
        count = extra.get("playlist_count")
        if isinstance(count, int) and count > 0:
            set_total_count(task_id, min(count, total_hint) if total_hint > 0 else count)

        title = str(extra.get("title") or "")
        index = extra.get("playlist_index")
        if title:
            set_current_video(task_id, title, index if isinstance(index, int) else None)

        update_video_progress(task_id, min(max(percent, 0.0), 1.0) * 100)

        if extra.get("status") == "finished" and title:
            # yt-dlp 对同一视频的多个格式会各触发一次 finished，按 id 去重。
            key = str(extra.get("id") or title)
            if key not in finished_ids:
                finished_ids.add(key)
                increment_downloaded(task_id, title)
                update_video_progress(task_id, 0.0)

    return cb


_DOWNLOAD_ARCHIVES = {
    "bilibili": ".bilibili-download-archive.txt",
    "youtube": ".youtube-download-archive.txt",
}


def _archive_tokens_for_asset(platform: str, asset_id: str) -> set[str]:
    """把 media_assets.asset_id 还原成 yt-dlp 下载归档里的视频 id。"""
    if not asset_id:
        return set()
    if platform == "youtube":
        prefix = "youtube:"
        return {asset_id[len(prefix) :]} if asset_id.startswith(prefix) else set()
    if platform == "bilibili":
        prefix = "bilibili:"
        if not asset_id.startswith(prefix):
            return set()
        parts = asset_id[len(prefix) :].split(":")
        if not parts or not parts[0]:
            return set()
        tokens = {parts[0]}
        if len(parts) > 1 and parts[1].startswith("p"):
            tokens.add(f"{parts[0]}_{parts[1]}")
        return tokens
    return set()


def _prune_download_archive(archive_path: Path, tokens: set[str]) -> int:
    """从 yt-dlp 的永久归档里删除指定视频 id。

    归档的作用是跳过已下载视频；但文件被手动删除（或被对账标记为
    ``missing``）后，归档里的 id 仍在，导致「补下未下载」什么都不下。
    在 missing 模式下先剔除这些 id，文件才可能被真正补回来。
    """
    if not tokens or not archive_path.is_file():
        return 0
    try:
        lines = archive_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        logger.warning(f"读取下载归档失败: {archive_path}", exc_info=True)
        return 0
    kept: list[str] = []
    removed = 0
    for line in lines:
        parts = line.split()
        if parts and parts[-1] in tokens:
            removed += 1
            continue
        kept.append(line)
    if not removed:
        return 0
    try:
        archive_path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    except OSError:
        logger.warning(f"写回下载归档失败: {archive_path}", exc_info=True)
        return 0
    return removed


def _resolve_sync_plan(mode: str, batch_size: int | None, last_fetch_time: str | None) -> dict[str, Any]:
    """把同步模式翻译成下载参数。

    - incremental: 只拉 last_fetch_time 之后的内容；
    - missing: 拉完整列表（interval=None）但 skip_existing=True，只补下缺失视频；
    - full: 拉完整列表且强制重下（skip_existing=False）。
    """
    max_counts = None
    interval = None
    if batch_size is not None:
        max_counts = batch_size
        mode_label = f"每批 {batch_size} 个"
    elif mode == "full":
        mode_label = "全部"
    elif mode == "missing":
        # 补下缺失：不受 last_fetch_time 限制，但跳过磁盘上已有的视频。
        mode_label = "补下未下载"
    else:
        interval = _build_interval_from_last_fetch(last_fetch_time)
        mode_label = f"增量（{interval}）" if interval else "增量（退化全量）"

    return {
        "max_counts": max_counts,
        "interval": interval,
        "mode_label": mode_label,
        "skip_existing": mode != "full",
        "existing_source": "file" if mode == "full" else "file+db",
    }


@register_worker("creator_sync")
class CreatorSyncWorker(BaseWorker):
    """创作者同步 Worker - 下载 + 自动转写。

    mode:
      - incremental: 基于 last_fetch_time 的时间范围增量同步
      - missing: 拉取完整列表，但跳过已下载/已归档，只补下缺失的视频
      - full: 拉取博主全部视频并强制重下（危险）
    """

    task_type = "creator_sync"

    def __init__(self) -> None:
        super().__init__()
        self._mode = "incremental"
        self._last_progress = 0.0

    def _get_task_context_kwargs(self, **run_kwargs: Any) -> dict[str, Any]:
        return {"creator_uid": run_kwargs.get("uid", "")}

    async def report_progress(
        self,
        progress: float,
        message: str,
        *,
        stage: str = "",
        pipeline_progress: dict | None = None,
        result_summary: dict | None = None,
        subtasks: list | None = None,
    ) -> None:
        """覆盖基类方法，支持 result_summary/subtasks 透传（与 transcribe_files 兼容）。"""
        progress = max(self._last_progress, float(progress))
        self._last_progress = progress
        await update_task_progress(
            self._task_id,
            progress,
            message,
            f"creator_sync_{self._mode}",
            result_summary,
            subtasks,
            stage,
            pipeline_progress,
        )

    async def run(
        self,
        task_id: str,
        *,
        uid: str,
        mode: str = "incremental",
        batch_size: int | None = None,
        original_params: dict | None = None,
    ) -> None:
        self._mode = mode
        self._last_progress = 0.0

        # 查询创作者信息
        with get_db_connection() as conn:
            cursor = conn.execute(
                "SELECT uid, sec_user_id, nickname, platform FROM creators WHERE uid = ? LIMIT 1",
                (uid,),
            )
            creator_row = cursor.fetchone()

        if not creator_row:
            raise RuntimeError(f"Creator not found: {uid}")

        platform = (
            creator_row.get("platform") if isinstance(creator_row, dict) else creator_row["platform"]
        ) or "douyin"
        sec_user_id = (
            creator_row.get("sec_user_id") if isinstance(creator_row, dict) else creator_row["sec_user_id"]
        ) or ""
        display_name = (
            creator_row.get("nickname") if isinstance(creator_row, dict) else creator_row["nickname"]
        ) or uid

        from media_tools.core.config import is_auto_pipeline_enabled

        if platform == "douyin" and is_auto_pipeline_enabled():
            from media_tools.creators.stream_pipeline import run_creator_stream_sync

            await run_creator_stream_sync(
                self,
                task_id,
                uid=uid,
                mode=mode,
                batch_size=batch_size,
            )
            return

        # 查询 last_fetch_time（增量模式需要）
        last_fetch_time = None
        if mode == "incremental":
            with get_db_connection() as conn:
                cursor = conn.execute(
                    "SELECT last_fetch_time FROM creators WHERE uid = ?",
                    (uid,),
                )
                row = cursor.fetchone()
                if row:
                    last_fetch_time = row["last_fetch_time"] if isinstance(row, dict) else row[0]

        # 确定下载参数
        plan = _resolve_sync_plan(mode, batch_size, last_fetch_time)
        max_counts = plan["max_counts"]
        interval = plan["interval"]
        mode_label = plan["mode_label"]

        from media_tools.core.config import get_download_engine

        native_douyin = platform == "douyin" and get_download_engine() == "native"

        await self.report_progress(0.05, f"开始同步 {display_name} 的视频（{mode_label}）...", stage="fetching")

        skip_existing = plan["skip_existing"]
        if mode == "missing":
            self._unarchive_missing_videos(uid, platform)
        total_downloaded = 0
        all_new_files: list[str] = []
        last_result: dict[str, Any] = {}
        transcribe_stats = {"success_count": 0, "failed_count": 0, "total": 0}
        all_subtasks: list[dict] = []

        info = get_download_progress(task_id) or {}
        await self.report_progress(0.1, "下载中...", stage=info.get("stage", "downloading"))

        if platform == "bilibili":
            logger.info(f"[创作者同步] 使用 yt-dlp 下载 B 站 UP 主 {display_name} (mid={sec_user_id or uid})")
            new_files = await self._download_bilibili(task_id, uid, sec_user_id, max_counts, skip_existing, last_result)
        elif platform == "youtube":
            logger.info(f"[创作者同步] 使用 yt-dlp 下载 YouTube 频道 {display_name} (channel_id={sec_user_id or uid})")
            new_files = await self._download_youtube(task_id, uid, sec_user_id, max_counts, skip_existing, last_result)
        else:
            engine_label = "native" if native_douyin else "F2"
            logger.info(f"[创作者同步] 使用 {engine_label} 下载抖音用户 {display_name} (sec_user_id={sec_user_id})")
            new_files = await self._download_douyin(
                task_id, uid, sec_user_id, max_counts, skip_existing, interval, last_result
            )

        logger.info(f"[创作者同步] 下载阶段完成 — {display_name}: {len(new_files)} 个新文件")

        # 对账
        missing_items, missing_subtasks, reconcile_total, reconcile_missing = await self._reconcile(uid)
        if missing_items:
            all_subtasks.extend(missing_subtasks)
        if reconcile_total > 0:
            await self.report_progress(0.72, f"对账完成：缺失 {reconcile_missing} 条", stage="auditing")

        # 自动转写
        auto_transcribe = get_runtime_setting_bool("auto_transcribe")
        auto_delete = get_runtime_setting_bool("auto_delete", True)
        if auto_transcribe and new_files:
            tr = await transcribe_files(task_id, self._progress_fn, new_files, display_name, auto_delete)
            transcribe_stats["success_count"] += tr.get("success_count", 0)
            transcribe_stats["failed_count"] += tr.get("failed_count", 0)
            transcribe_stats["total"] += tr.get("total", 0)
            all_subtasks.extend(tr.get("subtasks", []))

        total_downloaded = len(new_files)
        all_new_files.extend(new_files)

        # 更新创作者信息
        await self._update_creator_info(last_result, uid)

        # 刷新头像（仅更新 CDN URL，best-effort，失败不影响同步）
        await self._refresh_avatar(platform, uid, sec_user_id)

        # 构建结果摘要（native 部分作品下载失败时计入 failed，避免误判为完全成功而推进水位）
        result_summary = self._build_result_summary(transcribe_stats, reconcile_total, reconcile_missing)
        dl_failed = int(last_result.get("failed_count") or 0) if native_douyin else 0
        fetch_error_text = str(last_result.get("fetch_error") or "") if native_douyin else ""
        skipped_dl = len(last_result.get("skipped_files") or []) if native_douyin else 0
        if native_douyin and (transcribe_stats["total"] > 0 or reconcile_total > 0):
            s_val = int(result_summary.get("success") or 0)
            f_val = int(result_summary.get("failed") or 0)
            sk_val = int(result_summary.get("skipped") or 0)
            if dl_failed > 0:
                if s_val <= 0 and reconcile_missing == 0:
                    s_val = s_val or len(new_files)
                f_val += dl_failed
            if dl_failed > 0 or fetch_error_text:
                sk_val = skipped_dl
            result_summary = {"success": s_val, "failed": f_val, "skipped": sk_val, "total": s_val + f_val + sk_val}
        elif native_douyin and dl_failed > 0:
            result_summary = {
                "success": len(new_files),
                "failed": dl_failed,
                "skipped": skipped_dl,
                "total": len(new_files) + dl_failed + skipped_dl,
            }
        if native_douyin and fetch_error_text and not result_summary.get("failed"):
            result_summary["failed"] = 1
            result_summary["total"] = (
                int(result_summary.get("success") or 0)
                + int(result_summary.get("failed") or 0)
                + int(result_summary.get("skipped") or 0)
            )
        msg = self._build_message(
            display_name, total_downloaded, transcribe_stats, reconcile_total, reconcile_missing, mode
        )
        if native_douyin and dl_failed > 0:
            msg = f"{msg}，下载失败 {dl_failed} 个"
        if fetch_error_text:
            msg = f"{msg}（列表拉取异常：{fetch_error_text[:40]}）"

        # 三态决策（仅在下载与对账无缺失且无转写失败时推进增量水位 last_fetch_time）
        rs_success = int(result_summary.get("success") or 0)
        rs_failed = int(result_summary.get("failed") or 0)
        if rs_failed == 0 and dl_failed == 0 and not fetch_error_text:
            if (
                last_result.get("success") is not False
                and not last_result.get("fetch_error")
                and last_result.get("list_complete") is not False
            ):
                with get_db_connection() as conn:
                    conn.execute(
                        "UPDATE creators SET last_fetch_time = CURRENT_TIMESTAMP WHERE uid = ?",
                        (uid,),
                    )
                    conn.commit()
            await self.finalize_success(msg, result_summary=result_summary, subtasks=all_subtasks or None)
        elif fetch_error_text and not new_files and dl_failed == 0:
            await self.finalize_failure(
                msg,
                error_msg=fetch_error_text,
                result_summary=result_summary,
                subtasks=all_subtasks or None,
            )
        elif rs_success > 0 or len(new_files) > 0:
            error_msg = None
            if fetch_error_text:
                error_msg = fetch_error_text
            elif dl_failed > 0:
                error_msg = f"下载失败 {dl_failed} 个作品"
            elif transcribe_stats["failed_count"] > 0:
                error_msg = f"转写失败 {transcribe_stats['failed_count']} 个视频"
            elif reconcile_total > 0 and reconcile_missing > 0:
                error_msg = f"下载对账缺失 {reconcile_missing} 条"
            await self.finalize_partial(
                msg,
                error_msg=error_msg,
                result_summary=result_summary,
                subtasks=all_subtasks or None,
            )
        else:
            error_msg = None
            if fetch_error_text:
                error_msg = fetch_error_text
            elif dl_failed > 0 or last_result.get("fetch_error"):
                error_msg = str(last_result.get("fetch_error") or last_result.get("error") or f"下载失败 {dl_failed} 个作品")
            elif transcribe_stats["failed_count"] > 0:
                error_msg = f"转写失败 {transcribe_stats['failed_count']} 个视频"
            elif reconcile_total > 0 and reconcile_missing > 0:
                error_msg = f"下载对账缺失 {reconcile_missing} 条"
            await self.finalize_failure(
                msg,
                error_msg=error_msg,
                result_summary=result_summary,
                subtasks=all_subtasks or None,
            )

    # ------------------------------------------------------------------
    # 下载逻辑
    # ------------------------------------------------------------------
    def _unarchive_missing_videos(self, uid: str, platform: str) -> None:
        """missing 模式：把已标记为缺失的视频从 yt-dlp 归档中剔除。

        B站 / YouTube 使用 ``download_archive`` 永久记录下载过的 id。文件被删
        除后 id 不会自动移除，``skip_existing`` 会把这些视频当作“已下载”跳过，
        于是「补下未下载」永远补不回来。抖音走 F2，没有归档文件，无需处理。
        """
        filename = _DOWNLOAD_ARCHIVES.get(platform)
        if not filename:
            return
        archive_path = get_download_path() / filename
        if not archive_path.is_file():
            return
        tokens: set[str] = set()
        try:
            with get_db_connection() as conn:
                rows = conn.execute(
                    "SELECT asset_id FROM media_assets WHERE creator_uid = ? AND video_status = 'missing'",
                    (uid,),
                ).fetchall()
        except (sqlite3.Error, OSError) as e:
            logger.warning(f"[创作者同步] 查询缺失视频失败，跳过归档清理: {e}")
            return
        for row in rows:
            asset_id = row["asset_id"] if isinstance(row, sqlite3.Row) else row[0]
            tokens |= _archive_tokens_for_asset(platform, str(asset_id or ""))
        removed = _prune_download_archive(archive_path, tokens)
        if removed:
            logger.info(f"[创作者同步] 已从下载归档移除 {removed} 条缺失视频，本次将重新下载")

    async def _download_bilibili(
        self,
        task_id: str,
        uid: str,
        sec_user_id: str,
        max_counts: int | None,
        skip_existing: bool,
        last_result: dict[str, Any],
    ) -> list[str]:
        from media_tools.platform.bilibili import download_up_by_url

        mid = sec_user_id or uid.split(":", 1)[-1]
        url = f"https://space.bilibili.com/{mid}"
        logger.info(f"[B站下载] 启动: space.bilibili.com/{mid} (max={max_counts or '全部'}, skip={skip_existing})")
        init_download_progress(task_id, total=max_counts or 0, stage=Stage.DOWNLOADING)
        dl_task = asyncio.create_task(
            asyncio.to_thread(
                download_up_by_url,
                url,
                max_counts,
                skip_existing,
                _make_ytdlp_progress_cb(task_id, max_counts or 0),
                task_id,
                False,
                not skip_existing,
            )
        )
        poll_task = asyncio.create_task(self._poll_download(task_id))
        try:
            try:
                result = await dl_task
            except (RuntimeError, OSError, ValueError) as e:
                error_msg = str(e)
                logger.error(f"[B站下载] 失败: {error_msg}")
                if "412" in error_msg or "blocked" in error_msg.lower():
                    await self.report_progress(
                        0.5,
                        "B站请求被拦截(412)，请更换IP或稍后重试",
                        stage="downloading",
                    )
                    raise RuntimeError(f"B站请求被拦截(412)，请更换IP或稍后重试: {error_msg}")
                raise
        finally:
            poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll_task
            clear_download_progress(task_id)
        if isinstance(result, dict):
            last_result.update(result)
            cookie_warning = result.get("cookie_warning")
            if cookie_warning:
                if result.get("cookie_status") == "blocked":
                    msg = f"B站请求被风控拦截，本次以匿名方式下载：{cookie_warning}"
                else:
                    msg = f"B站 Cookie 已失效，本次以匿名方式下载：{cookie_warning}"
                await self.report_progress(0.5, msg, stage="downloading")
            if result.get("success") is False:
                err = str(result.get("error") or "未知错误")
                if "412" in err:
                    err = f"B站请求被拦截(412)，请更换IP或稍后重试: {err}"
                logger.error(f"[B站下载] 失败: {err}")
                raise RuntimeError(err)
            new_files = result.get("new_files") or []
            uploader = result.get("uploader")
            logger.info(
                f"[B站下载] 结束: {len(new_files)} 个新文件"
                f"{'，UP主=' + uploader.get('nickname', '?') if uploader else ''}"
            )
            return new_files
        logger.warning(f"[B站下载] 返回格式异常: {type(result)}")
        return []

    async def _download_youtube(
        self,
        task_id: str,
        uid: str,
        sec_user_id: str,
        max_counts: int | None,
        skip_existing: bool,
        last_result: dict[str, Any],
    ) -> list[str]:
        from media_tools.platform.youtube import download_channel_by_url

        channel_id = sec_user_id or uid.split(":", 1)[-1]
        url = f"https://www.youtube.com/channel/{channel_id}"
        logger.info(f"[YouTube下载] 启动: {url} (max={max_counts or '全部'}, skip={skip_existing})")
        init_download_progress(task_id, total=max_counts or 0, stage=Stage.DOWNLOADING)
        dl_task = asyncio.create_task(
            asyncio.to_thread(
                download_channel_by_url,
                url,
                max_counts,
                skip_existing,
                _make_ytdlp_progress_cb(task_id, max_counts or 0),
                task_id,
                False,
                not skip_existing,
            )
        )
        poll_task = asyncio.create_task(self._poll_download(task_id))
        try:
            try:
                result = await dl_task
            except (RuntimeError, OSError, ValueError) as e:
                error_msg = str(e)
                logger.error(f"[YouTube下载] 失败: {error_msg}")
                raise
        finally:
            poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll_task
            clear_download_progress(task_id)
        if isinstance(result, dict):
            last_result.update(result)
            new_files = result.get("new_files") or []
            uploader = result.get("uploader")
            logger.info(
                f"[YouTube下载] 结束: {len(new_files)} 个新文件"
                f"{'，频道=' + uploader.get('nickname', '?') if uploader else ''}"
            )
            return new_files
        logger.warning(f"[YouTube下载] 返回格式异常: {type(result)}")
        return []

    async def _download_douyin(
        self,
        task_id: str,
        uid: str,
        sec_user_id: str,
        max_counts: int | None,
        skip_existing: bool,
        interval: str | None,
        last_result: dict[str, Any],
    ) -> list[str]:
        from media_tools.core.config import get_download_engine
        from media_tools.platform.douyin import download_by_url
        from media_tools.scheduler import ledger as task_ledger

        if sec_user_id.startswith("MS4w"):
            url = f"https://www.douyin.com/user/{sec_user_id}"
        else:
            url = f"https://www.douyin.com/user/{uid}"

        existing_source = "file" if self._mode == "full" else "file+db"

        if get_download_engine() == "native":
            from media_tools.download.native.service import native_download_user

            try:
                result = await native_download_user(
                    url,
                    max_counts=max_counts,
                    skip_existing=skip_existing,
                    interval=interval,
                    existing_source=existing_source,
                    task_id=task_id,
                    progress_start=0.1,
                    progress_end=0.68 if task_ledger.is_ledger_enabled() else 0.58,
                    task_type=f"creator_sync_{self._mode}",
                    advance_watermark=False,
                )
            finally:
                clear_download_progress(task_id)

            if isinstance(result, dict):
                last_result.update(result)
            if not isinstance(result, dict):
                raise RuntimeError(f"下载失败: {result}")
            return result.get("new_files") or []

        dl_task = asyncio.create_task(
            asyncio.to_thread(
                download_by_url,
                url,
                max_counts,
                False,
                skip_existing,
                task_id,
                interval,
                existing_source,
            )
        )
        poll_task = asyncio.create_task(self._poll_download(task_id))
        try:
            result = await dl_task
        finally:
            poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll_task
            clear_download_progress(task_id)

        if isinstance(result, dict):
            last_result.update(result)

        if not isinstance(result, dict) or not result.get("success"):
            err = result.get("error") if isinstance(result, dict) else ""
            msg = f"下载失败: {err}" if err else f"下载失败: {result}"
            logger.warning(msg)
            raise RuntimeError(msg)

        return (result.get("new_files") or []) if isinstance(result, dict) else []

    async def _poll_download(self, task_id: str) -> None:
        """轮询共享下载进度表并上报任务进度（抖音/B站/YouTube 通用）。"""
        while True:
            await asyncio.sleep(2)
            info = get_download_progress(task_id)
            if not info:
                continue
            d = info.get("download_progress", {}).get("downloaded", 0)
            s = info.get("download_progress", {}).get("skipped", 0)
            dl_info = info.get("download_progress") or {}
            total = dl_info.get("total", 0) or 0
            current_video = dl_info.get("current_video", "")
            current_index = dl_info.get("current_index", 0)
            current_pct = min(max(float(dl_info.get("current_video_progress") or 0.0), 0.0), 100.0)
            if total > 0:
                partial = current_pct / 100.0
                # playlist_index 能覆盖被跳过的视频，比单看已下载数更接近真实位置。
                fraction = (current_index - 1 + partial) / total if current_index > 0 else (d + partial) / total
                progress = 0.1 + 0.6 * min(fraction, 1.0)
            else:
                progress = min(0.65, 0.1 + (d + s) * 0.05)
            if current_video:
                if total > 0:
                    message = f"正在下载 ({current_index}/{total}): {current_video} {current_pct:.0f}%"
                else:
                    message = f"正在下载: {current_video} {current_pct:.0f}%"
            else:
                message = f"已下载 {d} 个，跳过 {s} 个"
            await self.report_progress(
                progress,
                message,
                stage=info.get("stage", "downloading"),
                pipeline_progress={
                    "download": {
                        "done": d,
                        "total": total,
                        "current_title": current_video,
                        "current_index": current_index,
                        "current_progress": current_pct,
                        "current_video_progress": current_pct,
                    },
                },
            )

    # ------------------------------------------------------------------
    # 对账逻辑
    # ------------------------------------------------------------------
    async def _reconcile(self, uid: str) -> tuple[list[dict], list[dict], int, int]:
        missing_items: list[dict[str, Any]] = []
        missing_subtasks: list[dict[str, Any]] = []
        reconcile_total = 0
        reconcile_missing = 0
        try:
            with get_db_connection() as conn:
                cursor = conn.execute("SELECT aweme_id, desc FROM video_metadata WHERE uid = ?", (uid,))
                rows = cursor.fetchall()
                if rows:
                    videos: list[tuple[str, str]] = []
                    for r in rows:
                        aweme_id = r["aweme_id"] if isinstance(r, sqlite3.Row) else r[0]
                        title = r["desc"] if isinstance(r, sqlite3.Row) else r[1]
                        videos.append((str(aweme_id), str(title or "")))

                    reconcile_total = len(videos)
                    placeholders = ",".join(["?"] * len(videos))
                    cursor = conn.execute(
                        f"SELECT asset_id, video_status FROM media_assets WHERE creator_uid = ? AND asset_id IN ({placeholders})",
                        (uid, *[v[0] for v in videos]),
                    )
                    status_map = {}
                    for r in cursor.fetchall():
                        asset_id = r["asset_id"] if isinstance(r, sqlite3.Row) else r[0]
                        video_status = r["video_status"] if isinstance(r, sqlite3.Row) else r[1]
                        status_map[str(asset_id)] = str(video_status or "")

                    for aweme_id, title in videos:
                        video_status = status_map.get(aweme_id) or ""
                        if video_status not in ("downloaded", "archived"):
                            reason = "未找到已下载文件"
                            reconcile_missing += 1
                            missing_items.append(
                                {
                                    "aweme_id": aweme_id,
                                    "title": title,
                                    "status": "manual_required",
                                    "reason": reason,
                                    "attempts": 0,
                                }
                            )
                            missing_subtasks.append({"title": title, "status": "manual_required", "error": reason})

                    if missing_items:
                        try:
                            row = conn.execute(
                                "SELECT payload FROM task_queue WHERE task_id = ?",
                                (self._task_id,),
                            ).fetchone()
                            existing_raw = (
                                row["payload"] if row and isinstance(row, sqlite3.Row) else (row[0] if row else None)
                            )
                            base: dict[str, Any] = {}
                            if existing_raw:
                                try:
                                    parsed = json.loads(str(existing_raw))
                                except (TypeError, ValueError, json.JSONDecodeError):
                                    parsed = {}
                                if isinstance(parsed, dict):
                                    base = parsed
                            base["missing_items"] = missing_items
                            conn.execute(
                                "UPDATE task_queue SET payload = ? WHERE task_id = ?",
                                (json.dumps(base, ensure_ascii=False), self._task_id),
                            )
                            conn.commit()
                        except sqlite3.Error:
                            pass
        except (sqlite3.Error, OSError, ValueError, TypeError):
            missing_items = []
            missing_subtasks = []
            reconcile_total = 0
            reconcile_missing = 0

        return missing_items, missing_subtasks, reconcile_total, reconcile_missing

    # ------------------------------------------------------------------
    # 辅助方法
    # ------------------------------------------------------------------
    async def _update_creator_info(self, last_result: dict[str, Any], uid: str) -> None:
        uploader = last_result.get("uploader")
        if not uploader or not uploader.get("nickname"):
            return
        with get_db_connection() as conn:
            creator_columns = get_table_columns(conn, "creators")
            if "homepage_url" in creator_columns:
                conn.execute(
                    "UPDATE creators SET nickname = ?, homepage_url = ? WHERE uid = ?",
                    (uploader["nickname"], uploader.get("homepage_url", ""), uid),
                )
            else:
                conn.execute(
                    "UPDATE creators SET nickname = ? WHERE uid = ?",
                    (uploader["nickname"], uid),
                )
            conn.commit()

    async def _refresh_avatar(self, platform: str, uid: str, sec_user_id: str) -> None:
        """同步后刷新创作者头像 CDN URL（不下载图片）。

        - best-effort：任何异常都吞掉，绝不影响同步结果
        - 仅当拿到非空头像、且 creators 表有 avatar 列时才写入
        - 空头像不覆盖已有值
        """
        try:
            avatar = await self._fetch_avatar(platform, uid, sec_user_id)
        except (RuntimeError, OSError, ValueError) as e:
            logger.warning(f"[头像刷新] 获取失败，跳过: {e}")
            return

        if not avatar:
            return

        try:
            with get_db_connection() as conn:
                if "avatar" not in get_table_columns(conn, "creators"):
                    return
                conn.execute("UPDATE creators SET avatar = ? WHERE uid = ?", (avatar, uid))
                conn.commit()
            logger.info(f"[头像刷新] 已更新 {uid} 的头像 URL")
        except sqlite3.Error as e:
            logger.warning(f"[头像刷新] 写库失败，跳过: {e}")

    async def _fetch_avatar(self, platform: str, uid: str, sec_user_id: str) -> str:
        """按平台获取头像 CDN URL；获取不到返回空串。"""
        if platform == "bilibili":
            from media_tools.bilibili.nickname import fetch_bilibili_profile

            mid = sec_user_id or uid.split(":", 1)[-1]
            profile = await fetch_bilibili_profile(mid)
            return profile.get("avatar", "") or ""

        if platform == "youtube":
            from media_tools.platform.youtube import fetch_youtube_channel_info

            channel_id = sec_user_id or uid.split(":", 1)[-1]
            url = f"https://www.youtube.com/channel/{channel_id}"
            info = await asyncio.to_thread(fetch_youtube_channel_info, url)
            return info.get("avatar", "") or ""

        # douyin：复用 F2 实时 profile
        from media_tools.douyin.core.following_mgr import _fetch_user_info_via_f2

        if not sec_user_id:
            return ""
        url = f"https://www.douyin.com/user/{sec_user_id}"
        user_info = await asyncio.to_thread(_fetch_user_info_via_f2, url, sec_user_id)
        if isinstance(user_info, dict):
            return user_info.get("avatar_url", "") or ""
        return ""

    def _build_result_summary(
        self,
        transcribe_stats: dict[str, int],
        reconcile_total: int,
        reconcile_missing: int,
    ) -> dict[str, int]:
        if transcribe_stats["total"] > 0:
            return {
                "success": transcribe_stats["success_count"],
                "failed": transcribe_stats["failed_count"],
                "skipped": 0,
                "total": transcribe_stats["total"],
            }
        elif reconcile_total > 0:
            return {
                "success": max(reconcile_total - reconcile_missing, 0),
                "failed": reconcile_missing,
                "skipped": 0,
                "total": reconcile_total,
            }
        return {"success": 0, "failed": 0, "skipped": 0, "total": 0}

    def _build_message(
        self,
        display_name: str,
        total_downloaded: int,
        transcribe_stats: dict[str, int],
        reconcile_total: int,
        reconcile_missing: int,
        mode: str,
    ) -> str:
        if transcribe_stats["total"] > 0:
            return (
                f"{display_name} 同步完成：下载 {total_downloaded} 个，"
                f"转写成功 {transcribe_stats['success_count']} 个，"
                f"失败 {transcribe_stats['failed_count']} 个"
            )
        elif reconcile_total > 0 and reconcile_missing > 0:
            return (
                f"{display_name} 同步完成：入库 {reconcile_total} 条，缺失 {reconcile_missing} 条，可在任务详情中补齐"
            )
        return f"{display_name} 同步完成：共 {total_downloaded} 个新视频（{mode}）"

    async def _progress_fn(
        self,
        p: float,
        m: str,
        result_summary: dict | None = None,
        subtasks: list | None = None,
        stage: str = "",
        pipeline_progress: dict | None = None,
    ) -> None:
        """透传给 transcribe_files 的进度回调。"""
        await self.report_progress(
            p,
            m,
            stage=stage,
            pipeline_progress=pipeline_progress,
            result_summary=result_summary,
            subtasks=subtasks,
        )
