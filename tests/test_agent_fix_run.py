"""One fix as three jobs, whichever front door asked for it."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from github import GithubException

from scripts.agent_fix import run
from scripts.agent_fix.change import UnexpectedCrash
from scripts.agent_fix.ci_job import JOB_MINUTES, JobCommands, JobSpec, setup_script
from scripts.agent_fix.comment import render_result
from scripts.agent_fix.models import (
    CandidateAction,
    FailedTest,
    Failure,
    FixCandidate,
    FixOutcome,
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
from scripts.agent_fix.state import encode, load, save
from scripts.common.valkey_ci import Source
from scripts.common.workflow_artifacts import WorkflowArtifact

_BOT = "valkeyrie-ops[bot]"
_HEAD = "b" * 40
_CANDIDATE = FixCandidate(action=CandidateAction.PATCH, patch="diff", changed_paths=("src/a.c",))


def _pr_plan(job_name="test-ubuntu-latest") -> FixPlan:
    """A PR command's plan: the PR's CI run, on a bot-owned branch into unstable."""
    task = FixTask(
        Failure(repo_full_name="valkey-io/valkey", run_id=100, head_sha=_HEAD, job_id=22, job_name=job_name,
                base_branch="unstable", pr_number=42, workflow="ci"),
        FixTarget(kind=TargetKind.UPDATE_PR, repo_full_name="valkey-io/valkey", branch="agent/fix/x",
                  expected_sha=_HEAD),
        FixPolicy.GENERAL,
    )
    return FixPlan(front_door=FrontDoor.PR, task=task, comment_id=7)


@pytest.fixture
def front_door(monkeypatch):
    """The PR front door, its planner, publisher and reporter replaced by records."""
    seen = SimpleNamespace(planned=None, reported=[], published=[])

    def planner(_gh, _artifacts, request, *, bot_login):
        return seen.planned

    def reporter(_gh, plan, result):
        seen.reported.append(result)
        return {"action": result.kind.value}

    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.PR, (planner, reporter))
    return seen


_WORKFLOWS = Path(__file__).parent / "fixtures" / "valkey_workflows"


@pytest.fixture
def workflows(monkeypatch):
    """Valkey's workflow files, as the plan reads them at the failed commit."""
    read = []

    def workflow_source(_gh, repository, workflow, ref):
        read.append((repository, workflow, ref))
        return (_WORKFLOWS / f"{workflow}.yml").read_text(encoding="utf-8")

    monkeypatch.setattr(run, "workflow_source", workflow_source)
    return read


def _plan(tmp_path, planned):
    artifacts = SimpleNamespace(download_job_log=lambda _repo, _job: "[err]: TTL expiration in tests/integration/rdb.tcl")
    return run.plan(MagicMock(), artifacts, FrontDoor.PR, {}, bot_login=_BOT, out=tmp_path)


def test_a_failure_its_job_can_host_is_fixed_in_that_job(front_door, workflows, tmp_path):
    front_door.planned = _pr_plan()

    outputs = _plan(tmp_path, front_door.planned)

    assert outputs == {
        "mode": "job", "job": "test-ubuntu-latest", "runs_on": "ubuntu-latest", "container": "",
        "timeout_minutes": str(JOB_MINUTES), "use_repo": "valkey-io/valkey", "use_git_ref": _HEAD,
        "extra_repository": "ianlancetaylor/libbacktrace", "extra_ref": "b9e40069c0b47a722286b94eb5231f7f05c08713",
        "extra_path": "libbacktrace", "ci_changes": "", "upstream": "", "push_repo": "",
    }
    # The PR's run used the workflow at its head.
    assert workflows == [("valkey-io/valkey", "ci", _HEAD)]
    # Everything the later jobs need survives the handoff, the job log included.
    assert load(tmp_path / run.PLAN_FILE, FixPlan) == replace(
        front_door.planned, job_log="[err]: TTL expiration in tests/integration/rdb.tcl",
    )
    spec = load(tmp_path / run.JOB_FILE, JobSpec)
    assert spec.commands.runtest == "./runtest --verbose --tags -slow --dump-logs"
    assert (tmp_path / run.SETUP_FILE).read_text(encoding="utf-8") == setup_script(spec)


def test_a_scheduled_failure_is_resolved_from_its_scheduled_workflow(front_door, workflows, tmp_path):
    plan = _pr_plan("test-sanitizer-address (clang)")
    failure = replace(plan.task.failure, source=Source.DAILY, pr_number=0, workflow="")
    front_door.planned = replace(plan, task=replace(plan.task, failure=failure))

    assert _plan(tmp_path, front_door.planned)["job"] == "test-sanitizer-address (clang)"
    assert workflows == [("valkey-io/valkey", "daily", _HEAD)]
    assert load(tmp_path / run.JOB_FILE, JobSpec).env == {"CC": "clang"}


def test_a_release_branchs_weekly_job_is_resolved_from_the_workflow_that_ran_it(front_door, workflows, tmp_path):
    """Weekly runs the default branch's daily.yml on each release branch: 8.0's own has no test-ubuntu-tls-io-threads."""
    plan = _pr_plan("test-sanitizer-address (clang)")
    failure = replace(plan.task.failure, source=Source.DAILY, workflow="weekly", workflow_sha="f" * 40)
    front_door.planned = replace(plan, task=replace(plan.task, failure=failure))

    outputs = _plan(tmp_path, front_door.planned)

    assert workflows == [("valkey-io/valkey", "daily", "f" * 40)]
    # The fix is still prepared on the commit it is pushed to.
    assert outputs["job"] == "test-sanitizer-address (clang)" and outputs["use_git_ref"] == _HEAD


def test_an_issue_fix_replays_the_job_from_the_tip_it_checks_out(front_door, workflows, tmp_path):
    """The scheduled run tested an older commit; its setup must match the tree it runs in."""
    tip = "c" * 40
    plan = _pr_plan("test-sanitizer-address (clang)")
    failure = replace(plan.task.failure, source=Source.DAILY, pr_number=0, workflow="")
    target = replace(plan.task.target, kind=TargetKind.DRAFT_PR, expected_sha=tip)
    front_door.planned = replace(plan, task=replace(plan.task, failure=failure, target=target))

    outputs = _plan(tmp_path, front_door.planned)

    assert outputs["use_git_ref"] == tip
    assert workflows == [("valkey-io/valkey", "daily", tip)]


def test_a_failure_its_job_cannot_host_is_fixed_on_the_bots_runner(front_door, workflows, tmp_path):
    front_door.planned = _pr_plan("test-no-workflow-has-this-job")

    assert _plan(tmp_path, front_door.planned) == {"mode": "local", "ci_changes": "", "upstream": "", "push_repo": ""}
    assert (tmp_path / run.PLAN_FILE).exists()
    assert not (tmp_path / run.JOB_FILE).exists()


def test_a_job_that_failed_in_its_build_is_fixed_in_that_job_from_make(front_door, workflows, tmp_path):
    """A step of the setup failed before any test: the replay tolerates it, and the fix has to make it pass."""
    plan = _pr_plan("test-ubuntu-jemalloc")
    failure = replace(plan.task.failure, source=Source.DAILY, workflow="weekly", workflow_sha="f" * 40,
                      failed_step="make")
    front_door.planned = replace(plan, task=replace(plan.task, failure=failure))

    outputs = _plan(tmp_path, front_door.planned)

    assert outputs["mode"] == "job" and front_door.reported == []
    spec = load(tmp_path / run.JOB_FILE, JobSpec)
    assert spec.commands.failed_step == "make"
    assert spec.commands.build == (
        "make all-with-unit-tests SERVER_CFLAGS='-Werror' USE_LIBBACKTRACE=yes"  # testprep's own line is an install
    )
    assert "agent_fix_failed_step='make'" in (tmp_path / run.SETUP_FILE).read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(("failed_step", "why"), [
    ("Install libbacktrace", "which runs an action, not the repository's code; there is nothing for a fix to change"),
    ("Install gtest", "which sets the runner up before the build, not the repository's code; "
                      "there is nothing for a fix to change"),
    ("testprep", "which only installs packages; there is nothing in the repository for a fix to change"),
])
def test_a_job_that_failed_in_a_step_with_nothing_to_fix_is_refused_at_the_plan(
    front_door, workflows, tmp_path, failed_step, why,
):
    plan = _pr_plan("test-ubuntu-jemalloc")
    failure = replace(plan.task.failure, source=Source.DAILY, workflow="weekly", workflow_sha="f" * 40,
                      failed_step=failed_step)
    front_door.planned = replace(plan, task=replace(plan.task, failure=failure))

    outputs = _plan(tmp_path, front_door.planned)

    # Reported through the front door, like a fix the engine declines: its comment retires the job.
    assert outputs == {"mode": "done", "action": "refused"}
    (result,) = front_door.reported
    assert result.kind is ResultKind.REFUSED and result.task == front_door.planned.task
    assert render_result(result) == (
        "No fix for `test-ubuntu-jemalloc` ([run](https://github.com/valkey-io/valkey/actions/runs/100)). "
        f"The job failed in its step `{failed_step}`, {why}."
    )
    # Nothing for a fix job to run; the plan stays as the attempt's record.
    assert not (tmp_path / run.JOB_FILE).exists() and not (tmp_path / run.SETUP_FILE).exists()
    assert (tmp_path / run.PLAN_FILE).exists()


def test_a_job_that_failed_in_its_build_or_tests_is_fixed_as_before(front_door, workflows, tmp_path):
    for failed_step, replayed in (("make", "make"), ("test", "")):
        plan = _pr_plan("test-ubuntu-jemalloc")
        failure = replace(plan.task.failure, source=Source.DAILY, workflow="weekly", workflow_sha="f" * 40,
                          failed_step=failed_step)
        front_door.planned = replace(plan, task=replace(plan.task, failure=failure))

        assert _plan(tmp_path, front_door.planned)["mode"] == "job"
        assert front_door.reported == []
        assert load(tmp_path / run.JOB_FILE, JobSpec).commands.failed_step == replayed


def test_a_workflow_that_cannot_be_read_falls_back_to_the_bots_runner(front_door, monkeypatch, tmp_path):
    front_door.planned = _pr_plan()

    def unreadable(*_args):
        raise GithubException(404, "Not Found", None)

    monkeypatch.setattr(run, "workflow_source", unreadable)

    assert _plan(tmp_path, front_door.planned) == {"mode": "local", "ci_changes": "", "upstream": "", "push_repo": ""}


@pytest.mark.parametrize(("branch", "policy", "kind", "expected"), [
    ("agent/backport/sweep/9.0", FixPolicy.BACKPORT, TargetKind.UPDATE_PR, "true"),
    ("agent/fix/x", FixPolicy.GENERAL, TargetKind.UPDATE_PR, ""),
    ("agent/backport/sweep/9.0", FixPolicy.GENERAL, TargetKind.UPDATE_PR, ""),
    ("agent/backport/sweep/9.0", FixPolicy.BACKPORT, TargetKind.SUGGEST, ""),
])
def test_only_a_bot_owned_backport_branch_asks_publish_for_workflows(
    front_door, workflows, tmp_path, branch, policy, kind, expected,
):
    plan = _pr_plan()
    target = replace(plan.task.target, branch=branch, kind=kind)
    front_door.planned = replace(plan, task=replace(plan.task, target=target, policy=policy))

    assert _plan(tmp_path, front_door.planned)["ci_changes"] == expected


def test_a_suggestion_is_never_run_in_a_job(front_door, workflows, tmp_path):
    plan = _pr_plan()
    front_door.planned = replace(plan, task=replace(plan.task, target=replace(plan.task.target,
                                                                             kind=TargetKind.SUGGEST)))

    assert _plan(tmp_path, front_door.planned) == {"mode": "local", "ci_changes": "", "upstream": "", "push_repo": ""}
    assert workflows == []


_UNSTABLE = "e" * 40
_SHARD_TEST = FailedTest("Replica keeps its shard_id", "tests/unit/cluster/reset.tcl")


def _sweep_plan(job_name="test-sanitizer-address (clang)") -> FixPlan:
    """A sweep PR's failure on 8.0, whose fix may be made for unstable too."""
    task = FixTask(
        Failure(repo_full_name="valkey-io/valkey", run_id=100, head_sha=_HEAD, job_id=22, job_name=job_name,
                base_branch="8.0", pr_number=5077, source=Source.DAILY, workflow="daily", workflow_sha="f" * 40),
        FixTarget(kind=TargetKind.UPDATE_PR, repo_full_name="valkey-io/valkey", base_repo_full_name="valkey-io/valkey",
                  branch="agent/backport/sweep/8.0", expected_sha=_HEAD, fix_branch="agent/backport/ci-sweep/8.0",
                  upstream_branch="unstable"),
        FixPolicy.BACKPORT,
    )
    return FixPlan(front_door=FrontDoor.FOLLOW_UP, task=task, job_log="the log")


_RELEASE_FIX = FixCandidate(
    action=CandidateAction.PATCH, patch="diff", changed_paths=(_SHARD_TEST.file,), failing_tests=(_SHARD_TEST,),
)


def test_a_fix_that_opens_its_own_pull_request_is_shown_the_ones_already_open(front_door, workflows, tmp_path, monkeypatch):
    """Only a sweep's fix was: a detector issue's fix opened a second pull request for a defect that had one."""
    from scripts.agent_fix.models import OpenFix

    asked = []
    monkeypatch.setattr(run.upstream, "find_open_fixes", lambda _gh, task, tests: asked.append(task) or (
        OpenFix(number=11, title="Fix it"),
    ))
    pr = _pr_plan()
    draft = replace(pr, task=replace(pr.task, target=replace(pr.task.target, kind=TargetKind.DRAFT_PR)))

    for planned, shown in ((_sweep_plan("test-ubuntu-latest"), True), (draft, True), (pr, False)):
        front_door.planned = planned
        _plan(tmp_path, planned)
        saved = load(tmp_path / run.PLAN_FILE, FixPlan)
        assert [fix.number for fix in saved.task.open_fixes] == ([11] if shown else []), planned.task.target


def test_a_failed_jobs_record_in_ci_goes_to_the_fix_job_with_its_plan(front_door, workflows, tmp_path, monkeypatch):
    """The fix job has no GitHub token: what the workflow's earlier runs show is looked up here or not at all."""
    from scripts.agent_fix.models import CiHistory, CiRun

    history = CiHistory(
        workflow="ci", event="pull_request", branch="agent/fix/x", job="test-ubuntu-latest", caller="", tests=(),
        runs=(CiRun(run_id=100, created="2026-03-01 00:10", sha=_HEAD, job="failure"),),
    )
    asked = []
    monkeypatch.setattr(
        run, "find_ci_history", lambda _gh, _artifacts, failure, tests: asked.append((failure, tests)) or history,
    )
    front_door.planned = _pr_plan()

    _plan(tmp_path, front_door.planned)

    assert load(tmp_path / run.PLAN_FILE, FixPlan).task.ci_history == history
    # Of the failed job, and of the tests its log shows failing, as the engine reads them.
    assert asked == [(front_door.planned.task.failure, (FailedTest("TTL expiration", "tests/integration/rdb.tcl"),))]

    # A labelled issue and a revision have no failed job to look up.
    monkeypatch.setattr(run, "find_ci_history", lambda *_args: pytest.fail("no job failed"))
    for door, planned in ((FrontDoor.LABEL, _label_plan()), (FrontDoor.REVIEW, _review_plan())):
        monkeypatch.setitem(run._FRONT_DOORS, door, (lambda *_a, planned=planned, **_k: planned, MagicMock()))
        run.plan(MagicMock(), SimpleNamespace(download_job_log=lambda *_a: ""), door, {}, bot_login=_BOT, out=tmp_path)
        assert load(tmp_path / run.PLAN_FILE, FixPlan).task.ci_history is None


def test_a_sweeps_fix_is_planned_for_unstable_after_its_own(front_door, workflows, tmp_path):
    front_door.planned = _sweep_plan()

    assert _plan(tmp_path, front_door.planned)["upstream"] == "true"


def _unstable_repo(*, files=(_SHARD_TEST.file,)):
    repo = MagicMock()
    repo.get_branch.return_value.commit.sha = _UNSTABLE

    def get_contents(path, ref):
        assert ref == _UNSTABLE
        if path not in files:
            raise GithubException(404, "Not Found", None)

    repo.get_contents.side_effect = get_contents
    gh = MagicMock()
    gh.get_repo.return_value = repo
    return gh


def _plan_upstream(tmp_path, gh, candidate=_RELEASE_FIX, plan=None):
    save(tmp_path / "plan" / run.PLAN_FILE, plan or _sweep_plan())
    save(tmp_path / "fix" / run.OUTCOME_FILE, FixOutcome(candidate=candidate, started=True))
    return run.plan_upstream(gh, tmp_path / "plan", tmp_path / "fix", tmp_path / "out", tmp_path / "result")


def test_a_sweeps_fix_is_made_for_unstable_in_unstables_own_job(workflows, tmp_path):
    outputs = _plan_upstream(tmp_path, _unstable_repo())

    assert outputs["mode"] == "job" and outputs["job"] == "test-sanitizer-address (clang)"
    assert outputs["use_git_ref"] == _UNSTABLE
    # Unstable's own workflow at its tip, not the one the release branch ran.
    assert workflows == [("valkey-io/valkey", "daily", _UNSTABLE)]
    spec = load(tmp_path / "out" / run.JOB_FILE, JobSpec)
    assert (tmp_path / "out" / run.SETUP_FILE).read_text(encoding="utf-8") == setup_script(spec)
    assert load(tmp_path / "out" / run.PLAN_FILE, FixPlan) == _sweep_plan()
    assert load(tmp_path / "out" / run.RELEASE_FILE, FixCandidate) == _RELEASE_FIX
    assert (tmp_path / "out" / run.SHA_FILE).read_text(encoding="utf-8") == _UNSTABLE
    # Its outcome comes from that job.
    assert not (tmp_path / "result" / run.OUTCOME_FILE).exists()


def test_a_fix_whose_test_has_a_pull_request_into_unstable_gets_no_job_there(workflows, tmp_path, monkeypatch):
    settled = replace(_RELEASE_FIX, action=CandidateAction.REFUSE, open_fix=9)
    asked = []
    monkeypatch.setattr(run.upstream, "settled", lambda _gh, task, candidate, tests: asked.append(tests) or settled)

    outputs = _plan_upstream(tmp_path, _unstable_repo())

    assert outputs == {"mode": ""} and workflows == [] and asked == [(_SHARD_TEST,)]
    assert load(tmp_path / "result" / run.OUTCOME_FILE, FixOutcome) == FixOutcome(candidate=settled, started=True)
    assert not (tmp_path / "out" / run.PLAN_FILE).exists()


def test_a_fix_for_a_test_unstable_lacks_is_published_as_it_is(workflows, tmp_path):
    outputs = _plan_upstream(tmp_path, _unstable_repo(files=()))

    assert outputs == {"mode": ""} and workflows == []
    assert load(tmp_path / "result" / run.OUTCOME_FILE, FixOutcome) == FixOutcome(candidate=_RELEASE_FIX, started=True)


@pytest.mark.parametrize("present", [_SHARD_TEST.file, "tests/unit/other.tcl"])
def test_upstream_planning_checks_the_logged_file_before_the_authors_alternative(workflows, tmp_path, present):
    other = FailedTest("Another test", "tests/unit/other.tcl")
    plan = replace(_sweep_plan(), job_log=f"[err]: {_SHARD_TEST.name} in {_SHARD_TEST.file}")
    gh = _unstable_repo(files=(present,))

    result = _plan_upstream(tmp_path, gh, replace(_RELEASE_FIX, failing_tests=(other,)), plan)

    assert result["mode"] == "job"
    paths = [call.args[0] for call in gh.get_repo.return_value.get_contents.call_args_list]
    assert paths == ([_SHARD_TEST.file] if present == _SHARD_TEST.file else [_SHARD_TEST.file, other.file])


@pytest.mark.parametrize("location", ["src/unit/test_crc64.cpp:29: Failure\n", ""])
def test_upstream_plans_a_gtest_whose_repo_path_the_log_does_not_establish(workflows, tmp_path, location):
    log = f"[ RUN      ] Crc64Test.TestCrc64\n{location}[  FAILED  ] Crc64Test.TestCrc64 (0 ms)"
    gh = _unstable_repo(files=())

    outputs = _plan_upstream(tmp_path, gh, plan=replace(_sweep_plan(), job_log=log))

    assert outputs["mode"] == "job"
    gh.get_repo.return_value.get_contents.assert_not_called()


@pytest.mark.parametrize("candidate", [
    None, replace(_RELEASE_FIX, adapts="c" * 40), replace(_RELEASE_FIX, not_run=True),
    replace(_RELEASE_FIX, action=CandidateAction.PORT), FixCandidate(action=CandidateAction.REFUSE),
    # A product change is needed, but an open pull request already makes it.
    FixCandidate(action=CandidateAction.REFUSE, needs_upstream="Drop it.", failing_tests=(_SHARD_TEST,), open_fix=2283),
])
def test_only_a_run_fix_of_the_bots_own_is_made_for_unstable(workflows, tmp_path, candidate):
    gh = _unstable_repo()

    assert _plan_upstream(tmp_path, gh, candidate) == {"mode": ""}
    assert load(tmp_path / "result" / run.OUTCOME_FILE, FixOutcome).candidate == candidate
    gh.get_repo.assert_not_called()


def test_a_refusal_because_the_fix_is_a_product_change_is_tried_on_unstable(workflows, tmp_path):
    refused = FixCandidate(
        action=CandidateAction.REFUSE, summary="The fix is in the server.",
        needs_upstream="clusterProcessPacket has to drop the packet.", failing_tests=_RELEASE_FIX.failing_tests,
    )

    outputs = _plan_upstream(tmp_path, _unstable_repo(), refused)
    # After a review turned an earlier diagnosis down, too: the session then found the server at fault, as
    # the review had, and the fix was not tried where it belongs.
    assert _plan_upstream(tmp_path / "again", _unstable_repo(), replace(refused, undiagnosed=True))["mode"] == outputs["mode"]

    assert outputs["mode"] == "job" and load(tmp_path / "out" / run.RELEASE_FILE, FixCandidate) == refused
    assert not (tmp_path / "result" / run.OUTCOME_FILE).exists()


def test_a_fix_whose_job_has_no_result_is_left_to_publish(tmp_path):
    save(tmp_path / "plan" / run.PLAN_FILE, _sweep_plan())

    assert run.plan_upstream(MagicMock(), tmp_path / "plan", tmp_path / "fix", tmp_path / "out", tmp_path / "result") \
        == {"mode": ""}
    assert not (tmp_path / "result").exists()


def test_without_a_job_on_unstable_to_host_it_the_fix_is_made_on_the_bots_runner(workflows, tmp_path):
    outputs = _plan_upstream(tmp_path, _unstable_repo(), plan=_sweep_plan("test-no-workflow-has-this-job"))

    assert outputs == {"mode": "local"}
    assert not (tmp_path / "out" / run.JOB_FILE).exists()
    assert load(tmp_path / "out" / run.RELEASE_FILE, FixCandidate) == _RELEASE_FIX
    assert (tmp_path / "out" / run.SHA_FILE).read_text(encoding="utf-8") == _UNSTABLE
    assert not (tmp_path / "result" / run.OUTCOME_FILE).exists()


def test_the_fix_job_for_unstable_makes_the_release_branchs_fix_there(monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, _sweep_plan())
    save(tmp_path / run.RELEASE_FILE, _RELEASE_FIX)
    (tmp_path / run.SHA_FILE).write_text(_UNSTABLE, encoding="utf-8")
    made = replace(_RELEASE_FIX, upstream_refusal="no")
    seen = {}

    def prepare_upstream(task, job_log, release, **kwargs):
        seen.update(task=task, log=job_log, release=release, **kwargs)
        return made

    monkeypatch.setattr(run, "prepare_upstream", prepare_upstream)
    monkeypatch.setattr(run, "prepare_fix", lambda *_a, **_k: pytest.fail("the release branch's fix is made"))

    outcome = run.fix(tmp_path, tmp_path / "out", repo_dir="/job")

    assert seen == {"task": _sweep_plan().task, "log": "the log", "release": _RELEASE_FIX, "sha": _UNSTABLE,
                    "repo_dir": "/job", "job": None}
    assert outcome == FixOutcome(candidate=made, started=True)


def test_a_crash_after_the_plan_is_reported_as_a_failed_attempt(front_door, tmp_path):
    """The saved plan records the silent attempt even when planning later fails."""
    front_door.planned = _pr_plan()

    def unreadable(_repo, _job):
        raise OSError("the log download kept failing")

    artifacts = SimpleNamespace(download_job_log=unreadable)
    outputs = run.plan(MagicMock(), artifacts, FrontDoor.PR, {}, bot_login=_BOT, out=tmp_path)

    assert outputs == {"mode": "done", "action": "failed"}
    (result,) = front_door.reported
    assert result.kind is ResultKind.FAILED and "the log download kept failing" in result.summary
    assert load(tmp_path / run.PLAN_FILE, FixPlan) == front_door.planned


@pytest.mark.parametrize(("final", "outputs"), [
    ({"action": "skipped", "reason": "x"}, {"mode": "done", "action": "skipped"}),
    ({"action": "failed"}, {"mode": "done", "action": "failed"}),
])
def test_a_final_answer_ends_the_run_at_the_plan(front_door, tmp_path, final, outputs):
    front_door.planned = final

    assert _plan(tmp_path, final) == outputs
    assert not (tmp_path / run.PLAN_FILE).exists()


def test_the_fix_job_prepares_from_the_plan_alone_with_the_jobs_own_commands(monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, replace(_pr_plan(), job_log="the log"))
    commands = JobCommands(build="make", runtest="./runtest --dump-logs")
    save(tmp_path / run.JOB_FILE, JobSpec(
        job_id="j", name="j", runs_on="ubuntu-latest", container="", timeout_minutes=10, env={"CC": "gcc"},
        steps=(), checkout=None, commands=commands,
    ))
    seen = {}

    def prepare_fix(task, job_log, **kwargs):
        seen.update(task=task, log=job_log, **kwargs)
        return _CANDIDATE

    monkeypatch.setattr(run, "prepare_fix", prepare_fix)

    outcome = run.fix(tmp_path, tmp_path / "out", repo_dir="/job")

    assert seen == {"task": _pr_plan().task, "log": "the log", "repo_dir": "/job", "job": commands}
    assert load(tmp_path / "out" / run.OUTCOME_FILE, FixOutcome) == outcome
    assert outcome == FixOutcome(candidate=_CANDIDATE, started=True)
    # A CI fix on the bot's pull request for a labelled issue is made as that unreviewed change was.
    own = _pr_plan().task
    save(tmp_path / run.PLAN_FILE, replace(_pr_plan(), task=replace(own, target=replace(own.target, branch="agent/fix/issue-7-500"))))
    monkeypatch.setattr(run, "prepare_fix", lambda *_a, **_k: pytest.fail("this head is the bot's own change"))
    monkeypatch.setattr(run, "prepare_own_fix", prepare_fix)
    run.fix(tmp_path, tmp_path / "out", repo_dir="/job")
    assert seen["task"].target.branch == "agent/fix/issue-7-500"


def test_a_fix_the_bots_runner_took_over_is_not_given_the_jobs_commands(monkeypatch, tmp_path):
    """The plan was made for the failed job, which stopped before the fix started: its commands are not this runner's."""
    save(tmp_path / run.PLAN_FILE, replace(_pr_plan(), job_log="the log"))
    save(tmp_path / run.JOB_FILE, JobSpec(
        job_id="j", name="j", runs_on="ubuntu-latest", container="alpine", timeout_minutes=10, env={},
        steps=(), checkout=None, commands=JobCommands(build="make 32bit", runtest="./runtest --dump-logs"),
    ))
    seen = {}
    monkeypatch.setattr(run, "prepare_fix", lambda *_args, **kwargs: seen.update(kwargs) or _CANDIDATE)

    outcome = run.fix(tmp_path, tmp_path / "out")

    assert seen == {"repo_dir": "", "job": None}
    assert outcome == FixOutcome(candidate=_CANDIDATE, started=True)


def test_the_fix_job_records_what_its_own_sessions_cost_and_publish_carries_it(front_door, monkeypatch, tmp_path):
    """Every outcome carries it, a failure's too; sessions run before the fix are not its own."""
    from scripts.ai import runtime as agent_runtime

    monkeypatch.setattr(agent_runtime, "_spent", [9.0])
    save(tmp_path / run.PLAN_FILE, _pr_plan())

    def prepare_fix(*_args, **_kwargs):
        agent_runtime._spent.extend([1.5, 0.25])
        raise RuntimeError("agent died")

    monkeypatch.setattr(run, "prepare_fix", prepare_fix)

    outcome = run.fix(tmp_path, tmp_path / "out")

    assert outcome.cost_usd == 1.75 and "agent died" in outcome.error
    assert load(tmp_path / "out" / run.OUTCOME_FILE, FixOutcome).cost_usd == 1.75
    assert _publish(tmp_path, tmp_path / "out") == {"action": "failed", "cost_usd": 1.75}
    # A fix job that never got to a session reports none.
    save(tmp_path / "setup" / run.OUTCOME_FILE, FixOutcome(error="setup failed"))
    assert "cost_usd" not in _publish(tmp_path, tmp_path / "setup")


def test_a_fix_job_stopped_mid_fix_leaves_an_attempt_that_started(monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, _pr_plan())
    monkeypatch.setattr(run, "prepare_fix", MagicMock(side_effect=KeyboardInterrupt))

    with pytest.raises(KeyboardInterrupt):
        run.fix(tmp_path, tmp_path / "out")

    left = load(tmp_path / "out" / run.OUTCOME_FILE, FixOutcome)
    assert left.started and left.candidate is None and "stopped before the fix finished" in left.error


def test_a_setup_replay_failure_records_its_phase_and_run(tmp_path):
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    writer = script[script.index("write_failure_outcome() {"):script.index("\nrestore_agent() {")]
    setup_job = script[script.index("setup_job() {"):script.index("\nrun_fix() {")]
    agent = tmp_path / "agent"
    agent.mkdir()
    program = f"""
set -u
read_state() {{ :; }}
python() {{
  if [[ "$*" == *scripts.agent_fix.sandbox* ]]; then
    return 23
  fi
  return 127
}}
{writer}
{setup_job}
mode=job
user="$(id -un)"
uid="$(id -u)"
agent="$TEST_AGENT"
repo="$TEST_AGENT"
sandbox="$TEST_AGENT"
out="$TEST_OUT"
set +e
setup_job
status=$?
printf '%s\\n' "$status"
"""
    result = subprocess.run(
        ["bash", "-c", program],
        env={
            **os.environ,
            "TEST_AGENT": str(agent),
            "TEST_OUT": str(tmp_path / "out"),
            "GITHUB_SERVER_URL": "https://github.example",
            "GITHUB_REPOSITORY": "valkey-io/valkey-ci-agent",
            "GITHUB_RUN_ID": "41394055294",
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "23"
    recorded = json.loads((tmp_path / "out" / run.OUTCOME_FILE).read_text(encoding="utf-8"))
    assert "stopped in a step other than the one the job failed in, before the fix agent ran" in recorded["error"]
    assert (
        "https://github.example/valkey-io/valkey-ci-agent/actions/runs/41394055294"
        in recorded["error"]
    )


def test_agent_setup_failure_records_a_result_without_python_or_a_staged_checkout(tmp_path):
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    writer = script[script.index("write_failure_outcome() {"):script.index("\nrestore_agent() {")]
    ensure = script[script.index("ensure_result() {"):script.index("\ncleanup() {")]
    program = f"""
set -u
{writer}
{ensure}
out="$TEST_OUT"
GITHUB_SERVER_URL="https://github.example"
GITHUB_REPOSITORY="valkey-io/valkey-ci-agent"
GITHUB_RUN_ID="41643802266"
ensure_result
"""

    result = subprocess.run(
        ["bash", "-c", program],
        env={**os.environ, "TEST_OUT": str(tmp_path / "out")},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    recorded = json.loads((tmp_path / "out" / run.OUTCOME_FILE).read_text(encoding="utf-8"))
    assert "fix job stopped before the fix engine wrote a result" in recorded["error"]
    assert "https://github.example/valkey-io/valkey-ci-agent/actions/runs/41643802266" in recorded["error"]


def _publish(tmp_path, outcome_dir):
    return run.publish_and_report(
        MagicMock(), tmp_path, outcome_dir, git_env={}, run_url="https://run",
    )


def test_a_fix_that_crashed_or_never_finished_is_reported_as_failed(front_door, monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, _pr_plan())
    monkeypatch.setattr(run, "prepare_fix", MagicMock(side_effect=RuntimeError("agent died")))
    run.fix(tmp_path, tmp_path / "out")

    _publish(tmp_path, tmp_path / "out")
    _publish(tmp_path, tmp_path / "nothing")

    crashed, missing = front_door.reported
    assert crashed.kind is ResultKind.FAILED and "agent died" in crashed.summary
    assert missing.kind is ResultKind.FAILED and "https://run" in missing.summary


def test_only_an_attempt_whose_engine_never_started_is_marked_on_its_plan(
    front_door, monkeypatch, tmp_path,
):
    """A runner that could not install or build says nothing about the failure: the plan records that."""
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    save(tmp_path / run.PLAN_FILE, _pr_plan())
    monkeypatch.setattr(run, "prepare_fix", MagicMock(side_effect=RuntimeError("agent died")))
    run.fix(tmp_path, tmp_path / "crashed")
    save(tmp_path / "setup" / run.OUTCOME_FILE, FixOutcome(error="the failed job's setup and build replay failed"))

    _publish(tmp_path, tmp_path / "crashed")
    assert not load(tmp_path / run.PLAN_FILE, FixPlan).never_started and not outputs.exists()

    for never_started in ("setup", "nothing"):
        save(tmp_path / run.PLAN_FILE, _pr_plan())
        _publish(tmp_path, tmp_path / never_started)
        assert load(tmp_path / run.PLAN_FILE, FixPlan) == replace(_pr_plan(), never_started=True)
    assert outputs.read_text(encoding="utf-8") == "never_started=true\n" * 2
    assert all(result.kind is ResultKind.FAILED for result in front_door.reported)


def test_a_result_that_cannot_be_read_is_reported_as_failed(front_door, tmp_path):
    save(tmp_path / run.PLAN_FILE, _pr_plan())
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / run.OUTCOME_FILE).write_text('{"candidate": {"not": "a candidate"', encoding="utf-8")

    _publish(tmp_path, tmp_path / "out")

    (unreadable,) = front_door.reported
    assert unreadable.kind is ResultKind.FAILED and "could not be read" in unreadable.summary
    assert not load(tmp_path / run.PLAN_FILE, FixPlan).never_started


def test_the_candidate_is_published_as_its_target_says(front_door, monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, _pr_plan())
    save(tmp_path / run.OUTCOME_FILE, FixOutcome(candidate=_CANDIDATE))
    seen = {}

    def publish(_gh, task, candidate, *, git_env, pre_push_check=None):
        seen.update(task=task, candidate=candidate)
        return FixResult(kind=ResultKind.OPENED, summary="opened", task=task)

    monkeypatch.setattr(run, "publish_candidate", publish)

    assert _publish(tmp_path, tmp_path) == {"action": "opened"}
    assert seen == {"task": _pr_plan().task, "candidate": _CANDIDATE}


def test_every_front_door_plans_publishes_and_reports():
    assert set(run._FRONT_DOORS) == set(FrontDoor)


@pytest.mark.parametrize(("action", "exit_code"), [("failed", 1), ("refused", 0)])
def test_the_cli_fails_only_for_failed_publication(monkeypatch, action, exit_code):
    class AuthContext:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def env(self):
            return {}

    monkeypatch.setenv("TARGET_TOKEN", "token")
    monkeypatch.setattr(run, "Github", lambda **_kwargs: MagicMock())
    monkeypatch.setattr(run, "GitAuth", lambda *_args, **_kwargs: AuthContext())
    monkeypatch.setattr(run, "publish_and_report", lambda *_args, **_kwargs: {"action": action})

    assert run.main(["publish", "--plan", "plan", "--outcome", "outcome"]) == exit_code


@pytest.mark.parametrize(("dispatched", "active", "planned"), [
    # Started by hand while as many labelled runs as may be are active: left to the dispatcher.
    (False, run.issue_dispatch.MAX_RUNS, False),
    (False, run.issue_dispatch.MAX_RUNS - 1, True),
    # The dispatcher kept to the cap when it started this run.
    (True, run.issue_dispatch.MAX_RUNS + 3, True),
])
def test_a_labelled_run_started_by_hand_keeps_to_the_cap_on_runs(monkeypatch, tmp_path, dispatched, active, planned):
    runs = [SimpleNamespace(id=run_id, status="in_progress", display_title=f"Agent fix issue #{run_id}")
            for run_id in range(1, active + 1)]
    workflow = SimpleNamespace(get_runs=lambda **_kwargs: runs)
    detector = SimpleNamespace(get_runs=lambda **_kwargs: [])
    agent_repo = SimpleNamespace(
        get_workflow={"agent-fix-labelled.yml": workflow, "agent-fix-ci-issues.yml": detector}.__getitem__,
    )
    outputs, plans = [], []
    monkeypatch.setenv("TARGET_TOKEN", "token")
    monkeypatch.setenv("AGENT_TOKEN", "agent-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "valkey-io/valkey-ci-agent")
    monkeypatch.setenv("GITHUB_RUN_ID", "100")
    monkeypatch.setattr(run, "Github", lambda **_kwargs: SimpleNamespace(get_repo=lambda _name: agent_repo))
    monkeypatch.setattr(run, "ArtifactClient", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(run, "plan", lambda *_args, **_kwargs: plans.append(_args) or {"mode": "local"})
    monkeypatch.setattr(run, "_write_outputs", outputs.append)
    request = json.dumps({"repo": "valkey-io/valkey", "issue": 7, "attempt": 0, "replay": "", "dispatched": dispatched})

    assert run.main(["plan", "--front-door", "label", "--request", request, "--out", str(tmp_path)]) == 0

    # A run left to the dispatcher touches nothing: the issue keeps its label, and gets no comment.
    assert bool(plans) is planned
    assert outputs == [{"mode": "local"} if planned else {"mode": "done", "action": "skipped"}]


def test_prior_followup_plans_load_from_agent_artifacts() -> None:
    plan = replace(_pr_plan(), front_door=FrontDoor.FOLLOW_UP)
    client = MagicMock()
    client.list_named_artifacts.return_value = [
        WorkflowArtifact(1, "agent-fix-plan-x", 1, False, run_id=10),
        WorkflowArtifact(2, "agent-fix-plan-x", 1, True, run_id=9),
        WorkflowArtifact(3, "agent-fix-plan-x", 1, False, run_id=8),
        WorkflowArtifact(4, "agent-fix-plan-x", 1, False, run_id=7),
    ]
    client.download_artifact.side_effect = [
        {"plan.json": json.dumps(encode(plan)).encode()},
        {"plan.json": b"{bad"},
    ]

    loaded = run.load_prior_plans(
        client,
        "o/agent",
        "agent-fix-plan-x",
        current_run_id=10,
    )

    assert loaded == (plan,)
    client.list_named_artifacts.assert_called_once_with(
        "o/agent",
        "agent-fix-plan-x",
        max_artifacts=run._PRIOR_PLAN_ARTIFACTS,
    )
    assert client.download_artifact.call_count == 2


def test_a_publication_that_raises_is_reported_as_failed(front_door, monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, _pr_plan())
    save(tmp_path / run.OUTCOME_FILE, FixOutcome(candidate=_CANDIDATE))
    monkeypatch.setattr(run, "publish_candidate", MagicMock(side_effect=RuntimeError("push failed")))

    _publish(tmp_path, tmp_path)

    (result,) = front_door.reported
    assert result.kind is ResultKind.FAILED and "push failed" in result.summary


def test_every_type_a_fix_job_decodes_resolves_on_the_oldest_python_the_job_may_have():
    """A job's container brings its own Python, as old as 3.9 (CentOS Stream 9),
    where ``X | None`` in an annotation cannot be evaluated."""
    import ast
    import dataclasses
    import typing

    from scripts.agent_fix import ci_job, models, verification

    def decoded(kind, seen):
        if kind in seen or not (isinstance(kind, type) and dataclasses.is_dataclass(kind)):
            return
        seen.add(kind)
        for hint in typing.get_type_hints(kind).values():
            for arg in (hint, *typing.get_args(hint)):
                for inner in (arg, *typing.get_args(arg)):
                    decoded(inner, seen)

    seen: set = set()
    for root in (models.FixPlan, models.FixOutcome, ci_job.JobSpec):
        decoded(root, seen)
    offenders = []
    for kind in seen:
        source = Path(__import__(kind.__module__, fromlist=["_"]).__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ClassDef) and node.name == kind.__name__:
                for item in node.body:
                    if isinstance(item, ast.AnnAssign) and "|" in ast.unparse(item.annotation):
                        offenders.append(f"{kind.__name__}.{ast.unparse(item.target)}")
    assert {models.Failure, ci_job.JobSpec, verification.JobCommands} <= seen
    assert offenders == []


def test_the_run_page_says_whether_a_fix_was_published(tmp_path, monkeypatch):
    """A refused fix is a green run: the summary keeps it from reading as a fix."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    run.write_summary({"action": "refused", "summary": "No safe fix."})
    run.write_summary({"action": "suggested", "summary": "Patched the test."})

    text = summary.read_text(encoding="utf-8")
    assert "**refused** (no fix published)" in text and "No safe fix." in text
    assert "**suggested** (a fix was published)" in text
    assert "cost" not in text
    run.write_summary({"action": "opened", "summary": "Opened #9.", "cost_usd": 12.694})
    assert "The agent sessions cost $12.69." in summary.read_text(encoding="utf-8")


# --- a labelled issue: no failed job, a change made from a test written first -------

def _label_plan(**target) -> FixPlan:
    """A labelled issue's plan: on unstable's tip, hosted by Valkey's pull request job."""
    task = FixTask(
        Failure(repo_full_name="valkey-io/valkey", run_id=0, head_sha=_HEAD, job_id=0, job_name="test-ubuntu-latest",
                base_branch="unstable", issue_number=7, workflow="ci"),
        FixTarget(**{"kind": TargetKind.DRAFT_PR, "repo_full_name": "valkey-io/valkey", "branch": "agent/fix/issue-7-5",
                     "expected_sha": _HEAD, **target}),
        FixPolicy.GENERAL,
        request=IssueRequest(number=7, title="value is wrong", body="It says before."),
    )
    return FixPlan(front_door=FrontDoor.LABEL, task=task, attempt=1)


def test_a_labelled_issue_has_no_log_and_is_hosted_by_the_pull_request_job(monkeypatch, workflows, tmp_path):
    planned = _label_plan()
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.LABEL, (lambda *_a, **_k: planned, MagicMock()))
    artifacts = SimpleNamespace(download_job_log=lambda *_a: pytest.fail("no job failed"))

    outputs = run.plan(MagicMock(), artifacts, FrontDoor.LABEL, {}, bot_login=_BOT, out=tmp_path)

    assert (outputs["mode"], outputs["job"], outputs["use_git_ref"]) == ("job", "test-ubuntu-latest", _HEAD)
    assert outputs["use_repo"] == "valkey-io/valkey"
    # The branch's own workflow, at the commit the change is made on.
    assert workflows == [("valkey-io/valkey", "ci", _HEAD)]
    assert load(tmp_path / run.PLAN_FILE, FixPlan) == planned


def test_the_change_is_made_on_the_targets_code_whichever_fork_its_branch_goes_to(monkeypatch, workflows, tmp_path):
    planned = _label_plan(repo_full_name="valkeyrie/valkey", base_repo_full_name="valkey-io/valkey")
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.LABEL, (lambda *_a, **_k: planned, MagicMock()))

    outputs = run.plan(MagicMock(), SimpleNamespace(), FrontDoor.LABEL, {}, bot_login=_BOT, out=tmp_path)

    assert outputs["use_repo"] == "valkey-io/valkey"
    # And the publish job is told where the push goes, so that it mints the fork's token for this run alone.
    assert outputs["push_repo"] == "valkeyrie/valkey"


def test_the_plan_names_the_fork_its_push_goes_to_whatever_the_front_door():
    """The fork's token is minted for a run that pushes there, and for no other: not by front door, by plan."""
    assert run.pushed_to_fork(_label_plan(repo_full_name="valkeyrie/valkey", base_repo_full_name="valkey-io/valkey").task) == "valkeyrie/valkey"
    assert run.pushed_to_fork(_label_plan().task) == ""
    on_fork = _pr_plan().task
    on_fork = replace(on_fork, target=replace(on_fork.target, repo_full_name="valkeyrie/valkey", base_repo_full_name="valkey-io/valkey"))
    assert run.pushed_to_fork(on_fork) == "valkeyrie/valkey"
    assert run.pushed_to_fork(_pr_plan().task) == ""


def test_the_head_of_the_bots_own_change_pr_is_never_built_by_a_jobs_setup(workflows):
    """A job's setup and build run as the workflow user; that head is a change nobody has reviewed."""
    head = replace(_label_plan(kind=TargetKind.UPDATE_PR).task, request=None)

    assert run.job_for(MagicMock(), head) is None
    assert run.job_for(MagicMock(), _label_plan().task).name == "test-ubuntu-latest"
    # A detector issue's fix shares the prefix, not the rule: its failed job is replayed as before.
    detector = replace(head, target=replace(head.target, branch="agent/fix/ci-issue-7-100"))
    assert run.job_for(MagicMock(), detector).name == "test-ubuntu-latest"


def test_a_labelled_issues_change_is_prepared_from_a_test_not_a_log(monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, _label_plan())
    seen = {}

    def prepare_change(task, *, repo_dir, job):
        seen.update(task=task, repo_dir=repo_dir, job=job)
        return _CANDIDATE

    monkeypatch.setattr(run, "prepare_change", prepare_change)
    monkeypatch.setattr(run, "prepare_fix", lambda *_a, **_k: pytest.fail("no job failed"))

    outcome = run.fix(tmp_path, tmp_path / "out", repo_dir="/checkout")

    assert outcome == FixOutcome(candidate=_CANDIDATE, started=True)
    assert seen == {"task": _label_plan().task, "repo_dir": "/checkout", "job": None}


def test_a_ci_fix_is_written_without_a_link_from_a_count_in_the_log(monkeypatch, tmp_path):
    from scripts.agent_fix.models import UpstreamRun

    plan = _sweep_plan()
    task = replace(plan.task, failure=replace(plan.task.failure, pr_number=77))
    save(tmp_path / run.PLAN_FILE, replace(plan, task=task))
    made = UpstreamRun(sha=_UNSTABLE, tests=(), verification="Review: node #2 is the one.", summary="Replica #5 lags.")
    written = replace(_RELEASE_FIX, root_cause="Node #1 lost its epoch, as #77 and #4092 show.", upstream=made,
                      failing_check="Node #1 never syncs")
    monkeypatch.setattr(run, "prepare_fix", lambda *_a, **_k: written)

    candidate = run.fix(tmp_path, tmp_path / "out", repo_dir="/checkout").candidate

    # The first node, not issue 1; the sweep's own pull request and an upstream one are what they were.
    assert candidate.root_cause == "Node #\u200b1 lost its epoch, as #77 and #4092 show."
    assert candidate.failing_check == "Node #\u200b1 never syncs"
    # What the same agent wrote of the fix for the default branch is read the same way.
    assert candidate.upstream.summary == "Replica #\u200b5 lags."
    assert candidate.upstream.verification == "Review: node #\u200b2 is the one."
    assert candidate.patch == written.patch


@pytest.mark.parametrize("plan", [_sweep_plan(), _label_plan()])
def test_nothing_an_agent_wrote_about_a_change_points_to_redis_sources(monkeypatch, tmp_path, plan):
    """An issue or a log may name a Redis pull request, and the agent repeats what it read."""
    save(tmp_path / run.PLAN_FILE, plan)
    written = replace(
        _RELEASE_FIX, reasoning="The group is kept as it was before redis/redis#123.",
        root_cause="Reprocessing dates from 0123abc (redis/redis#123).",
    )
    for prepare in ("prepare_fix", "prepare_change"):
        monkeypatch.setattr(run, prepare, lambda *_a, **_k: written)

    candidate = run.fix(tmp_path, tmp_path / "out", repo_dir="/checkout").candidate

    assert candidate.reasoning == "The group is kept as it was before (reference removed)."
    assert candidate.root_cause == "Reprocessing dates from 0123abc."


def test_only_what_a_reviewer_the_bot_listens_to_wrote_is_a_reference_a_revision_may_repeat():
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment

    thread = ReviewThread(
        node_id="T1", comment_id=1, path="tests/unit/a.tcl", line=3, diff_hunk="@@ -1 +1 @@ test {Instance #5 synced} {",
        comments=(ThreadComment("stranger", "Same as #13?"), ThreadComment("committer", "Do it as #12 did.", True)),
    )
    task = replace(_sweep_plan().task, revision=Revision(
        title="Wait (#9)", body="| `--only 'Instance #5 synced'` | 40 |", base_sha=_HEAD, threads=(thread,),
    ))

    # Not the bot's own title and table, the diff, or a comment that asks for nothing.
    assert run._referred(task) == {12, 5077, 0}


def test_a_published_reports_change_is_written_without_a_link_to_an_issue_of_a_private_reports_number(monkeypatch, tmp_path):
    plan = _label_plan()
    save(tmp_path / run.PLAN_FILE, replace(plan, task=replace(plan.task, request=replace(plan.task.request, promoted=True))))
    written = replace(_CANDIDATE, summary="Rejects a negative epoch, as #12 found.", title="Reject it (#12)")
    monkeypatch.setattr(run, "prepare_change", lambda *_a, **_k: written)

    outcome = run.fix(tmp_path, tmp_path / "out", repo_dir="/checkout")

    assert outcome.candidate == replace(written, summary="Rejects a negative epoch, as #\u200b12 found.", title="Reject it (#\u200b12)")
    # An issue a committer wrote and labelled: the agent's ``#12`` is that issue, and links.
    save(tmp_path / run.PLAN_FILE, plan)
    assert run.fix(tmp_path, tmp_path / "out", repo_dir="/checkout").candidate == written


def test_a_crash_nobody_reported_ends_the_attempt_and_answers_the_issue(monkeypatch, tmp_path, caplog):
    """A [BUG] issue whose test crashes the server: the labelling is answered, in words that say nothing of it."""
    save(tmp_path / run.PLAN_FILE, _label_plan())
    monkeypatch.setattr(run, "prepare_change", MagicMock(side_effect=UnexpectedCrash))
    reported = []
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.LABEL, (
        MagicMock(), lambda _gh, _plan, result: reported.append(result) or {"action": result.kind.value},
    ))

    with caplog.at_level("INFO"):
        outcome = run.fix(tmp_path, tmp_path / "out")
    run.publish_and_report(MagicMock(), tmp_path, tmp_path / "out", git_env={}, run_url="https://run")

    assert outcome == FixOutcome(error="the run stopped before it had a result", started=True, ended=True)
    assert "Traceback" not in caplog.text
    (ended,) = reported
    assert ended.kind is ResultKind.ENDED and ended.candidate is None
    assert ended.summary == "The attempt ended without a result."
    # The plan is not marked never started: the attempt ran, and is not to be counted again.
    assert not load(tmp_path / run.PLAN_FILE, FixPlan).never_started


@pytest.mark.parametrize(("outcome", "exit_code"), [
    (FixOutcome(candidate=_CANDIDATE, started=True), 0),
    (FixOutcome(error="the run stopped before it had a result", started=True, ended=True), 0),
    (FixOutcome(error="boom", started=True), 1),
])
def test_the_fix_job_fails_only_when_the_attempt_failed(monkeypatch, outcome, exit_code):
    """An ended attempt answers its request in publish: the run is not shown red for it."""
    monkeypatch.setattr(run, "fix", lambda *_args, **_kwargs: outcome)

    assert run.main(["fix", "--plan", "plan", "--out", "out"]) == exit_code


def test_a_fix_job_that_was_stopped_is_a_failure_not_an_ending(monkeypatch, tmp_path):
    """What a cancelled or timed-out job leaves behind is retried; only the engine's own rule ends a request."""
    save(tmp_path / run.PLAN_FILE, _label_plan())
    monkeypatch.setattr(run, "prepare_change", MagicMock(side_effect=KeyboardInterrupt))
    reported = []
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.LABEL, (
        MagicMock(), lambda _gh, _plan, result: reported.append(result) or {"action": result.kind.value},
    ))

    with pytest.raises(KeyboardInterrupt):
        run.fix(tmp_path, tmp_path / "out")
    run.publish_and_report(MagicMock(), tmp_path, tmp_path / "out", git_env={}, run_url="https://run")

    left = load(tmp_path / "out" / run.OUTCOME_FILE, FixOutcome)
    assert left.started and not left.ended
    (stopped,) = reported
    assert stopped.kind is ResultKind.FAILED and "stopped before the fix finished" in stopped.summary


def _review_plan() -> FixPlan:
    """A review's plan: no job failed, the bot's own pull request is revised for its threads."""
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment

    plan = _pr_plan()
    thread = ReviewThread(node_id="T1", comment_id=1, path="tests/unit/a.tcl", line=3, diff_hunk="",
                          comments=(ThreadComment("alice", "Say why."),), asked_at="2026-11-18T05:35:52Z")
    task = replace(
        plan.task, failure=replace(plan.task.failure, run_id=0, job_id=0, job_name="", workflow=""),
        revision=Revision(title="Wait for the child", body="", base_sha="c" * 40, threads=(thread,)),
    )
    return FixPlan(front_door=FrontDoor.REVIEW, task=task, comment_id=900)


def test_a_revision_has_no_failed_job_and_is_made_on_the_bots_runner(monkeypatch, workflows, tmp_path):
    planned = _review_plan()
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.REVIEW, (lambda *_a, **_k: planned, MagicMock()))
    artifacts = SimpleNamespace(download_job_log=MagicMock(side_effect=AssertionError("there is no job log")))

    outputs = run.plan(MagicMock(), artifacts, FrontDoor.REVIEW, {}, bot_login=_BOT, out=tmp_path)

    assert outputs == {"mode": "local", "push_repo": ""}
    assert workflows == []
    # The threads survive the handoff to the fix and publish jobs.
    assert load(tmp_path / run.PLAN_FILE, FixPlan) == planned


def test_the_fix_job_revises_a_reviewed_pull_request(monkeypatch, tmp_path):
    save(tmp_path / run.PLAN_FILE, _review_plan())
    seen = {}
    monkeypatch.setattr(run, "prepare_fix", MagicMock(side_effect=AssertionError("no job failed")))
    monkeypatch.setattr(run, "prepare_review", MagicMock(side_effect=AssertionError("not for a labelled issue")))
    monkeypatch.setattr(run, "prepare_revision", lambda task, **kwargs: seen.update(task=task, **kwargs) or _CANDIDATE)

    outcome = run.fix(tmp_path, tmp_path / "out")

    assert seen == {"task": _review_plan().task, "repo_dir": ""}
    assert outcome == FixOutcome(candidate=_CANDIDATE, started=True)
    # The bot's pull request for a labelled issue is revised with what its change had to pass besides.
    reviewed = _review_plan()
    save(tmp_path / run.PLAN_FILE, replace(reviewed, task=replace(reviewed.task, request=_label_plan().task.request)))
    monkeypatch.setattr(run, "prepare_revision", MagicMock(side_effect=AssertionError("it is a labelled issue's")))
    monkeypatch.setattr(run, "prepare_change", MagicMock(side_effect=AssertionError("the pull request has its test")))
    monkeypatch.setattr(run, "prepare_review", lambda task, *, repo_dir: _CANDIDATE)
    assert run.fix(tmp_path, tmp_path / "out").candidate == _CANDIDATE


def test_looking_after_a_pull_request_counts_its_failed_attempts_from_earlier_plans(monkeypatch, tmp_path):
    planner = MagicMock(return_value={"action": "skipped"})
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.UPKEEP, (planner, MagicMock()))
    earlier = (replace(_pr_plan(), front_door=FrontDoor.UPKEEP),)

    run.plan(
        MagicMock(), None, FrontDoor.UPKEEP, {"repo": "valkey-io/valkey"}, bot_login="bot", out=tmp_path,
        prior_plans=earlier,
    )

    assert planner.call_args.kwargs["prior_plans"] == earlier


def test_a_pull_request_a_committer_took_over_during_the_run_is_not_pushed_to(monkeypatch, tmp_path):
    """The check is the push's own, right before it: a review that lands during the clone and the commit is seen."""
    plan = _pr_plan()
    save(tmp_path / run.PLAN_FILE, replace(plan, front_door=FrontDoor.UPKEEP))
    save(tmp_path / run.OUTCOME_FILE, FixOutcome(candidate=_CANDIDATE))
    reported, seen = [], {}
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.UPKEEP, (MagicMock(), lambda _gh, _plan, result: reported.append(result)))
    monkeypatch.setattr(run.upkeep, "taken_over_since", lambda _gh, _plan: "A committer has reviewed this pull request.")

    def publish_candidate(_gh, task, candidate, *, pre_push_check, **_kwargs):
        seen["check"] = pre_push_check
        return FixResult(kind=ResultKind.REFUSED, summary=pre_push_check(), task=task, candidate=candidate)

    monkeypatch.setattr(run, "publish_candidate", publish_candidate)

    _publish(tmp_path, tmp_path)

    assert reported[0].kind is ResultKind.REFUSED and "A committer has reviewed" in reported[0].summary
    # Only a pull request the bot looks after is rechecked this way.
    save(tmp_path / run.PLAN_FILE, plan)
    _publish(tmp_path, tmp_path)
    assert seen["check"] is None


@pytest.mark.parametrize(("pushed_to", "token"), [("valkeyrie/valkey", "fork-token"), ("valkey-io/valkey", "token")])
def test_a_push_to_the_bots_fork_uses_the_forks_token(monkeypatch, tmp_path, pushed_to, token):
    save(tmp_path / run.PLAN_FILE, _label_plan(repo_full_name=pushed_to))
    used = []

    class AuthContext:
        def __init__(self, token, **_kwargs):
            used.append(token)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def env(self):
            return {}

    monkeypatch.setenv("TARGET_TOKEN", "token")
    monkeypatch.setenv("PUSH_TOKEN", "fork-token")
    monkeypatch.setenv("AGENT_FIX_PUSH_REPO", "valkeyrie/valkey")
    monkeypatch.setattr(run, "Github", lambda **_kwargs: MagicMock())
    monkeypatch.setattr(run, "GitAuth", AuthContext)
    monkeypatch.setattr(run, "publish_and_report", lambda *_args, **_kwargs: {"action": "opened"})

    assert run.main(["publish", "--plan", str(tmp_path), "--outcome", str(tmp_path)]) == 0
    assert used == [token]


def test_a_revision_of_a_pull_request_from_the_bots_fork_names_the_fork_it_is_pushed_to(monkeypatch, workflows, tmp_path):
    """Publish mints the fork's token by this, and by nothing else."""
    planned = _review_plan()
    target = replace(planned.task.target, repo_full_name="bot/valkey", base_repo_full_name="valkey-io/valkey")
    planned = replace(planned, task=replace(planned.task, target=target))
    monkeypatch.setitem(run._FRONT_DOORS, FrontDoor.REVIEW, (lambda *_a, **_k: planned, MagicMock()))

    outputs = run.plan(MagicMock(), MagicMock(), FrontDoor.REVIEW, {}, bot_login=_BOT, out=tmp_path)

    assert outputs == {"mode": "local", "push_repo": "bot/valkey"}


@pytest.mark.parametrize(("front_door", "request_", "rechecked"), [
    (FrontDoor.REVIEW, IssueRequest(number=7, title="t", body="b"), True),
    # A CI fix has no issue, and a committer's command vouches for the one it is for.
    (FrontDoor.REVIEW, None, False),
    (FrontDoor.PR, IssueRequest(number=7, title="t", body="b"), False),
])
def test_what_the_bot_revises_unasked_is_rechecked_against_its_issue_before_the_push(
    monkeypatch, front_door, request_, rechecked,
):
    planned = _review_plan()
    planned = replace(planned, front_door=front_door, task=replace(planned.task, request=request_))
    checks = []
    monkeypatch.setattr(run.review, "unvouched_since", lambda _gh, plan: f"changed since {plan.front_door.value}")
    monkeypatch.setattr(run, "publish_candidate", lambda *_args, pre_push_check, **_kwargs: checks.append(pre_push_check))

    run._published(MagicMock(), planned, FixCandidate(action=CandidateAction.PATCH), git_env={})

    assert (checks[0] is not None and checks[0]()) == (f"changed since {front_door.value}" if rechecked else False)
