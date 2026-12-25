from __future__ import annotations


def test_classify_error_treats_ssl_eof_token_get_as_network() -> None:
    from media_tools.transcribe.errors import ErrorType, classify_error

    err = RuntimeError("token-get failed: EOF occurred in violation of protocol (_ssl.c:1129)")
    assert classify_error(err) == ErrorType.NETWORK


def test_classify_error_keeps_token_invalid_as_auth() -> None:
    from media_tools.transcribe.errors import ErrorType, classify_error

    err = RuntimeError("invalid token: expired")
    assert classify_error(err) == ErrorType.AUTH


def test_classify_error_treats_not_login_messages_as_auth() -> None:
    from media_tools.accounts.quota import QwenNotLoggedInError
    from media_tools.transcribe.errors import ErrorType, classify_error

    assert classify_error(QwenNotLoggedInError("账号权限不足: 未登录")) == ErrorType.AUTH
    assert classify_error(RuntimeError("接口返回：当前账号未登录")) == ErrorType.AUTH


def test_classifier_does_not_misread_401_as_record_status_40() -> None:
    from media_tools.transcribe.errors import TranscribeErrorClassifier

    info = TranscribeErrorClassifier.classify("API request failed: 401 unauthorized")
    assert info.error_code == "AUTH_ERROR"


def test_classifier_prioritizes_login_failure_over_record_status_40() -> None:
    from media_tools.transcribe.errors import TranscribeErrorClassifier

    info = TranscribeErrorClassifier.classify("recordStatus=40 failReason=账号未登录")
    assert info.error_code == "AUTH_ERROR"


def test_classifier_keeps_explicit_record_status_codes() -> None:
    from media_tools.transcribe.errors import TranscribeErrorClassifier

    assert TranscribeErrorClassifier.classify("recordStatus=40").error_code == "SERVICE_UNAVAILABLE"
    assert TranscribeErrorClassifier.classify("recordStatus = 41").error_code == "UNSUPPORTED_FORMAT"


def test_should_switch_account_switches_on_auth_even_when_not_retryable() -> None:
    from media_tools.transcribe.errors import ErrorInfo, ErrorType, TranscribeError, classify_error
    from media_tools.transcribe.service import OrchestratorV2

    info = ErrorInfo(
        message="账号权限不足",
        suggestion="请更新 Cookie",
        retryable=False,
        error_code="AUTH_ERROR",
    )
    exc = TranscribeError(info, detail="401 unauthorized")
    error_type = classify_error(exc)

    orch = OrchestratorV2.__new__(OrchestratorV2)
    assert error_type == ErrorType.AUTH
    assert orch._should_switch_account(exc, error_type) is True
    assert (
        orch._should_switch_account(
            exc,
            ErrorType.SERVICE_UNAVAILABLE,
        )
        is False
    )
