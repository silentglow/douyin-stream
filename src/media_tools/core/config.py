from __future__ import annotations

"""统一配置系统 — AppConfig 是运行时配置的唯一事实源。

配置项归属：
- SystemSettings 表：concurrency, auto_transcribe, auto_delete, api_key（运行时用户可修改）
- config/config.yaml：cookie, download_path, naming（启动时确定）
- 环境变量：DEBUG, LOG_LEVEL, PIPELINE_* 系列（启动参数）

使用方式：
    from media_tools.core.config import get_app_config

    config = get_app_config()
    config.concurrency      # 并发数
    config.download_path    # 下载路径
    config.debug_mode       # 调试模式
"""

import logging
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DIRECT_PROXY_VALUES = {"direct", "none", "off", "false", "no_proxy", "no-proxy"}


def _has_env_any(*keys: str) -> bool:
    return any(key in os.environ for key in keys)


def setup_system_proxies() -> None:
    """自动将 macOS/Windows 系统级代理（例如 Clash 开启的系统代理）同步到当前进程及子进程的环境变量中。"""
    try:
        import urllib.request

        proxies = urllib.request.getproxies()
        for proto in ("http", "https"):
            # 仅在用户未显式配置进程环境变量时自动同步系统代理
            if proto in proxies and not _has_env_any(f"{proto}_proxy", f"{proto.upper()}_PROXY"):
                os.environ[f"{proto}_proxy"] = proxies[proto]
                logger.info(f"自动将系统级 {proto.upper()} 代理同步到进程环境: {proxies[proto]}")
        if "no" in proxies and not _has_env_any("no_proxy", "NO_PROXY"):
            os.environ["no_proxy"] = proxies["no"]
            logger.info(f"自动将系统级代理直连规则同步到进程环境: {proxies['no']}")
    except Exception as e:
        logger.warning(f"自动检测并设置系统代理失败: {e}")


setup_system_proxies()

from media_tools.store.db import get_db_connection


class ConfigError(Exception):
    """配置错误"""


# --- Runtime config backed by SystemSettings ---

_RUNTIME_DEFAULTS: dict[str, str] = {
    "concurrency": "10",
    "auto_transcribe": "false",
    "auto_delete": "true",
    "api_key": "",
    "export_format": "md",
    "download_engine": "f2",
    "task_ledger_enabled": "false",
    "auto_pipeline_enabled": "false",
    "pipeline_max_concurrent_tasks": "2",
    "pipeline_download_concurrency": "3",
    "pipeline_transcribe_concurrency": "2",
}


# --- Cache for system settings ---
import time

_settings_cache: dict[str, tuple[str, float]] = {}  # key -> (value, expire_time)
_settings_cache_ttl: int = 5  # 5 秒：配置变更后最坏需要 5s 被新读取看到
# 历史值 300（5 分钟）导致 DB 直接改 setting 后后端长时间感知不到新值；
# API 路径走 _set_system_setting 会主动 invalidate 缓存，不受影响。


def _get_system_setting(key: str) -> str | None:
    """从 SystemSettings 表读取单个配置值（带缓存）。"""
    now = time.time()

    # 先检查缓存
    cached = _settings_cache.get(key)
    if cached is not None:
        value, expire_time = cached
        if now < expire_time:
            return value

    # 缓存未命中或已过期，从数据库读取
    try:
        with get_db_connection() as conn:
            row = conn.execute("SELECT value FROM SystemSettings WHERE key = ?", (key,)).fetchone()
            value = row[0] if row else None

            # 更新缓存
            if value is not None:
                _settings_cache[key] = (value, now + _settings_cache_ttl)

            return value
    except (sqlite3.Error, OSError) as e:
        logger.warning(f"读取系统设置失败: {e}")
        return None


def _invalidate_settings_cache(key: str | None = None) -> None:
    """清除设置缓存。"""
    if key is None:
        _settings_cache.clear()
    else:
        _settings_cache.pop(key, None)


def _set_system_setting(key: str, value: str) -> None:
    set_runtime_settings({key: value})


def set_runtime_settings(updates: dict[str, str | bool | int]) -> None:
    """原子保存一批设置，提交成功后再失效缓存。"""
    values = [(key, str(value).lower() if isinstance(value, bool) else str(value)) for key, value in updates.items()]
    try:
        with get_db_connection() as conn:
            conn.executemany("INSERT OR REPLACE INTO SystemSettings (key, value) VALUES (?, ?)", values)
    except (sqlite3.Error, OSError) as e:
        raise ConfigError(f"无法保存配置 {', '.join(updates)}: {e}") from e
    for key in updates:
        _invalidate_settings_cache(key)


def get_runtime_setting(key: str, default: str | None = None) -> str:
    """读取运行时配置。优先从 SystemSettings 读取，fallback 到默认值。"""
    value = _get_system_setting(key)
    if value is not None:
        return value
    return default if default is not None else _RUNTIME_DEFAULTS.get(key, "")


def get_runtime_setting_bool(key: str, default: bool = False) -> bool:
    """读取布尔型运行时配置。"""
    raw = get_runtime_setting(key)
    if raw == "":
        return default
    return raw.lower() in ("true", "1", "yes", "on")


def get_runtime_setting_int(key: str, default: int = 0) -> int:
    """读取整型运行时配置。"""
    raw = get_runtime_setting(key)
    if raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def normalize_download_proxy(value: str) -> str | None:
    """Normalize UI/env proxy values for yt-dlp.

    Returns:
        None: inherit yt-dlp/environment proxy behavior.
        "": force direct connection (`--proxy ""`).
        URL: explicit proxy.
    """
    stripped = (value or "").strip()
    if not stripped:
        return None
    if stripped.lower() in _DIRECT_PROXY_VALUES:
        return ""
    return stripped


def set_runtime_setting(key: str, value: str | bool | int) -> None:
    """设置运行时配置，写入 SystemSettings 表。"""
    set_runtime_settings({key: value})


def get_download_engine() -> str:
    """抖音下载引擎开关：仅显式配置为 native 时启用新内核，其余一律回退 f2。"""
    raw = str(get_runtime_setting("download_engine", "f2") or "").strip().lower()
    return "native" if raw == "native" else "f2"


def is_auto_pipeline_enabled() -> bool:
    """阶段 3 全自动流水线总开关（默认关闭，关闭时完全走旧路径）。"""
    return get_runtime_setting_bool("auto_pipeline_enabled", False)


def get_pipeline_max_concurrent_tasks() -> int:
    """全自动流水线全局同时运行的任务数上限（1-16，默认 2）。"""
    raw = get_runtime_setting_int("pipeline_max_concurrent_tasks", 2)
    return max(1, min(16, raw))


# --- Config.yaml access (read-only for runtime) ---

_CONFIG_MGR: Any | None = None


def _get_config_mgr() -> Any:
    """延迟加载 douyin 配置管理器（兼容层）。"""
    global _CONFIG_MGR
    if _CONFIG_MGR is None:
        from media_tools.douyin.core.config_mgr import get_config

        _CONFIG_MGR = get_config()
    return _CONFIG_MGR


def reset_config_cache() -> None:
    """重置配置缓存（测试用）。"""
    global _CONFIG_MGR
    _CONFIG_MGR = None


def get_cookie() -> str:
    """获取 Cookie 字符串。来源：config.yaml（敏感信息暂不迁移到数据库）。"""
    return _get_config_mgr().get_cookie()


def has_cookie() -> bool:
    """检查是否配置了 Cookie。"""
    return _get_config_mgr().has_cookie()


def get_download_path() -> Path:
    """获取下载路径。来源：config.yaml。"""
    return _get_config_mgr().get_download_path()


def get_naming_format() -> str:
    """获取文件命名格式。来源：config.yaml。"""
    return _get_config_mgr().get_naming()


def get_project_root() -> Path:
    """获取项目根目录。来源：config.yaml。"""
    return _get_config_mgr().project_root


def get_db_path() -> Path:
    """获取数据库文件路径。来源：config.yaml。"""
    env_path = os.environ.get("MEDIA_TOOLS_DB_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return _get_config_mgr().get_db_path()


# --- Environment variable helpers ---


def _get_env_bool(key: str, default: bool = False) -> bool:
    """从环境变量读取布尔值。"""
    value = os.environ.get(key, "").strip().lower()
    if value == "":
        return default
    return value in ("true", "1", "yes", "on")


def _get_env_int(key: str, default: int = 0) -> int:
    """从环境变量读取整数值。"""
    value = os.environ.get(key, "").strip()
    if value == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _get_env_str(key: str, default: str = "") -> str:
    """从环境变量读取字符串值。"""
    return os.environ.get(key, default).strip()


# --- Unified AppConfig ---


class AppConfig:
    """统一应用配置接口 — 所有配置项的唯一入口。

    配置来源优先级（从高到低）：
    1. 环境变量
    2. SystemSettings 数据库表
    3. config.yaml
    4. 默认值
    """

    # === Runtime settings (SystemSettings) ===

    @property
    def concurrency(self) -> int:
        """并发数（同时处理的任务数量）。支持 PIPELINE_CONCURRENCY 环境变量覆盖。"""
        env_val = _get_env_int("PIPELINE_CONCURRENCY", 0)
        if env_val > 0:
            return env_val
        return get_runtime_setting_int("concurrency", 10)

    @property
    def auto_transcribe(self) -> bool:
        """是否自动转写下载的视频"""
        return get_runtime_setting_bool("auto_transcribe", False)

    @property
    def auto_delete(self) -> bool:
        """转写完成后是否自动删除源视频文件"""
        return get_runtime_setting_bool("auto_delete", True)

    @property
    def api_key(self) -> str:
        """API 密钥（用于认证）"""
        return get_runtime_setting("api_key", "")

    # === Static settings (config.yaml) ===

    @property
    def cookie(self) -> str:
        """抖音 Cookie（敏感信息）"""
        return get_cookie()

    @property
    def has_cookie(self) -> bool:
        """检查是否配置了 Cookie"""
        return has_cookie()

    @property
    def download_path(self) -> Path:
        """视频下载路径"""
        return get_download_path()

    @property
    def naming_format(self) -> str:
        """文件命名格式"""
        return get_naming_format()

    @property
    def project_root(self) -> Path:
        """项目根目录"""
        return get_project_root()

    @property
    def db_path(self) -> Path:
        """数据库文件路径"""
        return get_db_path()

    # === Environment settings ===

    @property
    def debug_mode(self) -> bool:
        """调试模式"""
        return _get_env_bool("DEBUG", False)

    @property
    def log_level(self) -> str:
        """日志级别 (DEBUG, INFO, WARNING, ERROR)"""
        return _get_env_str("LOG_LEVEL", "INFO").upper()

    @property
    def log_json_format(self) -> bool:
        """是否使用 JSON 格式日志"""
        return _get_env_bool("LOG_JSON_FORMAT", True)

    @property
    def pipeline_export_format(self) -> str:
        """Pipeline 导出格式 (md, docx, pdf, srt, txt)。优先从 SystemSettings 读取，fallback 到环境变量。"""
        db_value = get_runtime_setting("export_format", "")
        if db_value in ("md", "docx", "pdf", "srt", "txt"):
            return db_value
        return _get_env_str("PIPELINE_EXPORT_FORMAT", "md").lower()

    @property
    def pipeline_output_dir(self) -> str:
        """Pipeline 输出目录"""
        from media_tools.common.paths import get_transcripts_path

        return _get_env_str("PIPELINE_OUTPUT_DIR") or str(get_transcripts_path())

    @property
    def pipeline_delete_after_export(self) -> bool:
        """导出后是否删除源文件"""
        return _get_env_bool("PIPELINE_DELETE_AFTER_EXPORT", True)

    @property
    def pipeline_account_id(self) -> str:
        """Pipeline 默认账号 ID"""
        return _get_env_str("PIPELINE_ACCOUNT_ID", "")

    @property
    def bilibili_proxy(self) -> str:
        """B站下载代理。优先从 SystemSettings 读取，fallback 到环境变量。"""
        db_val = get_runtime_setting("bilibili_proxy", "")
        if db_val:
            return db_val
        return _get_env_str("BILIBILI_PROXY", "")

    @property
    def youtube_proxy(self) -> str:
        """YouTube 下载代理。优先从 SystemSettings 读取，fallback 到环境变量，最后回退到 B站代理"""
        db_val = get_runtime_setting("youtube_proxy", "")
        if db_val:
            return db_val
        val = _get_env_str("YOUTUBE_PROXY", "")
        if not val:
            val = self.bilibili_proxy
        return val

    @property
    def qwen_oss_upload_mode(self) -> str:
        """通义千问 OSS 上传模式 (multipart, auto, direct)。优先从 SystemSettings 读取，fallback 到环境变量。"""
        db_value = get_runtime_setting("qwen_oss_upload_mode", "")
        if db_value in ("multipart", "auto", "direct"):
            return db_value
        return _get_env_str("QWEN_OSS_UPLOAD_MODE", "multipart").lower()

    @property
    def qwen_oss_upload_concurrency(self) -> int:
        """单文件 OSS 分片并发上传度。优先 SystemSettings → 环境变量，默认 6，clamp 到 [1, 32]。"""
        db_value = get_runtime_setting_int("qwen_oss_upload_concurrency", 0)
        if 1 <= db_value <= 32:
            return db_value
        env_val = _get_env_int("QWEN_OSS_UPLOAD_CONCURRENCY", 6)
        return max(1, min(32, env_val))

    @property
    def qwen_oss_part_size_mb(self) -> int:
        """OSS 分片大小（MB）。0 = 按文件大小自动选（5/16/32 MB）。优先 SystemSettings → 环境变量。"""
        db_value = get_runtime_setting_int("qwen_oss_part_size_mb", 0)
        if db_value > 0:
            return db_value
        return _get_env_int("QWEN_OSS_PART_SIZE_MB", 0)

    @property
    def qwen_oss_bypass_proxy(self) -> bool:
        """是否在使用 Qwen OSS 上传时绕过系统代理。优先 SystemSettings → 环境变量，默认 True。"""
        db_value = get_runtime_setting("qwen_oss_bypass_proxy", "")
        if db_value != "":
            return db_value.lower() in ("true", "1", "yes", "on")
        return _get_env_bool("QWEN_OSS_BYPASS_PROXY", True)

    @property
    def task_stale_minutes(self) -> int:
        """任务超时判定时间（分钟）。支持 MEDIA_TOOLS_TASK_STALE_MINUTES 环境变量覆盖。"""
        env_val = _get_env_int("MEDIA_TOOLS_TASK_STALE_MINUTES", 0)
        if env_val > 0:
            return env_val
        return get_runtime_setting_int("task_stale_minutes", 20)

    # --- Compatibility aliases (deprecated, kept for transition) ---

    @property
    def export_format(self) -> str:
        """Pipeline 导出格式（兼容别名，请使用 pipeline_export_format）"""
        return self.pipeline_export_format

    @property
    def output_dir(self) -> str:
        """Pipeline 输出目录（兼容别名，请使用 pipeline_output_dir）"""
        return self.pipeline_output_dir

    @property
    def delete_after_export(self) -> bool:
        """导出后是否删除源文件（兼容别名，请使用 pipeline_delete_after_export）"""
        return self.pipeline_delete_after_export

    @property
    def account_id(self) -> str:
        """Pipeline 默认账号 ID（兼容别名，请使用 pipeline_account_id）"""
        return self.pipeline_account_id

    # === Derived properties ===

    @property
    def output_path(self) -> Path:
        """Pipeline 输出路径（解析后的绝对路径）"""
        return Path(self.pipeline_output_dir).resolve()

    # === Configuration validation ===

    def validate(self) -> list[str]:
        """验证所有配置项，返回错误列表"""
        errors = []

        if self.concurrency < 1:
            errors.append("concurrency 必须大于 0")

        if self.concurrency > 100:
            errors.append("concurrency 建议不超过 100")

        if self.pipeline_export_format not in ("md", "docx", "pdf", "srt", "txt"):
            errors.append(f"不支持的导出格式: {self.pipeline_export_format}")

        if not self.db_path.parent.exists():
            errors.append(f"数据库目录不存在: {self.db_path.parent}")

        if not self.download_path.exists():
            errors.append(f"下载目录不存在: {self.download_path}")

        output = Path(self.pipeline_output_dir)
        try:
            output.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            errors.append(f"无法创建输出目录 {output}: {e}")

        return errors

    # === Configuration description ===

    def describe(self) -> dict[str, Any]:
        """返回配置项描述字典（不包含敏感信息）"""
        return {
            "runtime": {
                "concurrency": self.concurrency,
                "auto_transcribe": self.auto_transcribe,
                "auto_delete": self.auto_delete,
                "api_key_set": bool(self.api_key),
                "export_format": self.pipeline_export_format,
            },
            "static": {
                "download_path": str(self.download_path),
                "naming_format": self.naming_format,
                "project_root": str(self.project_root),
                "db_path": str(self.db_path),
                "cookie_set": self.has_cookie,
            },
            "environment": {
                "debug_mode": self.debug_mode,
                "log_level": self.log_level,
                "log_json_format": self.log_json_format,
                "pipeline_export_format": self.pipeline_export_format,
                "pipeline_output_dir": self.pipeline_output_dir,
                "pipeline_delete_after_export": self.pipeline_delete_after_export,
                "pipeline_account_id_set": bool(self.pipeline_account_id),
                "bilibili_proxy_set": bool(self.bilibili_proxy),
                "qwen_oss_upload_mode": self.qwen_oss_upload_mode,
                "qwen_oss_upload_concurrency": self.qwen_oss_upload_concurrency,
                "qwen_oss_part_size_mb": self.qwen_oss_part_size_mb,
                "task_stale_minutes": self.task_stale_minutes,
            },
        }


# --- Configuration change listeners ---

_config_listeners: list[Callable[[str, Any, Any], None]] = []


def add_config_listener(listener: Callable[[str, Any, Any], None]) -> None:
    """添加配置变更监听器。

    Args:
        listener: 回调函数，接收 (key, old_value, new_value) 参数
    """
    _config_listeners.append(listener)


def notify_config_change(key: str, old_value: Any, new_value: Any) -> None:
    """通知所有监听器配置变更。"""
    for listener in _config_listeners:
        try:
            listener(key, old_value, new_value)
        except (TypeError, ValueError, RuntimeError, OSError) as e:
            logger.error(f"配置变更监听器执行失败: {e}")


# --- Global instances ---

_app_config = AppConfig()


def get_app_config() -> AppConfig:
    """获取全局 AppConfig 实例。"""
    return _app_config


# --- Deprecated: PipelineConfig 已删除，直接使用 AppConfig ---
# 保留别名供迁移期兼容
def load_pipeline_config() -> AppConfig:
    """获取全局 AppConfig 实例（PipelineConfig 的兼容别名）。"""
    return _app_config
