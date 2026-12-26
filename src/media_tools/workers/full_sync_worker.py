from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import datetime

from media_tools.douyin.core.cancel_registry import clear_download_progress, get_download_progress
from media_tools.douyin.core.following_mgr import list_users
from media_tools.platform.douyin import download_by_uid
from media_tools.scheduler.base import BaseWorker, register_worker
from media_tools.scheduler.repository import TaskRepository
from media_tools.store.db import get_db_connection


@register_worker("full_sync")
class FullSyncWorker(BaseWorker):
    """全量同步 Worker：遍历关注列表，逐个下载创作者视频。"""

    task_type = "full_sync"

    async def run(
        self,
        task_id: str,
        *,
        mode: str = "incremental",
        batch_size: int | None = None,
        original_params: dict | None = None,
    ) -> None:
        from media_tools.core.config import is_auto_pipeline_enabled

        if is_auto_pipeline_enabled():
            await self._run_via_persistent_queue(task_id, mode=mode, batch_size=batch_size)
            return

        users = list_users()
        if not users:
            await self.finalize_success("关注列表为空")
            return

        total = len(users)
        creator_success = 0
        creator_failed = 0
        new_video_count = 0
        skip_existing = True

        for index, user in enumerate(users, 1):
            uid = user.get("uid") or ""
            name = user.get("nickname") or user.get("name") or uid or f"creator-{index}"
            await self.report_progress(
                (index - 1) / total,
                f"正在同步 {name} ({index}/{total}) [{mode}]",
                stage="downloading",
            )

            interval = None
            if mode == "incremental":
                interval = await self._fetch_interval_for_uid(uid)

            existing_source = "file" if mode == "full" else "file+db"

            from media_tools.core.config import get_download_engine

            if get_download_engine() == "native":
                # native 全程在当前 loop 原生 await：取消（CancelledError / 停止标志）绝不进入 finally 写进度，
                # 水位由 native 内核在列表完整且 0 失败时按 UTC CURRENT_TIMESTAMP 推进，这里不重复写本地时间格式。
                from media_tools.download.native.service import native_download_by_url

                sec_user_id = user.get("sec_user_id") or ""
                profile_url = (
                    f"https://www.douyin.com/user/{sec_user_id}"
                    if sec_user_id.startswith("MS4w")
                    else f"https://www.douyin.com/user/{uid or sec_user_id}"
                )
                try:
                    result = await native_download_by_url(
                        profile_url,
                        max_counts=batch_size,
                        skip_existing=skip_existing,
                        interval=interval,
                        existing_source=existing_source,
                        task_id=task_id,
                        progress_start=(index - 1) / total,
                        progress_end=index / total,
                        task_type="full_sync",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 单博主异常记失败继续同步下一位
                    creator_failed += 1
                    await self.report_progress(
                        (index - 1) / total,
                        f"{name} 同步失败: {exc}",
                    )
                else:
                    if isinstance(result, dict) and result.get("success"):
                        creator_success += 1
                        new_video_count += len(result.get("new_files") or [])
                    else:
                        creator_failed += 1
                        new_video_count += len(result.get("new_files") or []) if isinstance(result, dict) else 0
                continue

            try:
                dl_task = asyncio.create_task(
                    asyncio.to_thread(
                        download_by_uid,
                        uid,
                        batch_size,
                        skip_existing,
                        task_id,
                        interval,
                        existing_source,
                    )
                )
                poll_task = asyncio.create_task(self._poll_creator_download(task_id, index, total, name, batch_size))
                try:
                    result = await dl_task
                finally:
                    poll_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await poll_task
                    clear_download_progress(task_id)

                if isinstance(result, dict) and result.get("success"):
                    creator_success += 1
                    new_video_count += len(result.get("new_files") or [])
                    await self._update_last_fetch_time(uid)
                else:
                    creator_failed += 1
            except asyncio.CancelledError:
                raise
            except (RuntimeError, OSError) as exc:
                creator_failed += 1
                await self.report_progress(
                    (index - 1) / total,
                    f"{name} 同步失败: {exc}",
                )
            finally:
                await self.report_progress(
                    index / total,
                    f"已完成 {name} ({index}/{total})",
                )

        result_summary = {
            "success": creator_success,
            "failed": creator_failed,
            "skipped": 0,
            "total": total,
        }
        msg = (
            f"全量同步完成：成功 {creator_success} 位，失败 {creator_failed} 位，"
            f"新增 {new_video_count} 个视频（{mode}）"
        )
        if creator_failed == 0:
            await self.finalize_success(msg, result_summary=result_summary)
        elif creator_success > 0:
            await self.finalize_partial(
                msg,
                error_msg=f"{creator_failed} 位创作者同步失败",
                result_summary=result_summary,
            )
        else:
            await self.finalize_failure(
                msg,
                error_msg=f"全部 {total} 位创作者同步失败",
                result_summary=result_summary,
            )

    async def _run_via_persistent_queue(
        self,
        task_id: str,
        *,
        mode: str,
        batch_size: int | None,
    ) -> None:
        from media_tools.scheduler.pipeline_queue import enqueue_task_sync

        norm_mode = mode if mode in ("incremental", "missing", "full") else "incremental"
        with get_db_connection() as conn:
            rows = conn.execute(
                "SELECT uid, sec_user_id, nickname FROM creators WHERE COALESCE(platform, 'douyin') = 'douyin' "
                "AND COALESCE(sync_status, 'active') != 'deleted'"
            ).fetchall()
            creators_by_uid: dict[str, dict] = {}
            for r in rows:
                uid_val = str(r["uid"] or "").strip()
                if uid_val:
                    creators_by_uid[uid_val] = dict(r)
            for user in list_users():
                uid_val = str(user.get("uid") or "").strip()
                if uid_val and uid_val not in creators_by_uid:
                    creators_by_uid[uid_val] = {
                        "uid": uid_val,
                        "sec_user_id": user.get("sec_user_id"),
                        "nickname": user.get("nickname"),
                    }
                    conn.execute(
                        "INSERT OR IGNORE INTO creators (uid, sec_user_id, nickname, platform, sync_status) "
                        "VALUES (?, ?, ?, 'douyin', 'active')",
                        (uid_val, user.get("sec_user_id"), user.get("nickname")),
                    )
            conn.commit()

        if not creators_by_uid:
            await self.finalize_success("关注列表为空")
            return

        tids: list[str] = []
        for uid_val in creators_by_uid:
            tid, _ = enqueue_task_sync(
                f"creator_sync_{norm_mode}",
                {"uid": uid_val, "mode": norm_mode, "batch_size": batch_size},
                priority=0,
                coalesce=True,
                source="full_sync",
            )
            tids.append(tid)

        TaskRepository.patch_payload(task_id, {"enqueued_task_ids": tids, "enqueued_count": len(tids)})
        await self.finalize_success(
            f"已投递 {len(tids)} 位创作者到自动同步队列",
            result_summary={"success": 0, "failed": 0, "skipped": 0, "total": 0},
        )

    async def _fetch_interval_for_uid(self, uid: str) -> str | None:
        def _fetch():
            try:
                with get_db_connection() as conn:
                    cursor = conn.execute(
                        "SELECT last_fetch_time FROM creators WHERE uid = ?",
                        (uid,),
                    )
                    row = cursor.fetchone()
                    last_fetch = (row["last_fetch_time"] if isinstance(row, dict) else row[0]) if row else None
                from media_tools.creators.sync import _build_interval_from_last_fetch

                return _build_interval_from_last_fetch(last_fetch)
            except (sqlite3.Error, OSError):
                return None

        return await asyncio.to_thread(_fetch)

    async def _update_last_fetch_time(self, uid: str) -> None:
        def _update():
            try:
                with get_db_connection() as conn:
                    conn.execute(
                        "UPDATE creators SET last_fetch_time = ? WHERE uid = ?",
                        (datetime.now().isoformat(), uid),
                    )
            except sqlite3.Error:
                pass

        await asyncio.to_thread(_update)

    async def _poll_creator_download(
        self,
        task_id: str,
        index: int,
        total: int,
        name: str,
        batch_size: int | None,
    ) -> None:
        while True:
            await asyncio.sleep(5)
            info = get_download_progress(task_id)
            if not info:
                continue
            d = info.get("download_progress", {}).get("downloaded", 0)
            s = info.get("download_progress", {}).get("skipped", 0)
            info.get("details", [])
            info.get("errors", [])
            progress = (index - 1) / total + 0.5 / total * min(d / max(batch_size or 50, 1), 1.0)
            await self.report_progress(
                progress,
                f"{name}：已下载 {d} 个，跳过 {s} 个",
                pipeline_progress={"download": {"done": d, "skipped": s}},
            )
