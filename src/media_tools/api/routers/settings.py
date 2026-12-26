import logging
import sqlite3
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from media_tools.accounts.auth_state import default_qwen_auth_state_path, has_qwen_auth_state, save_qwen_cookie_string
from media_tools.accounts.db_account_pool import build_qwen_auth_state_path_for_account
from media_tools.accounts.quota import get_quota_snapshot, remaining_hours_from_snapshot
from media_tools.accounts.repository import AccountRepository, persist_nickname
from media_tools.accounts.status import claim_qwen_quota, get_qwen_account_status
from media_tools.bilibili.cookie_check import check_bilibili_cookie
from media_tools.core.config import (
    ConfigError,
    get_app_config,
    get_download_engine,
    get_pipeline_max_concurrent_tasks,
    get_runtime_setting,
    get_runtime_setting_bool,
    get_runtime_setting_int,
    normalize_download_proxy,
    set_runtime_settings,
)
from media_tools.core.cookie_manager import get_cookie_manager
from media_tools.douyin.core.config_mgr import get_config
from media_tools.transcribe.errors import ErrorType, classify_error

router = APIRouter(prefix="/api/v1/settings", tags=["settings"], redirect_slashes=False)
logger = logging.getLogger(__name__)


class QwenConfigRequest(BaseModel):
    cookie_string: str


class QwenAccountRequest(BaseModel):
    cookie_string: str
    remark: str = ""


class QwenCookieUpdateRequest(BaseModel):
    cookie_string: str


class DouyinAccountRequest(BaseModel):
    cookie_string: str
    remark: str = ""


class BilibiliAccountRequest(BaseModel):
    cookie_string: str
    remark: str = ""


class BilibiliCookieCheckRequest(BaseModel):
    cookie_string: str | None = None
    account_id: str | None = None


class YoutubeAccountRequest(BaseModel):
    cookie_string: str
    remark: str = ""


class GlobalSettingsRequest(BaseModel):
    concurrency: int | None = None
    auto_delete: bool | None = None
    auto_transcribe: bool | None = None
    export_format: str | None = None
    transcript_output_dir: str | None = None
    youtube_proxy: str | None = None
    bilibili_proxy: str | None = None
    download_engine: str | None = None
    task_ledger_enabled: bool | None = None
    auto_pipeline_enabled: bool | None = None
    pipeline_max_concurrent_tasks: int | None = None
    pipeline_download_concurrency: int | None = None
    pipeline_transcribe_concurrency: int | None = None


class RemarkRequest(BaseModel):
    remark: str


@router.get("")
def get_settings():
    accounts = AccountRepository.list_by_platform("douyin")
    qwen_accounts = AccountRepository.list_by_platform("qwen")
    bilibili_accounts = AccountRepository.list_by_platform("bilibili")
    youtube_accounts = AccountRepository.list_by_platform("youtube")

    concurrency = get_runtime_setting_int("concurrency", 10)
    auto_delete = get_runtime_setting_bool("auto_delete", True)
    auto_transcribe = get_runtime_setting_bool("auto_transcribe", False)
    export_format = get_runtime_setting("export_format", "md")
    transcript_output_dir = get_runtime_setting("transcript_output_dir", "")
    youtube_proxy = get_runtime_setting("youtube_proxy", "")
    bilibili_proxy = get_runtime_setting("bilibili_proxy", "")
    douyin_accounts_count = len(accounts)
    qwen_accounts_count = len(qwen_accounts)
    bilibili_accounts_count = len(bilibili_accounts)
    youtube_accounts_count = len(youtube_accounts)

    def _active_count(rows: list[dict]) -> int:
        return sum(1 for row in rows if row.get("status") == "active")

    douyin_active_count = _active_count(accounts)
    qwen_active_count = _active_count(qwen_accounts)
    bilibili_active_count = _active_count(bilibili_accounts)
    youtube_active_count = _active_count(youtube_accounts)

    douyin_primary_configured = get_config().has_cookie()
    douyin_cookie_source = "pool" if douyin_accounts_count > 0 else ("config" if douyin_primary_configured else "none")
    qwen_configured = has_qwen_auth_state()
    # qwen_configured 在池中有 active 账号或本地存在默认 storage state 时为 True；
    # 若池内全部是 expired/invalid 账号，不能把“池里有记录”当成“可用”。
    qwen_ready = qwen_active_count > 0 or (qwen_accounts_count == 0 and qwen_configured)
    douyin_ready = douyin_primary_configured or douyin_active_count > 0
    bilibili_ready = bilibili_active_count > 0
    youtube_ready = youtube_active_count > 0
    can_download = douyin_ready or bilibili_ready or youtube_ready
    can_transcribe = qwen_ready

    return {
        "qwen_configured": qwen_configured,
        "douyin_accounts": accounts,
        "qwen_accounts": qwen_accounts,
        "bilibili_accounts": bilibili_accounts,
        "youtube_accounts": youtube_accounts,
        "global_settings": {
            "concurrency": concurrency,
            "auto_delete": auto_delete,
            "auto_transcribe": auto_transcribe,
            "export_format": export_format,
            "transcript_output_dir": transcript_output_dir,
            "youtube_proxy": youtube_proxy,
            "bilibili_proxy": bilibili_proxy,
            "download_engine": get_download_engine(),
            "task_ledger_enabled": get_runtime_setting_bool("task_ledger_enabled", False),
            "auto_pipeline_enabled": get_runtime_setting_bool("auto_pipeline_enabled", False),
            "pipeline_max_concurrent_tasks": get_pipeline_max_concurrent_tasks(),
            "pipeline_download_concurrency": max(1, min(8, get_runtime_setting_int("pipeline_download_concurrency", 3))),
            "pipeline_transcribe_concurrency": max(
                1, min(8, get_runtime_setting_int("pipeline_transcribe_concurrency", 2))
            ),
        },
        "status_summary": {
            "qwen_ready": qwen_ready,
            "douyin_ready": douyin_ready,
            "bilibili_ready": bilibili_ready,
            "youtube_ready": youtube_ready,
            "douyin_accounts_count": douyin_accounts_count,
            "douyin_active_accounts_count": douyin_active_count,
            "douyin_primary_configured": douyin_primary_configured,
            "douyin_cookie_source": douyin_cookie_source,
            "qwen_accounts_count": qwen_accounts_count,
            "qwen_active_accounts_count": qwen_active_count,
            "bilibili_accounts_count": bilibili_accounts_count,
            "bilibili_active_accounts_count": bilibili_active_count,
            "youtube_accounts_count": youtube_accounts_count,
            "youtube_active_accounts_count": youtube_active_count,
            "can_download": can_download,
            "can_transcribe": can_transcribe,
            "can_run_pipeline": can_download and can_transcribe,
        },
    }


_MIN_COOKIE_LENGTH = 20


def _validate_cookie_string(cookie_string: str) -> str:
    trimmed = cookie_string.strip()
    if not trimmed:
        raise HTTPException(status_code=400, detail="Cookie 不能为空")
    if len(trimmed) < _MIN_COOKIE_LENGTH:
        raise HTTPException(status_code=400, detail=f"Cookie 格式无效或过短（最少 {_MIN_COOKIE_LENGTH} 字符）")
    if "=" not in trimmed:
        raise HTTPException(status_code=400, detail="Cookie 格式无效，应为 key=value;key=value 格式")
    return trimmed


@router.post("/douyin")
async def add_douyin_account(req: DouyinAccountRequest):
    try:
        cookie = _validate_cookie_string(req.cookie_string)
        account_id = str(uuid.uuid4())
        # 导入时顺带自检一次：确认过期则直接以 expired 入库，避免先显示可用再纠正
        initial_status = "active"
        nickname = ""
        try:
            from media_tools.douyin.core.cookie_check import check_douyin_cookie

            result = await check_douyin_cookie(cookie)
            if result.status == "expired":
                initial_status = "expired"
            nickname = result.nickname or ""
        except Exception:  # noqa: BLE001 - 昵称获取失败不应阻塞账号导入
            logger.debug("抖音账号导入时获取昵称失败", exc_info=True)
        AccountRepository.create(account_id, "douyin", cookie, req.remark, status=initial_status)
        persist_nickname("douyin", account_id, nickname)
        if initial_status == "active":
            from media_tools.scheduler.pipeline_queue import notify_douyin_cookie_available

            notify_douyin_cookie_available()
        return {"status": "success", "account_id": account_id}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/douyin/{account_id}")
def delete_douyin_account(account_id: str):
    try:
        rowcount = AccountRepository.delete(account_id, "douyin")
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/douyin/{account_id}/remark")
def update_douyin_account_remark(account_id: str, req: RemarkRequest):
    try:
        rowcount = AccountRepository.update_remark(account_id, "douyin", req.remark)
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/bilibili/accounts")
def add_bilibili_account(req: BilibiliAccountRequest):
    try:
        cookie = _validate_cookie_string(req.cookie_string)
        account_id = str(uuid.uuid4())
        # 导入时顺带自检一次：确认过期则直接以 expired 入库
        initial_status = "active"
        nickname = ""
        try:
            proxy = normalize_download_proxy(get_app_config().bilibili_proxy)
            result = check_bilibili_cookie(cookie, proxy=proxy)
            if result.status == "expired":
                initial_status = "expired"
            nickname = result.nickname or ""
        except Exception:  # noqa: BLE001 - 昵称获取失败不应阻塞账号导入
            logger.debug("B站账号导入时获取昵称失败", exc_info=True)
        AccountRepository.create(account_id, "bilibili", cookie, req.remark, status=initial_status)
        persist_nickname("bilibili", account_id, nickname)
        return {"status": "success", "account_id": account_id}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


def _resolve_bilibili_cookie(cookie_string: str | None, account_id: str | None) -> tuple[str, str, str | None]:
    """确定要自检的 B站 Cookie、来源以及对应的账号 ID。"""
    if cookie_string and cookie_string.strip():
        return cookie_string.strip(), "input", None

    manager = get_cookie_manager()
    if account_id:
        # 自检需要能读取已标记 expired 的账号，因此不限制 status。
        cookie = AccountRepository.get_cookie_data(account_id, "bilibili")
        if not cookie:
            raise HTTPException(status_code=404, detail="B站账号不存在")
        return cookie, "account", account_id

    account = manager.get_active_account("bilibili")
    if account:
        return account.cookie_data, "pool", account.account_id
    return "", "none", None


@router.post("/bilibili/cookie/check")
def check_bilibili_cookie_endpoint(req: BilibiliCookieCheckRequest | None = None):
    """B站 Cookie 自检：判断 Cookie 是否仍处于登录态，并把结果写回账号状态。"""
    req = req or BilibiliCookieCheckRequest()
    cookie, source, account_id = _resolve_bilibili_cookie(req.cookie_string, req.account_id)
    proxy = normalize_download_proxy(get_app_config().bilibili_proxy)
    result = check_bilibili_cookie(cookie, proxy=proxy)

    if account_id and result.status in ("valid", "expired"):
        get_cookie_manager().mark_account_status("bilibili", account_id, "active" if result.valid else "expired")
    persist_nickname("bilibili", account_id, result.nickname)

    return {"status": "success", "source": source, "result": result.to_dict()}


@router.delete("/bilibili/accounts/{account_id}")
def delete_bilibili_account(account_id: str):
    try:
        rowcount = AccountRepository.delete(account_id, "bilibili")
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/bilibili/accounts/{account_id}/remark")
def update_bilibili_account_remark(account_id: str, req: RemarkRequest):
    try:
        rowcount = AccountRepository.update_remark(account_id, "bilibili", req.remark)
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/youtube/accounts")
def add_youtube_account(req: YoutubeAccountRequest):
    try:
        cookie = _validate_cookie_string(req.cookie_string)
        account_id = str(uuid.uuid4())
        AccountRepository.create(account_id, "youtube", cookie, req.remark)
        return {"status": "success", "account_id": account_id}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/youtube/accounts/{account_id}")
def delete_youtube_account(account_id: str):
    try:
        rowcount = AccountRepository.delete(account_id, "youtube")
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/youtube/accounts/{account_id}/remark")
def update_youtube_account_remark(account_id: str, req: RemarkRequest):
    try:
        rowcount = AccountRepository.update_remark(account_id, "youtube", req.remark)
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/qwen/status")
async def get_qwen_status():
    return await get_qwen_account_status()


@router.post("/qwen/claim")
async def claim_qwen_quota_endpoint():
    """手动触发领取每日 Qwen 额度"""
    try:
        return await claim_qwen_quota()
    except (RuntimeError, OSError, ValueError) as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/global")
def update_global_settings(req: GlobalSettingsRequest):
    try:
        updates: dict[str, str | bool | int] = {}
        if req.concurrency is not None:
            if req.concurrency < 1 or req.concurrency > 100:
                raise HTTPException(status_code=400, detail="concurrency 必须在 1-100 之间")
            updates["concurrency"] = req.concurrency
        if req.auto_delete is not None:
            updates["auto_delete"] = req.auto_delete
        if req.auto_transcribe is not None:
            updates["auto_transcribe"] = req.auto_transcribe
        if req.export_format is not None:
            if req.export_format not in ("md", "docx", "pdf", "srt", "txt"):
                raise HTTPException(status_code=400, detail="export_format must be one of: md, docx, pdf, srt, txt")
            updates["export_format"] = req.export_format
        if req.transcript_output_dir is not None:
            import os

            from media_tools.common.paths import get_project_root

            target = Path(req.transcript_output_dir).resolve()
            project_root = get_project_root().resolve()
            if not target.is_relative_to(project_root):
                raise HTTPException(status_code=400, detail="transcript_output_dir 必须在项目目录内")
            if not os.path.isdir(target):
                raise HTTPException(status_code=400, detail="transcript_output_dir 目录不存在")
            updates["transcript_output_dir"] = str(target)
        if req.youtube_proxy is not None:
            updates["youtube_proxy"] = req.youtube_proxy.strip()
        if req.bilibili_proxy is not None:
            updates["bilibili_proxy"] = req.bilibili_proxy.strip()
        if req.download_engine is not None:
            engine = req.download_engine.strip().lower()
            if engine not in ("f2", "native"):
                raise HTTPException(status_code=400, detail="download_engine must be one of: f2, native")
            updates["download_engine"] = engine
        if req.task_ledger_enabled is not None:
            updates["task_ledger_enabled"] = req.task_ledger_enabled
        if req.auto_pipeline_enabled is not None:
            updates["auto_pipeline_enabled"] = req.auto_pipeline_enabled
        if req.pipeline_max_concurrent_tasks is not None:
            if req.pipeline_max_concurrent_tasks < 1 or req.pipeline_max_concurrent_tasks > 16:
                raise HTTPException(status_code=400, detail="pipeline_max_concurrent_tasks 必须在 1-16 之间")
            updates["pipeline_max_concurrent_tasks"] = req.pipeline_max_concurrent_tasks
        if req.pipeline_download_concurrency is not None:
            if req.pipeline_download_concurrency < 1 or req.pipeline_download_concurrency > 8:
                raise HTTPException(status_code=400, detail="pipeline_download_concurrency 必须在 1-8 之间")
            updates["pipeline_download_concurrency"] = req.pipeline_download_concurrency
        if req.pipeline_transcribe_concurrency is not None:
            if req.pipeline_transcribe_concurrency < 1 or req.pipeline_transcribe_concurrency > 8:
                raise HTTPException(status_code=400, detail="pipeline_transcribe_concurrency 必须在 1-8 之间")
            updates["pipeline_transcribe_concurrency"] = req.pipeline_transcribe_concurrency

        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")
        set_runtime_settings(updates)
        if updates.keys() & {"auto_pipeline_enabled", "task_ledger_enabled", "pipeline_max_concurrent_tasks"}:
            from media_tools.scheduler.pipeline_queue import wake_pipeline_dispatcher_threadsafe

            wake_pipeline_dispatcher_threadsafe()
        return {"status": "success"}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (ConfigError, sqlite3.Error, OSError) as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/qwen")
def update_qwen_key(req: QwenConfigRequest):
    try:
        cookie = _validate_cookie_string(req.cookie_string)
        save_qwen_cookie_string(cookie, default_qwen_auth_state_path())
        return {"status": "success"}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (sqlite3.Error, OSError) as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/qwen/accounts")
async def add_qwen_account(req: QwenAccountRequest):
    try:
        cookie = _validate_cookie_string(req.cookie_string)
        account_id = str(uuid.uuid4())
        auth_state_path = build_qwen_auth_state_path_for_account(account_id)
        save_qwen_cookie_string(cookie, auth_state_path, sync_db=False)

        status = "active"
        validation: dict[str, object] = {
            "ok": True,
            "remaining_hours": 0,
            "error_type": "",
            "message": "",
        }
        try:
            snapshot = await get_quota_snapshot(
                auth_state_path=auth_state_path,
                account_id=account_id,
            )
            validation["remaining_hours"] = remaining_hours_from_snapshot(snapshot)
        except (RuntimeError, OSError, ValueError, TypeError) as exc:
            et = classify_error(exc)
            validation["ok"] = False
            validation["error_type"] = et.value
            validation["message"] = str(exc)
            validation["remaining_hours"] = 0
            if et == ErrorType.AUTH:
                status = "expired"

        AccountRepository.create(
            account_id,
            "qwen",
            req.cookie_string,
            req.remark,
            auth_state_path=str(auth_state_path),
            status=status,
        )
        return {"status": "success", "account_id": account_id, "validation": validation}
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/qwen/accounts/{account_id}/cookie")
def update_qwen_account_cookie(account_id: str, req: QwenCookieUpdateRequest):
    try:
        cookie = _validate_cookie_string(req.cookie_string)
        existing_path = AccountRepository.get_auth_state_path(account_id, "qwen")
        auth_state_path = Path(existing_path) if existing_path else build_qwen_auth_state_path_for_account(account_id)

        save_qwen_cookie_string(cookie, auth_state_path, sync_db=False)

        AccountRepository.update_cookie_and_status(
            account_id,
            "qwen",
            cookie,
            auth_state_path=str(auth_state_path),
            status="active",
        )

        return {"status": "success", "account_id": account_id}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/qwen/accounts/{account_id}")
def delete_qwen_account(account_id: str):
    try:
        rowcount = AccountRepository.delete(account_id, "qwen")
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (sqlite3.Error, OSError) as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/qwen/accounts/rehydrate")
def rehydrate_qwen_accounts():
    try:
        rows = AccountRepository.list_qwen_with_cookie()

        results: list[dict[str, str]] = []
        updated = 0
        skipped = 0
        failed = 0

        for row in rows:
            account_id = str(row.get("account_id") or "").strip()
            cookie_data = str(row.get("cookie_data") or "").strip()
            existing_path = str(row.get("auth_state_path") or "").strip()
            auth_state_path = (
                Path(existing_path) if existing_path else build_qwen_auth_state_path_for_account(account_id)
            )

            if not cookie_data:
                skipped += 1
                results.append(
                    {
                        "account_id": account_id,
                        "status": "skipped",
                        "reason": "empty-cookie",
                        "auth_state_path": str(auth_state_path),
                    }
                )
                continue

            try:
                save_qwen_cookie_string(cookie_data, auth_state_path, sync_db=False)
            except (ValueError, OSError, sqlite3.Error) as exc:
                failed += 1
                results.append(
                    {
                        "account_id": account_id,
                        "status": "failed",
                        "reason": str(exc),
                        "auth_state_path": str(auth_state_path),
                    }
                )
                continue

            updated += 1
            results.append(
                {
                    "account_id": account_id,
                    "status": "updated",
                    "reason": "",
                    "auth_state_path": str(auth_state_path),
                }
            )

            if not existing_path:
                AccountRepository.update_auth_state_path(
                    account_id,
                    "qwen",
                    str(auth_state_path),
                    status="active",
                )

        return {
            "status": "success",
            "updated": updated,
            "skipped": skipped,
            "failed": failed,
            "results": results,
        }
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/qwen/accounts/{account_id}/remark")
def update_qwen_account_remark(account_id: str, req: RemarkRequest):
    try:
        rowcount = AccountRepository.update_remark(account_id, "qwen", req.remark)
        if rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
