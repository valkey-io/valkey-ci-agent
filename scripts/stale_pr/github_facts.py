"""Read what GitHub knows about a pull request.

:func:`build_facts` turns the raw JSON of a PR, its timeline, its review
comments and the issues it links into a :class:`PRFacts`. It is pure, so it can
be tested on recorded responses. :func:`fetch_facts` is the thin layer that calls the API through
PyGithub, with the repository's shared retry helper; it only reads.

Who counts as a maintainer comes from GitHub itself: every comment and review
carries an ``author_association``, and OWNER, MEMBER and COLLABORATOR mean the
author has a role in the repository or its organization. That needs no extra
permission, so a read-only token is enough.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from scripts.common.github_client import retry_github_call
from scripts.stale_pr.activity import (
    AGENT_LOGINS,
    MAINTAINER_ASSOCIATIONS,
    association,
    compute_activity,
    is_bot,
    parse_time,
)
from scripts.stale_pr.models import Comment, CrossReference, LinkedIssue, PRFacts

# Hidden in the comment the job posts, so later runs find it.
COMMENT_MARKER = "<!-- valkey-ci-agent:stale-pr -->"
MAX_BODY_CHARS = 4000
MAX_LINKED_ISSUES = 5
_RETRIES = 3

# "Fixes #12", "closes: #12", "Resolves https://github.com/o/r/issues/12".
_CLOSING_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s+"
    r"(?:https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/issues/|#)(?P<number>\d+)",
    re.IGNORECASE,
)


def build_facts(
    pr: Mapping[str, Any],
    timeline: Sequence[Mapping[str, Any]],
    *,
    repo: str,
    review_comments: Sequence[Mapping[str, Any]] = (),
    issues: Mapping[int, Mapping[str, Any]] | None = None,
    issue_timelines: Mapping[int, Sequence[Mapping[str, Any]]] | None = None,
) -> PRFacts:
    """Assemble one PR's facts from raw API JSON.

    *issues* and *issue_timelines* hold the linked issues, by number; an issue
    missing from them is skipped.
    """
    issues = issues or {}
    issue_timelines = issue_timelines or {}
    number = int(pr["number"])
    author = (pr.get("user") or {}).get("login") or ""
    comments = tuple(_comments(timeline, review_comments))
    maintainers = tuple(sorted({
        c.author for c in comments if c.association in MAINTAINER_ASSOCIATIONS and c.author.casefold() != author.casefold()
    }, key=str.casefold))
    activity = compute_activity(timeline, author=author, review_comments=review_comments)

    linked = []
    for issue_number in linked_issue_numbers(pr.get("body") or "", repo=repo)[:MAX_LINKED_ISSUES]:
        issue = issues.get(issue_number)
        if issue is None or "pull_request" in issue:
            continue
        others = tuple(sorted({
            ref.number for ref in _cross_references(issue_timelines.get(issue_number, ()), repo=repo)
            if ref.is_pr and ref.state == "open" and ref.number != number
        }))
        linked.append(LinkedIssue(
            number=issue_number, title=issue.get("title") or "", state=issue.get("state") or "", other_open_prs=others,
        ))

    return PRFacts(
        number=number,
        url=pr.get("html_url") or "",
        title=pr.get("title") or "",
        body=_truncate(pr.get("body") or ""),
        author=author,
        draft=bool(pr.get("draft")),
        labels=tuple(label.get("name") or "" for label in pr.get("labels") or ()),
        created_at=parse_time(pr.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc),
        base_ref=(pr.get("base") or {}).get("ref") or "",
        head_sha=(pr.get("head") or {}).get("sha") or "",
        activity=activity,
        maintainers=maintainers,
        comments=comments,
        changes_requested_by=_changes_requested_by(comments),
        linked_issues=tuple(linked),
        cross_references=tuple(_cross_references(timeline, repo=repo)),
        job_comment_url=_job_comment_url(timeline),
    )


def linked_issue_numbers(body: str, *, repo: str) -> list[int]:
    """Issues *body* says the PR closes, in order, counting only this repository's."""
    numbers: dict[int, None] = {}
    for match in _CLOSING_RE.finditer(body):
        if match.group("repo") and match.group("repo").casefold() != repo.casefold():
            continue
        numbers.setdefault(int(match.group("number")), None)
    return list(numbers)


def fetch_facts(gh_repo: Any, number: int) -> PRFacts:
    """Read PR *number*'s facts from GitHub. *gh_repo* is a PyGithub ``Repository``."""
    pr = retry_github_call(lambda: gh_repo.get_pull(number), retries=_RETRIES, description=f"get PR {number}")
    timeline = _timeline(gh_repo, number)
    review_comments = retry_github_call(
        lambda: [comment.raw_data for comment in pr.get_review_comments()],
        retries=_RETRIES, description=f"read review comments of #{number}",
    )
    repo = gh_repo.full_name
    issues: dict[int, Mapping[str, Any]] = {}
    issue_timelines: dict[int, list[Mapping[str, Any]]] = {}
    for issue_number in linked_issue_numbers(pr.raw_data.get("body") or "", repo=repo)[:MAX_LINKED_ISSUES]:
        issue = _get_issue(gh_repo, issue_number)
        if issue is None:
            continue
        issues[issue_number] = issue.raw_data
        issue_timelines[issue_number] = _timeline(gh_repo, issue_number)
    return build_facts(
        pr.raw_data, timeline, repo=repo, review_comments=review_comments,
        issues=issues, issue_timelines=issue_timelines,
    )


def _get_issue(gh_repo: Any, number: int) -> Any | None:
    """The issue, or None if it was deleted or moved: that is not worth failing the PR for."""
    try:
        return retry_github_call(lambda: gh_repo.get_issue(number), retries=_RETRIES, description=f"get issue {number}")
    except Exception as exc:
        if getattr(exc, "status", None) in (404, 410):
            return None
        raise


def _timeline(gh_repo: Any, number: int) -> list[Mapping[str, Any]]:
    def read() -> list[Mapping[str, Any]]:
        return [event.raw_data for event in gh_repo.get_issue(number).get_timeline()]

    return retry_github_call(read, retries=_RETRIES, description=f"read timeline of #{number}")


def _comments(
    timeline: Iterable[Mapping[str, Any]], review_comments: Iterable[Mapping[str, Any]] = (),
) -> Iterable[Comment]:
    """The comments and reviews people wrote, oldest first. Bots and the agent are left out."""
    found = []
    for event in timeline:
        kind = event.get("event")
        if kind == "commented":
            found.append(_comment(event, "comment", event.get("created_at")))
        elif kind == "reviewed":
            found.append(_comment(event, "review", event.get("submitted_at"), state=str(event.get("state") or "")))
    for raw in review_comments:
        found.append(_comment(raw, "review-comment", raw.get("created_at")))
    people = [c for c in found if c is not None]
    return sorted(people, key=lambda c: c.created_at)


def _comment(raw: Mapping[str, Any], kind: str, at: Any, *, state: str = "") -> Comment | None:
    user = raw.get("user") or raw.get("actor") or {}
    login = user.get("login") or ""
    created = parse_time(at)
    if not login or created is None or is_bot(login, user.get("type")):
        return None
    return Comment(
        url=raw.get("html_url") or "",
        author=login,
        association=association(raw),
        created_at=created,
        kind=kind,
        body=_truncate(raw.get("body") or ""),
        review_state=state.upper(),
    )


def _changes_requested_by(comments: Sequence[Comment]) -> tuple[str, ...]:
    """Reviewers whose most recent deciding review requests changes."""
    latest: dict[str, str] = {}
    for c in comments:
        if c.kind == "review" and c.review_state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[c.author] = c.review_state
    return tuple(sorted((login for login, state in latest.items() if state == "CHANGES_REQUESTED"), key=str.casefold))


def _cross_references(timeline: Iterable[Mapping[str, Any]], *, repo: str) -> list[CrossReference]:
    refs: dict[int, CrossReference] = {}
    for event in timeline:
        if event.get("event") != "cross-referenced":
            continue
        issue = (event.get("source") or {}).get("issue") or {}
        # A mention from another repository can carry the same number as a PR here.
        if not issue.get("number") or not _in_repo(issue, repo):
            continue
        pull = issue.get("pull_request") or {}
        refs[int(issue["number"])] = CrossReference(
            number=int(issue["number"]),
            title=issue.get("title") or "",
            is_pr=bool(pull),
            state=issue.get("state") or "",
            merged=bool(pull.get("merged_at")),
        )
    return list(refs.values())


def _in_repo(issue: Mapping[str, Any], repo: str) -> bool:
    url = str(issue.get("repository_url") or "")
    return url.casefold().endswith(f"/repos/{repo}".casefold())


def _job_comment_url(timeline: Iterable[Mapping[str, Any]]) -> str | None:
    """The newest comment the agent posted with its marker, if any."""
    url = None
    for event in timeline:
        if event.get("event") != "commented":
            continue
        login = ((event.get("user") or event.get("actor") or {}).get("login") or "").casefold()
        if login in {name.casefold() for name in AGENT_LOGINS} and COMMENT_MARKER in (event.get("body") or ""):
            url = event.get("html_url") or ""
    return url


def _truncate(text: str) -> str:
    return text if len(text) <= MAX_BODY_CHARS else text[:MAX_BODY_CHARS] + "\n[truncated]"
