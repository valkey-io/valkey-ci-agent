"""Tests for GitHub API retry helpers."""

from __future__ import annotations

import pytest
import requests
from github.GithubException import GithubException

from scripts.common.github_client import retry_github_call, write_once_client


def test_retry_github_call_retries_retryable_errors(monkeypatch) -> None:
    calls = {"count": 0}

    def operation() -> str:
        calls["count"] += 1
        if calls["count"] < 3:
            raise GithubException(429, {"message": "rate limit"})
        return "ok"

    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)
    monkeypatch.setattr("scripts.common.github_client.random.uniform", lambda _a, _b: 0.0)

    result = retry_github_call(operation, retries=3, description="test call")

    assert result == "ok"
    assert calls["count"] == 3


def test_retry_github_call_retries_a_connection_that_timed_out(monkeypatch) -> None:
    """A plan job died on a connect timeout PyGithub's own ten retries gave up on: once more here."""
    calls = {"count": 0}

    def operation() -> str:
        calls["count"] += 1
        if calls["count"] < 2:
            raise requests.exceptions.ConnectTimeout("Connection to api.github.com timed out. (connect timeout=15)")
        return "ok"

    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)

    assert retry_github_call(operation, retries=2, description="test call") == "ok"
    assert calls["count"] == 2


def test_retry_github_call_makes_two_attempts_unless_told_otherwise(monkeypatch) -> None:
    calls = {"count": 0}

    def operation() -> str:
        calls["count"] += 1
        raise GithubException(502, {"message": "bad gateway"})

    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)

    with pytest.raises(GithubException):
        retry_github_call(operation, description="test call")

    assert calls["count"] == 2


@pytest.mark.parametrize("status", [401, 404])
def test_retry_github_call_does_not_retry_permanent_errors(status: int) -> None:
    calls = {"count": 0}

    def operation() -> str:
        calls["count"] += 1
        raise GithubException(status, {"message": "permanent"})

    with pytest.raises(GithubException):
        retry_github_call(operation, retries=3, description="test call")

    assert calls["count"] == 1


def test_retry_github_call_raises_after_exhausting_retries(monkeypatch) -> None:
    calls = {"count": 0}

    def operation() -> str:
        calls["count"] += 1
        raise GithubException(429, {"message": "rate limit"})

    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)
    monkeypatch.setattr("scripts.common.github_client.random.uniform", lambda _a, _b: 0.0)

    with pytest.raises(GithubException):
        retry_github_call(operation, retries=3, description="test call")

    assert calls["count"] == 3


def test_retry_github_call_honors_retry_after(monkeypatch) -> None:
    calls = {"count": 0}
    sleeps: list[float] = []

    def operation() -> str:
        calls["count"] += 1
        if calls["count"] == 1:
            raise GithubException(429, {"message": "rate limit"}, {"Retry-After": "17"})
        return "ok"

    monkeypatch.setattr("scripts.common.github_client.time.sleep", sleeps.append)

    assert retry_github_call(operation, retries=2, description="test call") == "ok"
    assert sleeps == [17.0]


def test_retry_github_call_logs_exhausted_retries(monkeypatch, caplog) -> None:
    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)

    def operation() -> str:
        raise GithubException(503, {"message": "unavailable"})

    with pytest.raises(GithubException):
        retry_github_call(operation, retries=2, description="get repo org/x")

    messages = [r.getMessage() for r in caplog.records]
    assert any("attempt 1/2" in m for m in messages)
    assert any(
        r.levelname == "ERROR" and "get repo org/x failed after 2 attempt(s)" in r.getMessage()
        for r in caplog.records
    )


def test_retry_github_call_does_not_log_permanent_errors(caplog) -> None:
    def operation() -> str:
        raise GithubException(404, {"message": "Not Found"})

    with pytest.raises(GithubException):
        retry_github_call(operation, retries=3, description="probe")

    # A 404 probe is often expected; the caller decides whether it matters.
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_write_once_client_retries_a_read_and_no_post(monkeypatch) -> None:
    """PyGithub's own client sends a POST again on a 5xx, which GitHub may have answered after doing the work."""
    from urllib3.util.retry import Retry

    built = {}
    monkeypatch.setattr("scripts.common.github_client.Github", lambda **kwargs: built.update(kwargs) or "client")

    assert write_once_client("token", per_page=100) == "client"

    retry = built["retry"]
    assert not retry.is_retry("POST", 502) and retry.is_retry("GET", 502)
    assert retry.allowed_methods == Retry.DEFAULT_ALLOWED_METHODS
    assert built["per_page"] == 100
