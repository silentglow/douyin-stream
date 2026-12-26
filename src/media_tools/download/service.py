from __future__ import annotations

import asyncio
import re
from concurrent.futures import CancelledError as FutureCancelledError
from dataclasses import dataclass, field
from typing import Any


def _use_native_douyin(url: str) -> bool:
    from media_tools.core.config import get_download_engine

    return resolve_platform(url) == "douyin" and get_download_engine() == "native"


@dataclass
class DownloadResult:
    """下载结果标准化容器，统一三个下载器的返回格式"""

    success: bool = True
    new_files: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    error: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def from_raw(raw: dict[str, Any]) -> DownloadResult:
        """从原始返回值构造，兼容各种下载器的返回格式"""
        if not isinstance(raw, dict):
            return DownloadResult(success=False, error=f"无效的下载结果: {type(raw).__name__}")
        return DownloadResult(
            success=bool(raw.get("success", True)),
            new_files=raw.get("new_files") or raw.get("downloaded_files") or [],
            skipped_files=raw.get("skipped_files") or raw.get("skipped") or [],
            error=str(raw.get("error", "")),
            raw=raw,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "new_files": self.new_files,
            "skipped_files": self.skipped_files,
            "error": self.error,
            "success_count": len(self.new_files),
            "failed_count": 0 if self.success else 1,
            **self.raw,
        }


def resolve_platform(url: str) -> str:
    value = (url or "").lower()
    if "bilibili.com" in value or "b23.tv" in value:
        return "bilibili"
    if "youtube.com" in value or "youtu.be" in value:
        return "youtube"
    return "douyin"


def is_aweme_url(url: str) -> bool:
    """判断是否为抖音单个视频链接（/video/xxx），而非用户主页链接（/user/xxx）"""
    return bool(re.search(r"douyin\.com/video/\d+", url))


def download_by_url(
    url: str, max_counts: int | None, disable_auto_transcribe: bool, skip_existing: bool, task_id: str | None = None
) -> DownloadResult:
    platform = resolve_platform(url)
    if platform == "douyin" and _use_native_douyin(url):
        from media_tools.download.native.bridge import run_native_on_main_loop
        from media_tools.download.native.service import native_download_by_url

        try:
            raw = run_native_on_main_loop(
                native_download_by_url(
                    url,
                    max_counts=max_counts,
                    disable_auto_transcribe=disable_auto_transcribe,
                    skip_existing=skip_existing,
                    task_id=task_id,
                    progress_end=0.68,
                ),
                timeout=None,
            )
        except (asyncio.CancelledError, FutureCancelledError):
            raise asyncio.CancelledError from None
        return DownloadResult.from_raw(raw)

    raw: dict[str, Any]
    if platform == "bilibili":
        from media_tools.platform.bilibili import download_up_by_url

        raw = download_up_by_url(
            url,
            max_counts=max_counts,
            skip_existing=skip_existing,
            task_id=task_id,
            disable_auto_transcribe=disable_auto_transcribe,
        )
    elif platform == "youtube":
        from media_tools.platform.youtube import download_channel_by_url

        raw = download_channel_by_url(
            url,
            max_counts=max_counts,
            skip_existing=skip_existing,
            task_id=task_id,
            disable_auto_transcribe=disable_auto_transcribe,
        )
    else:
        if is_aweme_url(url):
            from media_tools.platform.douyin import download_aweme_by_url

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                import concurrent.futures

                with concurrent.futures.ThreadPoolExecutor() as pool:
                    raw = pool.submit(asyncio.run, download_aweme_by_url(url, task_id=task_id)).result()
            else:
                raw = asyncio.run(download_aweme_by_url(url, task_id=task_id))
        else:
            from media_tools.platform.douyin import download_by_url as douyin_download

            raw = douyin_download(url, max_counts, disable_auto_transcribe, skip_existing, task_id=task_id)
    return DownloadResult.from_raw(raw)


async def download_by_url_async(
    url: str,
    max_counts: int | None = None,
    disable_auto_transcribe: bool = True,
    skip_existing: bool = True,
    task_id: str | None = None,
    *,
    interval: str | None = None,
    existing_source: str = "file+db",
    progress_start: float = 0.05,
    progress_end: float = 0.68,
    task_type: str = "download",
    **native_kwargs: Any,
) -> DownloadResult:
    """原生 async 下载入口：``download_engine == "native"`` 且为抖音链接时直接在调用方 loop 执行。

    非 native 或非抖音时回退 legacy（``asyncio.to_thread`` 包裹同步 router），保证开关切回 ``f2`` 立即恢复原行为。
    取消统一以 ``asyncio.CancelledError`` 向上传播，绝不包装成失败结果。
    """
    if _use_native_douyin(url):
        from media_tools.download.native.service import native_download_by_url

        raw = await native_download_by_url(
            url,
            max_counts=max_counts,
            disable_auto_transcribe=disable_auto_transcribe,
            skip_existing=skip_existing,
            task_id=task_id,
            interval=interval,
            existing_source=existing_source,
            progress_start=progress_start,
            progress_end=progress_end,
            task_type=task_type,
            **native_kwargs,
        )
        return DownloadResult.from_raw(raw)

    return await asyncio.to_thread(
        download_by_url, url, max_counts, disable_auto_transcribe, skip_existing, task_id
    )
