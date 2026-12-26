import asyncio
import contextlib
import json
import logging
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path as _Path
from typing import Any

from fastapi import APIRouter, HTTPException, Path

from media_tools.api.schemas import (
    AssetRetranscribeRequest,
    BatchPipelineRequest,
    CreatorDownloadRequest,
    CreatorTranscribeCleanupRetryRequest,
    CreatorTranscribeRequest,
    DownloadBatchRequest,
    FullSyncRequest,
    LocalTranscribeRequest,
    PipelineRequest,
    RecoverAwemeTranscribeRequest,
    RetryFailedAssetsRequest,
    ScanDirectoryRequest,
)

# WebSocket
from media_tools.api.websocket_manager import manager, websocket_endpoint
from media_tools.assets.reconciler import reconcile_transcripts
from media_tools.assets.repository import AssetRepository
from media_tools.common.paths import get_download_path, get_transcripts_path
from media_tools.core.config import get_runtime_setting_bool
from media_tools.douyin.core.cancel_registry import clear_cancel_event, clear_download_progress, set_cancel_event
from media_tools.scheduler.dispatcher import (
    _retry_task_worker,
    _start_task_worker,
    dispatch_new_task,
    resume_paused_task,
)

# Task operations
from media_tools.scheduler.ops import (
    _mark_task_cancelled,
    _mark_task_paused,
)
from media_tools.scheduler.progress import build_pipeline_progress
from media_tools.scheduler.repository import TaskRepository
from media_tools.scheduler.state import (
    _active_tasks,
    clear_task_deletion,
    clear_task_pause_request,
    request_task_deletion,
    request_task_pause,
)
from media_tools.services.cleanup import cleanup_paths_allowlist
from media_tools.services.file_browser import scan_directory, select_folder

router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"], redirect_slashes=False)
logger = logging.getLogger(__name__)


router.websocket("/ws")(websocket_endpoint)


@router.post("/pipeline")
async def trigger_pipeline(req: PipelineRequest):
    task_id = str(uuid.uuid4())
    return await dispatch_new_task(
        task_id,
        "pipeline",
        {
            "url": req.url,
            "max_counts": req.max_counts,
            "auto_delete": req.auto_delete,
        },
    )


def _serialize_tasks_for_response(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from media_tools.scheduler import ledger as task_ledger

    ledger_on = task_ledger.is_ledger_enabled()
    ids_to_serialize = [
        r["task_id"] for r in rows if ledger_on or task_ledger.is_pipeline_managed_payload(r.get("payload"))
    ]
    items_map = task_ledger.load_items_map_sync(ids_to_serialize) if ids_to_serialize else {}
    out: list[dict[str, Any]] = []
    for r in rows:
        if ledger_on or task_ledger.is_pipeline_managed_payload(r.get("payload")):
            out.append(task_ledger.serialize_task(r, items_map.get(r["task_id"], [])))
        else:
            r.pop("revision", None)
            out.append(r)
    return out


@router.get("/active")
def get_active_tasks():
    try:
        return _serialize_tasks_for_response(TaskRepository.find_active())
    except sqlite3.Error:
        logger.exception("get_active_tasks failed")
        raise HTTPException(status_code=500, detail="获取活跃任务失败")


def _enrich_task_with_pipeline_progress(task: dict[str, Any]) -> None:
    payload_raw = task.get("payload")
    payload: dict[str, Any] = {}
    if isinstance(payload_raw, str) and payload_raw:
        try:
            parsed = json.loads(payload_raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            payload = parsed

    pipeline_progress = build_pipeline_progress(
        str(task.get("task_type") or ""),
        str(task.get("status") or ""),
        task.get("progress"),
        payload,
    )
    if pipeline_progress:
        payload["pipeline_progress"] = pipeline_progress
        task["payload"] = json.dumps(payload, ensure_ascii=False)


@router.get("/history")
def get_task_history():
    try:
        from media_tools.scheduler import ledger as task_ledger

        if task_ledger.is_ledger_enabled():
            return _serialize_tasks_for_response(TaskRepository.list_recent(200))
        tasks = _serialize_tasks_for_response(TaskRepository.list_recent(200))
        for task in tasks:
            if not task_ledger.is_pipeline_managed_payload(task.get("payload")):
                _enrich_task_with_pipeline_progress(task)
        return tasks
    except sqlite3.Error:
        logger.exception("get_task_history failed")
        raise HTTPException(status_code=500, detail="获取任务历史失败")


@router.delete("/history")
def clear_task_history():
    try:
        # 暂停任务不在运行协程注册表中，但仍可恢复，不能被“清除历史”删除。
        active_task_ids = set(_active_tasks.keys()) | set(TaskRepository.find_paused_ids())
        deleted_task_ids = TaskRepository.delete_all_except(active_task_ids)
        for task_id in deleted_task_ids:
            clear_cancel_event(task_id)
            clear_download_progress(task_id)
        return {"status": "success", "message": "历史任务已清除"}
    except (sqlite3.Error, OSError) as e:
        logger.exception("clear_task_history failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/clear")
def clear_task_history_compat():
    return clear_task_history()


@router.delete("/{task_id}")
async def delete_task(task_id: str = Path(..., min_length=1, max_length=128)):
    try:
        # 删除/取消的语义优先于此前的暂停请求，避免 worker 把本次取消误标成 PAUSED。
        clear_task_pause_request(task_id)
        # 先 get 再 cancel，避免 rerun 期间 pop 错任务（identity 校验）
        active_task = _active_tasks.get(task_id)
        if active_task is not None:
            request_task_deletion(task_id)
            set_cancel_event(task_id)
            try:
                from media_tools.platform.bilibili import cancel_download

                cancel_download(task_id)
            except (RuntimeError, OSError, ImportError):
                pass
            active_task.cancel()
            try:
                # 与 cancel_task 一致用 5s 超时，避免任务在不可中断 await 上时端点阻塞
                await asyncio.wait_for(active_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                pass
            # cancel 完成后再确认一次：只有仍然是同一个 task 才 pop，
            # 防止 rerun 在此期间注册了新任务而被误删。
            if _active_tasks.get(task_id) is active_task:
                _active_tasks.pop(task_id, None)

        clear_cancel_event(task_id)
        TaskRepository.delete(task_id)
        if active_task is None or active_task.done():
            clear_task_deletion(task_id)
        return {"status": "success", "message": "任务已删除"}
    except (sqlite3.Error, OSError) as e:
        logger.exception(f"delete_task failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{task_id}")
def get_task_status(task_id: str = Path(..., min_length=1, max_length=128)):
    try:
        from media_tools.scheduler import ledger as task_ledger

        task = TaskRepository.find_by_id(task_id)
        if task:
            if task_ledger.is_ledger_enabled():
                return _serialize_tasks_for_response([task])[0]
            if task_ledger.is_pipeline_managed_payload(task.get("payload")):
                return _serialize_tasks_for_response([task])[0]
            task.pop("revision", None)
            _enrich_task_with_pipeline_progress(task)
            return task
        raise HTTPException(status_code=404, detail="任务不存在")
    except sqlite3.Error:
        logger.exception("get_task_status failed")
        raise HTTPException(status_code=500, detail="获取任务状态失败")


@router.post("/{task_id}/pause")
async def pause_task(task_id: str = Path(..., min_length=1, max_length=128)):
    """暂停任务。

    Worker 没有可持久化的执行断点，因此暂停会终止当前协程并保留原始参数；
    恢复时会使用同一任务记录重新执行工作流。
    """
    try:
        status, task_type = TaskRepository.get_status(task_id)
        if not status:
            raise HTTPException(status_code=404, detail="任务不存在")
        if status == "PAUSED":
            return {"status": "success", "message": "任务已暂停"}
        if status not in ("PENDING", "RUNNING"):
            raise HTTPException(status_code=409, detail=f"当前状态 {status} 不能暂停")

        request_task_pause(task_id)
        # 先持久化 PAUSED，阻止 worker 在取消竞态中的迟到进度/完成回调将状态改回 RUNNING。
        paused = await _mark_task_paused(task_id, task_type)
        active_task = _active_tasks.get(task_id)
        if active_task is None:
            clear_task_pause_request(task_id)
            if not paused:
                raise HTTPException(status_code=409, detail="任务状态已变化，无法暂停")
            return {"status": "success", "message": "任务已暂停"}

        try:
            from media_tools.platform.bilibili import cancel_download

            cancel_download(task_id)
        except (RuntimeError, OSError, ImportError):
            pass
        set_cancel_event(task_id)
        active_task.cancel()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(active_task, timeout=5.0)
        if active_task.done():
            if _active_tasks.get(task_id) is active_task:
                _active_tasks.pop(task_id, None)
            clear_task_pause_request(task_id)
        return {"status": "success", "message": "任务已暂停" if paused else "已请求暂停任务"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError, asyncio.CancelledError) as e:
        logger.exception(f"pause_task failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{task_id}/resume")
async def resume_task(task_id: str = Path(..., min_length=1, max_length=128)):
    """恢复暂停任务（会从头重新执行未持久化的工作流）。"""
    try:
        task_type, payload_str, status = TaskRepository.get_task_type_payload_status(task_id)
        if not status or not task_type:
            raise HTTPException(status_code=404, detail="任务不存在")
        if status != "PAUSED":
            raise HTTPException(status_code=409, detail=f"当前状态 {status} 不能恢复")
        active_task = _active_tasks.get(task_id)
        if active_task is not None and not active_task.done():
            raise HTTPException(status_code=409, detail="任务仍在暂停处理中，请稍后再恢复")
        try:
            original_params = json.loads(payload_str) if payload_str else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            original_params = {}
        if not isinstance(original_params, dict):
            raise HTTPException(status_code=400, detail="任务原始参数无效，无法恢复")
        from media_tools.core.config import is_auto_pipeline_enabled
        from media_tools.scheduler import ledger as task_ledger

        if task_ledger.is_pipeline_managed_payload(original_params) and is_auto_pipeline_enabled():
            from media_tools.scheduler.pipeline_queue import requeue_task

            clear_task_pause_request(task_id)
            clear_cancel_event(task_id)
            await requeue_task(
                task_id,
                preserve_completed=True,
                next_run_delay=0.0,
                clear_suspend=True,
            )
            return {"task_id": task_id, "status": "queued", "message": "任务已恢复并加入队列"}

        original_params = task_ledger.extract_original_params(original_params)

        clear_task_pause_request(task_id)
        clear_cancel_event(task_id)
        return await resume_paused_task(task_id, task_type, original_params)
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError, asyncio.CancelledError) as e:
        logger.exception(f"resume_task failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str = Path(..., min_length=1, max_length=128)):
    try:
        # 明确取消要覆盖已发出的暂停意图。
        clear_task_pause_request(task_id)
        status, task_type = TaskRepository.get_status(task_id)
        if not status:
            raise HTTPException(status_code=404, detail="任务不存在")
        if status in ("COMPLETED", "FAILED", "CANCELLED"):
            raise HTTPException(status_code=409, detail=f"任务已处于 {status} 状态，无法取消")

        try:
            from media_tools.platform.bilibili import cancel_download

            cancel_download(task_id)
        except (RuntimeError, OSError, ImportError):
            pass

        set_cancel_event(task_id)

        active_task = _active_tasks.get(task_id)
        if active_task is not None:
            active_task.cancel()
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(active_task, timeout=5.0)
            # 只有确认仍是同一任务才从注册表移除，防止误删 rerun 产生的新任务
            if _active_tasks.get(task_id) is active_task:
                _active_tasks.pop(task_id, None)
            await _mark_task_cancelled(task_id, task_type)
            return {"status": "success", "message": "Task cancelled"}
        else:
            await _mark_task_cancelled(task_id, task_type)
            return {"status": "success", "message": "Task marked as cancelled (was not running)"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError, asyncio.CancelledError) as e:
        logger.exception(f"cancel_task failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{task_id}/auto-retry")
async def set_auto_retry(task_id: str, enabled: bool = True):
    try:
        TaskRepository.set_auto_retry(task_id, enabled)
        return {"status": "success", "message": f"自动重试已{'启用' if enabled else '禁用'}"}
    except (sqlite3.Error, OSError, RuntimeError) as e:
        logger.exception(f"set_auto_retry failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/{task_id}/priority")
async def update_task_priority(task_id: str, priority: int):
    try:
        from media_tools.scheduler import ledger as task_ledger

        ok = TaskRepository.update_priority(task_id, priority)
        if not ok:
            raise HTTPException(status_code=404, detail="任务不存在")

        if task_ledger.should_use_ledger(task_id):
            with task_ledger.ledger_conn() as conn:
                snap = task_ledger.refresh_serialized_in_conn(conn, task_id)
            if snap:
                await task_ledger.broadcast_serialized(snap)

        await manager.broadcast(
            {
                "type": "task_priority_change",
                "payload": {
                    "task_id": task_id,
                    "priority": priority,
                },
            }
        )

        from media_tools.scheduler.pipeline_queue import wake_pipeline_dispatcher_threadsafe

        wake_pipeline_dispatcher_threadsafe()
        return {"status": "success", "message": "任务优先级已更新"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError) as e:
        logger.exception(f"update_task_priority failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{task_id}/rerun")
async def rerun_task(task_id: str):
    try:
        task = TaskRepository.find_by_id(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")

        task_type, payload_str, current_status = TaskRepository.get_task_type_payload_status(task_id)

        try:
            original_params = json.loads(payload_str) if payload_str else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            original_params = {}
        if not isinstance(original_params, dict):
            original_params = {}

        from media_tools.scheduler import ledger as task_ledger

        is_managed = task_ledger.is_pipeline_managed_payload(original_params)
        allowed_statuses = ("FAILED", "CANCELLED", "PAUSED", "PARTIAL_FAILED", "COMPLETED") if is_managed else (
            "FAILED",
            "CANCELLED",
            "PAUSED",
        )
        if current_status not in allowed_statuses:
            raise HTTPException(status_code=409, detail=f"当前状态 {current_status} 不能重新运行")

        from media_tools.core.config import is_auto_pipeline_enabled

        if is_managed and is_auto_pipeline_enabled():
            from media_tools.scheduler.pipeline_queue import requeue_task

            clear_task_pause_request(task_id)
            clear_cancel_event(task_id)
            await requeue_task(
                task_id,
                preserve_completed=False,
                next_run_delay=0.0,
                clear_suspend=True,
            )
            return {"task_id": task_id, "status": "queued", "message": "任务已重新加入队列"}

        original_params = task_ledger.extract_original_params(original_params)
        if task_ledger.is_ledger_enabled():
            snap = await task_ledger.reset_for_rerun(
                task_id,
                task_type or "pipeline",
                original_params,
                "任务已重新开始...",
                require_statuses=("FAILED", "CANCELLED", "PAUSED"),
            )
            if snap is None:
                raise HTTPException(status_code=409, detail=f"当前状态 {current_status} 不能重新运行")
            return await _start_task_worker(task_id, task_type, original_params)

        original_params["_resumed"] = True

        TaskRepository.mark_running(task_id, 0.0)
        return await _start_task_worker(task_id, task_type, original_params)

    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError, asyncio.CancelledError) as e:
        logger.exception(f"rerun_task failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{task_id}/retry")
async def retry_task(task_id: str):
    try:
        task_type, payload_str = TaskRepository.get_task_type_and_payload(task_id)
        if not task_type:
            raise HTTPException(status_code=404, detail="任务不存在")

        try:
            original_params = json.loads(payload_str) if payload_str else {}
        except (json.JSONDecodeError, TypeError):
            original_params = {}
        from media_tools.scheduler import ledger as task_ledger

        original_params = task_ledger.extract_original_params(original_params)

        return await _retry_task_worker(task_id, task_type, original_params)

    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError, asyncio.CancelledError) as e:
        logger.exception(f"retry_task failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{task_id}/retry-failed")
async def retry_failed_subtasks(task_id: str):
    try:
        task = TaskRepository.find_by_id(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")

        try:
            payload = json.loads(task.get("payload") or "{}")
        except (json.JSONDecodeError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        failed_paths: list[str] = []
        for item in payload.get("subtasks") or []:
            if not isinstance(item, dict) or item.get("status") != "failed":
                continue
            path = item.get("video_path") or item.get("file_path")
            if isinstance(path, str) and path.strip() and _Path(path).exists():
                failed_paths.append(path.strip())

        failed_paths = list(dict.fromkeys(failed_paths))
        if not failed_paths:
            raise HTTPException(status_code=409, detail="没有可重试的失败视频路径")

        delete_after = bool(payload.get("delete_after", get_runtime_setting_bool("auto_delete", True)))
        directory_root = payload.get("directory_root") if isinstance(payload.get("directory_root"), str) else None
        new_task_id = str(uuid.uuid4())
        result = await dispatch_new_task(
            new_task_id,
            "local_transcribe",
            {
                "file_paths": failed_paths,
                "delete_after": delete_after,
                "directory_root": directory_root,
                "retry_failed_from_task_id": task_id,
            },
        )
        result["file_count"] = len(failed_paths)
        return result

    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError, asyncio.CancelledError) as e:
        logger.exception(f"retry_failed_subtasks failed for {task_id}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/transcribe/retry-failed-assets")
async def retry_failed_assets(req: RetryFailedAssetsRequest):
    """从 media_assets 真相源派发重试：按 creator/platform/error_type 过滤。

    与旧的 /tasks/{id}/retry-failed 区别：
      - 不依赖某个历史 task 的 payload.subtasks
      - 跨任务、跨时间都能聚合——"这个创作者所有失败的"、"所有 quota 错误的"
    """
    try:
        from media_tools.assets.service import MediaAssetService

        limit = req.limit or 1000
        rows = MediaAssetService.find_pending_to_transcribe(
            creator_uid=req.creator_uid,
            platform=req.platform,
            error_types=req.error_types,
            only_failed=True,
            limit=limit,
        )

        downloads = get_download_path()
        file_paths: list[str] = []
        asset_ids: list[str] = []
        missing: list[str] = []
        for row in rows:
            vp = (row.get("video_path") or "").strip()
            if not vp:
                continue
            candidate = _Path(vp)
            if not candidate.is_absolute():
                candidate = (downloads / vp).resolve()
            if candidate.exists() and candidate.is_file():
                file_paths.append(str(candidate))
                asset_ids.append(row["asset_id"])
            else:
                missing.append(row["asset_id"])

        if not file_paths:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "没有可重试的失败视频（DB 标记为 failed 但磁盘上找不到对应文件）",
                    "failed_in_db": len(rows),
                    "missing_file_assets": missing[:50],
                },
            )

        file_paths = list(dict.fromkeys(file_paths))
        delete_after = bool(
            req.delete_after if req.delete_after is not None else get_runtime_setting_bool("auto_delete", True)
        )
        new_task_id = str(uuid.uuid4())

        # 提前把新 task_id 记到 asset 上，让界面能看到"这批失败正在被哪个任务处理"
        for aid in asset_ids:
            try:
                MediaAssetService.mark_transcribe_running(aid, task_id=new_task_id)
            except Exception:  # noqa: BLE001  记录失败不阻塞主流程
                logger.warning(f"mark_transcribe_running({aid}) failed", exc_info=True)

        await dispatch_new_task(
            new_task_id,
            "local_transcribe",
            {
                "file_paths": file_paths,
                "delete_after": delete_after,
                "directory_root": None,
                "retry_failed_assets": {
                    "creator_uid": req.creator_uid,
                    "platform": req.platform,
                    "error_types": req.error_types,
                    "asset_ids": asset_ids,
                },
            },
        )
        return {
            "task_id": new_task_id,
            "status": "started",
            "file_count": len(file_paths),
            "missing_file_assets": missing,
        }
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError, asyncio.CancelledError) as e:
        logger.exception("retry_failed_assets failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/pipeline/batch")
async def trigger_batch_pipeline(req: BatchPipelineRequest):
    task_id = str(uuid.uuid4())
    return await dispatch_new_task(
        task_id,
        "pipeline",
        {
            "video_urls": req.video_urls,
            "auto_delete": req.auto_delete,
        },
    )


@router.post("/download/batch")
async def trigger_download_batch(req: DownloadBatchRequest):
    task_id = str(uuid.uuid4())
    return await dispatch_new_task(
        task_id,
        "download",
        {
            "video_urls": req.video_urls,
        },
    )


@router.post("/download/creator")
async def trigger_creator_download(req: CreatorDownloadRequest):
    task_id = str(uuid.uuid4())
    return await dispatch_new_task(
        task_id,
        f"creator_sync_{req.mode}",
        {
            "uid": req.uid,
            "mode": req.mode,
            "batch_size": req.batch_size,
            "priority": req.priority,
        },
    )


@router.post("/download/full-sync")
async def trigger_full_sync(req: FullSyncRequest):
    task_id = str(uuid.uuid4())
    return await dispatch_new_task(
        task_id,
        f"full_sync_{req.mode}",
        {
            "mode": req.mode,
            "batch_size": req.batch_size,
            "priority": req.priority,
        },
    )


@router.post("/transcribe/local")
async def trigger_local_transcribe(req: LocalTranscribeRequest):
    task_id = str(uuid.uuid4())
    delete_after = req.delete_after if req.delete_after is not None else False
    return await dispatch_new_task(
        task_id,
        "local_transcribe",
        {
            "file_paths": req.file_paths,
            "delete_after": delete_after,
            "directory_root": req.directory_root,
        },
    )


@router.post("/transcribe/creator")
async def trigger_creator_transcribe(req: CreatorTranscribeRequest):
    task_id = str(uuid.uuid4())
    result = await dispatch_new_task(
        task_id,
        "creator_transcribe",
        {
            "file_paths": [],
            "delete_after": req.delete_after,
            "directory_root": None,
            "creator_uid": req.uid,
        },
    )
    try:
        file_count = AssetRepository.count_pending_transcribe_by_creator(req.uid)
    except (sqlite3.Error, OSError, ValueError):
        file_count = 0

    result["file_count"] = file_count
    return result


@router.post("/transcribe/asset")
async def trigger_asset_retranscribe(req: AssetRetranscribeRequest):
    """重新转写单个素材：只重新跑转写，不重新下载视频。

    与 ``/transcribe/retry-failed-assets`` 的区别：后者只处理 failed，且按
    创作者/平台批量；这里面向详情页里任意一条“已下载但未完成”的素材。
    """
    asset = AssetRepository.find_by_id(req.asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="素材不存在")

    from media_tools.assets.file_ops import _resolve_asset_video_file
    from media_tools.assets.service import MediaAssetService

    resolved = _resolve_asset_video_file(
        creator_uid=asset.get("creator_uid"),
        source_url=asset.get("source_url"),
        video_path=asset.get("video_path"),
        download_dir=get_download_path(),
    )
    if not resolved or not resolved.exists() or not resolved.is_file():
        raise HTTPException(
            status_code=409,
            detail={
                "message": "视频文件不在本地，无法重新转写。请先同步下载该视频。",
                "asset_id": req.asset_id,
                "video_status": asset.get("video_status"),
            },
        )

    task_id = str(uuid.uuid4())
    try:
        MediaAssetService.mark_transcribe_running(req.asset_id, task_id=task_id)
    except Exception:  # noqa: BLE001  记录失败不阻塞主流程
        logger.warning(f"mark_transcribe_running({req.asset_id}) failed", exc_info=True)

    delete_after = bool(
        req.delete_after if req.delete_after is not None else get_runtime_setting_bool("auto_delete", True)
    )
    result = await dispatch_new_task(
        task_id,
        "local_transcribe",
        {
            "file_paths": [str(resolved)],
            "delete_after": delete_after,
            "directory_root": None,
            "asset_ids": [req.asset_id],
        },
    )
    result["file_count"] = 1
    return result


@router.post("/transcribe/creator/cleanup-retry")
def retry_creator_transcribe_cleanup(req: CreatorTranscribeCleanupRetryRequest):
    try:
        task = TaskRepository.find_by_id(req.task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")

        payload_raw = task.get("payload")
        payload: dict[str, Any] = {}
        if isinstance(payload_raw, str) and payload_raw:
            try:
                parsed = json.loads(payload_raw)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed = {}
            if isinstance(parsed, dict):
                payload = parsed

        raw_failed = payload.get("cleanup_failed_paths")
        failed_paths: list[_Path] = []
        if isinstance(raw_failed, list):
            for item in raw_failed:
                if isinstance(item, str) and item:
                    failed_paths.append(_Path(item))
                    continue
                if isinstance(item, dict):
                    path_value = item.get("path")
                    if isinstance(path_value, str) and path_value:
                        failed_paths.append(_Path(path_value))

        if not failed_paths:
            TaskRepository.patch_payload(
                req.task_id,
                {
                    "cleanup_failed_count": 0,
                    "cleanup_failed_paths": [],
                    "cleanup_retry_at": datetime.now().isoformat(),
                },
            )
            return {
                "task_id": req.task_id,
                "deleted_count": 0,
                "failed_count": 0,
                "failed_paths": [],
                "total_deleted_count": int(payload.get("cleanup_deleted_count") or 0),
            }

        downloads_root = get_download_path()
        transcripts_root = get_transcripts_path()
        outcome = cleanup_paths_allowlist(
            failed_paths,
            downloads_root=downloads_root,
            transcripts_root=transcripts_root,
        )

        remaining_failed = [fp for fp in outcome.failed_paths if fp.reason != "not_found"]
        previous_deleted = int(payload.get("cleanup_deleted_count") or 0)
        total_deleted = previous_deleted + int(outcome.deleted_count or 0)

        failed_payload = [{"path": fp.path, "reason": fp.reason} for fp in remaining_failed]
        TaskRepository.patch_payload(
            req.task_id,
            {
                "cleanup_deleted_count": total_deleted,
                "cleanup_failed_count": len(failed_payload),
                "cleanup_failed_paths": failed_payload,
                "cleanup_retry_at": datetime.now().isoformat(),
            },
        )

        return {
            "task_id": req.task_id,
            "deleted_count": outcome.deleted_count,
            "failed_count": len(failed_payload),
            "failed_paths": failed_payload,
            "total_deleted_count": total_deleted,
        }
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError) as e:
        logger.exception("retry_creator_transcribe_cleanup failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/recover/aweme")
async def trigger_recover_aweme_transcribe(req: RecoverAwemeTranscribeRequest):
    task_id = str(uuid.uuid4())
    return await dispatch_new_task(
        task_id,
        "recover_aweme_transcribe",
        {
            "creator_uid": req.creator_uid,
            "aweme_id": req.aweme_id,
            "title": req.title,
        },
    )


@router.post("/transcribe/select-folder")
def _select_folder():
    return select_folder()


@router.post("/transcribe/scan")
def _scan_directory(req: ScanDirectoryRequest):
    return scan_directory(req.directory)


@router.post("/reconcile-transcripts")
def _reconcile_transcripts():
    try:
        return reconcile_transcripts()
    except (OSError, RuntimeError, ValueError) as e:
        raise HTTPException(status_code=500, detail=str(e))
