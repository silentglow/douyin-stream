from __future__ import annotations

import io
import json
import urllib.error

import pytest

from media_tools.bilibili import cookie_check


class FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeOpener:
    def __init__(self, response: FakeResponse | Exception) -> None:
        self.response = response
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture(autouse=True)
def _clear_cache():
    cookie_check.clear_cookie_check_cache()
    yield
    cookie_check.clear_cookie_check_cache()


def _patch_opener(monkeypatch, response):
    opener = FakeOpener(response)
    monkeypatch.setattr(cookie_check, "_build_opener", lambda proxy: opener)
    return opener


def test_valid_cookie(monkeypatch) -> None:
    body = json.dumps({"code": 0, "data": {"isLogin": True, "uname": "tester", "mid": 42}})
    _patch_opener(monkeypatch, FakeResponse(200, body))

    result = cookie_check.check_bilibili_cookie("SESSDATA=ok; DedeUserID=42")

    assert result.valid is True
    assert result.status == cookie_check.STATUS_VALID
    assert result.nickname == "tester"
    assert result.mid == "42"


def test_expired_cookie(monkeypatch) -> None:
    body = json.dumps({"code": -101, "message": "账号未登录", "data": {"isLogin": False}})
    _patch_opener(monkeypatch, FakeResponse(200, body))

    result = cookie_check.check_bilibili_cookie("SESSDATA=stale; DedeUserID=42")

    assert result.valid is False
    assert result.status == cookie_check.STATUS_EXPIRED


def test_missing_sessdata_is_expired_without_network(monkeypatch) -> None:
    opener = _patch_opener(monkeypatch, FakeResponse(200, "{}"))

    result = cookie_check.check_bilibili_cookie("DedeUserID=42")

    assert result.status == cookie_check.STATUS_EXPIRED
    assert opener.calls == 0


def test_412_is_blocked(monkeypatch) -> None:
    error = urllib.error.HTTPError(
        cookie_check.NAV_ENDPOINT,
        412,
        "Precondition Failed",
        {},
        io.BytesIO(b""),
    )
    _patch_opener(monkeypatch, error)

    result = cookie_check.check_bilibili_cookie("SESSDATA=ok")

    assert result.valid is False
    assert result.status == cookie_check.STATUS_BLOCKED
    assert result.http_status == 412


def test_network_error_is_error(monkeypatch) -> None:
    _patch_opener(monkeypatch, OSError("boom"))

    result = cookie_check.check_bilibili_cookie("SESSDATA=ok")

    assert result.valid is False
    assert result.status == cookie_check.STATUS_ERROR


def test_result_is_cached(monkeypatch) -> None:
    body = json.dumps({"code": 0, "data": {"isLogin": True, "uname": "tester", "mid": 42}})
    opener = _patch_opener(monkeypatch, FakeResponse(200, body))

    cookie_check.check_bilibili_cookie("SESSDATA=ok")
    cookie_check.check_bilibili_cookie("SESSDATA=ok")

    assert opener.calls == 1
