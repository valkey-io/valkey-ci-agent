"""Open or update a GitHub PR for the release cut.

Owns PR-side primitives: finding an existing open PR for a branch, creating or
updating it, and a Markdown-table escape helper for the triage list in the PR body.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from scripts.backport.pr_creator import build_pull_create_head_ref, build_pull_search_head_ref
from scripts.common.github_client import retry_github_call
from scripts.common.text_utils import without_redis_sources

logger = logging.getLogger(__name__)


def find_existing_pr(
    repo: Any, *, base_repo: str, push_repo: str | None, branch: str, base_branch: str
) -> Any | None:
    """Return the open PR whose head is *branch* and base is *base_branch*, or None."""
    head_ref = build_pull_search_head_ref(base_repo, push_repo, branch)
    pulls = retry_github_call(
        lambda: list(repo.get_pulls(state="open", head=head_ref, base=base_branch)),
        description=f"search open PR for {head_ref} into {base_branch}",
    )
    return pulls[0] if pulls else None


_OWNER_NOTIFICATION_MARKER = "<!-- release-owner-notification -->"

# GitHub rejects an issue or PR body over 65536 characters with a 422, which
# would fail the whole cut after the notes commit is already pushed. Clamp with
# margin for the marker line the notification path may add.
_MAX_BODY_CHARS = 65000


def clamp_body(body: str) -> str:
    """Return *body* within GitHub's body-length limit, marking any truncation."""
    if len(body) <= _MAX_BODY_CHARS:
        return body
    notice = "\n\n*Body truncated to fit GitHub's length limit; see the preparation run log for the full detail.*"
    return body[: _MAX_BODY_CHARS - len(notice)].rstrip() + notice


def _ensure_owner_notification(pr: Any, release_owner: str) -> None:
    """Ask the release owner to review, exactly once per PR.

    The marker makes the notification recoverable and idempotent: a comment
    post that fails after PR creation is reconciled on the next run (which
    takes the existing-PR path), and a notification that already exists is
    never duplicated.
    """
    if not release_owner:
        return
    comments = retry_github_call(lambda: list(pr.get_issue_comments()), description=f"list PR #{pr.number} comments")
    if any(_OWNER_NOTIFICATION_MARKER in (comment.body or "") for comment in comments):
        return
    retry_github_call(
        lambda: pr.create_issue_comment(
            f"{_OWNER_NOTIFICATION_MARKER}\n@{release_owner}, please review this automated release PR."
        ),
        description=f"notify release owner on PR #{pr.number}",
    )


def open_or_update_pr(
    repo: Any,
    *,
    base_repo: str,
    push_repo: str | None,
    branch: str,
    base_branch: str,
    title: str,
    body: str,
    existing: Any | None,
    draft: bool = False,
    release_owner: str = "",
) -> str:
    """Update *existing* PR in place, or create a new one. Returns the PR URL.

    When *draft* is True the PR is held until a maintainer marks it ready.
    On updates the draft state is reconciled to match the current cut.
    """
    if existing is not None:
        retry_github_call(
            lambda: existing.edit(title=title, body=clamp_body(body)), description=f"update PR #{existing.number}",
        )
        reconcile_draft(existing, draft)
        _ensure_owner_notification(existing, release_owner)
        logger.info("Updated release PR #%s (draft=%s)", existing.number, draft)
        return existing.html_url
    head_ref = build_pull_create_head_ref(base_repo, push_repo, branch)
    pr = retry_github_call(
        lambda: repo.create_pull(
            title=title, body=clamp_body(body), head=head_ref, base=base_branch, draft=draft
        ),
        description="create release PR",
    )
    _ensure_owner_notification(pr, release_owner)
    logger.info("Opened release PR #%s (draft=%s)", pr.number, draft)
    return pr.html_url


def reconcile_draft(existing: Any, draft: bool) -> None:
    """Flip *existing*'s draft state to *draft* if it differs."""
    if bool(existing.draft) == draft:
        return
    if draft:
        retry_github_call(lambda: existing.convert_to_draft(), description=f"convert PR #{existing.number} to draft")
    else:
        retry_github_call(lambda: existing.mark_ready_for_review(), description=f"mark PR #{existing.number} ready")


_LINEBREAK_RE = re.compile(r"[\r\n]+")


def escape_cell(text: str) -> str:
    """Escape pipes and line breaks for a markdown table cell."""
    escaped = without_redis_sources(text).replace("\\", "\\\\").replace("|", "\\|")
    return _LINEBREAK_RE.sub(" ", escaped).strip()
