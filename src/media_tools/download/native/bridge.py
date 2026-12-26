from __future__ import annotations

"""同步入口到主 loop 原生 async 执行体的桥接（避免 to_thread + asyncio.run 各自为政）。"""

import asyncio
import contextlib
from collections.abc import Coroutine
from typing import Any

from media_tools.core import background
from media_tools.logger import get_logger

logger = get_logger("native.bridge")


def run_native_on_main_loop(coro: Coroutine[Any, Any, Any], *, timeout: float | None = 600.0) -> Any:
    """把 native 协程投递到服务主 loop 执行并同步等待结果。

    - 服务主 loop 正在运行且当前不在主 loop 线程：``run_coroutine_threadsafe`` 投递回主 loop，
      确保单博主锁、取消标志检查与任务取消（active_task.cancel()）都在同一个 loop 上生效；
    - 已在主 loop 线程内：同步阻塞会导致死锁，立即抛 RuntimeError 提示改用 async 接口；
    - 无服务主 loop（纯 CLI / 独立脚本）：若当前线程无 running loop 则 ``asyncio.run``，否则报错。
    """
    loop = background.get_main_loop()
    if loop is not None and loop.is_running():
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            coro.close()
            raise RuntimeError("已在主事件循环线程内，请直接 await download_by_url_async 而非调用同步桥接")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout=timeout)
        except BaseException:
            if not fut.done():
                fut.cancel()
            raise

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    coro.close()
    raise RuntimeError("当前线程已有运行中的事件循环，请直接 await download_by_url_async")


def close_coro_safely(coro: Coroutine[Any, Any, Any] | None) -> None:
    if coro is not None:
        with contextlib.suppress(Exception):
            coro.close()
