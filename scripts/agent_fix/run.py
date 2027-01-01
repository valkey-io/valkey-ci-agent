"""Run one fix as three jobs: plan, fix, publish; a sweep's, as five.

Every front door runs its fix the same way, through ``agent-fix-run.yml``:
a Test Failure Detector issue (:mod:`scripts.agent_fix.issues`), a maintainer's
command on a pull request (:mod:`scripts.agent_fix.main`), a bot-owned pull
request's red head (:mod:`scripts.backport.ci_followup`), an issue a
committer labelled for a change (:mod:`scripts.agent_fix.labelled`), the pull
request the bot opened for one (:mod:`scripts.agent_fix.upkeep`), and
maintainers' review comments on the bot's own pull request
(:mod:`scripts.agent_fix.review`), which has no failed job: its fix is revised
on the bot's runner (:func:`scripts.agent_fix.engine.prepare_revision`).

1. ``plan``: the front door validates its request and binds one exact failed
   job (a :class:`FixPlan`); this module resolves that job from the workflow
   that ran it, if it can host the fix (:mod:`scripts.agent_fix.ci_job`). A
   labelled issue has no failed job: its change is made in the target
   repository's pull request job, resolved the same way.
2. ``fix``: :func:`scripts.agent_fix.engine.prepare_fix`, or for a labelled
   issue :func:`scripts.agent_fix.change.prepare_change`, inside that job after
   its own setup and build (``scripts/agent_fix/job.sh``), or on the bot's own
   runner. It holds no GitHub token.
3. ``publish``: the candidate is published as its target says. A published
   fix or a refusal is reported on the target PR or issue; a failure stays in
   this repository's workflow logs and retry state.

A backport sweep's fix of the bot's own, for a test the default branch has
too, is made for the default branch before it is published:
``plan-upstream`` (:func:`plan_upstream`) resolves the default branch's own
job of the same name, and a second ``fix`` job, that one (or the bot's
runner, when it cannot host a fix), writes the fix there
(:func:`scripts.agent_fix.engine.prepare_upstream`). Its outcome is the one
published. A fix whose test already has a pull request into the default
branch gets no second job (:func:`scripts.agent_fix.upstream.settled`).

The plan, the resolved job and the fix's outcome pass between the jobs as
JSON (:mod:`scripts.agent_fix.state`).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Callable

from github import Auth, Github, GithubException

from scripts.agent_fix import comment, issue_dispatch, issues, labelled, review, upkeep, upstream
from scripts.agent_fix import main as pr_command
from scripts.agent_fix.change import UnexpectedCrash, prepare_change, prepare_own_fix, prepare_review
from scripts.agent_fix.ci_history import find_ci_history
from scripts.agent_fix.ci_job import JobSpec, NothingToFix, Unsupported, resolve, setup_script, workflow_source
from scripts.agent_fix.engine import (
    failed_tests,
    prepare_fix,
    prepare_revision,
    prepare_upstream,
    upstream_task,
)
from scripts.agent_fix.models import (
    CandidateAction,
    FixCandidate,
    FixOutcome,
    FixPlan,
    FixResult,
    FixTask,
    FrontDoor,
    ResultKind,
    TargetKind,
)
from scripts.agent_fix.policy import allows_ci_changes, push_repo
from scripts.agent_fix.publish import publish_candidate
from scripts.agent_fix.state import decode, load, save
from scripts.ai.runtime import spent_usd
from scripts.backport import ci_followup
from scripts.common.git_auth import GitAuth
from scripts.common.identity import APP_BOT_LOGIN
from scripts.common.text_utils import counts_unlinked, without_redis_sources
from scripts.common.workflow_artifacts import ArtifactClient

logger = logging.getLogger(__name__)

PLAN_FILE = "plan.json"
JOB_FILE = "job.json"
SETUP_FILE = "setup.sh"
OUTCOME_FILE = "outcome.json"
# In the plan of a fix for the default branch: the release branch's fix it is made from.
RELEASE_FILE = "release.json"
# And the default branch's commit it is made on.
SHA_FILE = "sha"
_PRIOR_PLAN_ARTIFACTS = 20

Planner = Callable[..., "FixPlan | dict[str, Any]"]
Reporter = Callable[..., "dict[str, Any]"]

# Each front door: how it plans a request, and how the result is reported.
# The candidate is published as its target says (scripts/agent_fix/publish.py).
_FRONT_DOORS: dict[FrontDoor, tuple[Planner, Reporter]] = {
    FrontDoor.ISSUE: (issues.plan_request, issues.report_result),
    FrontDoor.PR: (pr_command.plan_request, pr_command.report_result),
    FrontDoor.FOLLOW_UP: (ci_followup.plan_request, ci_followup.report_result),
    FrontDoor.LABEL: (labelled.plan_request, labelled.report_result),
    FrontDoor.UPKEEP: (upkeep.plan_request, ci_followup.report_result),
    FrontDoor.REVIEW: (review.plan_request, review.report_result),
}
# The front doors that count their failed attempts from earlier runs' plans.
_COUNTS_ATTEMPTS = (FrontDoor.FOLLOW_UP, FrontDoor.UPKEEP)


def plan(
    gh: Any,
    artifact_client: Any,
    front_door: FrontDoor,
    request: dict[str, Any],
    *,
    bot_login: str,
    out: Path,
    prior_plans: tuple[FixPlan, ...] = (),
) -> dict[str, str]:
    """Plan one request; the workflow's outputs.

    ``mode`` is ``job`` (the failed job hosts the fix: its runner, container,
    timeout and checkouts follow, and its spec and setup script are written
    next to the plan), ``local`` (it cannot), or ``done`` (the front door's
    result was final: a skip, or a refusal it already reported, with its
    ``action``; or the job failed in a step that runs an action, not the
    repository's code, which is refused and reported here).
    """
    planner, reporter = _FRONT_DOORS[front_door]
    planner_options: dict[str, Any] = {"bot_login": bot_login}
    if front_door in _COUNTS_ATTEMPTS:
        planner_options["prior_plans"] = prior_plans
    planned = planner(gh, artifact_client, request, **planner_options)
    if not isinstance(planned, FixPlan):
        print(json.dumps(planned, indent=2))
        return {"mode": "done", "action": str(planned.get("action") or "")}
    # This artifact is the retry ledger for silent follow-up failures. Save it
    # before log download/job resolution, then replace it below with the bound
    # plan that contains the job log.
    save(out / PLAN_FILE, planned)
    try:
        return _plan_job(gh, artifact_client, planned, out)
    except NothingToFix as exc:
        # Nothing in the repository for the fix engine to change. Refused
        # like a fix the engine declines, so that the front door retires the job.
        logger.info("%s is not fixed: %s", planned.task.failure.job_name, exc)
        result = FixResult(kind=ResultKind.REFUSED, summary=str(exc), task=planned.task)
        print(json.dumps(reporter(gh, planned, result), indent=2))
        return {"mode": "done", "action": ResultKind.REFUSED.value}
    except Exception as exc:  # noqa: BLE001 - a planned request always gets a reported result
        logger.exception("Planning the fix failed")
        # The publish job does not run without a plan: report here, so the
        # front door records the failed attempt instead of saying nothing.
        result = FixResult(
            kind=ResultKind.FAILED, summary=f"The fix attempt failed while planning: {exc}", task=planned.task,
        )
        print(json.dumps(reporter(gh, planned, result), indent=2))
        return {"mode": "done", "action": ResultKind.FAILED.value}


def _plan_job(gh: Any, artifact_client: Any, planned: FixPlan, out: Path) -> dict[str, str]:
    """Save ``planned`` with its job log, and how its fix runs: in the failed job, or not."""
    if planned.task.revision is not None:
        # No job failed: the pull request's fix is revised on the bot's runner.
        return {"mode": "local", "push_repo": pushed_to_fork(planned.task)}
    failure = planned.task.failure
    # A labelled issue has no failed job: its evidence is made in the fix job.
    job_log = "" if planned.task.request is not None else str(
        artifact_client.download_job_log(failure.repo_full_name, failure.job_id) or ""
    )
    fix_plan = replace(planned, job_log=job_log)
    target = fix_plan.task.target
    # A fix that becomes a pull request of its own, into the default branch for a sweep or into the
    # branch that failed: one already open may be that fix. A labelled issue has its own lookup.
    if fix_plan.task.request is None and (target.upstream_branch or target.kind is TargetKind.DRAFT_PR):
        # Read from the log, as the engine reads them: the fix job has no GitHub token.
        open_fixes = upstream.find_open_fixes(gh, fix_plan.task, failed_tests(fix_plan.task, job_log))
        fix_plan = replace(fix_plan, task=replace(fix_plan.task, open_fixes=open_fixes))
    if fix_plan.task.request is None and job_log:
        # What the workflow's earlier runs show of the job and its failing tests: the fix job cannot look them up.
        history = find_ci_history(gh, artifact_client, failure, failed_tests(fix_plan.task, job_log))
        fix_plan = replace(fix_plan, task=replace(fix_plan.task, ci_history=history))
    save(out / PLAN_FILE, fix_plan)
    return {
        **_job_outputs(gh, fix_plan.task, out),
        # Publish asks for workflows:write only when the push may change .github/.
        "ci_changes": "true" if allows_ci_changes(fix_plan.task) else "",
        # A sweep's fix may be made for the default branch too (plan_upstream).
        "upstream": "true" if fix_plan.task.target.upstream_branch else "",
        # The fork the push goes to, when it is one: publish mints that fork's token, and for no other run.
        "push_repo": pushed_to_fork(fix_plan.task),
    }


def pushed_to_fork(task: FixTask) -> str:
    """The fork ``task``'s branch is pushed to, or "" when the push goes to the repository the change is for."""
    target = task.target
    base = target.base_repo_full_name or task.failure.repo_full_name
    return target.repo_full_name if target.repo_full_name != base else ""


def _job_outputs(gh: Any, task: FixTask, out: Path) -> dict[str, str]:
    """Where ``task``'s fix runs: its job, saved in ``out`` with its setup, or the bot's runner."""
    spec = job_for(gh, task)
    if spec is None:
        return {"mode": "local"}
    save(out / JOB_FILE, spec)
    (out / SETUP_FILE).write_text(setup_script(spec), encoding="utf-8")
    checkout = spec.checkout
    return {
        "mode": "job",
        "job": spec.name,
        "runs_on": spec.runs_on,
        "container": spec.container,
        "timeout_minutes": str(spec.timeout_minutes),
        # The repository the change is for, not the fork its branch may be pushed to.
        "use_repo": task.target.base_repo_full_name or task.target.repo_full_name,
        "use_git_ref": checked_out(task),
        "extra_repository": checkout.repository if checkout else "",
        "extra_ref": checkout.ref if checkout else "",
        "extra_path": checkout.path if checkout else "",
    }


def plan_upstream(gh: Any, plan_dir: Path, outcome_dir: Path, out: Path, result_dir: Path) -> dict[str, str]:
    """Plan making a sweep's fix for the default branch in that branch's own job, or pass its outcome on.

    The fix is the bot's own patch, run on the release branch, for a test the
    default branch has too. The default branch's job is the one named like
    the failed job, in the same workflow file at the branch's tip: its setup
    installs and builds what the branch needs, and it runs the test the way
    the branch's CI does. Then ``out`` holds that job's plan, the release
    branch's fix (``RELEASE_FILE``) and the branch's tip (``SHA_FILE``), and
    ``mode`` is ``job``, or ``local`` when the job cannot host a fix, which
    is then made on the bot's runner. Otherwise the outcome for publish, the
    release branch's as it is, is in ``result_dir``. A refusal that says the
    fix is a product change (``FixCandidate.needs_upstream``) is planned the
    same way: only the default branch takes such a change. A fix whose test
    already has a pull request into the default branch is not made there
    again: the outcome in ``result_dir`` says what becomes of it
    (:func:`scripts.agent_fix.upstream.settled`).
    """
    fix_plan = load(plan_dir / PLAN_FILE, FixPlan)
    source = outcome_dir / OUTCOME_FILE
    if not source.is_file():
        # Publish reports a fix job that ended without a result.
        return {"mode": ""}
    result_dir.mkdir(parents=True, exist_ok=True)
    try:
        outcome = load(source, FixOutcome)
    except (OSError, ValueError, TypeError, KeyError):
        # Publish reports it as unreadable.
        shutil.copyfile(source, result_dir / OUTCOME_FILE)
        return {"mode": ""}
    candidate, task = outcome.candidate, fix_plan.task
    branch = task.target.upstream_branch
    tests = (*failed_tests(task, fix_plan.job_log), *candidate.failing_tests) if candidate else ()
    # The bot's own patch, or its refusal because the fix is a product change, which only the default branch takes.
    own = candidate is not None and (
        candidate.action is CandidateAction.PATCH and not candidate.adapts and not candidate.not_run
        # Not one that an open pull request already fixes. One made after a review turned an earlier
        # diagnosis down goes on too: the default branch's attempt is diagnosed and reviewed on its own.
        or candidate.action is CandidateAction.REFUSE and bool(candidate.needs_upstream)
        and not candidate.open_fix
    )
    if not (candidate and branch and tests and own):
        save(result_dir / OUTCOME_FILE, outcome)
        return {"mode": ""}
    repo = gh.get_repo(task.failure.repo_full_name)
    sha = repo.get_branch(branch).commit.sha
    # A Google Test basename or a name without a file needs the checkout.
    paths = dict.fromkeys(test.file for test in tests)
    if all("/" in path and not _has_file(repo, path, sha) for path in paths):
        logger.info("%s does not have the failing test: the fix is %s's own", branch, task.failure.base_branch)
        save(result_dir / OUTCOME_FILE, outcome)
        return {"mode": ""}
    settled = upstream.settled(gh, task, candidate, tests)
    if settled is not None:
        # Its test has a pull request into the branch already: what becomes of the fix is known without making it there.
        logger.info("%s already has a pull request for the failing test: no fix is made there", branch)
        save(result_dir / OUTCOME_FILE, replace(outcome, candidate=settled))
        return {"mode": ""}
    outputs = _job_outputs(gh, upstream_task(task, sha), out)
    save(out / PLAN_FILE, fix_plan)
    save(out / RELEASE_FILE, candidate)
    (out / SHA_FILE).write_text(sha, encoding="utf-8")
    return outputs


def _has_file(repo: Any, path: str, sha: str) -> bool:
    try:
        repo.get_contents(path, ref=sha)
    except GithubException as exc:
        if exc.status == 404:
            return False
        raise
    return True


def checked_out(task: FixTask) -> str:
    """The commit the fix is prepared on: the target's current head, else the failed one."""
    return task.target.expected_sha or task.failure.head_sha


def job_for(gh: Any, task: FixTask) -> JobSpec | None:
    """The failed job, from its workflow file at the checked-out commit, or None when it cannot host the fix.

    The setup replays in that tree, so it is that tree's workflow: a detector
    issue's fix is prepared on the branch tip, not the older commit the
    scheduled run tested. A run of every release branch is the exception: its
    jobs are the default branch's, which a release branch's own workflow may
    not have (``Failure.workflow_sha``). A suggestion is never run, so it
    needs no job. Nor does the head of a pull request the bot opened for a
    labelled issue: a job's setup and build run as the workflow user, and
    that tree holds a change nobody has reviewed yet, made from an issue
    anyone can write. It is built on the bot's runner, by the isolated
    account alone.
    """
    failure = task.failure
    workflow = failure.source.value if failure.source else failure.workflow
    if task.target.kind is TargetKind.SUGGEST or not workflow:
        return None
    if task.target.kind is TargetKind.UPDATE_PR and labelled.is_change_branch(task.target.branch):
        return None
    if failure.scheduled or not failure.pr_number:
        ref = f"refs/heads/{failure.base_branch}"
    else:
        ref = f"refs/pull/{failure.pr_number}/merge"
    try:
        sha = checked_out(task)
        source = workflow_source(gh, failure.repo_full_name, workflow, failure.workflow_sha or sha)
        # NothingToFix is not caught: the bot's runner cannot fix it either (plan refuses it).
        return resolve(source, failure.job_name, scheduled=failure.scheduled,
                       repository=failure.repo_full_name, sha=sha, ref=ref, failed_step=failure.failed_step)
    except (Unsupported, GithubException) as exc:
        logger.info("%s cannot host the fix, which is prepared on the bot's runner: %s", failure.job_name, exc)
        return None


def _referred(task: FixTask) -> frozenset[int]:
    """The issues and pull requests a CI fix's ``task`` is about: its own, and each ``#N`` its reviewers wrote.

    What a reviewer whose word the bot takes wrote with a hash sign is a
    reference the answer may repeat. Nothing else of the pull request is
    read, nor the job's log: their numbers may count things.
    """
    asked = "\n".join(
        comment.body for thread in (task.revision.threads if task.revision is not None else ())
        for comment in thread.comments if comment.authorized
    )
    return frozenset({
        *(int(number) for number in re.findall(r"#(\d+)", asked)),
        task.failure.pr_number, task.failure.issue_number, *(found.number for found in task.open_fixes),
    })


def fix(plan_dir: Path, out: Path, *, repo_dir: str = "") -> FixOutcome:
    """Prepare the planned fix, in the failed job's checkout ``repo_dir`` or a clone.

    In the job, it is built and tested with the job's own commands.
    """
    fix_plan = load(plan_dir / PLAN_FILE, FixPlan)
    spent = spent_usd()
    # What a job that is stopped mid-fix leaves behind: an attempt that started.
    save(out / OUTCOME_FILE, FixOutcome(error="the fix job stopped before the fix finished", started=True))
    try:
        # The job's commands are for its own checkout: a fix the bot's runner took over from it has none.
        job = load(plan_dir / JOB_FILE, JobSpec).commands if repo_dir and (plan_dir / JOB_FILE).exists() else None
        if (plan_dir / RELEASE_FILE).exists():
            release = load(plan_dir / RELEASE_FILE, FixCandidate)
            sha = (plan_dir / SHA_FILE).read_text(encoding="utf-8").strip()
            candidate = prepare_upstream(fix_plan.task, fix_plan.job_log, release, sha=sha, repo_dir=repo_dir, job=job)
        elif fix_plan.task.revision is not None:
            # A labelled issue's pull request is revised with what its change had to pass besides.
            revised = prepare_review if fix_plan.task.request is not None else prepare_revision
            candidate = revised(fix_plan.task, repo_dir=repo_dir)
        elif fix_plan.task.request is not None:
            candidate = prepare_change(fix_plan.task, repo_dir=repo_dir, job=job)
        else:
            own = labelled.is_change_branch(fix_plan.task.target.branch)
            candidate = (prepare_own_fix if own else prepare_fix)(fix_plan.task, fix_plan.job_log, repo_dir=repo_dir, job=job)
        if fix_plan.task.request is not None and fix_plan.task.request.promoted:
            # The issue's ``#12`` is a private report: what the agent wrote about it must not link issue 12.
            candidate = labelled.unlinked_candidate(candidate)
        if fix_plan.task.request is None:
            # "Node #1" in a job's log is the first node: published as the agent repeats it, it would link issue 1.
            referred = _referred(fix_plan.task)
            candidate = labelled.unlinked_candidate(candidate, lambda text: counts_unlinked(text, referred))
        # An issue or a log may point to Redis's sources, and the agent repeats what it read: nothing it wrote does.
        candidate = labelled.unlinked_candidate(candidate, without_redis_sources)
        outcome = FixOutcome(candidate=candidate, started=True)
    except UnexpectedCrash as exc:
        # Ended by a rule, not failed: publish answers the request, and says no more than this.
        logger.info("Agent-fix ended: %s", exc)
        outcome = FixOutcome(error=str(exc), started=True, ended=True)
    except Exception as exc:  # noqa: BLE001 - the publish job reports every outcome
        logger.exception("Agent-fix failed")
        outcome = FixOutcome(error=str(exc) or type(exc).__name__, started=True)
    # What the sessions cost goes with every outcome, a refusal's and an ended attempt's too: the number is the
    # run's, not the change's, and says nothing about the issue.
    outcome = replace(outcome, cost_usd=round(spent_usd() - spent, 4))
    logger.info("Agent-fix sessions cost $%.2f", outcome.cost_usd)
    save(out / OUTCOME_FILE, outcome)
    return outcome


def publish_and_report(
    gh: Any,
    plan_dir: Path,
    outcome_dir: Path,
    *,
    git_env: dict[str, str],
    run_url: str,
) -> dict[str, Any]:
    """Publish the fix job's candidate, or the reason there is none, and report it."""
    fix_plan = load(plan_dir / PLAN_FILE, FixPlan)
    try:
        outcome = load(outcome_dir / OUTCOME_FILE, FixOutcome)
    except FileNotFoundError:
        outcome = FixOutcome(error=f"the fix job ended without a result (see {run_url})")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        outcome = FixOutcome(error=f"the fix job's result could not be read ({exc}; see {run_url})", started=True)
    reporter = _FRONT_DOORS[fix_plan.front_door][1]
    if outcome.candidate is None and outcome.ended:
        result = FixResult(kind=ResultKind.ENDED, summary="The attempt ended without a result.", task=fix_plan.task)
    elif outcome.candidate is None:
        if not outcome.started:
            # The workflow uploads the plan again, for the runs that count this one's attempts.
            save(plan_dir / PLAN_FILE, replace(fix_plan, never_started=True))
            _write_outputs({"never_started": "true"})
        result = FixResult(
            kind=ResultKind.FAILED, summary=f"The agent-fix attempt failed: {outcome.error}", task=fix_plan.task,
        )
    else:
        try:
            result = _published(gh, fix_plan, outcome.candidate, git_env=git_env)
        except Exception as exc:  # noqa: BLE001 - every request gets a reported result
            logger.exception("Agent-fix publication failed")
            result = FixResult(kind=ResultKind.FAILED, summary=f"The agent-fix attempt failed: {exc}",
                               task=fix_plan.task, candidate=outcome.candidate)
    record = reporter(gh, fix_plan, result)
    # The run's cost rides on its record, whatever the front door: the trials tallied it by hand from the logs.
    # Absent when no session reported one, as for a fix job that died before its first.
    return {**record, "cost_usd": outcome.cost_usd} if outcome.cost_usd else record


def _published(gh: Any, fix_plan: FixPlan, candidate: FixCandidate, *, git_env: dict[str, str]) -> FixResult:
    """Publish ``candidate`` as its target says, after what only its front door can recheck."""
    # A pull request the bot looks after is rechecked for a committer taking it over right before the push, with
    # the clone, the apply and the commit done: a review that lands during those is seen too. So is the issue of
    # one the bot revises unasked.
    recheck: Callable[[], str] | None = None
    if fix_plan.front_door is FrontDoor.UPKEEP:
        recheck = partial(upkeep.taken_over_since, gh, fix_plan)
    elif fix_plan.front_door is FrontDoor.REVIEW and fix_plan.task.request is not None:
        recheck = partial(review.unvouched_since, gh, fix_plan)
    return publish_candidate(gh, fix_plan.task, candidate, git_env=git_env, pre_push_check=recheck)


def load_prior_plans(
    artifact_client: ArtifactClient,
    repo_full_name: str,
    artifact_name: str,
    *,
    current_run_id: int,
) -> tuple[FixPlan, ...]:
    """Load recent plans for one reusable-workflow key from agent artifacts."""
    plans: list[FixPlan] = []
    artifacts = artifact_client.list_named_artifacts(
        repo_full_name,
        artifact_name,
        max_artifacts=_PRIOR_PLAN_ARTIFACTS,
    )
    for artifact in artifacts:
        if artifact.expired or artifact.run_id == current_run_id:
            continue
        try:
            files = artifact_client.download_artifact(
                repo_full_name,
                artifact.artifact_id,
            )
            payload = next(
                data
                for path, data in files.items()
                if Path(path).name == PLAN_FILE
            )
            plans.append(decode(FixPlan, json.loads(payload)))
        except (StopIteration, UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
            logger.warning(
                "Ignoring unreadable prior plan artifact %s: %s",
                artifact.artifact_id,
                exc,
            )
    return tuple(plans)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan_ = commands.add_parser("plan", help="validate a request and plan its fix")
    plan_.add_argument("--front-door", required=True, choices=[door.value for door in FrontDoor])
    plan_.add_argument("--request", required=True, help="the front door's request, as JSON")
    plan_.add_argument("--out", required=True, type=Path)
    plan_.add_argument("--key", default="", help="this fix's workflow artifact key")
    upstream_ = commands.add_parser(
        "plan-upstream", help="plan making a sweep's fix for the default branch, in that branch's own job",
    )
    upstream_.add_argument("--plan", required=True, type=Path)
    upstream_.add_argument("--outcome", required=True, type=Path, help="the release branch's fix job's result")
    upstream_.add_argument("--out", required=True, type=Path)
    upstream_.add_argument("--result", required=True, type=Path, help="where the outcome for publish goes, if no job")
    fix_ = commands.add_parser("fix", help="prepare the planned fix; needs no GitHub token")
    fix_.add_argument("--plan", required=True, type=Path)
    fix_.add_argument("--out", required=True, type=Path)
    fix_.add_argument("--repo-dir", default="", help="the failed job's own checkout, if it hosts the fix")
    publish_ = commands.add_parser("publish", help="publish the fix and report it")
    publish_.add_argument("--plan", required=True, type=Path)
    publish_.add_argument("--outcome", required=True, type=Path)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "fix":
        outcome = fix(args.plan, args.out, repo_dir=args.repo_dir)
        # An attempt the engine ended is no failure: its outcome is saved, and publish answers the request.
        return 0 if outcome.candidate is not None or outcome.ended else 1

    token = os.environ.get("TARGET_TOKEN", "")
    if not token:
        parser.error("TARGET_TOKEN is required")
    gh = Github(auth=Auth.Token(token))
    bot_login = APP_BOT_LOGIN
    if args.command == "plan":
        try:
            request = json.loads(args.request)
        except ValueError:
            parser.error("--request must be JSON")
        if not isinstance(request, dict):
            parser.error("--request must be a JSON object")
        prior_plans: tuple[FixPlan, ...] = ()
        agent_token = os.environ.get("AGENT_TOKEN", "")
        agent_repo = os.environ.get("GITHUB_REPOSITORY", "")
        if FrontDoor(args.front_door) is FrontDoor.LABEL and not request.get("dispatched") and agent_token and agent_repo:
            # A run started by hand keeps to the dispatcher's bound too, the detector queue's runs counted with
            # the labelled queue's. The label stays on, for the dispatcher.
            agent = Github(auth=Auth.Token(agent_token)).get_repo(agent_repo)
            held = issue_dispatch.deferral(
                agent.get_workflow(issue_dispatch.LABELLED_WORKFLOW), agent.get_workflow(issue_dispatch.WORKFLOW),
                max_runs=issue_dispatch.MAX_RUNS, run_id=int(os.environ.get("GITHUB_RUN_ID", "0") or 0),
            )
            if held:
                logger.info("Issue #%s is left to the dispatcher, with its label: %s", request.get("issue"), held)
                _write_outputs({"mode": "done", "action": "skipped"})
                return 0
        if (
            FrontDoor(args.front_door) in _COUNTS_ATTEMPTS
            and args.key
            and agent_token
            and agent_repo
        ):
            agent_gh = Github(auth=Auth.Token(agent_token))
            prior_plans = load_prior_plans(
                ArtifactClient(agent_gh, token=agent_token),
                agent_repo,
                f"agent-fix-plan-{args.key}",
                current_run_id=int(os.environ.get("GITHUB_RUN_ID", "0") or 0),
            )
        outputs = plan(
            gh, ArtifactClient(gh, token=token), FrontDoor(args.front_door), request,
            bot_login=bot_login, out=args.out, prior_plans=prior_plans,
        )
        _write_outputs(outputs)
        action = outputs.get("action", "")
        return 1 if action == ResultKind.FAILED.value else 0
    if args.command == "plan-upstream":
        _write_outputs(plan_upstream(gh, args.plan, args.outcome, args.out, args.result))
        return 0

    run_url = comment.run_url()
    # A labelled issue's branch may live in the bot's own fork, which has a token of its own.
    push_token = os.environ.get("PUSH_TOKEN", "")
    if push_token and load(args.plan / PLAN_FILE, FixPlan).task.target.repo_full_name != push_repo():
        push_token = ""
    with GitAuth(push_token or token, prefix="agent-fix-git-askpass-") as auth:
        result = publish_and_report(
            gh, args.plan, args.outcome, git_env=auth.env(), run_url=run_url,
        )
    print(json.dumps(result, indent=2))
    write_summary(result)
    return 1 if result.get("action") == ResultKind.FAILED.value else 0


def write_summary(result: dict[str, Any]) -> None:
    """One line on the run's page: what the fix did, so a refusal does not read as a fix."""
    path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if not path:
        return
    action = str(result.get("action") or "unknown")
    summary = " ".join(str(result.get("summary") or "").split())[:500]
    published = action in {kind.value for kind in ResultKind if kind.successful}
    lines = [f"### Agent fix: **{action}**{' (a fix was published)' if published else ' (no fix published)'}", ""]
    if summary:
        lines += [summary, ""]
    cost = result.get("cost_usd")
    if isinstance(cost, (int, float)) and cost > 0:
        lines += [f"The agent sessions cost ${cost:.2f}.", ""]
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _write_outputs(outputs: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        print(json.dumps(outputs, indent=2))
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


if __name__ == "__main__":
    raise SystemExit(main())
