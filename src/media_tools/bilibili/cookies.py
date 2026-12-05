from __future__ import annotations

from media_tools.core.cookie_manager import get_cookie_manager


def get_bilibili_cookie_string() -> str:
    return get_cookie_manager().get_cookie("bilibili")


def mark_bilibili_cookie_expired() -> None:
    """把当前活跃的 B站账号标记为 expired。

    仅在 ``nav`` 明确返回未登录时调用；标记后账号池不再选中它，后续下载自动
    回退为匿名，设置页也会显示「过期」。
    """
    manager = get_cookie_manager()
    account = manager.get_active_account("bilibili")
    if account:
        manager.mark_account_status("bilibili", account.account_id, "expired")
