from __future__ import annotations

"""单博主并发单飞/排队互斥（主 loop 上的 asyncio.Lock，支持取消直达队列）。"""

import asyncio
import contextlib
import inspect
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from media_tools.douyin.core.cancel_registry import is_task_cancelled
from media_tools.download.native.gateway import TaskCancelledError
from media_tools.logger import get_logger

logger = get_logger("native.singleflight")

# 按事件循环隔离 Lock，避免跨测试 loop 复用已绑定旧 loop 的 Lock
_LOCKS_BY_LOOP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = weakref.WeakKeyDictionary()

_metrics: dict[str, int] = {
    "active_total": 0,
    "max_active_total": 0,
    "queue_wait_total": 0,
}
_key_active: dict[str, int] = {}
_key_max_active: dict[str, int] = {}


def reset_singleflight_metrics() -> None:
    for k in _metrics:
        _metrics[k] = 0
    _key_active.clear()
    _key_max_active.clear()


def get_singleflight_metrics() -> dict:
    return {
        **_metrics,
        "active_by_key": dict(_key_active),
        "max_active_by_key": dict(_key_max_active),
    }


def _get_lock(key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _LOCKS_BY_LOOP.get(loop)
    if per_loop is None:
        per_loop = {}
        _LOCKS_BY_LOOP[loop] = per_loop
    lock = per_loop.get(key)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[key] = lock
    return lock


def is_task_stopped(task_id: str | None) -> bool:
    """综合判断任务是否已请求取消/暂停/删除。"""
    if not task_id:
        return False
    if is_task_cancelled(task_id):
        return True
    try:
        from media_tools.scheduler.state import is_task_deleted, is_task_pause_requested

        if is_task_pause_requested(task_id) or is_task_deleted(task_id):
            return True
    except (ImportError, KeyError, RuntimeError):
        pass
    return False


@asynccontextmanager
async def creator_singleflight(
    key: str,
    *,
    task_id: str | None = None,
    on_queued: Callable[[], Awaitable[None] | None] | None = None,
) -> AsyncIterator[None]:
    """获取单博主互斥锁：先到先得，后来者排队；排队期间或拿到锁后若已取消则立即退出。

    - 取消安全：acquire 用独立子任务 + ``asyncio.wait`` 轮询取消标志；若取消瞬间 acquire
      恰好完成，在 finally 中负责释放锁并归还计数，绝不泄漏锁也不会把已取消任务放进临界区。
    - 互斥粒度：临界区包含翻页、下载落盘、media_assets/video_metadata 写入与水位推进。
    """
    lock_key = str(key or "unknown")
    lock = _get_lock(lock_key)
    entered_body = False
    acquire_task = asyncio.create_task(lock.acquire())

    try:
        queued_notified = False
        while True:
            _raise_if_stopped(task_id)
            done, _ = await asyncio.wait({acquire_task}, timeout=0.05)
            if acquire_task in done:
                if acquire_task.cancelled():
                    raise TaskCancelledError("acquire 被取消")
                exc = acquire_task.exception()
                if exc is not None:
                    raise exc
                break
            if not queued_notified:
                queued_notified = True
                _metrics["queue_wait_total"] += 1
                logger.info("单博主任务排队等待锁 key=%s task_id=%s", lock_key[:24], task_id)
                if on_queued is not None:
                    res = on_queued()
                    if inspect.isawaitable(res):
                        await res

        # 拿到锁后再次检查取消：排队期间被取消的任务拿到锁也绝不开始下载
        _raise_if_stopped(task_id)

        _key_active[lock_key] = _key_active.get(lock_key, 0) + 1
        _key_max_active[lock_key] = max(_key_max_active.get(lock_key, 0), _key_active[lock_key])
        _metrics["active_total"] += 1
        _metrics["max_active_total"] = max(_metrics["max_active_total"], _metrics["active_total"])
        entered_body = True
        yield
    finally:
        if not acquire_task.done():
            acquire_task.cancel()
            with contextlib.suppress(BaseException):
                await acquire_task
        if acquire_task.done() and not acquire_task.cancelled():
            got_lock = False
            with contextlib.suppress(Exception):
                got_lock = bool(acquire_task.result())
            if got_lock:
                if entered_body:
                    _key_active[lock_key] = max(0, _key_active.get(lock_key, 1) - 1)
                    _metrics["active_total"] = max(0, _metrics["active_total"] - 1)
                lock.release()


def _raise_if_stopped(task_id: str | None) -> None:
    if is_task_stopped(task_id):
        raise TaskCancelledError(f"任务 {task_id} 已取消/暂停/删除")
