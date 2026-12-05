from __future__ import annotations

from media_tools.core.cookie_manager import get_cookie_manager


def get_bilibili_cookie_string() -> str:
    return get_cookie_manager().get_cookie("bilibili")


def get_bilibili_cookie_and_account() -> tuple[str, str]:
    """返回当前活跃 B站账号的 Cookie 及其 account_id。

    下载器需要在 Cookie 失效时把「刚刚用过的那个账号」标记为 expired；只用
    ``get_active_account`` 重新查询会因为 LRU（``get_cookie`` 已把该账号的
    ``last_used`` 刷新到最新）而选中另一个健康账号，造成误伤。
    """
    manager = get_cookie_manager()
    account = manager.get_active_account("bilibili")
    if not account:
        return "", ""
    manager.mark_account_used("bilibili", account.account_id)
    return account.cookie_data.strip(), account.account_id


def mark_bilibili_cookie_expired(account_id: str = "") -> None:
    """把指定的 B站账号标记为 expired。

    仅在 ``nav`` 明确返回未登录时调用；标记后账号池不再选中它，后续下载自动
    回退为匿名，设置页也会显示「过期」。

    ``account_id`` 为空时退回「当前活跃账号」以兼容旧调用方。
    """
    manager = get_cookie_manager()
    if not account_id:
        account = manager.get_active_account("bilibili")
        account_id = account.account_id if account else ""
    if account_id:
        manager.mark_account_status("bilibili", account_id, "expired")
