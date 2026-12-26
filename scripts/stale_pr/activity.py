"""Work out when a pull request last saw real activity.

Reads the PR's timeline and its review comments (comments on lines of code,
which the timeline leaves out). Three dates come out:

* last code: the newest commit on the PR, merge commits included, or force
  push to its branch.
* last author: the newest comment or review by the PR's author.
* last maintainer: the newest comment or review by a maintainer other than the
  author. GitHub marks each comment and review with the writer's role in the
  repository (``author_association``); OWNER, MEMBER and COLLABORATOR count.

Comments and reviews by bots never count. Neither do events such as labels,
assignments or cross-references, which move GitHub's ``updated_at`` without
anyone working on the PR.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime
from typing import Any

from scripts.common.identity import APP_BOT_LOGIN, APP_LOGIN, BOT_LOGIN, BOT_NAME
from scripts.stale_pr.models import CommentActivity, PRActivity

# The agent's own accounts. GitHub reports their comments with type "Bot",
# but the logins are listed too in case a comment reaches us without a type.
AGENT_LOGINS = frozenset({BOT_LOGIN, BOT_NAME, APP_LOGIN, APP_BOT_LOGIN})
_AGENT_KEYS = frozenset(login.casefold() for login in AGENT_LOGINS)
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

_COMMENT_AND_REVIEW_EVENTS = frozenset({"commented", "reviewed"})


def compute_activity(
    events: Iterable[Mapping[str, Any]],
    *,
    author: str,
    review_comments: Iterable[Mapping[str, Any]] = (),
) -> PRActivity:
    """Return the last code, author and maintainer dates for one PR."""
    author_key = author.casefold()
    last_code: datetime | None = None
    last_author: datetime | None = None
    last_maintainer: datetime | None = None

    comments: list[CommentActivity] = []
    for event in events:
        code_at = _code_time(event)
        if code_at is not None:
            last_code = _most_recent(last_code, code_at)
            continue
        comments.extend(_timeline_comments(event))
    comments.extend(_review_comments(review_comments))

    for comment in comments:
        if is_bot(comment.login, comment.user_type):
            continue
        if comment.login.casefold() == author_key:
            last_author = _most_recent(last_author, comment.at)
        elif comment.association in MAINTAINER_ASSOCIATIONS:
            last_maintainer = _most_recent(last_maintainer, comment.at)

    return PRActivity(
        last_code_at=last_code,
        last_author_at=last_author,
        last_maintainer_at=last_maintainer,
    )


def _code_time(event: Mapping[str, Any]) -> datetime | None:
    """The time of a commit or force push, or None for any other event."""
    kind = event.get("event")
    if kind == "committed":
        # The committer date changes on a rebase; the author date does not.
        return parse_time((event.get("committer") or {}).get("date"))
    if kind == "head_ref_force_pushed":
        return parse_time(event.get("created_at"))
    return None


def _timeline_comments(event: Mapping[str, Any]) -> Iterator[CommentActivity]:
    """Yield each comment or review in a timeline *event*."""
    kind = event.get("event")
    if kind in _COMMENT_AND_REVIEW_EVENTS:
        # A review that is still pending has no submitted_at yet; nobody else can see it.
        at = parse_time(event.get("submitted_at") if kind == "reviewed" else event.get("created_at"))
        user = event.get("user") or event.get("actor") or {}
        if at is not None and user.get("login"):
            yield CommentActivity(user["login"], user.get("type") or "", association(event), at)


def _review_comments(comments: Iterable[Mapping[str, Any]]) -> Iterator[CommentActivity]:
    """Yield each inline review comment."""
    for comment in comments:
        at = parse_time(comment.get("created_at"))
        user = comment.get("user") or {}
        if at is not None and user.get("login"):
            yield CommentActivity(user["login"], user.get("type") or "", association(comment), at)


def is_bot(login: str, user_type: Any) -> bool:
    """Whether a commenter is a bot or one of the agent's own accounts."""
    key = login.casefold()
    return user_type == "Bot" or key.endswith("[bot]") or key in _AGENT_KEYS


def association(raw: Mapping[str, Any]) -> str:
    """The writer's role in the repository, as GitHub reports it (author_association)."""
    return str(raw.get("author_association") or "NONE").upper()


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _most_recent(current: datetime | None, candidate: datetime) -> datetime:
    return candidate if current is None or candidate > current else current
