"""Shared GitHub API retry helpers."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from typing import Any, TypeVar

import requests
from github import Auth, Github, GithubRetry
from github.GithubException import GithubException
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
# HTTP statuses worth retrying. Shared with raw-urllib callers
# (workflow_artifacts) that can't use retry_github_call directly.
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
_BASE_DELAY_SECONDS = 1.0
_MAX_DELAY_SECONDS = 8.0

# Substrings in 403 response messages that indicate rate limiting
# (as opposed to permanent permission errors).
_RATE_LIMIT_403_INDICATORS = (
    "rate limit",
    "abuse detection",
    "retry after",
    "secondary rate",
    "exceeded a secondary",
)


def _is_retryable_error(exc: Exception) -> bool:
    # No answer at all (a connect timeout PyGithub's own retries gave up on, a
    # reset): the network, not the request. Once more, after a pause.
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True
    if not isinstance(exc, GithubException):
        return False
    if exc.status in RETRYABLE_HTTP_STATUS:
        return True
    # Only retry 403 when it's clearly rate-limiting, not a permission error.
    if exc.status == 403:
        msg = str(exc).lower()
        return any(indicator in msg for indicator in _RATE_LIMIT_403_INDICATORS)
    return False


def transient_backoff_delay(attempt: int) -> float:
    """Jittered, capped exponential backoff for transient-failure retries."""
    return random.uniform(0, min(_MAX_DELAY_SECONDS, _BASE_DELAY_SECONDS * (2 ** attempt)))


def _retry_delay(exc: Exception, attempt: int) -> float:
    headers = getattr(exc, "headers", None) or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    if retry_after is not None:
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    return transient_backoff_delay(attempt)


def write_once_client(token: str, **options: Any) -> Github:
    """A client that sends a POST once, for the writes that must not happen twice.

    PyGithub retries a POST on a 5xx by default, and GitHub may have done
    what the first one asked: an issue is then opened twice, or a workflow
    started twice. A call that must not be made twice also takes
    ``retries=1`` (:func:`retry_github_call`).

    A GET is still retried. A POST GitHub refused for its rate is not waited
    out and sent again, as the default client does, and a read made as a
    POST (a GraphQL query) loses the client's retries too.
    """
    return Github(auth=Auth.Token(token), retry=GithubRetry(allowed_methods=Retry.DEFAULT_ALLOWED_METHODS), **options)


def retry_github_call(
    operation: Callable[[], _T],
    *,
    description: str,
    retries: int = 2,
) -> _T:
    """Retry transient GitHub API failures with exponential backoff.

    ``retries`` counts every attempt, the first included: 1 is for a call that
    must not be made twice.
    """
    for attempt in range(retries):
        try:
            return operation()
        except Exception as exc:
            if not _is_retryable_error(exc):
                # Non-retryable errors are often expected (404 probes); the
                # caller decides whether they matter.
                raise
            if attempt == retries - 1:
                logger.error(
                    "GitHub API call for %s failed after %d attempt(s): %s",
                    description, retries, exc,
                )
                raise
            wait_seconds = _retry_delay(exc, attempt)
            logger.warning(
                "Retrying GitHub API call for %s (attempt %d/%d) after %.2fs: %s",
                description,
                attempt + 1,
                retries,
                wait_seconds,
                exc,
            )
            time.sleep(wait_seconds)
    raise RuntimeError("unreachable: retry loop exited without returning or raising")
