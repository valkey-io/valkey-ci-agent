"""Shared state readers for the issues the bot works on: the Test Failure Detector's, and the ones a committer labels."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from scripts.agent_fix.models import IssueRequest
from scripts.common.github_client import retry_github_call
from scripts.test_failure_detector.issue_renderer import MARKER_NAMESPACE

# The label a committer puts on an issue to have the bot make its change (scripts/agent_fix/labelled.py).
AGENT_LABEL = "needs-agent-fix"
# Valkey's label for an issue the project has decided to do: a new command it asks for may then be added.
DECISION_LABEL = "major-decision-approved"
# How a rejection says an open pull request already links the issue: a
# publication that finds one checks whether it is its own (scripts/agent_fix/publish.py).
LINKED_PR = "already has an open linked pull request"
# Ends the text of an issue the bot published from a private report (scripts/agent_fix/promote.py).
PROMOTED_MARKER = "<!-- valkey-ci-agent:promoted-report -->"

_OCCURRENCE_RE = re.compile(
    rf"<!-- {re.escape(MARKER_NAMESPACE)}:last-key:(?P<run>\d+) -->"
)


def parse_detector_occurrence(body: str) -> int | None:
    """Return the run id from a detector occurrence marker."""
    marker = _OCCURRENCE_RE.search(body)
    if marker is None:
        return None
    return int(marker.group("run"))


# A closing keyword, then the issue among the references that follow it on
# the line: "Fixes #12", "closes: valkey-io/valkey#12", "Fixes #11 #12",
# "resolves https://github.com/o/r/issues/11, #12". GitHub itself closes only
# the first of a list, but its author is working on all of them; so is one
# who writes "Addresses #12".
_REFERENCE = r"\S*(?:#|/issues/)"
_CLOSING_REFERENCE = (
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|address(?:e[sd])?):?[ \t]+"
    rf"(?:{_REFERENCE}\d+[ \t,]*(?:and[ \t]+)?)*?{_REFERENCE}{{number}}(?!\d)"
)


def has_open_linked_pr(issue: Any) -> bool:
    """Return whether an open pull request says it closes ``issue``.

    A pull request that only mentions the issue ("Related failures: #12") is
    not working on it: one that cites the failure must not keep the issue
    from a fix.
    """
    return bool(open_linked_prs(issue))


def open_linked_prs(issue: Any, *, by: str = "") -> list[int]:
    """The open pull requests that say they close ``issue`` (:func:`has_open_linked_pr`); ``by``'s alone when given."""
    timeline = retry_github_call(
        lambda: list(issue.get_timeline()),
        retries=2,
        description=f"read issue #{issue.number} timeline",
    )
    closes = re.compile(_CLOSING_REFERENCE.format(number=int(issue.number)), re.IGNORECASE)
    linked: list[int] = []
    for event in timeline:
        if str(getattr(event, "event", "") or "") != "cross-referenced":
            continue
        source = getattr(getattr(event, "source", None), "issue", None)
        if (
            source is not None
            and getattr(source, "pull_request", None) is not None
            and str(getattr(source, "state", "") or "") == "open"
            and (not by or str(getattr(getattr(source, "user", None), "login", "") or "") == by)
            and closes.search(f"{getattr(source, 'title', '') or ''}\n{getattr(source, 'body', '') or ''}")
        ):
            linked.append(int(source.number))
    return linked


def labels_of(issue: Any) -> set[str]:
    """The names of the labels on ``issue``."""
    return {str(getattr(label, "name", "") or "") for label in getattr(issue, "labels", None) or ()}


@dataclass(frozen=True)
class Labelling:
    """One application of the label to an issue: its event, who applied it, and when."""

    event: int
    actor: str
    at: datetime


def labelling(issue: Any, label: str = AGENT_LABEL) -> Labelling | None:
    """The labelling that stands on ``issue``: the newest time ``label`` was applied, if it is still there."""
    if label not in labels_of(issue):
        return None
    events = retry_github_call(
        lambda: list(issue.get_events()), retries=2, description=f"read issue #{issue.number} events",
    )
    applied = [
        event for event in events
        if str(getattr(event, "event", "") or "") == "labeled"
        and str(getattr(getattr(event, "label", None), "name", "") or "") == label
    ]
    if not applied:
        return None
    newest = max(applied, key=lambda event: utc(event.created_at))
    return Labelling(
        event=int(newest.id), actor=str(getattr(getattr(newest, "actor", None), "login", "") or ""),
        at=utc(newest.created_at),
    )


def utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# The open pull requests GitHub will close the issue with: by a closing
# keyword, or linked by hand in the sidebar, which no timeline event shows.
_CLOSING_PULLS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      closedByPullRequestsReferences(first: 20, includeClosedPrs: false) {
        nodes { number state author { login } repository { nameWithOwner } }
      }
    }
  }
}
"""


def closing_pulls(repo: Any, issue: Any, bot_login: str) -> list[str]:
    """Somebody else's open pull requests that GitHub will close ``issue`` with, as ``#12`` or ``owner/name#12``.

    Read on the issue's own repository, which is the one labelled: a fork's
    issue in a rehearsal is looked up in the fork. The bot's own pull
    request is left to the recovery that runs before this check.
    """
    owner, name = str(repo.full_name).split("/", 1)
    _headers, answer = retry_github_call(
        lambda: repo.requester.graphql_query(
            _CLOSING_PULLS_QUERY, {"owner": owner, "name": name, "number": int(issue.number)},
        ),
        retries=2,
        description=f"read the pull requests that close issue #{issue.number}",
    )
    # GraphQL names an App by its slug, the REST API as slug[bot].
    bots = {bot_login, bot_login.removesuffix("[bot]")}
    closing = []
    for pull in answer["data"]["repository"]["issue"]["closedByPullRequestsReferences"]["nodes"]:
        if str(pull.get("state") or "") != "OPEN" or str((pull.get("author") or {}).get("login") or "") in bots:
            continue
        where = str((pull.get("repository") or {}).get("nameWithOwner") or "")
        closing.append(f"#{pull['number']}" if where in ("", repo.full_name) else f"{where}#{pull['number']}")
    return closing


def linked_rejection(repo: Any, issue: Any, bot_login: str) -> str:
    """Why ``issue`` is somebody else's by a pull request GitHub will close it with, or ""."""
    closing = closing_pulls(repo, issue, bot_login)
    return f"Issue #{issue.number} {LINKED_PR} ({closing[0]})." if closing else ""


def taken_rejection(issue: Any) -> str:
    """Why ``issue`` is somebody's already, or nobody's any more: closed, assigned, or fixed by an open pull request."""
    number = int(issue.number)
    if str(getattr(issue, "state", "") or "") != "open":
        return f"Issue #{number} is no longer open."
    if getattr(issue, "assignees", None):
        return f"Issue #{number} is now assigned; leaving it to the assignee."
    linked = open_linked_prs(issue)
    return f"Issue #{number} {LINKED_PR} (#{linked[0]})." if linked else ""


def request_rejection(issue: Any, request: IssueRequest) -> str:
    """Why the change made for ``request`` is no longer wanted on ``issue``, or "".

    Checked when the issue is picked up and again right before publishing: a
    person who took the issue meanwhile is not raced, taking the label off
    cancels the run even when someone puts it back, and the change answers
    the text a committer labelled, not one edited since.
    """
    number = int(issue.number)
    taken = taken_rejection(issue)
    if taken:
        return taken
    if AGENT_LABEL not in labels_of(issue):
        return f"Issue #{number} no longer has the `{AGENT_LABEL}` label."
    if request.label_event:
        standing = labelling(issue)
        if standing is None or standing.event != request.label_event:
            return f"Issue #{number} was labelled again after this run started."
    if (str(getattr(issue, "title", "") or ""), str(getattr(issue, "body", "") or "")) != (request.title, request.body):
        return f"Issue #{number} was edited after it was labelled."
    return ""
