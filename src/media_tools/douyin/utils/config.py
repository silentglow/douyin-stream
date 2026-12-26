#!/usr/bin/env python3
"""
统一配置加载模块

提供配置文件加载、路径解析等功能，支持：
- 自定义下载路径（留空则使用系统 Downloads 目录）
- 自动创建目录
- 路径规范化
"""

import os
import re
from pathlib import Path
from typing import Any

import yaml

from media_tools.logger import get_logger

logger = get_logger(__name__)
from media_tools.douyin.core.config_mgr import get_config

# 项目根目录
PROJECT_ROOT = get_config().project_root
CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"


def get_default_download_path() -> Path:
    """获取默认下载路径（系统 Downloads 目录下的抖音视频下载子目录）"""
    # 获取系统 Downloads 目录
    downloads = Path.home() / "Downloads"

    # 如果是 macOS，使用中文子目录名
    subfolder = "抖音视频下载"

    return downloads / subfolder


def sanitize_folder_name(name: str) -> str:
    """
    清理文件夹名称，移除不允许的字符

    Args:
        name: 原始名称（如博主昵称）

    Returns:
        清理后的安全文件夹名称
    """
    if not name:
        return "unknown"

    # 移除不允许的字符（保留中文、字母、数字、下划线、短横线、空格）
    # Windows 不允许: < > : " / \ | ? *
    # 同时移除前后空格
    name = name.strip()

    # 替换不允许的字符为下划线
    name = re.sub(r'[<>:"/\\|?*]', "_", name)

    # 移除连续的空格和下划线
    name = re.sub(r"[\s_]+", "_", name)

    # 移除首尾的下划线
    name = name.strip("_")

    # 如果清理后为空，使用 unknown
    if not name:
        return "unknown"

    # 限制长度（避免路径过长）
    if len(name) > 100:
        name = name[:100]

    return name


def load_config() -> dict[str, Any]:
    """加载配置文件"""
    if not CONFIG_PATH.exists():
        return {}

    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def get_download_path() -> Path:
    """
    获取下载路径

    优先级：
    1. 配置文件中的 download_path
    2. 系统 Downloads 目录下的抖音视频下载子目录

    Returns:
        下载路径（绝对路径）
    """
    config = load_config()

    # 从配置中读取
    custom_path = config.get("download_path", "")

    if custom_path:
        # 展开用户目录 (~)
        path = Path(custom_path).expanduser()
        # 如果是相对路径，相对于技能目录
        if not path.is_absolute():
            path = PROJECT_ROOT / path
    else:
        # 使用默认路径
        path = get_default_download_path()

    # 确保目录存在
    path.mkdir(parents=True, exist_ok=True)

    return path.resolve()


def get_user_folder_name(nickname: str, uid: str) -> str:
    """
    获取用户文件夹名称

    使用博主昵称作为文件夹名，如果昵称为空则使用 UID

    Args:
        nickname: 博主昵称
        uid: 博主 UID

    Returns:
        安全的文件夹名称
    """
    if nickname:
        return sanitize_folder_name(nickname)
    return str(uid)


def get_user_download_path(nickname: str = "", uid: str = "") -> Path:
    """
    获取用户下载路径

    Args:
        nickname: 博主昵称
        uid: 博主 UID

    Returns:
        用户下载路径
    """
    base_path = get_download_path()

    if nickname or uid:
        folder_name = get_user_folder_name(nickname, uid)
        return base_path / folder_name

    return base_path


def get_data_output_path() -> Path:
    """
    获取数据输出路径（data.js 和 index.html 所在目录）

    Returns:
        数据输出路径
    """
    return get_download_path()


def get_db_path() -> Path:
    """
    获取数据库路径

    数据库统一存放在 data 目录下

    Returns:
        数据库路径
    """
    env_path = os.environ.get("MEDIA_TOOLS_DB_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return get_config().get_db_path()


# 导出常用路径（延迟计算）
class Paths:
    """常用路径集合（延迟计算）"""

    _download_path: Path | None = None
    _data_output_path: Path | None = None
    _db_path: Path | None = None

    @classmethod
    def DOWNLOADS(cls) -> Path:
        """下载目录"""
        if cls._download_path is None:
            cls._download_path = get_download_path()
        return cls._download_path

    @classmethod
    def DATA_OUTPUT(cls) -> Path:
        """数据输出目录"""
        if cls._data_output_path is None:
            cls._data_output_path = get_data_output_path()
        return cls._data_output_path

    @classmethod
    def DB(cls) -> Path:
        """数据库路径"""
        if cls._db_path is None:
            cls._db_path = get_db_path()
        return cls._db_path

    @classmethod
    def reset(cls):
        """重置缓存的路径（用于配置更改后）"""
        cls._download_path = None
        cls._data_output_path = None
        cls._db_path = None


if __name__ == "__main__":
    # 测试
    logger.info(f"技能目录: {PROJECT_ROOT}")
    logger.info(f"配置文件: {CONFIG_PATH}")
    logger.info(f"默认下载路径: {get_default_download_path()}")
    logger.info(f"实际下载路径: {get_download_path()}")
    logger.info(f"数据库路径: {get_db_path()}")

    # 测试文件夹名称清理
    test_names = [
        "测试博主",
        "博主/名称",
        'test<>:"/\\|?*name',
        "  multiple   spaces  ",
        "",
    ]
    logger.info("\n文件夹名称清理测试:")
    for name in test_names:
        logger.info(f"  '{name}' -> '{sanitize_folder_name(name)}'")
