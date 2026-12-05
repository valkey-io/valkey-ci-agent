"""Plan one maintainer-requested CI fix, and report its result on the pull request.

A maintainer comments ``@valkeyrie-ops fix [<run-or-job-url>] [hint]`` on a
pull request; the comment poller dispatches ``agent-fix.yml`` with the request.
The fix runs like every other (:mod:`scripts.agent_fix.run`). A request the gate
refuses is answered right away. A request it cannot evaluate stays in the
workflow logs.

On a pull request the bot opened, a maintainer can also comment
``@valkeyrie-ops address [what else to change]``: its unanswered review
threads are addressed in one commit, as the comment poller starts it unasked
for the bot's CI fixes (:mod:`scripts.agent_fix.review`). On the pull request
for a labelled issue this command is the only way it starts, and a
committer's to give.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from scripts.agent_fix import review
from scripts.agent_fix.comment import render_result
from scripts.agent_fix.gate import (
    GateError,
    GateRejection,
    ParsedCommand,
    build_fix_task,
    parse_run_url,
)
from scripts.agent_fix.models import FixPlan, FixResult, FrontDoor, ResultKind, ThreadComment
from scripts.common.github_client import retry_github_call
from scripts.common.logging_utils import log_outcome

logger = logging.getLogger(__name__)

_AUTH_ORG = os.environ.get("AGENT_FIX_AUTH_ORG", "valkey-io")
_AUTH_TEAM = os.environ.get("AGENT_FIX_AUTH_TEAM", "contributors")
# agent-fix.yml's App token covers this repository only.
_SCOPE = "valkey-io/valkey"
# Ends the bot's answer to a command on a pull request.
COMMAND_MARKER = "<!-- valkey-ci-agent:ci-fix-command -->"


def plan_request(
    gh: Any,
    _artifact_client: Any,
    request: dict[str, Any],
    *,
    bot_login: str,
) -> FixPlan | dict[str, Any]:
    """The fix plan for one command, or the gate's answer, already posted.

    ``request`` holds ``repo``, ``pr``, and optionally ``run_url``, ``hint``,
    ``commenter`` and ``comment_id``. The commenter is whoever started the
    run, unless the poller started it for them (the bot itself). Raises
    ``ValueError`` for a malformed request.
    """
    repo_full_name = str(request.get("repo") or "")
    pr_number = int(request.get("pr") or 0)
    actor = os.environ.get("GITHUB_ACTOR", "")
    commenter = str(request.get("commenter") or "") if actor in ("", bot_login) else actor
    comment_id = int(request.get("comment_id") or 0)
    if repo_full_name != _SCOPE:
        raise ValueError(f"agent-fix.yml is scoped to {_SCOPE} (got {repo_full_name!r})")
    if not (pr_number > 0 and commenter):
        raise ValueError("an agent-fix request needs a positive PR number and a commenter")
    hint = str(request.get("hint") or "").strip()
    if str(request.get("command") or "fix") == "address":
        return _plan_review(gh, repo_full_name, pr_number, commenter, comment_id, hint)
    command = ParsedCommand("", "", 0, hint)
    if request.get("run_url"):
        parsed = parse_run_url(str(request["run_url"]))
        if parsed is None:
            raise ValueError(f"not a run or job URL: {request['run_url']}")
        command = ParsedCommand(
            run_owner=parsed.run_owner, run_repo=parsed.run_repo, run_id=parsed.run_id, hint=hint,
            job_id=parsed.job_id, run_attempt=parsed.run_attempt,
        )
    task = build_fix_task(
        gh, command=command, pr_repo_full_name=repo_full_name, pr_number=pr_number,
        commenter=commenter, org=_AUTH_ORG, auth_team=_AUTH_TEAM,
    )
    if isinstance(task, GateError):
        kind, body = ResultKind.FAILED, ""
    elif isinstance(task, GateRejection):
        kind, body = ResultKind.REFUSED, f"No fix prepared: {task.reason}"
    else:
        return FixPlan(front_door=FrontDoor.PR, task=task, comment_id=comment_id)
    return _report(gh, repo_full_name, pr_number, comment_id, body, kind, task.reason)


def _plan_review(
    gh: Any, repo_full_name: str, pr_number: int, commenter: str, comment_id: int, hint: str,
) -> FixPlan | dict[str, Any]:
    """The plan to revise the bot's own pull request for its review threads, or the answer why not."""
    try:
        repo = retry_github_call(lambda: gh.get_repo(repo_full_name), retries=2, description=f"get {repo_full_name}")
        pull = retry_github_call(lambda: repo.get_pull(pr_number), retries=2, description=f"get PR #{pr_number}")
        task, reason = None, review.not_revisable(pull, repo)
        if not reason:
            authorized = review.authorizer(gh, repo, pull)
            if not authorized(commenter):
                reason = f"{commenter} is not someone whose review the bot acts on here"
            else:
                task, reason = review.revision_task(
                    gh, repo, pull, authorize=authorized, asked=ThreadComment(commenter, hint, authorized=True),
                )
    except Exception as exc:  # noqa: BLE001 - transient reads stay in the workflow logs
        logger.exception("Planning the review of #%s failed", pr_number)
        return _report(gh, repo_full_name, pr_number, comment_id, "", ResultKind.FAILED, str(exc))
    if task is None:
        return _report(
            gh, repo_full_name, pr_number, comment_id, f"No change was pushed: {reason}.", ResultKind.REFUSED, reason,
        )
    return FixPlan(front_door=FrontDoor.PR, task=task, comment_id=comment_id)


def report_result(gh: Any, plan: FixPlan, result: FixResult) -> dict[str, Any]:
    failure = plan.task.failure
    revision = plan.task.revision is not None
    body = review.report_body(plan.task, result) if revision else render_result(result)
    record = _report(gh, failure.repo_full_name, failure.pr_number, plan.comment_id, body, result.kind, result.summary)
    if revision:
        # A revision answers in its threads too, once its report is up (``review.report_result``).
        review.answer_threads(gh, plan.task, result)
    return record


def _report(
    gh: Any,
    repo_full_name: str,
    pr_number: int,
    comment_id: int,
    body: str,
    kind: ResultKind,
    summary: str,
) -> dict[str, Any]:
    """Comment a fix or refusal on the PR, and react to the command either way.

    A failed attempt says nothing about the PR: the command gets a -1 reaction,
    and the reason stays in the workflow run.
    """
    try:
        if kind is not ResultKind.FAILED:
            _post_comment(gh, repo_full_name, pr_number, body)
    finally:
        _react_outcome(gh, repo_full_name, comment_id, kind)
    if kind is ResultKind.FAILED:
        level = logging.ERROR
    elif kind.successful:
        level = logging.INFO
    else:
        level = logging.WARNING
    log_outcome(
        logger, level, "CI fix for %s#%s %s: %s", repo_full_name, pr_number, kind.value, " ".join(summary.split()),
    )
    return {"repo": repo_full_name, "pr": pr_number, "action": kind.value, "summary": summary}


def _post_comment(gh: Any, repo_full_name: str, pr_number: int, body: str) -> None:
    # The marker says which workflow wrote the comment, for the weekly review of the bot's work (docs/learning.md).
    marked = f"{body}\n\n{COMMAND_MARKER}"
    retry_github_call(
        lambda: gh.get_repo(repo_full_name).get_issue(pr_number).create_comment(marked),
        retries=3,
        description=f"comment on PR #{pr_number}",
    )


def _react_outcome(
    gh: Any,
    repo_full_name: str,
    comment_id: int,
    kind: ResultKind,
) -> None:
    if not comment_id:
        return
    content = "+1" if kind.successful else "-1"

    def react() -> None:
        requester = gh.get_repo(repo_full_name)._requester  # noqa: SLF001 - raw reactions endpoint
        requester.requestJsonAndCheck(
            "POST",
            f"/repos/{repo_full_name}/issues/comments/{comment_id}/reactions",
            input={"content": content},
        )

    try:
        retry_github_call(
            react,
            retries=2,
            description=f"react to comment {comment_id}",
        )
    except Exception:  # noqa: BLE001 - reaction is best effort
        logger.warning("Could not react to triggering comment %s", comment_id, exc_info=True)
