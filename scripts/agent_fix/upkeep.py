"""Keep the pull request the bot opened for a labelled issue ready for its reviewer.

Until a committer reviews it or pushes to it, a pull request the bot opened
(:mod:`scripts.agent_fix.labelled`) is the bot's to look after. Each run looks
at every open one, and plans a change for the first that needs one:

- Its change conflicts with the base branch: the change is made again on the
  branch's tip, test first, and replaces the pull request's head. That is the
  only time it is rebased, because every push runs CI again.
- A job of its CI failed, and the base branch's own CI does not fail it: one
  failure is fixed the way a backport PR's is
  (:mod:`scripts.backport.ci_followup`). A failure the base branch has
  without the change is not this pull request's to fix.

A draft whose CI is green is marked ready for review as the run passes it,
which needs no change.

Once a committer has reviewed it or pushed to it, the bot leaves it alone,
and acts only when asked (``@valkeyrie-ops fix``).
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from itertools import islice
from typing import Any

from scripts.agent_fix import labelled
from scripts.agent_fix.comment import render_change
from scripts.agent_fix.github_runs import (
    FAILED_RUN_CONCLUSIONS,
    failed_jobs_for_run,
    newest_runs_by_workflow,
    newest_runs_for_head,
    workflow_file,
)
from scripts.agent_fix.models import (
    MAX_FAILED_ATTEMPTS,
    Failure,
    FixPlan,
    FixPolicy,
    FixResult,
    FixTarget,
    FixTask,
    FrontDoor,
    IssueRequest,
    ResultKind,
    TargetKind,
)
from scripts.agent_fix.policy import push_repo
from scripts.backport import ci_followup
from scripts.backport.registry import load_registry
from scripts.common.github_client import retry_github_call
from scripts.common.identity import COMMIT_EMAIL, LEGACY_COMMIT_EMAIL

logger = logging.getLogger(__name__)

_REBASE_MARKER = "<!-- valkey-ci-agent:agent-fix-rebase head={head} outcome={outcome} -->"
_REBASE_MARKER_RE = re.compile(r"<!-- valkey-ci-agent:agent-fix-rebase head=(?P<head>[0-9a-f]{40}) outcome=[a-z]+ -->")
_GREEN = frozenset({"success", "skipped", "neutral"})
# The base branch's finished runs that are read, newest first: enough to hold the last of every workflow.
_BASE_RUNS = 100


def plan_request(
    gh: Any,
    _artifact_client: Any,
    request: dict[str, Any],
    *,
    bot_login: str,
    registry: str = "repos.yml",
    prior_plans: tuple[FixPlan, ...] = (),
) -> FixPlan | dict[str, Any]:
    """The plan for the first thing one of ``request``'s (``{"repo"}``) pull requests needs, or that none does."""
    repo_full_name = str(request["repo"])
    entry = load_registry(registry).get_repo(repo_full_name)
    repo = retry_github_call(lambda: gh.get_repo(repo_full_name), retries=2, description=f"get {repo_full_name}")
    branch = str(repo.default_branch)
    reasons: dict[str, str] = {}
    base_failures: frozenset[str] | None = None
    for listed in labelled.change_pulls(repo, bot_login):
        number = int(listed["number"])
        name = f"#{number}"
        try:
            # The pull request itself, not its list entry, says whether it merges cleanly.
            pull = retry_github_call(lambda: repo.get_pull(number), retries=2, description=f"get {name}")
            if taken_over(repo, pull):
                reasons[name] = "a committer has reviewed it or pushed to it"
                continue
            if str(pull.head.repo.full_name) != (push_repo() or repo_full_name):
                # Opened before the bot's fork was set, or the reverse: this run's token cannot push there.
                reasons[name] = "its branch is not where the bot pushes now"
                continue
            if pull.mergeable is None:
                # GitHub is still working it out. Until it has, the head's CI may be green against an older base.
                reasons[name] = "GitHub has not yet said whether it merges"
                continue
            if pull.mergeable is False:
                plan, reasons[name] = _made_again(repo, pull, bot_login, prior_plans)
                if plan is not None:
                    return plan
                continue
            if base_failures is None:
                base_failures = _base_failures(gh, repo, branch)
            target, reasons[name] = ci_followup.followup_for_pr(
                gh, pull, repo_entry=entry, target_branch=branch, bot_login=bot_login,
                prior_plans=prior_plans, left_alone=base_failures,
            )
            if target is not None:
                return _ci_fix(repo_full_name, branch, pull, target)
            if pull.draft and _ci_is_green(gh, repo_full_name, pull):
                retry_github_call(pull.mark_ready_for_review, retries=2, description=f"mark {name} ready for review")
                reasons[name] = "its CI is green: marked ready for review"
        except Exception as exc:  # noqa: BLE001 - the pull requests after it are still looked after
            logger.warning("Could not look after %s: %s", name, exc)
            reasons[name] = f"it could not be looked at: {exc}"
    reason = "; ".join(f"{name}: {why}" for name, why in reasons.items())
    return {"repo": repo_full_name, "action": "skipped", "reason": reason or "no open pull request"}


def taken_over(repo: Any, pull: Any) -> bool:
    """Whether a committer has reviewed ``pull`` or anyone but the bot has pushed to it."""
    commits = retry_github_call(lambda: list(pull.get_commits()), retries=2, description=f"list #{pull.number}'s commits")
    for commit in commits:
        # The bot is the committer of everything it pushes, its port of somebody else's commit included, under
        # the App's identity or, before #180, the bot's own. A commit of its own that somebody amended or
        # rebased has that person as its committer.
        committer = getattr(getattr(commit, "commit", None), "committer", None)
        if str(getattr(committer, "email", "") or "") not in (COMMIT_EMAIL, LEGACY_COMMIT_EMAIL):
            return True
    reviews = retry_github_call(lambda: list(pull.get_reviews()), retries=2, description=f"list #{pull.number}'s reviews")
    is_committer = labelled.committer_check(repo)
    return any(is_committer(str(getattr(getattr(review, "user", None), "login", "") or "")) for review in reviews)


def _base_failures(gh: Any, repo: Any, branch: str) -> frozenset[str]:
    """The jobs that fail in the base branch's own CI: failures the pull request did not cause.

    In each workflow's newest run that has finished. The run of the branch's
    tip may be minutes old, and says nothing until it is over.
    """
    runs = retry_github_call(
        lambda: list(islice(repo.get_workflow_runs(branch=branch, status="completed"), _BASE_RUNS)),
        retries=2,
        description=f"list {branch}'s workflow runs",
    )
    names: set[str] = set()
    for run in newest_runs_by_workflow(run for run in runs if str(getattr(run, "head_branch", "") or "") == branch):
        if str(getattr(run, "conclusion", "") or "") in FAILED_RUN_CONCLUSIONS:
            names.update(job.name for job in failed_jobs_for_run(
                gh, str(repo.full_name), int(run.id), run_attempt=int(getattr(run, "run_attempt", 1) or 1),
            ))
    return frozenset(names)


def _ci_is_green(gh: Any, repo_full_name: str, pull: Any) -> bool:
    runs = newest_runs_for_head(gh, repo_full_name, branch=str(pull.head.ref), head_sha=str(pull.head.sha))
    return bool(runs) and all(
        str(getattr(run, "status", "") or "") == "completed" and str(getattr(run, "conclusion", "") or "") in _GREEN
        for run in runs
    )


def _ci_fix(repo_full_name: str, branch: str, pull: Any, target: ci_followup.FollowupTarget) -> FixPlan:
    """The plan to fix one failed job of the pull request's CI on its branch."""
    issue, _label = labelled.issue_of(pull)
    job = target.job
    failure = Failure(
        repo_full_name=repo_full_name,
        run_id=int(target.run.id),
        run_attempt=int(getattr(target.run, "run_attempt", 1) or 1),
        head_sha=target.head_sha,
        job_id=job.id,
        job_name=job.name,
        base_branch=branch,
        description=(
            f"the failure in job `{job.name}`. The bot opened this pull request for issue #{issue}. Fix the failure "
            f"only if this pull request's change causes it. If `{branch}` has it without the change, as a flaky "
            "or unrelated test does, choose `refuse` and say so: an unrelated fix does not belong here."
        ),
        pr_number=int(pull.number),
        workflow=workflow_file(target.run),
    )
    task = FixTask(
        failure=failure,
        target=FixTarget(
            kind=TargetKind.UPDATE_PR, repo_full_name=str(pull.head.repo.full_name), base_repo_full_name=repo_full_name,
            branch=target.head_branch, expected_sha=target.head_sha,
        ),
        policy=FixPolicy.GENERAL,
    )
    return FixPlan(front_door=FrontDoor.UPKEEP, task=task, markers=tuple(ci_followup.markers(failure, target.run, (job,))))


def _made_again(repo: Any, pull: Any, bot_login: str, prior_plans: tuple[FixPlan, ...]) -> tuple[FixPlan | None, str]:
    """The plan to make a conflicting pull request's change again on its base branch's tip, or why not."""
    head = str(pull.head.sha)
    comments = retry_github_call(
        lambda: list(pull.get_issue_comments()), retries=2, description=f"read #{pull.number}'s comments",
    )
    if any(match.group("head") == head for match in labelled.bot_markers(comments, bot_login, _REBASE_MARKER_RE)):
        return None, "it conflicts, and the bot already answered for this head"
    attempts = [plan for plan in prior_plans if plan.task.target.replaces == head]
    if sum(not plan.never_started for plan in attempts) >= MAX_FAILED_ATTEMPTS:
        return None, f"it conflicts, and {MAX_FAILED_ATTEMPTS} attempts to make the change again failed"
    if sum(plan.never_started for plan in attempts) >= ci_followup.MAX_UNSTARTED_PER_HEAD:
        return None, (
            f"it conflicts, and {ci_followup.MAX_UNSTARTED_PER_HEAD} attempts to make the change again never started"
        )
    request = request_again(repo, pull, bot_login)
    if request is None:
        return None, "it conflicts, and its issue is closed or was edited since it was labelled"
    branch = str(pull.base.ref)
    sha = str(retry_github_call(lambda: repo.get_branch(branch), retries=2, description=f"get {branch}").commit.sha)
    target = FixTarget(
        kind=TargetKind.UPDATE_PR, repo_full_name=str(pull.head.repo.full_name),
        base_repo_full_name=str(repo.full_name), branch=str(pull.head.ref), expected_sha=sha, replaces=head,
    )
    task = labelled.change_task(str(repo.full_name), branch, sha, request, target)
    return FixPlan(front_door=FrontDoor.UPKEEP, task=task), "it conflicts with its base branch"


def request_again(repo: Any, pull: Any, bot_login: str) -> IssueRequest | None:
    """The request the bot's pull request ``pull`` was made for, with its diff as the change to make again, or None.

    None when its issue is closed, or was edited after the labelling the pull
    request answers: the text is then not the one a committer vouched for.
    """
    number, label_event = labelled.issue_of(pull)
    issue = retry_github_call(lambda: repo.get_issue(number), retries=2, description=f"get issue #{number}")
    if str(getattr(issue, "state", "") or "") != "open":
        return None
    events = retry_github_call(lambda: list(issue.get_events()), retries=2, description=f"read issue #{number} events")
    applied = next((event for event in events if int(event.id) == label_event), None)
    if applied is None or labelled.edited_since(repo, issue, applied.created_at):
        return None
    files = retry_github_call(lambda: list(pull.get_files()), retries=2, description=f"read #{pull.number}'s diff")
    return replace(
        labelled.issue_request(repo, issue, label_event, bot_login),
        pr_number=int(pull.number),
        earlier="".join(f"--- a/{file.filename}\n+++ b/{file.filename}\n{file.patch or ''}\n" for file in files),
    )


def taken_over_since(gh: Any, plan: FixPlan) -> str:
    """Why the push ``plan`` prepared is no longer the bot's to make, or "".

    The run took hours. A committer who reviewed the pull request or pushed
    to it meanwhile has taken it over, and the bot acts only when asked.
    """
    failure = plan.task.failure
    repo = retry_github_call(lambda: gh.get_repo(failure.repo_full_name), retries=2, description="get the repository")
    pull = retry_github_call(lambda: repo.get_pull(failure.pr_number), retries=2, description=f"get #{failure.pr_number}")
    return "A committer has reviewed this pull request or pushed to it since." if taken_over(repo, pull) else ""


def report_result(gh: Any, plan: FixPlan, result: FixResult) -> dict[str, Any]:
    """Report a CI fix as the follow-up does, and a change made again in a comment of its own."""
    task = plan.task
    if task.request is None:
        return ci_followup.report_result(gh, plan, result)
    failure = task.failure
    if result.kind is not ResultKind.FAILED:
        marker = _REBASE_MARKER.format(head=task.target.replaces, outcome=result.kind.value)
        retry_github_call(
            lambda: gh.get_repo(failure.repo_full_name).get_pull(failure.pr_number)
            .create_issue_comment(f"{render_change(result)}\n\n{marker}"),
            retries=3,
            description=f"report on #{failure.pr_number}",
        )
    return {
        "repo": failure.repo_full_name, "pr": failure.pr_number, "action": result.kind.value,
        "summary": result.summary, "commit": result.commit_sha,
    }
