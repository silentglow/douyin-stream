from __future__ import annotations

"""转写工作者 - 视频转写逻辑"""

import asyncio
import inspect
import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)


async def _transcribe_files_legacy(task_id: str, _progress_fn, new_files: list, display_name: str, auto_delete: bool = False):
    """开关关闭时的原始转写流程（逐字保留，保证切回旧路后行为完全不变）。"""
    from media_tools.core.config import load_pipeline_config
    from media_tools.transcribe.service import create_orchestrator

    await _progress_fn(0.6, f"下载完成，准备转写 {len(new_files)} 个视频...", stage="transcribe")
    pipeline_config = load_pipeline_config()
    orchestrator = create_orchestrator(
        pipeline_config,
        creator_folder_override=display_name,
    )
    total = len(new_files)
    subtasks: list[dict] = []
    video_paths = [Path(f) for f in new_files]

    # 使用 orchestrator 的 transcribe_batch 统一并发控制
    # （共享 HTTP API context、账号互斥、导出限流）
    try:
        report = await orchestrator.transcribe_batch(video_paths, resume=False)
    except (OSError, RuntimeError) as exc:
        logger.error(f"批量转写失败: {exc}")
        for vp in video_paths:
            subtasks.append({"title": vp.stem[:60], "status": "failed", "error": str(exc), "video_path": str(vp)})
        return {
            "success_count": 0,
            "failed_count": total,
            "total": total,
            "subtasks": subtasks,
            "result_summary": {"success": 0, "failed": total, "skipped": 0, "total": total},
        }

    # 从 report 构建统计和子任务列表
    success_count = report.success
    failed_count = report.failed

    for r in report.results:
        title = Path(r.get("video_path", "")).stem[:60]
        if r.get("success"):
            subtasks.append({"title": title, "status": "completed"})
        else:
            error_msg = r.get("error", "转写失败")
            error_type = r.get("error_type", "unknown")
            subtasks.append(
                {
                    "title": title,
                    "status": "failed",
                    "error": f"[{error_type}] {error_msg}",
                    "video_path": r.get("video_path"),
                }
            )

    # 删除已成功转写的源视频
    if auto_delete:
        from media_tools.assets.service import MediaAssetService

        for r in report.results:
            if r.get("success"):
                vp = Path(r.get("video_path", ""))
                if MediaAssetService.mark_archived(vp):
                    try:
                        vp.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        logger.error(f"删除转写后视频失败: {vp}, {e}")
                else:
                    logger.warning(f"归档标记未命中记录，保留源视频: {vp}")

    result_summary = {
        "success": success_count,
        "failed": failed_count,
        "skipped": 0,
        "total": total,
    }
    await _progress_fn(
        0.9,
        f"转写完成：成功 {success_count} 个，失败 {failed_count} 个",
        result_summary=result_summary,
        subtasks=subtasks,
        stage="transcribe",
    )
    return {
        "success_count": success_count,
        "failed_count": failed_count,
        "total": total,
        "subtasks": subtasks,
        "result_summary": result_summary,
    }


def _read_current_task_progress(task_id: str) -> float:
    """读取任务当前 DB 进度，作为转写阶段进度区间的起点（保证绝不回退）。"""
    if not task_id:
        return 0.6
    try:
        from media_tools.store.db import get_db_connection

        with get_db_connection() as conn:
            row = conn.execute("SELECT progress FROM task_queue WHERE task_id = ?", (task_id,)).fetchone()
            if row is not None:
                val = row[0] if not isinstance(row, dict) else row.get("progress")
                if val is not None:
                    return max(0.0, min(0.95, float(val)))
    except (sqlite3.Error, OSError, TypeError, ValueError) as e:
        logger.debug(f"读取当前任务进度失败 task_id={task_id}: {e}")
    return 0.6


async def _safe_progress_call(
    progress_fn,
    progress: float,
    msg: str,
    *,
    stage: str = "transcribing",
    pipeline_progress: dict | None = None,
    result_summary: dict | None = None,
    subtasks: list | None = None,
) -> None:
    """兼容多种 _progress_fn 签名（有的不支持 pipeline_progress / result_summary）。"""
    if progress_fn is None:
        return

    attempts = []
    if pipeline_progress is not None and result_summary is not None:
        attempts.append(
            lambda: progress_fn(
                progress,
                msg,
                stage=stage,
                pipeline_progress=pipeline_progress,
                result_summary=result_summary,
                subtasks=subtasks,
            )
        )
    if pipeline_progress is not None:
        attempts.append(lambda: progress_fn(progress, msg, stage=stage, pipeline_progress=pipeline_progress))
    if result_summary is not None:
        attempts.append(
            lambda: progress_fn(progress, msg, result_summary=result_summary, subtasks=subtasks, stage=stage)
        )
    attempts.append(lambda: progress_fn(progress, msg, stage=stage))
    attempts.append(lambda: progress_fn(progress, msg))

    last_type_err: TypeError | None = None
    for fn in attempts:
        try:
            res = fn()
        except TypeError as e:
            last_type_err = e
            continue
        if inspect.isawaitable(res):
            await res
        return
    if last_type_err is not None:
        logger.debug(f"进度回调签名均不匹配，忽略本次进度: {last_type_err}")


async def transcribe_files(task_id: str, _progress_fn, new_files: list, display_name: str, auto_delete: bool = False):
    """转写一批视频文件，返回统计信息。

    账本开关开启时：
    - 接上 orchestrator.on_progress 回调，按文件终态去重计数，实时展示每个文件状态；
    - 以 DB 当前进度为区间起点 [base_progress, 0.95]，单调不减（绝不出现 0.72→0.6 或首帧跳 1.0）；
    - 批次结束以 report.results 对账终态（覆盖 on_progress 未发出的异常失败路径）。
    开关关闭时走 _transcribe_files_legacy 原路径。
    """
    from media_tools.scheduler import ledger as task_ledger

    if not task_ledger.is_ledger_enabled():
        return await _transcribe_files_legacy(task_id, _progress_fn, new_files, display_name, auto_delete=auto_delete)

    from media_tools.core.config import load_pipeline_config
    from media_tools.transcribe.service import create_orchestrator

    total = len(new_files)
    base_progress = _read_current_task_progress(task_id)
    end_progress = max(base_progress, 0.95)

    pipeline_config = load_pipeline_config()
    orchestrator = create_orchestrator(
        pipeline_config,
        creator_folder_override=display_name,
    )

    subtasks: list[dict] = []
    video_paths = [Path(f) for f in new_files]

    _file_states: dict[str, dict] = {}
    _terminal_keys: set[str] = set()
    _success_keys: set[str] = set()
    _failed_keys: set[str] = set()
    _pending: list = []
    state_lock = asyncio.Lock() if _has_running_loop() else None

    def _apply_progress(current: int, video_path: Path, status: str, account_id=None) -> tuple[float, dict]:
        nonlocal _last_sent
        key = str(video_path)
        title = video_path.stem
        if current == 1:
            _file_states[key] = {
                "title": title,
                "status": "completed",
                "stage": "完成",
                "video_path": key,
            }
            _terminal_keys.add(key)
            _success_keys.add(key)
            _failed_keys.discard(key)
        else:
            is_terminal_fail = "已达最大尝试次数" in status
            _file_states[key] = {
                "title": title,
                "status": "failed" if is_terminal_fail else "running",
                "stage": status,
                "video_path": key,
            }
            if is_terminal_fail:
                _terminal_keys.add(key)
                _failed_keys.add(key)
                _success_keys.discard(key)

        done_terminal = len(_terminal_keys)
        ratio = min(1.0, done_terminal / total) if total > 0 else 0.0
        progress = min(end_progress, max(_last_sent, base_progress + (end_progress - base_progress) * ratio))
        _last_sent = progress
        tr_info: dict = {"done": len(_success_keys), "failed": len(_failed_keys), "total": total, "current_video": title}
        if account_id:
            tr_info["account_id"] = account_id
        pp = {"transcribe": tr_info, "files": [dict(f) for f in _file_states.values()]}
        return progress, pp

    _last_sent = base_progress

    def _on_progress(current: int, total_cb: int, video_path: Path, status: str, account_id=None):
        del total_cb  # 回调 total 为单视频语义（恒为 1），不可作批量分母
        if state_lock is None:
            progress, pp = _apply_progress(current, video_path, status, account_id)
            msg_text = f"正在转写 ({pp['transcribe']['done'] + pp['transcribe']['failed']}/{total})：{video_path.stem} · {status}"
            coro = _safe_progress_call(_progress_fn, progress, msg_text, stage="transcribing", pipeline_progress=pp)
            _schedule_coro(coro, _pending)
            return

        async def _run():
            async with state_lock:
                progress, pp = _apply_progress(current, video_path, status, account_id)
                done_terminal = pp["transcribe"]["done"] + pp["transcribe"]["failed"]
                msg_text = f"正在转写 ({done_terminal}/{total})：{video_path.stem} · {status}"
            await _safe_progress_call(_progress_fn, progress, msg_text, stage="transcribing", pipeline_progress=pp)

        _schedule_coro(_run(), _pending)

    orchestrator.on_progress = _on_progress

    if total == 0:
        return {
            "success_count": 0,
            "failed_count": 0,
            "total": 0,
            "subtasks": [],
            "result_summary": {"success": 0, "failed": 0, "skipped": 0, "total": 0},
        }

    await _safe_progress_call(
        _progress_fn,
        base_progress,
        f"下载完成，准备转写 {total} 个视频...",
        stage="transcribing",
        pipeline_progress={"transcribe": {"done": 0, "failed": 0, "total": total}},
    )

    report = None
    batch_error: Exception | None = None
    try:
        report = await orchestrator.transcribe_batch(video_paths, resume=False)
    except (OSError, RuntimeError) as exc:
        logger.error(f"批量转写失败: {exc}")
        batch_error = exc
    finally:
        orchestrator.on_progress = None

    # 收敛所有已派发的进度任务，确保后续终帧不被迟到的中间帧覆盖
    await _drain_progress_tasks(_pending)

    subtasks = []
    seen_paths: set[str] = set()
    if report is not None:
        for r in report.results:
            vp_str = str(r.get("video_path") or "")
            if vp_str:
                seen_paths.add(vp_str)
            title = Path(vp_str).stem[:60]
            if r.get("success"):
                subtasks.append({"title": title, "status": "completed", "video_path": vp_str})
            else:
                error_msg = r.get("error", "转写失败")
                error_type = r.get("error_type", "unknown")
                subtasks.append(
                    {
                        "title": title,
                        "status": "failed",
                        "error": f"[{error_type}] {error_msg}",
                        "error_type": error_type,
                        "video_path": vp_str,
                    }
                )
        covered_names = {Path(s.get("video_path") or "").name for s in subtasks}
        for vp in video_paths:
            if str(vp) not in seen_paths and vp.name not in covered_names:
                subtasks.append({"title": vp.stem[:60], "status": "failed", "error": "未返回转写结果", "video_path": str(vp)})
    else:
        err_text = str(batch_error) if batch_error else "转写失败"
        for vp in video_paths:
            subtasks.append({"title": vp.stem[:60], "status": "failed", "error": err_text, "video_path": str(vp)})

    success_count = sum(1 for s in subtasks if s.get("status") == "completed")
    failed_count = total - success_count

    # 删除已成功转写的源视频
    if auto_delete and success_count > 0:
        from media_tools.assets.service import MediaAssetService

        for r in (report.results if report is not None else []):
            if r.get("success"):
                vp = Path(r.get("video_path", ""))
                try:
                    if MediaAssetService.mark_archived(vp):
                        vp.unlink()
                    else:
                        logger.warning(f"归档标记未命中记录，保留源视频: {vp}")
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logger.error(f"删除转写后视频失败: {vp}, {e}")

    result_summary = {
        "success": success_count,
        "failed": failed_count,
        "skipped": 0,
        "total": total,
    }
    final_progress = min(0.98, max(_last_sent, end_progress))
    await _safe_progress_call(
        _progress_fn,
        final_progress,
        f"转写完成：成功 {success_count} 个，失败 {failed_count} 个",
        result_summary=result_summary,
        subtasks=subtasks,
        stage="transcribing",
        pipeline_progress={
            "transcribe": {"done": success_count, "failed": failed_count, "total": total},
            "files": [
                {
                    "title": s["title"],
                    "status": s["status"],
                    "video_path": s.get("video_path"),
                    "stage": s["error"] if s.get("error") else "完成",
                }
                for s in subtasks
            ],
        },
    )
    return {
        "success_count": success_count,
        "failed_count": failed_count,
        "total": total,
        "subtasks": subtasks,
        "result_summary": result_summary,
    }


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _schedule_coro(coro, sink: list | None = None):
    """把回调产生的协程投递到运行中的事件循环（兼容工作线程触发），返回可等待句柄。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        task = loop.create_task(coro)
        if sink is not None:
            sink.append(task)
        return task
    # 回调在工作线程触发时投递回后台主循环
    try:
        from media_tools.core import background

        main_loop = background.get_main_loop()
    except Exception:  # noqa: BLE001
        main_loop = None
    if main_loop is not None and main_loop.is_running():
        fut = asyncio.run_coroutine_threadsafe(coro, main_loop)
        if sink is not None:
            sink.append(fut)
        return fut
    coro.close()
    return None


async def _drain_progress_tasks(pending: list) -> None:
    """终帧上报前收敛所有已派发的进度协程，避免迟到帧覆盖完成态。"""
    for p in list(pending):
        try:
            if isinstance(p, asyncio.Future):
                await p
            else:
                # concurrent.futures.Future 来自其他线程投递
                while not p.done():
                    await asyncio.sleep(0.01)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - 进度回调异常不影响主流程终态
            logger.debug(f"进度回调任务结束异常: {exc}")
