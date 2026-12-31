"""Keep the pull request the bot opened for a labelled issue ready for its reviewer.

Until a committer reviews it or pushes to it, a pull request the bot opened
(:mod:`scripts.agent_fix.labelled`) is the bot's to look after. Each run looks
at every open one, oldest first, and plans a change for the first that needs one.
One that conflicts with its base branch is not touched here: the comment
poller starts its revision (:mod:`scripts.agent_fix.review_poll`).

- A job of its CI failed, and the base branch's own CI does not fail it: one
  failure is fixed the way a backport PR's is
  (:mod:`scripts.backport.ci_followup`). A failure the base branch has
  without the change is not this pull request's to fix.

The bot opens these ready for review. One that is a draft, as they all were
before, is marked ready once its CI is green, which needs no change:
every green draft first, so that one that needs a change does not keep the
others waiting on it. Green skips what the follow-up skips, a job the base
branch fails too or one the registry ignores, and reads the head's check
runs with its workflow runs: DCO and codecov are check runs, not jobs. A
draft PR of the bot's for a detector issue (:mod:`scripts.agent_fix.issues`)
is marked ready the same way, and those PRs get nothing else here: a failure of
theirs is the detector's to report again.

Once a committer has reviewed it or pushed to it, the bot leaves it alone,
and acts only when asked (``@valkeyrie-ops fix``, ``@valkeyrie-ops address``).
"""

from __future__ import annotations

import logging
from itertools import islice
from typing import Any

from scripts.agent_fix import issues, labelled
from scripts.agent_fix.comment import UNFINISHED_RE
from scripts.agent_fix.github_runs import (
    FAILED_RUN_CONCLUSIONS,
    failed_jobs_for_run,
    newest_runs_by_workflow,
    newest_runs_for_head,
    workflow_file,
)
from scripts.agent_fix.models import (
    Failure,
    FixPlan,
    FixPolicy,
    FixTarget,
    FixTask,
    FrontDoor,
    TargetKind,
)
from scripts.agent_fix.policy import push_repo
from scripts.agent_fix.upstream import bot_pulls
from scripts.backport import ci_followup
from scripts.backport.registry import load_registry
from scripts.common.github_client import retry_github_call
from scripts.common.identity import COMMIT_EMAIL, LEGACY_COMMIT_EMAIL
from scripts.common.workflow_jobs import job_is_ignored

logger = logging.getLogger(__name__)

_GREEN = frozenset({"success", "skipped", "neutral"})
# The runs that are the base branch's own CI: not a pull request's, which a
# fork's branch of the same name would list under it.
_BASE_EVENTS = ("push", "schedule", "workflow_dispatch")
# The App whose check runs are the workflow runs' jobs, judged as runs above.
_ACTIONS_APP = "github-actions"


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
    repo = retry_github_call(lambda: gh.get_repo(repo_full_name), description=f"get {repo_full_name}")
    branch = str(repo.default_branch)
    reasons: dict[str, str] = {}
    pulls: list[tuple[str, Any]] = []
    # A detector issue's fix, of which only a draft is marked ready here (one search lists both kinds, with the bot's others).
    ci_fixes: set[str] = set()
    # Every page: the search lists them by last update, and the pull requests past the first page are the ones
    # that have waited longest. Oldest first, so the one waiting longest does not wait on the newest.
    listed_pulls = bot_pulls(repo, bot_login, branch, enough=lambda _pulls: False)
    for listed in sorted(listed_pulls, key=lambda listed: int(listed["number"])):
        number, head = int(listed["number"]), str(listed["headRefName"])
        name = f"#{number}"
        if head.startswith(issues.BRANCH_PREFIX):
            ci_fixes.add(name)
        elif not labelled.is_change_branch(head):
            continue
        try:
            # The pull request itself, not its list entry, says whether it merges cleanly.
            pull = retry_github_call(lambda: repo.get_pull(number), description=f"get {name}")
            if taken_over(repo, pull):
                reasons[name] = "a committer has reviewed it or pushed to it"
            elif name not in ci_fixes and str(pull.head.repo.full_name) != (push_repo() or repo_full_name):
                # Opened before the bot's fork was set, or the reverse: this run's token cannot push there.
                reasons[name] = "its branch is not where the bot pushes now"
            elif pull.mergeable is None:
                # GitHub is still working it out. Until it has, the head's CI may be green against an older base.
                reasons[name] = "GitHub has not yet said whether it merges"
            else:
                pulls.append((name, pull))
        except Exception as exc:  # noqa: BLE001 - the pull requests after it are still looked after
            logger.warning("Could not look after %s: %s", name, exc)
            reasons[name] = f"it could not be looked at: {exc}"
    base_failures: list[frozenset[str]] = []

    def left_alone() -> frozenset[str]:
        if not base_failures:
            base_failures.append(_base_failures(gh, repo, branch))
        return base_failures[0]

    # Every green draft is marked ready first: the run goes to one pull request, and a flip needs no run.
    for name, pull in pulls:
        if not pull.draft or pull.mergeable is False:
            continue
        if UNFINISHED_RE.search(str(getattr(pull, "body", "") or "")):
            # A draft because its fix did not get past its last round, not because its CI had yet to run.
            reasons[name] = "it is a draft that says what its fix did not get past: a person marks it ready"
            continue
        try:
            if _ci_is_green(gh, repo, pull, left_alone=left_alone(), ignored=entry.ci_followup_ignored_jobs):
                retry_github_call(pull.mark_ready_for_review, description=f"mark {name} ready for review")
                reasons[name] = "its CI is green: marked ready for review"
        except Exception as exc:  # noqa: BLE001 - the pull requests after it are still looked after
            logger.warning("Could not look after %s: %s", name, exc)
            reasons[name] = f"it could not be looked at: {exc}"
    for name, pull in pulls:
        if name in reasons:
            continue
        if name in ci_fixes:
            reasons[name] = "a detector issue's fix, which gets nothing here but a draft marked ready"
            continue
        try:
            if pull.mergeable is False:
                reasons[name] = "it conflicts with its base branch: the comment poller starts its revision"
                continue
            target, reasons[name] = ci_followup.followup_for_pr(
                gh, pull, repo_entry=entry, target_branch=branch, bot_login=bot_login,
                prior_plans=prior_plans, left_alone=left_alone(),
            )
            if target is not None:
                return _ci_fix(repo_full_name, branch, pull, target)
        except Exception as exc:  # noqa: BLE001 - the pull requests after it are still looked after
            logger.warning("Could not look after %s: %s", name, exc)
            reasons[name] = f"it could not be looked at: {exc}"
    reason = "; ".join(f"{name}: {why}" for name, why in reasons.items())
    return {"repo": repo_full_name, "action": "skipped", "reason": reason or "no open pull request"}


def taken_over(repo: Any, pull: Any) -> bool:
    """Whether a committer has reviewed ``pull`` or anyone but the bot has pushed to it."""
    commits = retry_github_call(lambda: list(pull.get_commits()), description=f"list #{pull.number}'s commits")
    for commit in commits:
        # The bot is the committer of everything it pushes, its port of somebody else's commit included, under
        # the App's identity or, before it had one, the bot's own. A commit of its own that somebody amended or
        # rebased has that person as its committer.
        committer = getattr(getattr(commit, "commit", None), "committer", None)
        if str(getattr(committer, "email", "") or "") not in (COMMIT_EMAIL, LEGACY_COMMIT_EMAIL):
            return True
    reviews = retry_github_call(lambda: list(pull.get_reviews()), description=f"list #{pull.number}'s reviews")
    is_committer = labelled.committer_check(repo)
    return any(is_committer(str(getattr(getattr(review, "user", None), "login", "") or "")) for review in reviews)


def _base_failures(gh: Any, repo: Any, branch: str) -> frozenset[str]:
    """The jobs that fail in the base branch's own CI: failures the pull request did not cause.

    In the newest finished run of each workflow, read workflow by workflow:
    a flat list of the branch's runs is a day or two of them, and a daily or
    weekly workflow falls out of it. The run of the branch's tip may be
    minutes old, and says nothing until it is over. Only the branch's own
    runs count (``_BASE_EVENTS``, from this repository): a pull request from
    a fork's branch of the same name is listed under it too.
    """
    workflows = retry_github_call(lambda: list(repo.get_workflows()), description=f"list {repo.full_name}'s workflows")
    runs = []
    for workflow in workflows:
        for event in _BASE_EVENTS:
            newest = retry_github_call(
                lambda: next(
                    (run for run in islice(workflow.get_runs(branch=branch, event=event, status="completed"), 10)
                     if _is_branchs_own(run, repo, branch)),
                    None,
                ),
                description=f"read {branch}'s newest {event} run of {workflow.path}",
            )
            if newest is not None:
                runs.append(newest)
    names: set[str] = set()
    for run in newest_runs_by_workflow(runs):
        if str(getattr(run, "conclusion", "") or "") in FAILED_RUN_CONCLUSIONS:
            names.update(job.name for job in failed_jobs_for_run(
                gh, str(repo.full_name), int(run.id), run_attempt=int(getattr(run, "run_attempt", 1) or 1),
            ))
    return frozenset(names)


def _is_branchs_own(run: Any, repo: Any, branch: str) -> bool:
    """Whether ``run`` ran ``branch`` of ``repo`` itself, by one of ``_BASE_EVENTS``."""
    head_repo = str(getattr(getattr(run, "head_repository", None), "full_name", "") or "")
    return (
        str(getattr(run, "head_branch", "") or "") == branch
        and head_repo == str(repo.full_name)
        and str(getattr(run, "event", "") or "") in _BASE_EVENTS
    )


def _ci_is_green(gh: Any, repo: Any, pull: Any, *, left_alone: frozenset[str], ignored: tuple[str, ...]) -> bool:
    """Whether the pull request's head passed its CI, but for the jobs the follow-up leaves alone.

    Its workflow runs have finished, and each passed, or failed only in jobs
    the base branch fails too (``left_alone``) or the registry ignores: the
    follow-up would fix nothing else, and the draft would wait forever. And
    the head's other check runs passed: DCO and codecov are check runs, not
    workflow runs, so a red one is no job of any run.
    """
    head_sha = str(pull.head.sha)
    runs = newest_runs_for_head(gh, str(repo.full_name), branch=str(pull.head.ref), head_sha=head_sha)
    if not runs or any(str(getattr(run, "status", "") or "") != "completed" for run in runs):
        return False
    for run in runs:
        conclusion = str(getattr(run, "conclusion", "") or "")
        if conclusion in _GREEN:
            continue
        if conclusion not in FAILED_RUN_CONCLUSIONS:
            return False
        failed = failed_jobs_for_run(
            gh, str(repo.full_name), int(run.id), run_attempt=int(getattr(run, "run_attempt", 1) or 1),
        )
        if not failed or not all(job.name in left_alone or job_is_ignored(job.name, ignored) for job in failed):
            return False
    checks = retry_github_call(
        lambda: list(repo.get_commit(head_sha).get_check_runs()), description=f"list #{pull.number}'s check runs",
    )
    return all(
        str(getattr(check, "status", "") or "") == "completed" and str(getattr(check, "conclusion", "") or "") in _GREEN
        for check in checks if str(getattr(getattr(check, "app", None), "slug", "") or "") != _ACTIONS_APP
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


def taken_over_since(gh: Any, plan: FixPlan) -> str:
    """Why the push ``plan`` prepared is no longer the bot's to make, or "".

    The run took hours. A committer who reviewed the pull request or pushed
    to it meanwhile has taken it over, and the bot acts only when asked.
    """
    failure = plan.task.failure
    repo = retry_github_call(lambda: gh.get_repo(failure.repo_full_name), description="get the repository")
    pull = retry_github_call(lambda: repo.get_pull(failure.pr_number), description=f"get #{failure.pr_number}")
    if taken_over(repo, pull):
        return "A committer has reviewed this pull request or pushed to it since."
    return ""
