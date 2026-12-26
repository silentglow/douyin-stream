from __future__ import annotations

import asyncio
import inspect
import sqlite3
from pathlib import Path
from typing import Any

from media_tools.logger import get_logger
from media_tools.store.db import get_db_connection, local_asset_id
from media_tools.transcribe.task_helpers import (
    archive_batch_sources,
    call_progress,
    create_managed_task,
    filter_supported_media_paths,
)

logger = get_logger("pipeline")


def _dispatch_progress(coro: Any, main_loop: asyncio.AbstractEventLoop) -> None:
    """把进度推送协程安全地交给事件循环执行。

    转写进度回调有两个触发上下文：
    1) 主协程内（如 poll_until_done 的轮询心跳）——此时有运行中的事件循环；
    2) 上传工作线程内——multipart 分片上传跑在 ``asyncio.to_thread`` 起的线程里
       （见 ``oss_upload._resumable_upload_via_oss2``，oss2 的进度回调在该线程触发），
       那里没有事件循环，直接 ``asyncio.create_task`` 会抛
       ``RuntimeError: no running event loop``。

    因此这里区分上下文：在事件循环线程内直接调度；在工作线程里用
    ``call_soon_threadsafe`` 把任务创建投递回主循环。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        main_loop.call_soon_threadsafe(create_managed_task, coro)
    else:
        create_managed_task(coro)


def _resolve_transcript_file(transcript_path: Any, output_dir: Path) -> Path | None:
    raw = str(transcript_path).strip() if transcript_path is not None else ""
    if not raw:
        return None
    path = Path(raw)
    if path.is_absolute():
        return path
    return output_dir / path


def _lookup_recorded_transcript_file(video_path: Path, output_dir: Path) -> Path | None:
    try:
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT transcript_path FROM media_assets WHERE asset_id = ? AND transcript_status = 'completed'",
                (local_asset_id(video_path),),
            ).fetchone()
    except sqlite3.Error as db_err:
        logger.error(f"查询本地转录文件失败 (asset={local_asset_id(video_path)}): {db_err}")
        return None
    if not row:
        return None
    transcript_path = row["transcript_path"] if isinstance(row, sqlite3.Row) else row[0]
    return _resolve_transcript_file(transcript_path, output_dir)


async def run_local_transcribe(
    file_paths: list[str], update_progress_fn=None, delete_after: bool = False, task_id: str | None = None
):
    """转写本地视频文件（不经过下载步骤）"""
    from media_tools.assets.service import MediaAssetService
    from media_tools.core.config import load_pipeline_config
    from media_tools.transcribe.service import create_orchestrator

    valid_paths = filter_supported_media_paths(file_paths)

    if not valid_paths:
        return {"success_count": 0, "failed_count": 0, "total": 0, "success_paths": [], "failed_paths": []}

    valid_paths, split_registry = await _prepare_split_paths(valid_paths, update_progress_fn)

    if not valid_paths:
        return {"success_count": 0, "failed_count": 0, "total": 0, "success_paths": [], "failed_paths": []}

    config = load_pipeline_config()
    output_dir = Path(config.output_dir).resolve()
    orchestrator = create_orchestrator(config)
    if hasattr(orchestrator, "_account_pool_service"):
        orchestrator._account_pool_service.resolve_accounts()
        effective_concurrency = orchestrator._account_pool_service.effective_concurrency or config.concurrency
    else:
        effective_concurrency = config.concurrency

    total = len(valid_paths)
    await call_progress(
        update_progress_fn,
        0.02,
        f"准备转写 {total} 个文件（并发 {effective_concurrency}）",
        stage="transcribe",
        pipeline_progress={"transcribe": {"done": 0, "total": total}},
    )
    from media_tools.transcribe.preview import extract_transcript_preview, extract_transcript_text

    subtasks: list[dict[str, Any]] = []
    success_paths: list[str] = []
    transcript_files: dict[str, str] = {}
    failed_paths: list[str] = []

    _pb_done = 0
    _terminal_keys: set[str] = set()
    # 批量并发时每个文件的实时状态，供任务抽屉「每文件一行」展示
    _file_states: dict[str, dict[str, Any]] = {}
    split_part_paths = {str(part.resolve()) for parts in split_registry.values() for part in parts}
    deletable = {str(path.resolve()): path for path in valid_paths if str(path.resolve()) not in split_part_paths}
    deleted: set[str] = set()
    # 抓住主事件循环：上传分片进度回调会在 to_thread 工作线程触发，需投递回此循环（见 _dispatch_progress）
    _main_loop = asyncio.get_running_loop()

    def _progress_callback(current: int, total_cb: int, video_path: Path, status: str, account_id: str | None = None):
        nonlocal _pb_done
        key = str(video_path)
        title = video_path.stem
        if current == 1 and total_cb == 1:
            _pb_done += 1
            _terminal_keys.add(key)
            _file_states[key] = {"title": title, "status": "completed", "stage": "完成", "video_path": key}
            resolved = str(video_path.resolve())
            if delete_after and resolved in deletable and resolved not in deleted:
                transcript_file = _lookup_recorded_transcript_file(video_path, output_dir)
                if transcript_file and not MediaAssetService.archive_and_delete(deletable[resolved], transcript_file):
                    deleted.add(resolved)
        else:
            is_failed = "已达最大尝试次数" in status
            if is_failed:
                _terminal_keys.add(key)
            _file_states[key] = {
                "title": title,
                "status": "failed" if is_failed else "running",
                "stage": status,
                "video_path": key,
            }
        progress = 0.02 + 0.93 * (len(_terminal_keys) / total) if total > 0 else 0.02
        transcribe_info: dict[str, Any] = {"done": _pb_done, "total": total, "current_video": title}
        if account_id:
            transcribe_info["account_id"] = account_id
        # 顶部进度条文案带上当前文件名；批量并发时也能看出正在处理哪个文件
        top_msg = f"{title} · {status}"
        _dispatch_progress(
            call_progress(
                update_progress_fn,
                progress,
                top_msg,
                stage="transcribe",
                pipeline_progress={"transcribe": transcribe_info, "files": list(_file_states.values())},
            ),
            _main_loop,
        )

    orchestrator.on_progress = _progress_callback

    report = await orchestrator.transcribe_batch(valid_paths, resume=False)
    split_sources_to_delete = (
        _find_successfully_transcribed_split_sources(split_registry, report, output_dir) if split_registry else []
    )

    if split_registry:
        _cleanup_split_parts(split_registry, report)

    # 批量处理额外 DB 更新（preview / text / FTS）和删除
    for item in report.results:
        video_path_str = item.get("video_path", "")
        success = item.get("success", False)
        video_path = Path(video_path_str) if video_path_str else None

        if success and video_path:
            transcript_path = item.get("transcript_path")
            if transcript_path:
                tp = _resolve_transcript_file(transcript_path, output_dir)
                preview = extract_transcript_preview(str(tp)) if tp else ""
                full_text = extract_transcript_text(str(tp)) if tp else ""
                try:
                    with get_db_connection() as conn:
                        asset_id = local_asset_id(video_path)
                        conn.execute(
                            """
                            UPDATE media_assets
                            SET transcript_preview = ?, transcript_text = ?, update_time = CURRENT_TIMESTAMP
                            WHERE asset_id = ?
                            """,
                            (preview, full_text, asset_id),
                        )
                        try:
                            title_row = conn.execute(
                                "SELECT title FROM media_assets WHERE asset_id = ?",
                                (asset_id,),
                            ).fetchone()
                            conn.execute(
                                "INSERT OR REPLACE INTO assets_fts(asset_id, title, transcript_text) VALUES (?, ?, ?)",
                                (asset_id, title_row["title"] if title_row else "", full_text or ""),
                            )
                        except sqlite3.Error as fts_err:
                            logger.error(f"FTS索引更新失败 (asset={asset_id}): {fts_err}")
                        conn.commit()
                except sqlite3.Error as db_err:
                    logger.error(f"DB更新失败 (asset={local_asset_id(video_path)}): {db_err}")

            resolved = str(video_path.resolve())
            transcript = _resolve_transcript_file(transcript_path, output_dir)
            if delete_after and resolved not in split_part_paths and resolved not in deleted:
                failure = (
                    MediaAssetService.archive_and_delete(deletable[resolved], transcript)
                    if resolved in deletable else ("archive_error", "转写结果不属于当前任务")
                )
                if failure:
                    report.success -= 1
                    report.failed += 1
                    failed_paths.append(str(video_path))
                    subtasks.append({
                        "title": video_path.stem, "status": "failed", "video_path": str(video_path),
                        "error_type": failure[0], "error": failure[1],
                    })
                    continue
                deleted.add(resolved)
            if transcript:
                transcript_files[str(video_path)] = str(transcript)
            success_paths.append(str(video_path))
            subtasks.append({"title": video_path.stem, "status": "completed"})

        else:
            if video_path:
                failed_paths.append(str(video_path))
            err_type = item.get("error_type", "")
            err_msg = item.get("error")
            attempts = item.get("attempts")
            error_text = ""
            if err_type and err_type != "unknown":
                error_text = f"{err_type}: {err_msg}" if err_msg else err_type
            else:
                error_text = str(err_msg) if err_msg else "unknown"
            if attempts and isinstance(attempts, int) and attempts > 1:
                error_text = f"{error_text} (attempts={attempts})"
            subtasks.append(
                {
                    "title": video_path.stem if video_path else "未知",
                    "status": "failed",
                    "error": error_text,
                    "error_type": err_type or None,
                    "attempts": attempts,
                    "video_path": str(video_path) if video_path else None,
                }
            )

    if delete_after and split_sources_to_delete:
        for source_path in split_sources_to_delete:
            if not source_path.is_symlink() and MediaAssetService.mark_archived(source_path) == 1:
                try:
                    source_path.unlink(missing_ok=True)
                except OSError:
                    MediaAssetService.restore_downloaded(source_path)
                    logger.warning("删除分段原始文件失败，已撤销归档: %s", source_path)

    await call_progress(
        update_progress_fn,
        0.98,
        f"转写完成，正在汇总 {total} 个结果...",
        stage="transcribe",
        pipeline_progress={"transcribe": {"done": report.success, "total": total}},
    )

    return {
        "success_count": report.success,
        "failed_count": report.failed,
        "total": total,
        "subtasks": subtasks,
        "success_paths": success_paths,
        "transcript_files": transcript_files,
        "failed_paths": failed_paths,
    }


def _build_progress_callback(
    update_progress_fn,
    base_progress: float,
    total_files: int | None = None,
    end_progress: float = 0.95,
):
    """构建转写进度回调，将单视频完成事件聚合为批量进度。

    修复旧实现用回调形参 total（恒为 1）遮蔽批量总数导致首个文件就跳 100% 的问题：
    - total 固定取本批次文件总数 total_files；
    - done 统计成功数，进度比例按终态文件数（成功 ∪ 终态失败，按 path 去重）推进；
    - 进度在 [base_progress, end_progress] 内单调不减。
    """
    _pb_done = 0
    _failed_done = 0
    _terminal_keys: set[str] = set()
    _file_states: dict[str, dict[str, Any]] = {}
    _last_sent = float(base_progress)
    _span_end = min(0.99, max(float(base_progress), float(end_progress)))
    # 抓住主事件循环：上传分片进度回调会在 to_thread 工作线程触发，需投递回此循环（见 _dispatch_progress）
    try:
        _main_loop = asyncio.get_running_loop()
    except RuntimeError:
        from media_tools.core import background

        _main_loop = background.get_main_loop()

    def _progress_callback(current: int, total_cb: int, video_path: Path, status: str, account_id: str | None = None):
        nonlocal _pb_done, _failed_done, _last_sent
        del total_cb  # 回调的 total 是单视频语义（恒为 1），不可用作批量分母
        key = str(video_path)
        title = video_path.stem
        was_terminal = key in _terminal_keys
        if current == 1:
            _file_states[key] = {"title": title, "status": "completed", "stage": "完成", "video_path": key}
            _terminal_keys.add(key)
            if not was_terminal:
                _pb_done += 1
        else:
            is_failed = "已达最大尝试次数" in status
            if is_failed and not was_terminal:
                _failed_done += 1
            if is_failed:
                _terminal_keys.add(key)
            _file_states[key] = {
                "title": title,
                "status": "failed" if is_failed else "running",
                "stage": status,
                "video_path": key,
            }
        total = int(total_files) if total_files and total_files > 0 else max(1, len(_file_states))
        ratio = min(1.0, len(_terminal_keys) / total) if total > 0 else 0.0
        progress = max(_last_sent, base_progress + (_span_end - base_progress) * ratio)
        progress = min(_span_end, progress)
        _last_sent = progress

        transcribe_info: dict[str, Any] = {
            "done": _pb_done,
            "failed": _failed_done,
            "total": total,
            "current_video": title,
        }
        if account_id:
            transcribe_info["account_id"] = account_id
        pp = {"transcribe": transcribe_info, "files": list(_file_states.values())}
        top_msg = f"{title} · {status}"
        result = _invoke_progress_compat(update_progress_fn, progress, top_msg, "transcribing", pp)
        if inspect.isawaitable(result):
            if _main_loop is not None:
                _dispatch_progress(result, _main_loop)
            else:
                result.close()
        elif result is not None:
            logger.warning(f"update_progress_fn 返回非协程: {type(result)}")
        return None

    return _progress_callback


def _invoke_progress_compat(update_progress_fn, progress: float, msg: str, stage: str, pp: dict | None = None):
    """按位置参数优先调用进度函数，兼容 stage/pipeline_progress 有无的多种签名。"""
    if pp is not None:
        try:
            return update_progress_fn(progress, msg, stage, pp)
        except TypeError:
            pass
    try:
        return update_progress_fn(progress, msg, stage)
    except TypeError:
        return update_progress_fn(progress, msg)


def _extract_export_file(report) -> str | None:
    """从转写报告中提取最后一个成功的导出文件路径。"""
    for item in reversed(getattr(report, "results", []) or []):
        transcript_path = item.get("transcript_path") if isinstance(item, dict) else None
        if isinstance(transcript_path, str) and transcript_path.strip():
            return transcript_path.strip()
    return None


def _extract_successful_paths(report) -> set[str]:
    """从转写报告中提取所有成功转写的视频路径（绝对路径字符串）。"""
    return {
        str(Path(item["video_path"]).resolve())
        for item in getattr(report, "results", [])
        if item.get("success") and item.get("video_path")
    }


def _find_successfully_transcribed_split_sources(
    registry: dict[Path, list[Path]],
    report,
    output_dir: Path,
) -> list[Path]:
    """找出所有 part 均成功且转录文件存在的原始大文件。"""
    result_by_path: dict[str, dict[str, Any]] = {}
    for item in getattr(report, "results", []) or []:
        video_path = item.get("video_path") if isinstance(item, dict) else None
        if video_path:
            result_by_path[str(Path(video_path).resolve())] = item

    ready: list[Path] = []
    for source, parts in registry.items():
        all_parts_ready = bool(parts)
        transcripts: set[Path] = set()
        for part in parts:
            item = result_by_path.get(str(part.resolve()))
            if not item or not item.get("success"):
                all_parts_ready = False
                break
            transcript_file = _resolve_transcript_file(item.get("transcript_path"), output_dir)
            if (
                not transcript_file or not transcript_file.is_file() or not transcript_file.stat().st_size
                or not transcript_file.resolve().is_relative_to(output_dir) or transcript_file.samefile(source)
                or transcript_file.resolve() in transcripts
            ):
                all_parts_ready = False
                logger.warning(f"跳过删除原始大文件：part 转录文件不存在或已丢失 ({part})")
                break
            transcripts.add(transcript_file.resolve())
        if all_parts_ready:
            ready.append(source)
    return ready


async def _prepare_split_paths(
    paths: list[Path],
    update_progress_fn,
) -> tuple[list[Path], dict[Path, list[Path]]]:
    """检测 paths 中 > 6GB 的源文件，用 ffmpeg `-c copy` 切分成多个 ≤ 6GB 的 part。
    返回 (展开后的 paths 列表, 原文件 -> part 列表 映射)。

    切分失败的源文件会被剔除并记 ERROR 日志，避免把它丢给云端再失败一次浪费时间。
    """
    from media_tools.transcribe import splitter

    to_split = [p for p in paths if splitter.needs_split(p)]
    if not to_split:
        return paths, {}

    await call_progress(
        update_progress_fn,
        0.01,
        f"检测到 {len(to_split)} 个 > 6GB 文件，正在切分...",
        stage="transcribe",
    )

    new_paths: list[Path] = []
    registry: dict[Path, list[Path]] = {}

    for p in paths:
        if not splitter.needs_split(p):
            new_paths.append(p)
            continue
        try:
            parts = await asyncio.to_thread(splitter.split_video, p)
            logger.info(f"文件已切分: {p.name} -> {len(parts)} part(s)")
            new_paths.extend(parts)
            registry[p] = parts
        except splitter.SplitError as e:
            logger.error(f"文件切分失败，跳过该文件: {p} - {e}")

    return new_paths, registry


def _cleanup_split_parts(registry: dict[Path, list[Path]], report) -> None:
    """根据 transcribe_batch 报告清理已成功转写的 part 文件；失败的 part 保留供排查。"""
    from media_tools.transcribe import splitter

    successful = _extract_successful_paths(report)

    for source, parts in registry.items():
        for part in parts:
            if str(Path(part).resolve()) in successful:
                splitter.cleanup_part(part)
        splitter.cleanup_cache_dir_if_empty(source)


def _build_subtasks(video_paths: list[Path], report) -> list[dict[str, Any]]:
    """从转写报告构建子任务列表（O(N) Map 查找）。"""
    result_by_path: dict[str, dict] = {}
    for r in getattr(report, "results", []) or []:
        vp = r.get("video_path", "") if isinstance(r, dict) else ""
        if vp:
            result_by_path[str(Path(vp).resolve())] = r

    subtasks: list[dict[str, Any]] = []
    for video_path in video_paths:
        result_item = result_by_path.get(str(video_path.resolve()))
        status = "completed" if result_item and result_item.get("success") else "failed"
        error = result_item.get("error") if result_item else None
        transcript_path = result_item.get("transcript_path") if result_item and result_item.get("success") else None
        transcript_path = transcript_path if isinstance(transcript_path, str) and transcript_path.strip() else None
        sub: dict[str, Any] = {
            "title": video_path.stem,
            "status": status,
            "error": error,
        }
        if transcript_path:
            sub["transcript_path"] = transcript_path
        # 失败的子任务必须带 video_path，否则 /tasks/{id}/retry-failed 无法找到路径，
        # 前端 failedRetryableCount 也会算成 0，"只重试失败" 按钮不显示。
        if status == "failed":
            sub["video_path"] = str(video_path)
        subtasks.append(sub)
    return subtasks


def _find_existing_videos_for_pipeline(url: str, platform: str) -> list[str]:
    """Pipeline 重试时：下载阶段返回空，尝试从数据库查找已下载的本地视频。"""
    from media_tools.common.paths import get_download_path

    downloads_path = get_download_path()
    existing: list[str] = []

    if platform == "bilibili":
        from media_tools.bilibili.url_parser import BilibiliUrlKind, normalize_bilibili_url

        normalized = normalize_bilibili_url(url)

        if normalized.kind == BilibiliUrlKind.SPACE and normalized.mid:
            creator_uid = f"bilibili_{normalized.mid}"
            rows = _query_media_assets(creator_uid=creator_uid, platform="bilibili")
            existing = _collect_existing_paths(rows, downloads_path)
            if existing:
                logger.info(f"B 站 pipeline 重试：从数据库找到 {len(existing)} 个已下载视频 (creator={creator_uid})")

        elif normalized.kind == BilibiliUrlKind.VIDEO and normalized.bvid:
            # 单个视频：通过 asset_id 或 source_url 匹配
            rows = _query_media_assets(
                asset_id_prefix=f"bilibili_{normalized.bvid}",
                source_url_pattern=f"%{normalized.bvid}%",
                platform="bilibili",
            )
            existing = _collect_existing_paths(rows, downloads_path)
            if existing:
                logger.info(f"B 站 pipeline 重试：从数据库找到单个已下载视频 (bvid={normalized.bvid})")
            else:
                # 兜底：数据库没有记录时，扫描下载目录按 bvid 匹配文件名
                # 扫描所有下载目录（扁平结构：downloads/<nickname>/）
                scan_dirs = [downloads_path / "bilibili"]
                for d in downloads_path.iterdir():
                    if d.is_dir() and d.name not in ("bilibili", ".bilibili-download-archive.txt"):
                        scan_dirs.append(d)
                mp4_files = []
                for scan_dir in scan_dirs:
                    if scan_dir.exists():
                        mp4_files.extend(f for f in scan_dir.glob("*.mp4") if f.stat().st_size > 10240)
                # 优先匹配文件名中包含 bvid 的视频
                matched = [f for f in mp4_files if normalized.bvid in f.name]
                candidates = matched if matched else mp4_files
                if candidates:
                    candidates = sorted(candidates, key=lambda f: f.stat().st_mtime, reverse=True)
                    existing.append(str(candidates[0]))
                    logger.info(f"B 站 pipeline 兜底：扫描目录找到视频 {candidates[0].name}")

    return existing


def _query_media_assets(
    *,
    creator_uid: str | None = None,
    asset_id_prefix: str | None = None,
    source_url_pattern: str | None = None,
    platform: str | None = None,
    limit: int = 10,
) -> list[dict]:
    """根据条件查询 media_assets 表中的视频记录。"""
    import sqlite3

    from media_tools.store.db import get_db_connection

    clauses: list[str] = ["video_status IN ('downloaded', 'pending', 'archived')"]
    params: list = []

    if creator_uid:
        clauses.append("creator_uid = ?")
        params.append(creator_uid)
    if asset_id_prefix:
        clauses.append("asset_id LIKE ?")
        params.append(f"{asset_id_prefix}%")
    if source_url_pattern:
        clauses.append("source_url LIKE ?")
        params.append(source_url_pattern)
    if platform:
        clauses.append("source_platform = ?")
        params.append(platform)

    sql = f"""
        SELECT video_path FROM media_assets
        WHERE {" AND ".join(clauses)}
        ORDER BY update_time DESC
        LIMIT ?
    """
    params.append(limit)

    try:
        with get_db_connection() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error as e:
        logger.warning(f"查询 media_assets 失败: {e}")
        return []


def _collect_existing_paths(rows: list[dict], downloads_path) -> list[str]:
    """从查询结果中收集磁盘上确实存在的视频路径。"""
    existing: list[str] = []
    for row in rows:
        vp = row.get("video_path")
        if not vp:
            continue
        p = downloads_path / vp
        if p.exists():
            existing.append(str(p))
    return existing


async def run_pipeline_for_user(
    url: str, max_counts: int, update_progress_fn, delete_after: bool = True, task_id: str | None = None
):
    from media_tools.core.config import get_download_engine, load_pipeline_config
    from media_tools.download.service import download_by_url as download_router
    from media_tools.download.service import download_by_url_async, resolve_platform
    from media_tools.scheduler import ledger as task_ledger
    from media_tools.transcribe.service import create_orchestrator

    native_douyin = resolve_platform(url) == "douyin" and get_download_engine() == "native"

    if not native_douyin:
        await call_progress(
            update_progress_fn,
            0.1,
            "正在下载视频...",
            stage="download",
            pipeline_progress={"download": {"done": 0, "total": max_counts or 0}},
        )

    # 1. Download - 使用 router（会自动选择 yt-dlp 或回退到 F2）
    platform = resolve_platform(url)

    try:
        if native_douyin:
            dl_result = await download_by_url_async(
                url,
                max_counts=max_counts,
                disable_auto_transcribe=True,
                skip_existing=True,
                task_id=task_id,
                progress_start=0.05,
                progress_end=0.68 if task_ledger.is_ledger_enabled() else 0.4,
                task_type="pipeline",
            )
        elif platform == "bilibili":
            # B站使用 yt-dlp
            from media_tools.platform.bilibili import download_up_by_url as bilibili_download

            dl_result = await asyncio.wait_for(
                asyncio.to_thread(bilibili_download, url, max_counts, True, None, task_id),
                timeout=600,
            )
        elif platform == "youtube":
            # YouTube使用 yt-dlp
            from media_tools.platform.youtube import download_channel_by_url as youtube_download

            dl_result = await asyncio.wait_for(
                asyncio.to_thread(youtube_download, url, max_counts, True, None, task_id),
                timeout=600,
            )
        else:
            # 抖音使用 download_router（会自动选择 yt-dlp 视频或回退到 F2 用户主页）
            # disable_auto_transcribe=True：pipeline 模式由 run_pipeline_for_user 自己控制转写
            dl_result = await asyncio.wait_for(
                asyncio.to_thread(download_router, url, max_counts, True, True, task_id),
                timeout=600,
            )
    except TimeoutError:
        logger.error(f"下载超时 (task_id={task_id}): {url}")
        await call_progress(update_progress_fn, 0.1, "下载超时，请检查网络或链接是否可用", stage="failed")
        return {"success_count": 0, "failed_count": 0, "error": "下载超时"}
    except asyncio.CancelledError:
        logger.info(f"下载任务被取消 (task_id={task_id})")
        raise

    # 检查是否被取消（下载完成后）
    if (hasattr(dl_result, "raw") and isinstance(dl_result.raw, dict) and dl_result.raw.get("cancelled")) or (
        isinstance(dl_result, dict) and dl_result.get("cancelled")
    ):
        await call_progress(update_progress_fn, 0.1, "任务已取消", stage="failed")
        return {"success_count": 0, "failed_count": 0, "cancelled": True}

    dl_error = ""
    if hasattr(dl_result, "new_files"):
        new_files = list(dl_result.new_files) if dl_result.new_files else []
        if not getattr(dl_result, "success", True) or getattr(dl_result, "error", ""):
            dl_error = getattr(dl_result, "error", "") or "下载失败"
    elif isinstance(dl_result, dict):
        new_files = dl_result.get("new_files") or []
        if dl_result.get("success") is False or dl_result.get("error"):
            dl_error = str(dl_result.get("error") or "下载失败")
    elif dl_result is False:
        new_files = []
        dl_error = "下载失败"
    else:
        new_files = []

    raw_dl_dict = (
        dl_result.raw
        if hasattr(dl_result, "raw") and isinstance(dl_result.raw, dict)
        else (dl_result if isinstance(dl_result, dict) else {})
    )
    native_dl_failed = int(raw_dl_dict.get("failed_count") or 0) if native_douyin else 0
    dl_failed_effective = max(native_dl_failed, 1 if (native_douyin and dl_error) else 0)
    dl_subtasks: list[dict[str, Any]] = []
    if dl_failed_effective > 0:
        for ferr in raw_dl_dict.get("failed_files") or []:
            aid, _, msg_part = str(ferr).partition(": ")
            dl_subtasks.append({"title": aid, "status": "failed", "error": msg_part or dl_error or "下载失败"})
        if not dl_subtasks:
            dl_subtasks.append({"title": url, "status": "failed", "error": dl_error or f"下载失败 {dl_failed_effective} 个作品"})
        if len(dl_subtasks) > dl_failed_effective:
            dl_subtasks = dl_subtasks[:dl_failed_effective]
        else:
            while len(dl_subtasks) < dl_failed_effective:
                dl_subtasks.append({"title": f"{url}#{len(dl_subtasks) + 1}", "status": "failed", "error": dl_error or "下载失败"})

    # 没有新下载的视频时，尝试查找已存在的本地视频（重试场景）
    if not new_files and not (native_douyin and dl_error):
        new_files = _find_existing_videos_for_pipeline(url, platform)

    if not new_files:
        if dl_error:
            await call_progress(update_progress_fn, 0.1, f"下载失败: {dl_error}", stage="failed")
            f_cnt = max(dl_failed_effective, 1) if native_douyin else 0
            out: dict[str, Any] = {"success_count": 0, "failed_count": f_cnt, "error": dl_error}
            if f_cnt > 0:
                out["total"] = f_cnt
                out["subtasks"] = dl_subtasks or [{"title": url, "status": "failed", "error": dl_error}]
            return out
        await call_progress(update_progress_fn, 1.0, "没有下载到新视频", stage="done")
        return {"success_count": 0, "failed_count": 0}

    tr_base = (0.68 if task_ledger.is_ledger_enabled() else 0.4) if native_douyin else 0.4
    await call_progress(
        update_progress_fn,
        tr_base,
        f"下载完成，准备转写 {len(new_files)} 个视频...",
        stage="transcribe",
        pipeline_progress={"download": {"done": len(new_files), "total": len(new_files)}},
    )

    # 2. Transcribe (并发批量转写)
    config = load_pipeline_config()
    orchestrator = create_orchestrator(config)

    # 使用批量并发转写
    # _fire_progress 在 transcribe_with_retry 内按单视频语义上报 (current=0/1, total=1)，
    # 但前端需要批量进度。闭包内自己维护 done 计数，按 "current==1 and total==1"
    # 识别单个视频完成，从而把进度平滑推进到 0.4→1.0。
    orchestrator.on_progress = _build_progress_callback(update_progress_fn, tr_base, total_files=len(new_files))

    # 转换为 Path 对象
    video_paths = [Path(f) for f in new_files]

    # 并发执行批量转写
    report = await orchestrator.transcribe_batch(video_paths, resume=False)

    if delete_after:
        archive_batch_sources(video_paths, report, config.output_dir)
    success_count = report.success
    failed_count = report.failed
    total_dl_tr_failed = failed_count + (dl_failed_effective if native_douyin else 0)
    export_file = _extract_export_file(report)

    await call_progress(update_progress_fn, 1.0, f"流水线完成: 成功 {success_count}, 失败 {total_dl_tr_failed}", stage="done")

    subtasks = (dl_subtasks if native_douyin else []) + _build_subtasks(video_paths, report)

    return {
        "success_count": success_count,
        "failed_count": total_dl_tr_failed,
        "total": success_count + total_dl_tr_failed,
        "subtasks": subtasks,
        **({"export_file": export_file} if export_file else {}),
    }


async def run_batch_pipeline(
    video_urls: list[str], update_progress_fn, delete_after: bool = True, task_id: str | None = None
):
    from media_tools.core.config import get_download_engine, load_pipeline_config
    from media_tools.download.service import download_by_url as download_router
    from media_tools.download.service import download_by_url_async, resolve_platform
    from media_tools.scheduler import ledger as task_ledger
    from media_tools.transcribe.service import create_orchestrator

    total = len(video_urls)
    if total == 0:
        return {"success_count": 0, "failed_count": 0}

    new_files = []
    dl_failed_count = 0
    dl_subtasks: list[dict[str, Any]] = []
    had_native = False
    batch_base = 0.4

    # Download phase
    for i, url in enumerate(video_urls):
        native_one = resolve_platform(url) == "douyin" and get_download_engine() == "native"
        had_native = had_native or native_one
        if not native_one:
            await call_progress(
                update_progress_fn, 0.4 * (i / total), f"正在下载 ({i + 1}/{total})", stage="download"
            )
        try:
            if native_one:
                batch_base = 0.68 if task_ledger.is_ledger_enabled() else 0.4
                cur_start = batch_base * (i / total)
                next_end = batch_base * ((i + 1) / total)
                dl_result = await download_by_url_async(
                    url,
                    max_counts=1,
                    disable_auto_transcribe=True,
                    skip_existing=True,
                    task_id=task_id,
                    progress_start=cur_start,
                    progress_end=next_end,
                    task_type="pipeline",
                )
            else:
                dl_result = await asyncio.wait_for(
                    asyncio.to_thread(download_router, url, 1, True, True, task_id),
                    timeout=300,
                )
        except TimeoutError:
            if native_one:
                dl_failed_count += 1
                dl_subtasks.append({"title": url, "status": "failed", "error": "下载超时"})
                continue
            logger.error(f"批量下载超时: {url}")
            continue
        except (OSError, RuntimeError, ValueError) as exc:
            if native_one:
                dl_failed_count += 1
                dl_subtasks.append({"title": url, "status": "failed", "error": str(exc) or "下载失败"})
                continue
            raise
        if native_one:
            raw_one = (
                dl_result.raw
                if hasattr(dl_result, "raw") and isinstance(dl_result.raw, dict)
                else (dl_result if isinstance(dl_result, dict) else {})
            )
            got_files = list(dl_result.new_files or []) if hasattr(dl_result, "new_files") else list(dl_result.get("new_files") or [])
            new_files.extend(got_files)
            ok_one = dl_result.success if hasattr(dl_result, "success") else bool(dl_result.get("success"))
            err_one = str(getattr(dl_result, "error", "") or (dl_result.get("error") if isinstance(dl_result, dict) else "") or "下载失败")
            item_failed = int(raw_one.get("failed_count") or 0)
            if not ok_one and item_failed == 0:
                item_failed = 1
            if item_failed > 0:
                dl_failed_count += item_failed
                url_subtasks: list[dict[str, Any]] = []
                for ferr in raw_one.get("failed_files") or []:
                    aid, _, msg_part = str(ferr).partition(": ")
                    url_subtasks.append({"title": aid, "status": "failed", "error": msg_part or err_one})
                if not url_subtasks:
                    url_subtasks.append({"title": url, "status": "failed", "error": err_one})
                url_subtasks = url_subtasks[:item_failed]
                while len(url_subtasks) < item_failed:
                    url_subtasks.append({"title": f"{url}#{len(url_subtasks) + 1}", "status": "failed", "error": err_one})
                dl_subtasks.extend(url_subtasks)
            continue
        if hasattr(dl_result, "new_files") and dl_result.new_files:
            new_files.extend(dl_result.new_files)
        elif isinstance(dl_result, dict) and dl_result.get("new_files"):
            new_files.extend(dl_result["new_files"])

    if not new_files:
        if had_native:
            return {
                "success_count": 0,
                "failed_count": dl_failed_count,
                "total": dl_failed_count,
                "subtasks": dl_subtasks,
            }
        return {"success_count": 0, "failed_count": total}

    # Transcribe phase (并发批量转写)
    config = load_pipeline_config()
    orchestrator = create_orchestrator(config)
    tr_base = batch_base if had_native else 0.4

    # 使用批量并发转写
    # 与 run_pipeline_for_user 同理：_fire_progress 按单视频语义上报，
    # 闭包内维护 done 计数，把进度平滑推进。
    orchestrator.on_progress = _build_progress_callback(update_progress_fn, tr_base, total_files=len(new_files))

    video_paths = [Path(f) for f in new_files]
    report = await orchestrator.transcribe_batch(video_paths, resume=False)

    if delete_after:
        archive_batch_sources(video_paths, report, config.output_dir)
    success_count = report.success
    failed_count = report.failed
    total_failed = failed_count + dl_failed_count
    export_file = _extract_export_file(report)

    await call_progress(
        update_progress_fn, 1.0, f"批量流水线完成: 成功 {success_count}, 失败 {total_failed}", stage="done"
    )

    subtasks = dl_subtasks + _build_subtasks(video_paths, report)

    return {
        "success_count": success_count,
        "failed_count": total_failed,
        "total": success_count + total_failed,
        "subtasks": subtasks,
        **({"export_file": export_file} if export_file else {}),
    }


async def run_download_only(video_urls: list[str], update_progress_fn, task_id: str | None = None):
    """仅下载视频，不转写"""
    from media_tools.core.config import get_download_engine
    from media_tools.download.service import DownloadResult, download_by_url_async, resolve_platform
    from media_tools.download.service import download_by_url as download_router
    from media_tools.scheduler import ledger as task_ledger

    total = len(video_urls)
    if total == 0:
        return {"success_count": 0, "failed_count": 0}

    success_count = 0
    failed_count = 0
    skipped_count = 0
    had_native = False
    subtasks: list[dict] = []
    ledger_on = bool(task_id) and task_ledger.is_ledger_enabled()

    def _ledger_by_url(url: str) -> bool:
        # 抖音（单视频或主页）由平台层按真实 aweme_id 记账并做落盘核对，这里不重复写 URL 行
        return ledger_on and resolve_platform(url) != "douyin"

    for i, url in enumerate(video_urls):
        native_one = resolve_platform(url) == "douyin" and get_download_engine() == "native"
        had_native = had_native or native_one
        cur_p = (0.68 * (i / total)) if (ledger_on or native_one) else (i / total)
        if not native_one:
            await call_progress(
                update_progress_fn,
                cur_p,
                f"正在下载 ({i + 1}/{total})",
                stage="download",
                pipeline_progress={"download": {"done": i, "total": total}},
            )
            if ledger_on:
                task_ledger.report_items_threadsafe(
                    task_id,
                    [],
                    msg=f"正在下载第 {i + 1} 个：{url}",
                    stage="downloading",
                    list_complete=False,
                )
            if _ledger_by_url(url):
                task_ledger.report_url_result_threadsafe(
                    task_id, url, task_ledger.ITEM_RUNNING, title=url, msg=f"正在下载第 {i + 1} 个：{url}"
                )
        try:
            if native_one:
                next_boundary = 0.68 * ((i + 1) / total) if ledger_on else (i + 1) / total
                result = await download_by_url_async(
                    url,
                    max_counts=1,
                    disable_auto_transcribe=True,
                    skip_existing=True,
                    task_id=task_id,
                    progress_start=cur_p,
                    progress_end=next_boundary,
                    task_type="download",
                )
            else:
                result = await asyncio.wait_for(
                    asyncio.to_thread(download_router, url, 1, True, True, task_id),
                    timeout=300,
                )
            ok = (
                isinstance(result, DownloadResult)
                and result.success
                or isinstance(result, dict)
                and result.get("success")
            )
            if native_one:
                raw_dict = (
                    result.raw
                    if isinstance(result, DownloadResult) and isinstance(result.raw, dict)
                    else (result if isinstance(result, dict) else {})
                )
                raw_files = list(result.new_files or []) if isinstance(result, DownloadResult) else list(result.get("new_files") or [])
                skipped_files = (
                    list(result.skipped_files or [])
                    if isinstance(result, DownloadResult)
                    else list(result.get("skipped_files") or [])
                )
                item_failed = int(raw_dict.get("failed_count") or 0)
                err_text = (
                    (result.error if isinstance(result, DownloadResult) else str(result.get("error") or "")) or "下载失败"
                )
                if not ok and item_failed == 0 and not raw_files:
                    item_failed = 1
                item_ok = len(raw_files)
                item_sk = len(skipped_files)

                def _append_skipped(path_or_id: str) -> None:
                    text = str(path_or_id)
                    entry: dict = {"title": Path(text).stem if "/" in text else text, "status": "skipped"}
                    if "/" in text:
                        entry["video_path"] = text
                    subtasks.append(entry)

                for fpath in raw_files:
                    subtasks.append(
                        {
                            "title": Path(str(fpath)).stem,
                            "status": "completed",
                            "video_path": str(fpath),
                        }
                    )
                for fpath in skipped_files:
                    _append_skipped(str(fpath))
                failed_files = raw_dict.get("failed_files") or []
                for ferr in failed_files:
                    aid, _, msg_part = str(ferr).partition(": ")
                    subtasks.append({"title": aid, "status": "failed", "error": msg_part or err_text})
                if len(failed_files) < item_failed:
                    for extra in range(item_failed - len(failed_files)):
                        subtasks.append({"title": f"{url}#{extra + 1}", "status": "failed", "error": err_text})
                success_count += item_ok
                skipped_count += item_sk
                failed_count += item_failed
            elif ok:
                success_count += 1
                subtasks.append({"title": url, "status": "completed"})
                if _ledger_by_url(url):
                    raw_files = (
                        result.new_files
                        if isinstance(result, DownloadResult)
                        else result.get("new_files") or []
                    )
                    landed = [f for f in raw_files if isinstance(f, str) and Path(f).exists()]
                    if landed:
                        item_status = task_ledger.ITEM_COMPLETED
                        item_path: str | None = landed[0]
                    elif raw_files:
                        # 声明有文件但磁盘上不存在：按失败如实记账（任务返回值不改，保持与旧调用方兼容）
                        item_status = task_ledger.ITEM_FAILED
                        item_path = None
                    else:
                        # 未给出 new_files（例如本地已有跳过）记 skipped
                        item_status = task_ledger.ITEM_SKIPPED
                        item_path = None
                    task_ledger.report_url_result_threadsafe(
                        task_id,
                        url,
                        item_status,
                        local_path=item_path,
                        error="声明落盘但文件不存在" if item_status == task_ledger.ITEM_FAILED else None,
                        msg=f"已处理第 {i + 1} 个：{url}",
                    )
            else:
                failed_count += 1
                if isinstance(result, DownloadResult):
                    err_text = result.error or "下载失败"
                elif isinstance(result, dict):
                    err_text = str(result.get("error") or "下载失败")
                else:
                    err_text = "下载失败"
                subtasks.append({"title": url, "status": "failed", "error": err_text})
                if _ledger_by_url(url):
                    task_ledger.report_url_result_threadsafe(
                        task_id, url, task_ledger.ITEM_FAILED, error=err_text, msg=f"下载失败：{err_text}"
                    )
        except TimeoutError:
            logger.error(f"下载超时 {url}")
            failed_count += 1
            subtasks.append({"title": url, "status": "failed", "error": "下载超时"})
            if _ledger_by_url(url):
                task_ledger.report_url_result_threadsafe(task_id, url, task_ledger.ITEM_FAILED, error="下载超时")
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error(f"下载失败 {url}: {exc}")
            failed_count += 1
            subtasks.append({"title": url, "status": "failed", "error": str(exc)})
            if _ledger_by_url(url):
                task_ledger.report_url_result_threadsafe(task_id, url, task_ledger.ITEM_FAILED, error=str(exc))

    if ledger_on and not any(resolve_platform(u) == "douyin" and get_download_engine() == "native" for u in video_urls):
        task_ledger.report_items_threadsafe(task_id, [], list_complete=True, stage="auditing")

    return {
        "success_count": success_count,
        "failed_count": failed_count,
        "total": (success_count + failed_count + skipped_count) if had_native else total,
        "skipped_count": skipped_count,
        "subtasks": subtasks,
    }
