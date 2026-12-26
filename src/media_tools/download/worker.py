from __future__ import annotations

import logging
from typing import Any

from media_tools.scheduler.base import BaseWorker, register_worker
from media_tools.transcribe.worker import run_download_only

logger = logging.getLogger(__name__)


@register_worker("download")
class DownloadWorker(BaseWorker):
    """纯下载 Worker，不转写。"""

    task_type = "download"

    async def run(self, task_id: str, *, req: Any) -> None:
        result = await run_download_only(
            video_urls=req.video_urls,
            update_progress_fn=self._progress_fn,
            task_id=task_id,
        )
        s_count = int(result.get("success_count", 0) or 0)
        f_count = int(result.get("failed_count", 0) or 0)
        sk_count = int(result.get("skipped_count", 0) or 0)
        total = max(int(result.get("total", 0) or 0), s_count + f_count + sk_count)
        subtasks = result.get("subtasks") or None
        result_summary = {"success": s_count, "failed": f_count, "skipped": sk_count, "total": total}
        msg = f"下载完成：成功 {s_count} 个，失败 {f_count} 个"
        if sk_count:
            msg = f"{msg}，跳过 {sk_count} 个"
        if f_count == 0:
            await self.finalize_success(msg, result_summary=result_summary, subtasks=subtasks)
        elif s_count > 0 or sk_count > 0:
            await self.finalize_partial(msg, error_msg=f"下载失败 {f_count} 个视频", result_summary=result_summary, subtasks=subtasks)
        else:
            await self.finalize_failure(msg, error_msg=f"下载失败 {f_count} 个视频", result_summary=result_summary, subtasks=subtasks)

    async def _progress_fn(self, p: float, m: str, stage: str = "", pipeline_progress: dict | None = None) -> None:
        await self.report_progress(p, m, stage=stage, pipeline_progress=pipeline_progress)
