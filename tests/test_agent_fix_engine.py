from __future__ import annotations

import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.agent_fix import engine as engine_mod
from scripts.agent_fix import upstream as upstream_mod
from scripts.agent_fix.agent import WRONG_DIAGNOSIS, AgentTimeout, WritingSession
from scripts.agent_fix.ci_job import JobCommands
from scripts.agent_fix.models import (
    CandidateAction,
    Failure,
    FixCandidate,
    FixContext,
    FixPolicy,
    FixResult,
    FixTarget,
    FixTask,
    IssueRequest,
    ResultKind,
    Source,
    TargetKind,
)
from scripts.agent_fix.verification import TestRun, VerifyPlan, failure_report, shows_crash
from tests.git_helpers import git


@pytest.fixture(autouse=True)
def _approving_review_and_no_tests(monkeypatch):
    """Keep edit-loop tests focused on the edit loop.

    Every failure gets a plan whose build and test pass, unless a test plans
    its own. The real review and test runner start agents and processes;
    these tests use their own scripts directly instead. Their fixes change
    one product file and bring no test, so the rule for a product change is
    off unless a test is about it.
    """
    monkeypatch.setattr(engine_mod, "review_candidate", lambda *a, **k: (True, "looks right"))
    monkeypatch.setattr(engine_mod, "_verify_product_change", lambda *_args: "")
    monkeypatch.setattr(engine_mod, "isolated_user", lambda: "")
    monkeypatch.setattr(
        engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: VerifyPlan(build="true", test="true", tests=tests),
    )


_LOG = "exact failed job log"
_REAL_PLAN_FOR = engine_mod.plan_for
_REAL_VERIFY_PRODUCT_CHANGE = engine_mod._verify_product_change


def test_a_c_unit_tests_file_is_located_in_the_checkout(tmp_path):
    (tmp_path / "src" / "unit").mkdir(parents=True)
    (tmp_path / "src" / "unit" / "test_crc64.cpp").write_text("", encoding="utf-8")
    tests = (FailedTest("Crc64Test.TestCrc64", "test_crc64.cpp"), FailedTest("x", "tests/unit/expire.tcl"),
             FailedTest("Gone.Test", "test_gone.cpp"))

    assert engine_mod.locate_unit_tests(str(tmp_path), tests) == (
        FailedTest("Crc64Test.TestCrc64", "src/unit/test_crc64.cpp"), tests[1], tests[2],
    )


def test_a_sentinel_test_is_searched_for_by_name_though_nothing_runs_it(tmp_path):
    """Its name finds the upstream fix; with no file, no plan runs it and no history is read."""
    log = "09:24:21> SENTINEL SIMULATE-FAILURE valkey-cli hint: FAILED: caught an error in the test\n"
    tests = engine_mod.failed_tests(_task("a" * 40), log)

    assert tests == (FailedTest("SENTINEL SIMULATE-FAILURE valkey-cli hint", ""),)
    assert _REAL_PLAN_FOR(str(tmp_path), tests, scheduled=False) is None
    # A runtest failure in the same log is the one to fix.
    both = "[err]: INCR fails in tests/unit/type/incr.tcl\n" + log
    assert engine_mod.failed_tests(_task("a" * 40), both) == (FailedTest("INCR fails", "tests/unit/type/incr.tcl"),)


def _source_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "value.txt").write_text("before\n", encoding="utf-8")
    git(repo, "add", "value.txt")
    git(repo, "commit", "-m", "initial")
    return repo, git(repo, "rev-parse", "HEAD")


def _task(
    head_sha: str,
    *,
    kind: TargetKind = TargetKind.UPDATE_PR,
    job_id: int = 99,
) -> FixTask:
    failure = Failure(
        repo_full_name="owner/repo",
        run_id=42,
        head_sha=head_sha,
        job_id=job_id,
        job_name="tests",
        base_branch="main",
        pr_number=17,
    )
    target = FixTarget(
        kind=kind,
        repo_full_name="owner/repo",
        branch="agent/fix/17",
        expected_sha=head_sha,
    )
    return FixTask(failure, target, FixPolicy.GENERAL)


def _install_clone(monkeypatch, source: Path):
    calls = []

    def fake_clone(repo_full_name, destination, sha, *, pull_number=0):
        calls.append((repo_full_name, sha, pull_number))
        shutil.copytree(source, destination)
        git(destination, "checkout", "--detach", sha)
        # Like a real clone: the default branch as origin/HEAD. A test's
        # "upstream" branch stands for it when there is one.
        default = "upstream" if git(destination, "branch", "--list", "upstream") else sha
        git(destination, "update-ref", "refs/remotes/origin/main", default)
        git(destination, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        return True

    monkeypatch.setattr(engine_mod, "shallow_clone_at_sha", fake_clone)
    return calls


def test_the_budget_leaves_a_round_after_verification() -> None:
    assert engine_mod.PREPARE_BUDGET_S - engine_mod._VERIFY_RESERVE_S >= engine_mod._MIN_ROUND_S


def test_prepare_fix_binds_exact_job_and_builds_binary_patch(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    clone_calls = _install_clone(monkeypatch, source)
    seen = {}

    def agent(task, repo_dir, job_log, **_kwargs):
        seen["task"] = task
        seen["job_log"] = job_log
        (Path(repo_dir) / "value.txt").write_text("after\n", encoding="utf-8")
        (Path(repo_dir) / "asset.bin").write_bytes(b"\x00\x01\x02new binary\xff")
        return FixCandidate(
            action=CandidateAction.PATCH,
            summary="Prepared the fix",
            failing_check="tests",
            root_cause="The expected value is stale.",
            reasoning="Update the value and binary fixture.",
            validation="focused check",
            changed_paths=("asset.bin", "value.txt"),
        )

    task = _task(head_sha)
    candidate = engine_mod.prepare_fix(task, _LOG, agent_func=agent)

    assert clone_calls == [("owner/repo", head_sha, 17)]
    assert seen == {"task": task, "job_log": "exact failed job log"}
    assert candidate.action is CandidateAction.PATCH
    assert candidate.changed_paths == ("asset.bin", "value.txt")
    assert "diff --git a/value.txt b/value.txt" in candidate.patch
    assert "diff --git a/asset.bin b/asset.bin" in candidate.patch
    assert "GIT binary patch" in candidate.patch


def test_prepare_fix_refuses_without_exact_log_or_edits(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    task = _task(head_sha)

    no_log = engine_mod.prepare_fix(task, "", agent_func=lambda *args, **kwargs: None)
    assert no_log.action is CandidateAction.REFUSE
    assert "exact failed-job log is unavailable" in no_log.summary

    no_edits = engine_mod.prepare_fix(
        task,
        _LOG,
        agent_func=lambda *args, **kwargs: FixCandidate(
            action=CandidateAction.PATCH,
            failing_check="tests",
            root_cause="cause",
            reasoning="fix",
            changed_paths=("value.txt",),
        ),
    )
    assert no_edits.action is CandidateAction.REFUSE
    assert "You chose `patch` but changed no files." in no_edits.summary


def test_prepare_fix_rejects_agent_commit(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)

    def committing_agent(task, repo_dir, job_log, **_kwargs):
        repo = Path(repo_dir)
        (repo / "value.txt").write_text("committed\n", encoding="utf-8")
        git(repo, "add", "value.txt")
        git(repo, "commit", "-m", "agent must not commit")
        return FixCandidate(action=CandidateAction.PATCH)

    candidate = engine_mod.prepare_fix(
        _task(head_sha),
        _LOG,
        agent_func=committing_agent,
    )

    assert candidate.action is CandidateAction.REFUSE
    assert "created a commit" in candidate.summary


def test_prepare_fix_sends_a_mixed_port_and_edits_back(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    feedback = []

    def mixed_agent(task, repo_dir, job_log, **kwargs):
        feedback.append(kwargs["feedback"])
        (Path(repo_dir) / "value.txt").write_text("edited\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PORT,
            failing_check="tests",
            root_cause="The branch lacks the upstream repair.",
            reasoning="Port the merged repair.",
            port_commit="b" * 40,
            validation="not authoritative",
        )

    candidate = engine_mod.prepare_fix(
        _task(head_sha),
        _LOG,
        agent_func=mixed_agent,
    )

    assert candidate.action is CandidateAction.REFUSE
    assert "You mixed an upstream port with working-tree edits: choose one." in feedback[1]
    assert "still holds your previous edits" in feedback[1]


def test_a_mistake_in_what_the_agent_hands_back_goes_back_to_it(tmp_path, monkeypatch) -> None:
    """A fix with no root cause is for the agent to complete, not a final refusal."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    feedback = []

    def agent(task, repo_dir, job_log, **kwargs):
        feedback.append(kwargs["feedback"])
        (Path(repo_dir) / "value.txt").write_text("fixed\n", encoding="utf-8")
        # The failing check it left out is the job's, and a field it left empty does not cost a round.
        return FixCandidate(action=CandidateAction.PATCH, root_cause="", reasoning="fix")

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=agent, review_func=lambda *a, **k: (True, "fixes it"),
    )

    assert candidate.action is CandidateAction.PATCH and candidate.failing_check == "tests"
    assert feedback == [""]


def _upstream_commit(source: Path, head_sha: str, content: str = "fixed\n") -> str:
    """A commit on another branch of ``source``, as a merged upstream fix would be."""
    git(source, "checkout", "-q", "-b", "upstream")
    (source / "value.txt").write_text(content, encoding="utf-8")
    git(source, "commit", "-qam", "Fix the value (#1)")
    commit = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", head_sha)
    return commit


def _port_agent(*commits):
    rounds = iter(commits)

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        agent.feedback.append(feedback)
        return FixCandidate(
            action=CandidateAction.PORT,
            failing_check="tests",
            root_cause="The branch lacks the upstream repair.",
            reasoning="Port the merged repair.",
            port_commit=next(rounds),
            validation="model claimed success",
        )

    agent.feedback = []
    return agent


def test_a_port_that_does_not_apply_comes_back_with_its_diff(tmp_path, monkeypatch) -> None:
    """Without the diff the agent cannot adapt the commit it found."""
    source, base_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, base_sha)
    (source / "value.txt").write_text("changed on this branch\n", encoding="utf-8")
    git(source, "commit", "-qam", "Diverge")
    head_sha = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    agent = _port_agent(*[commit] * engine_mod.MAX_ROUNDS)

    engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent)

    assert "Adapt it as a `patch` if it is the right fix" in agent.feedback[1]
    assert "Its diff:" in agent.feedback[1] and "-before\n+fixed" in agent.feedback[1]


def test_prepare_fix_refuses_a_port_without_a_full_sha(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)

    candidate = engine_mod.prepare_fix(
        _task(head_sha),
        _LOG,
        agent_func=_port_agent(*["abc123"] * engine_mod.MAX_ROUNDS),
        review_func=lambda *a, **k: (True, "unused"),
    )

    assert candidate.action is CandidateAction.REFUSE
    assert "not a full commit SHA" in candidate.summary


def test_prepare_fix_accepts_clean_full_sha_port_without_validation(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    reviewed = []

    candidate = engine_mod.prepare_fix(
        _task(head_sha),
        _LOG,
        agent_func=_port_agent(commit),
        review_func=lambda candidate, *a, **k: reviewed.append(candidate.patch) or (True, "fixes it"),
    )

    assert candidate.action is CandidateAction.PORT
    assert candidate.port_commit == commit
    assert candidate.patch == ""
    assert candidate.validation == ""
    # The port was cherry-picked into the checkout for its review.
    assert "+fixed" in reviewed[0]
    assert "Review: fixes it" in candidate.verification


def test_other_issues_are_checked_with_a_ports_change_still_in_the_tree(tmp_path, monkeypatch) -> None:
    """A port's cherry-pick is undone after its round: the check must come first, with its patch."""
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    seen = []

    def other_issues_touched(_task, candidate, repo_dir, *_args, **_kwargs):
        tree = subprocess.run(["git", "-C", repo_dir, "diff", "HEAD"], capture_output=True, text=True).stdout
        seen.append(("+fixed" in candidate.patch, "+fixed" in tree))
        return ()

    monkeypatch.setattr(engine_mod, "other_issues_touched", other_issues_touched)
    engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=_port_agent(commit), review_func=lambda *a, **k: (True, "ok"),
    )

    assert seen == [(True, True)]


def test_a_port_that_does_not_apply_goes_back_to_the_agent(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    agent = _port_agent("b" * 40, commit)

    candidate = engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent)

    assert candidate.action is CandidateAction.PORT
    assert candidate.port_commit == commit
    assert agent.feedback[1].startswith(f"Refusing to port {'b' * 12}:")


def test_a_port_is_tested_and_the_checkout_restored(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    seen = []

    def test(repo_dir, command, timeout):
        seen.append((Path(repo_dir) / "value.txt").read_text())
        return TestRun(passed=True, output="ok")

    def agent(task, repo_dir, job_log, **_kwargs):
        agent.trees.append((Path(repo_dir) / "value.txt").read_text())
        return _port_agent(commit)(task, repo_dir, job_log)

    agent.trees = []
    monkeypatch.setattr(engine_mod, "_verify", lambda candidate, repo_dir, *a, **_k: seen.append(
        (Path(repo_dir) / "value.txt").read_text()) or "it still fails")
    candidate = engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent, test_func=test)

    assert candidate.action is CandidateAction.REFUSE
    # Each round tested the ported content, and each next round started clean.
    assert seen == ["fixed\n"] * engine_mod.MAX_ROUNDS
    assert agent.trees == ["before\n"] * engine_mod.MAX_ROUNDS


def test_prepare_fix_caps_comment_sized_patch(tmp_path, monkeypatch) -> None:
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    suggestion = engine_mod.target_capabilities(TargetKind.SUGGEST)
    monkeypatch.setattr(
        engine_mod,
        "target_capabilities",
        lambda _kind: replace(suggestion, patch_limit=100),
    )

    def large_agent(task, repo_dir, job_log, **_kwargs):
        (Path(repo_dir) / "value.txt").write_text("x" * 1000, encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH,
            failing_check="tests",
            root_cause="cause",
            reasoning="fix",
            changed_paths=("value.txt",),
        )

    candidate = engine_mod.prepare_fix(
        _task(head_sha, kind=TargetKind.SUGGEST),
        _LOG,
        agent_func=large_agent,
    )

    assert candidate.action is CandidateAction.REFUSE
    assert "too large" in candidate.summary
    assert "100 characters" in candidate.summary


def test_prepare_fix_rejects_an_action_disabled_by_target_capabilities(
    tmp_path,
    monkeypatch,
) -> None:
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    capabilities = engine_mod.target_capabilities(TargetKind.UPDATE_PR)
    monkeypatch.setattr(
        engine_mod,
        "target_capabilities",
        lambda _kind: replace(
            capabilities,
            allowed_actions=frozenset(
                {CandidateAction.PORT, CandidateAction.REFUSE}
            ),
        ),
    )

    def patch_agent(task, repo_dir, job_log, **_kwargs):
        (Path(repo_dir) / "value.txt").write_text("after\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH,
            failing_check="tests",
            root_cause="cause",
            reasoning="fix",
            changed_paths=("value.txt",),
        )

    candidate = engine_mod.prepare_fix(
        _task(head_sha),
        _LOG,
        agent_func=patch_agent,
    )

    assert candidate.action is CandidateAction.REFUSE
    assert "patch action is not supported" in candidate.summary


def test_a_file_the_agent_changed_and_did_not_list_is_pointed_out_not_refused(tmp_path, monkeypatch) -> None:
    """The tree is the patch. A list that does not match it used to cost a whole round, of up to two hours."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    reviewed = []

    def agent(task, repo_dir, job_log, **_kwargs):
        (Path(repo_dir) / "value.txt").write_text("fixed\n", encoding="utf-8")
        (Path(repo_dir) / "generated.txt").write_text("incidental\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH,
            failing_check="tests",
            root_cause="cause",
            reasoning="fix",
            changed_paths=("value.txt",),
        )

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=agent,
        review_func=lambda candidate, *a, **k: reviewed.append(candidate.verification) or (True, "both belong"),
    )

    assert candidate.action is CandidateAction.PATCH
    assert candidate.changed_paths == ("generated.txt", "value.txt") and "+incidental" in candidate.patch
    # The reviewer, and the report, are told which file was not listed.
    note = "The patch also changes `generated.txt`, which its author did not list"
    assert note in reviewed[0] and note in candidate.verification


def test_prepare_fix_gives_the_agent_the_whole_job_log(
    tmp_path,
    monkeypatch,
) -> None:
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    seen = {}
    log = "start-" + "x" * 1_000_000 + "-final-error"

    def agent(task, repo_dir, job_log, **_kwargs):
        seen["log"] = job_log
        return FixCandidate(action=CandidateAction.REFUSE, summary="no fix")

    candidate = engine_mod.prepare_fix(_task(head_sha), log, agent_func=agent)

    assert candidate.action is CandidateAction.REFUSE
    # The failing test's own output is often in the middle of a long log.
    assert seen["log"] == log


def test_draft_issue_uses_current_target_sha_with_exact_old_run_evidence(
    tmp_path,
    monkeypatch,
) -> None:
    source, current_sha = _source_repo(tmp_path)
    clone_calls = _install_clone(monkeypatch, source)
    task = _task(current_sha, kind=TargetKind.DRAFT_PR)
    task = replace(
        task,
        failure=replace(task.failure, head_sha="f" * 40),
    )

    candidate = engine_mod.prepare_fix(
        task,
        _LOG,
        agent_func=lambda *args, **kwargs: FixCandidate(
            action=CandidateAction.REFUSE,
            summary="already fixed on the current branch",
        ),
    )

    assert candidate.action is CandidateAction.REFUSE
    assert clone_calls == [("owner/repo", current_sha, 17)]


# --- the feedback loop: test without and with the patch, review, retry -------------

# What a fake author of a test-only patch says the server does.
_SERVER_IS_RIGHT = "`replicationCron` in `src/replication.c` reconnects within a second, as it promises."


def _value_agent(*values, failure_type=None):
    """An agent writing each of ``values`` in turn, recording the feedback it got."""
    from scripts.agent_fix.models import FailureType, ThreadReply

    rounds = iter(values)
    feedback = []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        agent.feedback.append(feedback)
        agent.logs.append(job_log)
        agent.found.append((Path(repo_dir) / "value.txt").read_text(encoding="utf-8"))
        (Path(repo_dir) / "value.txt").write_text(f"{next(rounds)}\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="value check", root_cause="stale value",
            reasoning="set the right value", changed_paths=("value.txt",),
            failure_type=failure_type or FailureType.DETERMINISTIC,
            # A revision answers every thread it was shown.
            replies=tuple(
                ThreadReply(thread.node_id, True, "Done.") for thread in (task.revision.threads if task.revision else ())
            ),
        )

    agent.feedback = feedback
    # The job log and the tree each session was given.
    agent.logs, agent.found = [], []
    return agent


def _prepare(tmp_path, monkeypatch, agent, *, kind=TargetKind.UPDATE_PR, review=None, test=None, log=_LOG):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    return engine_mod.prepare_fix(
        _task(head_sha, kind=kind), log, agent_func=agent,
        review_func=review or (lambda *a, **k: (True, "fixes the stale value")),
        test_func=test or engine_mod.run_test_command,
    )


def test_a_fix_whose_test_passes_with_it_is_accepted(tmp_path, monkeypatch):
    agent = _value_agent("right")
    candidate = _prepare(tmp_path, monkeypatch, agent)
    assert candidate.action is CandidateAction.PATCH
    assert agent.feedback == [""]
    assert "passed, but its output does not count completed loops" in candidate.verification
    assert "Review: fixes the stale value" in candidate.verification


def test_a_ci_fix_that_changes_c_source_is_formatted_as_the_repository_checks_it(tmp_path, monkeypatch):
    """A fix to the server went out as its session typed it, and the repository's format check failed on the
    pull request. Code formats the lines the patch changed, where the branch has a style to format them by."""
    from scripts.agent_fix.models import FailureType

    monkeypatch.setattr(engine_mod.shutil, "which", lambda name: f"/pinned/{name}")
    ran = []

    def agent(task, repo_dir, job_log, **_kwargs):  # noqa: ARG001
        (Path(repo_dir) / "src").mkdir(exist_ok=True)
        (Path(repo_dir) / "src" / "value.c").write_text("int  value;\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="value check", root_cause="stale value",
            reasoning="set the right value", changed_paths=("src/value.c",), failure_type=FailureType.DETERMINISTIC,
        )

    def test(repo_dir, command, timeout):  # noqa: ARG001
        ran.append(command)
        return engine_mod.TestRun(True, "")

    _prepare(tmp_path, monkeypatch, agent, test=test)

    # Only where a style file is found: a release branch without one keeps its lines as they were written.
    assert ran[0] == "/pinned/clang-format -i --fallback-style=none --lines=1:1 -- src/value.c"


def test_a_fix_whose_test_still_fails_goes_back_with_the_output(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    agent = _value_agent("almost", "right")
    candidate = _prepare(tmp_path, monkeypatch, agent)
    assert candidate.action is CandidateAction.PATCH
    assert "With your change" in agent.feedback[1] and "loops=1` could not run the tests" in agent.feedback[1]
    # The round it was accepted on is in the run's log, and not in what is published of the fix.
    assert f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text and "round" not in candidate.verification
    assert "+right" in candidate.patch and "almost" not in candidate.patch


def test_the_next_round_is_told_what_the_last_one_concluded(tmp_path, monkeypatch):
    """Each session starts without the last one's reading of the code."""
    agent = _value_agent("almost", "right")
    candidate = _prepare(tmp_path, monkeypatch, agent)
    assert candidate.action is CandidateAction.PATCH
    assert "The answer that was sent back concluded" in agent.feedback[1]
    assert "- Root cause: stale value\n- Change: set the right value" in agent.feedback[1]
    assert agent.feedback[1].endswith("The working tree still holds your previous edits; revise them.")


def test_a_rejected_review_goes_back_to_the_agent(tmp_path, monkeypatch):
    verdicts = iter([(False, "skips the assertion"), (True, "fixes the cause")])
    agent = _value_agent("right", "right")
    candidate = _prepare(tmp_path, monkeypatch, agent, review=lambda *a, **k: next(verdicts))
    assert candidate.action is CandidateAction.PATCH
    assert agent.feedback[1].startswith("A reviewer rejected the patch: skips the assertion")
    assert agent.feedback[1].endswith("The working tree still holds your previous edits; revise them.")
    # The patch is revised, not written again: the second session finds it in the tree.
    assert agent.found == ["before\n", "right\n"]


_UNNEEDED = "the default branch already bumps the epoch since #4092"


def test_a_rejected_diagnosis_starts_the_next_round_from_the_working_commit(tmp_path, monkeypatch):
    """A patch whose premise is wrong is not refined; the log is read again."""
    verdicts = iter([(False, _UNNEEDED, WRONG_DIAGNOSIS), (True, "fixes the cause")])
    agent = _value_agent("right", "right")
    candidate = _prepare(tmp_path, monkeypatch, agent, review=lambda *a, **k: next(verdicts))

    assert candidate.action is CandidateAction.PATCH
    # The second session does not find the first one's patch in the tree.
    assert agent.found == ["before\n", "before\n"]
    told = agent.feedback[1]
    assert told.startswith(f"A reviewer rejected the diagnosis: {_UNNEEDED}")
    assert "Your previous session's diagnosis was rejected, and its patch with it" in told
    assert "- Root cause: stale value\n- Change: set the right value" in told
    # Both ways out are results: the log is still the evidence, and it is still given.
    assert "the failed job's log, which is still the evidence" in told
    assert "an existing change already fixes the failure" in told and "no cause" in told
    assert told.endswith("The working tree was reset to the working commit; it holds no earlier edits.")
    assert agent.logs == [_LOG, _LOG]


def test_a_patch_that_fails_its_test_after_a_rejected_diagnosis_is_revised_like_any_other(tmp_path, monkeypatch):
    verdicts = iter([(False, _UNNEEDED, WRONG_DIAGNOSIS), (True, "fixes the cause")])
    agent = _value_agent("right", "almost", "right")
    candidate = _prepare(tmp_path, monkeypatch, agent, review=lambda *a, **k: next(verdicts))

    assert candidate.action is CandidateAction.PATCH
    # Only the round after the rejected diagnosis starts clean: the one after it finds the patch that failed.
    assert agent.found == ["before\n", "before\n", "almost\n"]
    assert "rejected the diagnosis" not in agent.feedback[2]
    assert agent.feedback[2].endswith("The working tree still holds your previous edits; revise them.")


def test_a_refusal_after_a_rejected_diagnosis_is_the_result_and_says_what_the_review_found(tmp_path, monkeypatch):
    rounds = iter([None, FixCandidate(action=CandidateAction.REFUSE, summary="#4092 already fixes it here.")])
    patching = _value_agent("right")

    def agent(task, repo_dir, job_log, **kwargs):
        return next(rounds) or patching(task, repo_dir, job_log, **kwargs)

    candidate = _prepare(tmp_path, monkeypatch, agent, review=lambda *a, **k: (False, _UNNEEDED, WRONG_DIAGNOSIS))

    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused and candidate.undiagnosed
    assert candidate.summary == "#4092 already fixes it here."
    assert f"An earlier attempt: A reviewer rejected the diagnosis: {_UNNEEDED}" in candidate.verification


def test_a_patch_sent_back_only_for_how_it_is_written_does_not_spend_a_round(tmp_path, monkeypatch, caplog):
    """A field of the answer named in the cause, like a comment too long, goes back before anything is run or
    reviewed: two of three rounds went on that, and a fix that needed all three opened nothing."""
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    caplog.set_level("INFO")

    def naming(values, names):
        def agent(task, repo_dir, job_log, **kwargs):
            made = values(task, repo_dir, job_log, **kwargs)
            return replace(made, root_cause="The value in failing_check is stale") if next(names) else made
        return agent

    values = _value_agent("almost", "almost", "almost", "almost", "right")
    candidate = _prepare(tmp_path, monkeypatch, naming(values, iter([True, False, True, False, False])))

    assert candidate.action is CandidateAction.PATCH and f"accepted, as round 3 of {engine_mod.MAX_ROUNDS}" in caplog.text
    assert [feedback.split(",")[0] for feedback in values.feedback[1::2]] == ["Your `root_cause` names `failing_check`"] * 2

    # Twice only: after that each one is a round, so an author that never rewords it still ends.
    (tmp_path / "again").mkdir()
    values = _value_agent(*["right"] * 5)
    refused = _prepare(tmp_path / "again", monkeypatch, naming(values, iter([True] * 5)))
    assert refused.summary.startswith("None of 3 attempts passed its test and review. Last: Your `root_cause` names")
    # Without the line on what the tree holds, which is for the next session and not for a maintainer.
    assert "working tree" not in refused.summary and "working tree" in values.feedback[-1]
    # A cause no check or review ever read, here one sent back for its wording, is not what the rounds found.
    assert refused.root_cause == ""
    assert len(values.feedback) == 5


def test_a_refusal_after_a_rejected_patch_is_not_one_after_a_rejected_diagnosis(tmp_path, monkeypatch):
    """Only a review that turns down the diagnosis leaves the cause unestablished; one that turns down a patch does not."""
    rounds = iter([None, FixCandidate(action=CandidateAction.REFUSE, summary="This branch never had the fault.")])
    patching = _value_agent("right")

    def agent(task, repo_dir, job_log, **kwargs):
        return next(rounds) or patching(task, repo_dir, job_log, **kwargs)

    candidate = _prepare(tmp_path, monkeypatch, agent, review=lambda *a, **k: (False, "skips the assertion"))

    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused and not candidate.undiagnosed
    assert "An earlier attempt" not in candidate.verification



def test_rounds_that_end_on_a_rejected_diagnosis_say_the_cause_was_not_established(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    agent = _value_agent("right", "right", "right")
    candidate = _prepare(tmp_path, monkeypatch, agent, review=lambda *a, **k: (False, _UNNEEDED, WRONG_DIAGNOSIS))

    assert candidate.action is CandidateAction.REFUSE and not candidate.agent_refused
    assert candidate.summary == (
        "No diagnosis of the failure held up in review, so its cause is not established and no fix was made. "
        f"Last: A reviewer rejected the diagnosis: {_UNNEEDED}"
    )
    # A patch a reviewer kept sending back for its lines passed its tests: it is kept, as a draft that says so.
    (tmp_path / "again").mkdir()
    sent_back = _prepare(tmp_path / "again", monkeypatch, _value_agent("right", "right", "right"),
                         review=lambda *a, **k: (False, "skips the assertion"))
    assert sent_back.action is CandidateAction.PATCH
    assert sent_back.draft_why == "Not approved by the bot's reviewer: skips the assertion"
    # What the patch was written for is kept with it; a diagnosis the review rejected is not.
    assert sent_back.root_cause == "stale value" and candidate.root_cause == ""
    # Nor is one that a review rejected in an earlier round and the later rounds only repeated.
    (tmp_path / "once").mkdir()
    reviews = iter([(False, _UNNEEDED, WRONG_DIAGNOSIS), (False, "skips the assertion"), (False, "skips the assertion")])
    repeated = _prepare(tmp_path / "once", monkeypatch, _value_agent("right", "right", "right"),
                        review=lambda *a, **k: next(reviews))
    assert repeated.action is CandidateAction.REFUSE and repeated.draft_why == ""
    assert repeated.summary.startswith("None of 3 attempts passed its test and review.") and repeated.root_cause == ""


def test_a_suggestion_is_reviewed_but_its_code_is_never_run(tmp_path, monkeypatch):
    test = []
    candidate = _prepare(tmp_path, monkeypatch, _value_agent("right"), kind=TargetKind.SUGGEST,
                         test=lambda *a: test.append(a) or TestRun(True, ""))
    assert candidate.action is CandidateAction.PATCH
    assert test == []


def test_no_new_round_starts_without_time_to_finish_it(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 60)
    agent = _value_agent("almost", "right")
    # A failed attempt, which a follow-up retries, not a refusal that retires the job.
    with pytest.raises(RuntimeError, match=r"^Ran out of time after 1 round\(s\)\."):
        _prepare(tmp_path, monkeypatch, agent)
    assert len(agent.feedback) == 1


# --- existing fixes, and the command that verifies the patch -----------------

from scripts.agent_fix.models import FailedTest  # noqa: E402
from scripts.agent_fix.prior_fixes import PriorFix  # noqa: E402
from scripts.agent_fix.verification import LOOPS, VerifyPlan  # noqa: E402

_LOG_WITH_FAILURE = (
    "2026-10-15T01:33:46.2219673Z [err]: value is right in tests/unit/value.tcl\n"
    "Expected 'before' to be equal to 'right'\n"
)


def _with_plan(monkeypatch, seen=None):
    def plan_for(repo_dir, tests, *, scheduled, job=None):
        if seen is not None:
            seen.update(tests=tests, scheduled=scheduled, job=job)
        # The loop count rides along as an argument, not a comment: under load
        # the whole command is one line, where a comment would hide its end.
        notes = ("The failed job could not host the fix, so a plain build stands in for it.",) if job is None else ()
        return VerifyPlan(
            build="true",
            test=f'test "$(head -1 value.txt)" = right && : loops={LOOPS}',
            notes=notes,
            tests=tests,
        )

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)


def test_a_failure_nothing_can_run_gets_a_fix_that_is_reviewed_and_said_not_to_be_run(tmp_path, monkeypatch):
    """A job that failed outside any test, with nothing upstream to port.

    People fixed each with a few lines read from the log. The bot may propose
    one, but never as tested: it is reviewed, and published as not run.
    """
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)
    agent, reviewed, timeouts = _value_agent("right"), [], []

    def recording_agent(*args, timeout, **kwargs):
        timeouts.append(timeout)
        return agent(*args, **kwargs)

    def review(candidate, *_args, **_kwargs):
        reviewed.append(candidate.verification)
        return True, "reads right"

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=recording_agent, review_func=review,
        test_func=lambda *_args: pytest.fail("nothing is run"),
    )

    assert candidate.action is CandidateAction.PATCH and candidate.not_run
    assert engine_mod._NOT_RUN in candidate.verification and engine_mod._NOT_RUN in reviewed[0]
    assert "passed" not in candidate.verification and "Review: reads right" in candidate.verification
    # The review still gets its time after the agent.
    assert timeouts[0] <= engine_mod.PREPARE_BUDGET_S - engine_mod._REVIEW_RESERVE_S


def test_a_backport_branch_never_gets_a_fix_that_was_not_run(tmp_path, monkeypatch):
    """There only an upstream change is accepted, and with nothing to port there is no fix."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)

    candidate = engine_mod.prepare_fix(
        _backport(_task(head_sha)), _LOG, agent_func=lambda *a, **k: pytest.fail("no edit"),
    )

    assert candidate.action is CandidateAction.REFUSE and not candidate.not_run
    assert "could not be checked" in candidate.summary


def _runs_value_check(results):
    """A test runner that evaluates the plan command, recording each run."""
    def run(repo_dir, command, timeout):
        outcome = engine_mod.run_test_command(repo_dir, command, timeout)
        report = (
            "\n".join(["[ok]: value is right (1 ms)"] * 40) if outcome.passed
            else "[err]: value is right in tests/unit/value.tcl"
        )
        if "loops=" in command:  # not the build, which runs first and alone
            loops = command.split("loops=", 1)[-1].split()[0]
            results.append(((Path(repo_dir) / "value.txt").read_text().splitlines()[0], loops))
        return TestRun(outcome.passed, outcome.output, report)

    return run


def test_the_fix_is_verified_with_the_jobs_command(tmp_path, monkeypatch):
    """The fix is run with the plan made from the failed job, and the same loops are then run without it."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    seen, runs = {}, []
    _with_plan(monkeypatch, seen)
    agent = _value_agent("right")
    contexts = []

    def recording_agent(*args, **kwargs):
        contexts.append(kwargs["context"])
        return agent(*args, **kwargs)

    task = _task(head_sha)
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("value is right", "tests/unit/value.tcl"),)))
    candidate = engine_mod.prepare_fix(
        task, _LOG_WITH_FAILURE, agent_func=recording_agent,
        test_func=_runs_value_check(runs),
    )

    assert candidate.action is CandidateAction.PATCH
    assert seen["tests"] == (FailedTest("value is right", "tests/unit/value.tcl"),)
    # With the fix once, for the reviewer. Approved, once more and looped; then the same loops with the fix taken out.
    assert runs == [("right", "1"), ("right", "1"), ("right", "40"), ("before", "40")]
    assert contexts[0].verification.startswith("Code checks your change with")
    assert contexts[0].verified_by_code
    # The agent is told before it starts what a change to product source has to bring.
    assert engine_mod._PRODUCT_NEEDS_TEST in contexts[0].verification
    assert "passed 40 loop(s)" in candidate.verification
    # What is published is what ran, with the plan's note, not what the agent was told.
    assert "Code checks" not in candidate.verification
    assert candidate.verification.count("a plain build stands in for it") == 1


def test_a_detector_issue_for_a_c_unit_test_is_verified_with_gtest(tmp_path, monkeypatch):
    """The whole path: the issue's test, located in the checkout, repeated by name with the real planner."""
    source, head_sha = _source_repo(tmp_path)
    (source / "src" / "unit").mkdir(parents=True)
    (source / "src" / "unit" / "Makefile").write_text("test-unit:\n", encoding="utf-8")
    (source / "src" / "unit" / "test_crc64.cpp").write_text("TEST(Crc64Test, TestCrc64) {}\n", encoding="utf-8")
    (source / "deps" / "gtest-parallel").mkdir(parents=True)
    (source / "deps" / "gtest-parallel" / "gtest_parallel.py").write_text("", encoding="utf-8")
    git(source, "add", "src", "deps")
    git(source, "commit", "-m", "unit test")
    head_sha = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    runs, contexts = [], []

    def gtest_runner(repo_dir, command, timeout):
        """A unit-test binary whose verdict is value.txt's content."""
        if "gtest_parallel.py" not in command:
            assert command.startswith("make ")  # the build, which runs first and alone
            return TestRun(True, "")
        assert "gtest_parallel.py ./valkey-unit-gtests --timeout_per_test 300 --repeat=" in command
        assert "--gtest_filter=Crc64Test.TestCrc64)" in command  # a PR's run: no --accurate
        value = (Path(repo_dir) / "value.txt").read_text().splitlines()[0]
        runs.append((value, command.split("--repeat=", 1)[1].split()[0]))
        if value == "right":
            repeats = int(runs[-1][1])
            return TestRun(True, "", "\n".join(f"[{n}/{repeats}] Crc64Test.TestCrc64 (1 ms)" for n in range(1, repeats + 1)))
        return TestRun(False, "", "src/unit/test_crc64.cpp:29: Failure\n[  FAILED  ] Crc64Test.TestCrc64 (0 ms)")

    agent = _value_agent("right")

    def recording_agent(*args, **kwargs):
        contexts.append(kwargs["context"])
        return agent(*args, **kwargs)

    task = _task(head_sha, kind=TargetKind.DRAFT_PR)
    task = replace(task, failure=replace(
        task.failure, issue_number=7, pr_number=0,
        failed_tests=(FailedTest("Crc64Test.TestCrc64", "test_crc64.cpp"),),
    ))
    candidate = engine_mod.prepare_fix(task, _LOG, agent_func=recording_agent, test_func=gtest_runner)

    assert candidate.action is CandidateAction.PATCH
    assert runs == [("right", "1"), ("right", "1"), ("right", "40"), ("before", "40")]
    assert "--repeat=40 --gtest_filter=Crc64Test.TestCrc64)`" in contexts[0].verification
    assert "passed 40 loop(s)" in candidate.verification
    # The one failing line stands for a run that stopped there.
    assert "Without the fix, the test failed 1 of 1 loop(s); with it, 0 of 40." in candidate.verification


def test_a_flaky_fix_is_verified_with_a_flakes_loops(tmp_path, monkeypatch):
    from scripts.agent_fix.models import FailureType

    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    runs = []
    _with_plan(monkeypatch)
    task = _task(head_sha)
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("value is right", "tests/unit/value.tcl"),)))
    candidate = engine_mod.prepare_fix(
        task, _LOG_WITH_FAILURE, agent_func=_value_agent("right", failure_type=FailureType.FLAKY),
        test_func=_runs_value_check(runs),
    )

    assert candidate.action is CandidateAction.PATCH
    assert runs == [("right", "1"), ("right", "1"), ("right", "40"), ("before", "40")]


def test_a_fix_that_does_not_stop_the_failure_goes_back(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    agent = _value_agent("almost", "right")

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG_WITH_FAILURE, agent_func=agent,
        test_func=_runs_value_check([]),
    )

    assert candidate.action is CandidateAction.PATCH
    assert "the failing test still fails within 1 loop(s)" in agent.feedback[1]


def _fails_without_the_fix(runs, failed=3):
    """A runner whose test passes every loop with the fix, and fails ``failed`` of them without it."""
    def run(repo_dir, command, _timeout):
        if "loops=" not in command:  # the build, which runs first and alone
            return TestRun(True, "")
        value = (Path(repo_dir) / "value.txt").read_text().splitlines()[0]
        loops = int(command.split("loops=", 1)[-1].split()[0])
        runs.append((value, loops))
        bad = 0 if value == "right" else min(failed, loops)
        report = ["[err]: value is right in tests/unit/value.tcl"] * bad + ["[ok]: value is right (1 ms)"] * (loops - bad)
        return TestRun(not bad, "", "\n".join(report))

    return run


def test_a_fix_is_run_without_it_too_and_both_counts_are_reported(tmp_path, monkeypatch):
    """A test that fails once in hundreds of runs passes 40 loops without any fix: the report says which it was."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    runs, reviewed = [], []
    task = _task(head_sha)
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("value is right", "tests/unit/value.tcl"),)))

    def review(candidate, *_args, **_kwargs):
        reviewed.append(candidate.verification)
        return True, "ok"

    candidate = engine_mod.prepare_fix(
        task, _LOG_WITH_FAILURE, agent_func=_value_agent("right"), review_func=review,
        test_func=_fails_without_the_fix(runs),
    )

    assert runs == [("right", 1), ("right", 1), ("right", 40), ("before", 40)]
    # The fix is put back: the patch is still the one that was checked.
    assert candidate.action is CandidateAction.PATCH and "+right" in candidate.patch
    counts = "Without the fix, the test failed 3 of 40 loop(s); with it, 0 of 40."
    assert counts in candidate.verification.splitlines()
    # The reviewer read the fix after one run of its test: the loops followed its approval.
    assert "passed 1 loop(s)." in reviewed[0] and "Without the fix" not in reviewed[0]
    assert "passed 1 loop(s)." not in candidate.verification


def test_a_test_that_does_not_fail_without_the_fix_either_is_said_so_and_the_fix_stands(tmp_path, monkeypatch):
    """A flaky test rarely fails on demand: that is a result, and the fix is still reviewed and published."""
    runs = []
    candidate = _prepare(
        tmp_path, monkeypatch, _value_agent("right"), test=_fails_without_the_fix(runs, failed=0), log=_LOG_WITH_FAILURE,
    )

    assert candidate.action is CandidateAction.PATCH
    assert runs[-1] == ("before", 40)
    assert (
        "Without the fix, the same 40 loop(s) did not fail either, so passing them does not show that the fix works."
        in candidate.verification.splitlines()
    )


def test_the_run_without_the_fix_is_made_once_for_all_rounds(tmp_path):
    """The code without the fix is the same in every round, and so is what its loops show."""
    repo, candidate = _fixed_checkout(tmp_path)
    runs, unfixed = [], {}

    def run(repo_dir, command, _timeout):
        if command != "make":
            runs.append(((Path(repo_dir) / "value.txt").read_text().strip(), command.rsplit(" ", 1)[-1]))
        return TestRun(True, "", "\n".join(["[ok]: t (1 ms)"] * 40))

    for _round in range(2):
        checks: list[str] = []
        assert engine_mod._verify(candidate, repo, _LOOPED, run, time.monotonic() + 7200, checks, unfixed=unfixed) == ""
        assert sum(line.startswith("Without the fix") for line in checks) == 1

    assert runs == [("right", "1"), ("right", "40"), ("before", "40"), ("right", "1"), ("right", "40")]


def test_a_candidate_the_review_turns_down_is_not_looped(tmp_path, monkeypatch, caplog):
    """Three rounds each looped their test for the fix and without it, and the review turned each down for what
    it read in the patch: the loops showed it nothing."""
    caplog.set_level("INFO")
    verdicts = iter([(False, "skips the assertion"), (True, "fixes the cause")])
    runs, timeouts = [], []

    def review(*_args, timeout, **_kwargs):
        timeouts.append(timeout)
        return next(verdicts)

    candidate = _prepare(
        tmp_path, monkeypatch, _value_agent("right", "right"), review=review,
        test=_fails_without_the_fix(runs, failed=0), log=_LOG_WITH_FAILURE,
    )

    assert candidate.action is CandidateAction.PATCH and f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text
    # The first round ran its test once. The second, approved, ran it once more, looped, and without the fix.
    assert runs == [("right", 1), ("right", 1), ("right", 1), ("right", 40), ("before", 40)]
    assert candidate.verification.count("Without the fix") == 1
    # The loops that follow a review keep their time through it.
    assert max(timeouts) <= engine_mod.PREPARE_BUDGET_S - engine_mod._LOOP_BUDGET_S


def _conversations(tmp_path, monkeypatch, verdicts):
    """A fix that is sent back until ``verdicts`` run out: the candidate, and for each session the conversation
    it was given to take up ("" for one that starts) and whether it was sent feedback."""
    answers, seen = iter(verdicts), []
    writes = _value_agent(*["right"] * len(verdicts))

    def agent(task, repo_dir, job_log, *, session=None, feedback="", **kwargs):
        seen.append((session.id, bool(feedback)))
        session.id = session.id or f"conversation-{len(seen)}"
        return writes(task, repo_dir, job_log, feedback=feedback, **kwargs)

    candidate = _prepare(
        tmp_path, monkeypatch, agent, review=lambda *a, **k: next(answers),
        test=_fails_without_the_fix([], failed=0), log=_LOG_WITH_FAILURE,
    )
    return candidate, seen


def test_a_fix_that_is_sent_back_is_taken_up_in_the_same_conversation(tmp_path, monkeypatch, caplog):
    """A patch sent back for the length of a comment went to a new session, which read the log, the guide and
    the code again for a quarter of an hour to shorten it."""
    caplog.set_level("INFO")
    candidate, seen = _conversations(tmp_path, monkeypatch, [(False, "the comment narrates the fix"), (True, "fine")])

    assert candidate.action is CandidateAction.PATCH and f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text
    assert seen == [("", False), ("conversation-1", True)]


def test_a_rejected_diagnosis_starts_a_conversation_of_its_own(tmp_path, monkeypatch):
    """No revision of that patch is the fix, and a session that wrote it would defend it: the next one reads the
    log again, told what the review found."""
    wrong = (False, "The log shows another cause.", WRONG_DIAGNOSIS)
    candidate, seen = _conversations(tmp_path, monkeypatch, [wrong, (True, "fine")])

    assert candidate.action is CandidateAction.PATCH
    assert seen == [("", False), ("", True)]


def test_a_candidate_whose_loops_fail_after_its_approval_goes_back(tmp_path, monkeypatch, caplog):
    """The review reads a candidate that passed once. One that then fails a loop is not accepted on that word."""
    caplog.set_level("INFO")
    runs, reviews = [], []

    def run(repo_dir, command, _timeout):
        if "loops=" not in command:
            return TestRun(True, "")
        loops = int(command.split("loops=", 1)[-1].split()[0])
        runs.append(loops)
        # The first candidate passes one run and fails in its loops; the second passes them.
        flaky = loops > 1 and runs.count(40) == 1
        report = ["[err]: value is right in tests/unit/value.tcl"] if flaky else ["[ok]: value is right (1 ms)"] * loops
        return TestRun(not flaky, "", "\n".join(report))

    def review(candidate, *_args, **_kwargs):  # noqa: ARG001
        reviews.append(candidate.verification)
        return True, "fixes the cause"

    agent = _value_agent("right", "right")
    candidate = _prepare(tmp_path, monkeypatch, agent, review=review, test=run, log=_LOG_WITH_FAILURE)

    assert candidate.action is CandidateAction.PATCH and f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text
    assert agent.feedback[1].startswith("With your change, the failing test still fails within 40 loop(s)")
    # Each round was read before its loops, and the report carries one review: the round's that passed them.
    assert len(reviews) == 2 and candidate.verification.count("Review: ") == 1


def _runs_wider(alone, block, whole=True, tests=(FailedTest("value is right", "tests/unit/value.tcl"),)):
    """A plan that runs its test alone, then in its block, then in its file, and a runner that gives each its results in
    turn: None is a run the clock stopped, "" one the harness failed, and "crash" one the server's crash ended."""
    plans = [
        VerifyPlan(build="make", test=f"{name} --fastfail loops={LOOPS}", tests=tests) for name in ("alone", "block", "whole")
    ]
    plan = replace(plans[0], fallback=replace(plans[1], fallback=replace(plans[2], single_run=True)))
    results = {"alone": alone, "block": block, "whole": whole}

    def run(_repo, command, timeout):
        name, _, loops = command.removeprefix("make").removeprefix(" && ").partition(" loops=")
        name = name.removesuffix(" --fastfail")
        if not name:
            return TestRun(True, "")
        run.names.append(name)
        turns = results[name] if isinstance(results[name], list) else [results[name]]
        passed = turns.pop(0) if len(turns) > 1 else turns[0]
        if passed is None:
            return TestRun(False, f"timed out after {timeout}s", timed_out=True)
        if passed == "":
            return TestRun(False, "couldn't open socket: connection refused")
        if passed == "crash":
            return TestRun(False, "crashed by signal: 11", crashed=True)
        report = "\n".join(f"[ok]: {test.name} (1 ms)" if passed else f"[err]: {test.name} in {test.file}" for test in tests)
        return TestRun(passed, report, "\n".join([report] * int(loops)), seconds=1.0)

    run.names = []
    return plan, run


@pytest.mark.parametrize(("alone", "block", "ran"), [
    ([True, False, True], True, ["alone"]), ([True, False, True], None, ["alone"]), ([True, "crash", True], True, ["alone"]),
    (False, [True, False, True], ["alone", "block"]),
])
def test_an_approved_fix_whose_test_then_fails_goes_back_whatever_a_wider_run_shows(tmp_path, monkeypatch, alone, block, ran):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    plan, run = _runs_wider(alone, block)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: plan)
    monkeypatch.setattr(engine_mod, "_verify_product_change", lambda *_args: "")
    agent = _value_agent("right", "right, and why")

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG_WITH_FAILURE, agent_func=agent,
        review_func=lambda *_args, **_kwargs: (True, "fixes the cause"), test_func=run,
    )

    assert candidate.action is CandidateAction.PATCH and "+right, and why" in candidate.patch
    assert agent.feedback[1].startswith("With your change, ") and f"`make && {ran[-1]}" in agent.feedback[1]
    assert sorted(set(run.names)) == ran


@pytest.mark.parametrize("rounds", ["one", "two"])
def test_an_approved_fix_is_kept_when_only_a_wider_run_can_say_that_its_test_passes(tmp_path, monkeypatch, rounds):
    """The harness failed once after the review, or the test of a later round needs what comes before it in its file."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    plan, run = _runs_wider([True, ""] if rounds == "one" else [True, False], True)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: plan)
    monkeypatch.setattr(engine_mod, "_verify_product_change", lambda *_args: "")
    verdicts = iter([(True, "fixes the cause")] if rounds == "one" else [(False, "too short"), (True, "fixes the cause")])
    agent = _value_agent("right", "right, and why")

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG_WITH_FAILURE, agent_func=agent, review_func=lambda *_args, **_kwargs: next(verdicts), test_func=run,
    )

    assert candidate.action is CandidateAction.PATCH and not candidate.draft_why
    assert len(agent.feedback) == (1 if rounds == "one" else 2) and "block" in run.names


def test_a_test_gets_no_wider_run_after_the_review_than_the_one_it_passed_by_before_it(tmp_path, monkeypatch):
    repo, _candidate = _fixed_checkout(tmp_path, "tests/unit/a.tcl")
    (Path(repo) / "tests" / "unit" / "a.tcl").write_text('right\ntest "New one" {\n    waits\n}\n', encoding="utf-8")
    candidate = FixCandidate(action=CandidateAction.PATCH, patch=engine_mod.tree_patch(repo))
    new = (FailedTest("New one", "tests/unit/a.tcl"),)

    def ran(plan, run, **follows):
        monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: plan)
        run.names.clear()
        failed = engine_mod._verify_added_tests(
            _task("a" * 40), candidate, repo, run, time.monotonic() + 7200, [], None, **follows,
        )
        return failed, list(run.names)

    for alone, block, names in (([True, False], True, ["alone"]), (False, [True, False], ["alone", "block"])):
        plan, run = _runs_wider(alone, block, tests=new)
        passed: list[VerifyPlan] = []
        assert ran(plan, run, once=True, passed=passed) == ("", names)
        failed, again = ran(plan, run, reviewed=True, passed=passed)
        assert failed.startswith("Your patch adds `New one` in `tests/unit/a.tcl`, which does not pass.") and again == names

    # One that passed only in its file has its file again.
    plan, run = _runs_wider(False, False, tests=new)
    passed = []
    assert ran(plan, run, once=True, passed=passed) == ("", ["alone", "block", "whole"])
    assert ran(plan, run, reviewed=True, passed=passed)[0] == ""


def _loops_failing_once(runs):
    """A runner whose test passes every single run, and fails the first looped run made of it."""
    def run(repo_dir, command, _timeout):  # noqa: ARG001
        if "loops=" not in command:
            return TestRun(True, "")
        loops = int(command.split("loops=", 1)[-1].split()[0])
        runs.append(loops)
        flaky = loops > 1 and runs.count(40) == 1
        report = ["[err]: value is right in tests/unit/value.tcl"] if flaky else ["[ok]: value is right (1 ms)"] * loops
        return TestRun(not flaky, "", "\n".join(report))

    return run


def test_a_candidate_nobody_read_whose_loops_fail_goes_back_too(tmp_path, monkeypatch):
    """A review that runs out of time leaves a candidate to loop for its draft. Loops that fail are no draft,
    and no end of the attempt either: the author is told of them."""
    answers = iter([AgentTimeout("the review agent failed (exit 1): timeout after 900s"), (True, "fixes the cause")])

    def review(*_args, **_kwargs):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    agent = _value_agent("right", "right")
    candidate = _prepare(
        tmp_path, monkeypatch, agent, kind=TargetKind.DRAFT_PR, review=review, test=_loops_failing_once([]),
        log=_LOG_WITH_FAILURE,
    )

    assert candidate.action is CandidateAction.PATCH and candidate.draft_why == ""
    assert agent.feedback[1].startswith("With your change, the failing test still fails within 40 loop(s)")


@pytest.mark.parametrize("hangs", ["the build", "the test", "the loops"])
def test_a_run_that_hangs_after_an_approval_goes_back_with_time_left_to_answer_it(tmp_path, monkeypatch, hangs):
    """The test had passed in seconds before the review. After it, one run waited for all the hours that were left, and
    the fix was accepted with "No time was left", or its author told with no time for an answer."""
    hung = []

    def once_after_the_first_review(command, reviews):
        kind = "the loops" if "--loops 40" in command else "the test" if "--loops 1 " in command else "the build"
        if reviews and kind == hangs and not hung:
            hung.append(command)
            return True
        return False

    candidate, reviews = _rounds_of_a_fix(tmp_path, monkeypatch, [(True, "fine")] * 2, hangs=once_after_the_first_review)

    assert candidate.action is CandidateAction.PATCH and candidate.draft_why == "" and len(reviews) == 2
    assert candidate.patch == reviews[1] != reviews[0]
    assert "passed 40 loop(s)" in candidate.verification and engine_mod._NOT_LOOPED not in candidate.verification


def test_a_fix_its_review_approved_is_not_lost_to_an_earlier_draft(tmp_path, monkeypatch):
    """The second round's fix was approved, and the clock ran out in the build that follows a review: what was
    opened was the first round's, which the review had turned down."""
    verdicts = [(False, "It hides the failure."), (True, "fine")]
    # The second review ends with less time left than a build takes.
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 2600)
    accepted, reviews = _rounds_of_a_fix(tmp_path / "fix", monkeypatch, verdicts, build_s=280.0)

    assert accepted.draft_why == "" and len(reviews) == 2 and accepted.patch == reviews[1] != reviews[0]
    assert engine_mod._NOT_LOOPED in accepted.verification and "half-built" not in accepted.patch

    # One that requires its loops is made again, and is not given up for the draft either.
    monkeypatch.setattr(engine_mod, "_fix_loop", partial(engine_mod._fix_loop, min_loops=engine_mod.UPSTREAM_MIN_LOOPS))
    with pytest.raises(RuntimeError, match="did not finish in the time left"):
        _rounds_of_a_fix(tmp_path / "upstream", monkeypatch, verdicts, build_s=280.0)
    # Nor when what follows its review hangs until no time is left for another round.
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 3600)
    with pytest.raises(RuntimeError, match="Ran out of time after .* it waits for something that does not come"):
        _rounds_of_a_fix(tmp_path / "hung", monkeypatch, verdicts, hangs=lambda _command, reviews: len(reviews) == 2)


def test_a_review_leaves_the_loops_their_time_and_is_never_cut_short_for_them():
    budget, reserve = engine_mod._LOOP_BUDGET_S, engine_mod._REVIEW_RESERVE_S

    def given(left, loops_follow=True):
        return engine_mod._review_time(time.monotonic() + left, loops_follow)

    # With room for both, the loops keep their budget and the review has the rest.
    assert abs(given(budget + 2 * reserve) - 2 * reserve) <= 1
    # With less, the review keeps its own time, and the loops what is over.
    assert abs(given(reserve + 600) - reserve) <= 1 and abs(given(reserve - 600) - (reserve - 600)) <= 1
    # Where no loops follow, the review may use all of it.
    assert abs(given(budget + 2 * reserve, loops_follow=False) - (budget + 2 * reserve)) <= 1


# --- a fix to product source: a test has to fail without it -------------------------

_ADDED_TEST = "tests/unit/value.tcl"


def _product_fix_task(head_sha: str) -> FixTask:
    task = _task(head_sha)
    return replace(task, failure=replace(task.failure, failed_tests=(FailedTest("value is right", _ADDED_TEST),)))


def test_a_product_fix_whose_failing_test_fails_every_run_without_it_needs_no_other_test(tmp_path, monkeypatch):
    """A failing test that reaches the defect every run is already the test of the fix."""
    monkeypatch.setattr(engine_mod, "_verify_product_change", _REAL_VERIFY_PRODUCT_CHANGE)
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    runs = []

    candidate = engine_mod.prepare_fix(
        _product_fix_task(head_sha), _LOG_WITH_FAILURE, agent_func=_value_agent("right"),
        test_func=_runs_value_check(runs),
    )

    assert candidate.action is CandidateAction.PATCH
    # After the one run for the reviewer: once with the patch, then every run of the evidence without its
    # product change. The loops follow the review.
    assert runs[1:2 + engine_mod.EVIDENCE_RUNS] == [("right", "1")] + [("before", "1")] * engine_mod.EVIDENCE_RUNS
    assert runs[-2:] == [("right", "40"), ("before", "40")]
    # In the report the loops still come first, as they did when they ran first.
    lines = candidate.verification.splitlines()
    assert next(at for at, line in enumerate(lines) if "passed 40 loop(s)" in line) < next(
        at for at, line in enumerate(lines) if "fails without the change" in line)
    assert (
        "The failing test, `value is right`, fails without the change to `value.txt` (3 of 3 runs) and passes with it."
        in candidate.verification.splitlines()
    )


def _flaky_runner(seen):
    """The failing test passes whatever the tree holds, as a flaky one mostly does; an added test tells the fix."""
    def run(repo_dir, command, _timeout):
        if "loops=" not in command:  # the build
            return TestRun(True, "")
        fixed = (Path(repo_dir) / "value.txt").read_text().splitlines()[0] == "right"
        added = (Path(repo_dir) / _ADDED_TEST).exists()
        seen.append((fixed, added))
        report = ["[ok]: value is right (1 ms)"]
        if added:
            report.append("[ok]: value is fixed (1 ms)" if fixed else f"[err]: value is fixed in {_ADDED_TEST}")
        return TestRun(fixed or not added, "", "\n".join(report))

    return run


def _product_fix_agent(*, with_test: bool):
    """A fix to ``value.txt``; with its own test from the start, or only once it is sent back for one."""
    feedback_seen = []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        feedback_seen.append(feedback)
        (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
        changed = ["value.txt"]
        if with_test or feedback:
            (Path(repo_dir) / _ADDED_TEST).parent.mkdir(parents=True, exist_ok=True)
            (Path(repo_dir) / _ADDED_TEST).write_text('test "value is fixed" {\n    assert_fixed\n}\n', encoding="utf-8")
            changed.append(_ADDED_TEST)
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="value check", root_cause="stale value",
            reasoning="set the right value", changed_paths=tuple(changed),
        )

    agent.feedback = feedback_seen
    return agent


def test_a_product_fix_brings_a_test_that_fails_without_it_and_passes_with_it(tmp_path, monkeypatch):
    """The server fix, with a test built to fail without it."""
    monkeypatch.setattr(engine_mod, "_verify_product_change", _REAL_VERIFY_PRODUCT_CHANGE)
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    seen = []
    agent = _product_fix_agent(with_test=True)

    candidate = engine_mod.prepare_fix(
        _product_fix_task(head_sha), _LOG_WITH_FAILURE, agent_func=agent, test_func=_flaky_runner(seen),
    )

    assert candidate.action is CandidateAction.PATCH and agent.feedback == [""]
    assert candidate.changed_paths == (_ADDED_TEST, "value.txt")
    # Only the product change is left out: the patch's own test stays, and fails every run there.
    assert [run for run in seen if run == (False, True)] == [(False, True)] * engine_mod.EVIDENCE_RUNS
    assert (
        "A test the patch adds, `value is fixed`, fails without the change to `value.txt` (3 of 3 runs) and passes with it."
        in candidate.verification.splitlines()
    )
    assert "+right" in candidate.patch and '+test "value is fixed"' in candidate.patch


def test_a_product_fix_with_no_test_that_fails_without_it_goes_back_for_one(tmp_path, monkeypatch, caplog):
    """The failing test passes without the fix too: nothing shows that the change to the product is the fix."""
    caplog.set_level("INFO")
    monkeypatch.setattr(engine_mod, "_verify_product_change", _REAL_VERIFY_PRODUCT_CHANGE)
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    agent = _product_fix_agent(with_test=False)

    candidate = engine_mod.prepare_fix(
        _product_fix_task(head_sha), _LOG_WITH_FAILURE, agent_func=agent, test_func=_flaky_runner([]),
    )

    assert agent.feedback[1].startswith(
        "Your patch changes `value.txt`, and nothing shows that change is the fix: without it, `true && test"
    )
    assert "passes. The failing test only meets the defect by chance. Add a test that reaches it on purpose" in agent.feedback[1]
    assert candidate.action is CandidateAction.PATCH and f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text
    assert "A test the patch adds, `value is fixed`, fails without the change to `value.txt`" in candidate.verification


@pytest.mark.parametrize(("results", "seen"), [
    # Now and then is chance, not a test of the defect.
    ([TestRun(False, "", "[err]: t in tests/unit/a.tcl"), TestRun(True, "", "[ok]: t (1 ms)"),
      TestRun(False, "", "[err]: t in tests/unit/a.tcl")],
     "without it, no test failed every one of 3 runs of `true && true`"),
    # Nor is a build the test's own file breaks, or a server that does not start.
    ([TestRun(False, "a.c:1:5: error: unknown type name bool", "")],
     "fails, but not on a test's own assertion"),
])
def test_a_test_that_does_not_fail_every_run_on_its_own_assertion_is_not_the_test_of_a_product_fix(tmp_path, results, seen):
    repo, candidate = _fixed_checkout(tmp_path)
    candidate = replace(candidate, changed_paths=("value.txt",))
    without = iter(results)

    def run(repo_dir, _command, _timeout):
        fixed = (Path(repo_dir) / "value.txt").read_text() == "right\n"
        return TestRun(True, "", "[ok]: t (1 ms)") if fixed else next(without)

    feedback = _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, repo, _LOOPED, run, time.monotonic() + 600, [], None,
    )

    assert feedback.startswith("Your patch changes `value.txt`") and seen in feedback
    # The patch passed its tests, and nothing shows it is the fix: a missing proof, said as one.
    assert isinstance(feedback, engine_mod._NoProof)
    assert (Path(repo) / "value.txt").read_text() == "right\n"


def _without_product_change(tmp_path, results):
    """What the check makes of ``results``, the runs with the product change taken out: (feedback, checks)."""
    repo, candidate = _fixed_checkout(tmp_path)
    candidate = replace(candidate, changed_paths=("value.txt",))
    without, checks = iter(results), []

    def run(repo_dir, _command, _timeout):
        fixed = (Path(repo_dir) / "value.txt").read_text() == "right\n"
        return TestRun(True, "", "[ok]: t (1 ms)") if fixed else next(without)

    feedback = _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, repo, _LOOPED, run, time.monotonic() + 600, checks, None,
    )
    assert (Path(repo) / "value.txt").read_text() == "right\n"
    return feedback, checks


def test_a_crash_before_any_test_gave_a_result_is_not_a_test_failing_without_the_product_change(tmp_path):
    """Without the product change the tree may simply not start: that says nothing about a test."""
    crashed = TestRun(False, "=== VALKEY BUG REPORT START ===\ncrashed by signal: 11", "", crashed=True)

    feedback, checks = _without_product_change(tmp_path, [crashed] * engine_mod.EVIDENCE_RUNS)

    assert checks == []
    assert feedback.startswith(
        "Your patch changes `value.txt`. Without that change, `true && true` crashed before any test gave a result"
    )
    # Said apart from a test that does not fail without the change, which asks for another test.
    assert "nothing shows that change is the fix" not in feedback and "crashed by signal: 11" in feedback


@pytest.mark.parametrize("report", [
    # runtest's own line for the test, as --durable reports a crash under it.
    "[err]: t in tests/unit/a.tcl",
    # The test client lost its server while the test ran: the stack names the test.
    '[exception]: Executing test client: I/O error reading reply.\n"test "t" {',
])
def test_a_crash_the_report_ties_to_a_test_is_that_test_failing_without_the_product_change(tmp_path, report):
    crashed = TestRun(False, "crashed by signal: 11", report, crashed=True)

    feedback, checks = _without_product_change(tmp_path, [crashed] * engine_mod.EVIDENCE_RUNS)

    assert feedback == ""
    assert checks == [
        "The failing test, `t`, fails without the change to `value.txt` (3 of 3 runs) and passes with it.",
    ]


def test_a_crash_in_one_run_does_not_stand_for_the_test_failing_in_it(tmp_path):
    """Every run has to show the test's own failure: a crash with no result is not one of them."""
    failed = TestRun(False, "", "[err]: t in tests/unit/a.tcl")
    crashed = TestRun(False, "crashed by signal: 11", "", crashed=True)

    feedback, checks = _without_product_change(tmp_path, [failed, crashed, failed])

    assert checks == [] and "no test failed every one of 3 runs" in feedback


def test_a_filtered_command_that_crashed_before_any_test_ran_falls_back_to_the_tests_whole_file(tmp_path, monkeypatch):
    """A crash with no result says nothing about the test, so the next plan is tried, as for a run that cannot reach it."""
    repo, candidate = _fixed_checkout(tmp_path)
    candidate = replace(candidate, changed_paths=("value.txt",))
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: _chain())
    seen, checks = [], []
    crashed = TestRun(False, "crashed by signal: 11", "", crashed=True)

    def run(repo_dir, command, _timeout):
        name = command.split(" && ")[-1].split()[0]
        if (Path(repo_dir) / "value.txt").read_text() == "right\n":
            return TestRun(True, "", "[ok]: t (1 ms)")
        seen.append(name)
        return crashed if name in ("only", "isolated") else TestRun(False, "", "[err]: t in tests/unit/a.tcl")

    feedback = _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, repo, _chain(), run, time.monotonic() + 600, checks, None,
    )

    assert seen == ["only", "isolated", "whole", "whole", "whole"]
    assert feedback == ""
    assert checks == [
        "The failing test, `t`, fails without the change to `value.txt` (3 of 3 runs) and passes with it.",
    ]


def test_a_test_that_passes_only_in_its_whole_file_is_run_there_without_the_product_change_too(tmp_path, monkeypatch):
    """Alone it fails for want of an earlier test's setup, with the change or without: that is no test of the change."""
    repo, candidate = _fixed_checkout(tmp_path)
    candidate = replace(candidate, changed_paths=("value.txt",))
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: _chain())
    seen, checks = [], []

    def run(repo_dir, command, _timeout):
        if command == "make":
            return TestRun(True, "")
        name = command.split(" && ")[-1].split()[0]
        seen.append(((Path(repo_dir) / "value.txt").read_text().strip(), name))
        if name == "whole":
            return TestRun(True, "", "[ok]: t (1 ms)")
        return TestRun(False, "", "[err]: t in tests/unit/a.tcl")

    feedback = _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, repo, _chain(), run, time.monotonic() + 600, checks, None,
    )

    # One pass of the whole file does not tell such a test from a flaky one whose fix does not hold: three do.
    assert seen == [("right", "only"), ("right", "isolated"), *[("right", "whole")] * 3, ("before", "whole")]
    assert checks == []
    assert feedback.startswith(
        "Your patch changes `value.txt`, and nothing shows that change is the fix: without it, `make && whole` passes."
    )


def test_a_command_that_ran_the_tests_only_without_the_product_change_has_to_pass_with_it(tmp_path, monkeypatch):
    """Without the change the filtered command crashed before any result, and the whole file failed: with the change, so does it."""
    repo, candidate = _fixed_checkout(tmp_path)
    candidate = replace(candidate, changed_paths=("value.txt",))
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: _chain())
    crashed = TestRun(False, "crashed by signal: 11", "", crashed=True)
    checks = []

    def run(repo_dir, command, _timeout):
        name = command.split(" && ")[-1].split()[0]
        fixed = (Path(repo_dir) / "value.txt").read_text() == "right\n"
        if name == "whole":
            return TestRun(False, "", "[err]: t in tests/unit/a.tcl")
        return TestRun(True, "", "[ok]: t (1 ms)") if fixed else crashed

    feedback = _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, repo, _chain(), run, time.monotonic() + 600, checks, None,
    )

    assert checks == []
    assert feedback.startswith(
        "Your patch changes `value.txt`. Without that change, `make && only` gave no result for the tests, so "
        "`make && whole` ran in its place, and with the change `make && whole` does not pass"
    )
    # The tests do not pass with the patch: that is no missing proof, though it begins as one does.
    assert not isinstance(feedback, engine_mod._NoProof)
    assert (Path(repo) / "value.txt").read_text() == "right\n"


def test_a_runner_flag_cannot_be_evidence_of_a_product_fix(tmp_path, monkeypatch):
    repo, candidate = _fixed_checkout(tmp_path)
    candidate = replace(candidate, changed_paths=("value.txt",))
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: _LOOPED)
    checks = []

    def run(_repo, command, _timeout):
        if command == "make" or "--fastfail" in command:
            return TestRun(True, "", "[ok]: t (1 ms)")
        return TestRun(False, "", "[err]: t in tests/unit/a.tcl")

    feedback = _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, repo, _LOOPED, run, time.monotonic() + 600, checks, None,
    )

    assert "make && only --loops 1" in feedback
    assert not checks


def test_a_later_command_is_run_with_the_product_change_only_before_its_failures_count(tmp_path, monkeypatch):
    """Without the change every command crashed before a result: nothing is credited, so nothing more is run with it."""
    repo, candidate = _fixed_checkout(tmp_path)
    candidate = replace(candidate, changed_paths=("value.txt",))
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: _chain())
    crashed = TestRun(False, "crashed by signal: 11", "", crashed=True)
    fixed_runs = []

    def run(repo_dir, command, _timeout):
        if (Path(repo_dir) / "value.txt").read_text() == "right\n":
            fixed_runs.append(command)
            return TestRun(True, "", "[ok]: t (1 ms)")
        return crashed

    feedback = _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, repo, _chain(), run, time.monotonic() + 600, [], None,
    )

    assert feedback.startswith("Your patch changes `value.txt`. Without that change, `make && whole` crashed")
    assert fixed_runs == ["make", "make && only"]


def test_a_run_that_passed_counts_for_nothing_whatever_its_output_holds(tmp_path):
    """A wrapper that retries the tests exits 0 with the failed attempt's lines still in its output."""
    failed = TestRun(False, "", "[err]: t in tests/unit/a.tcl")
    retried = TestRun(True, "", "[err]: t in tests/unit/a.tcl\n[ok]: t (1 ms)")

    feedback, checks = _without_product_change(tmp_path, [failed, retried, retried])

    assert checks == [] and "no test failed every one of 3 runs" in feedback


def test_a_failing_test_the_patch_also_changes_is_reported_as_changed(tmp_path):
    """The report says whose test told the fix: the failing test as it was, or one the patch touched."""
    source, _ = _source_repo(tmp_path)
    (source / "tests" / "unit").mkdir(parents=True)
    (source / "tests" / "unit" / "a.tcl").write_text('test "t" {\n    assert_old\n}\n', encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "the test")
    (source / "tests" / "unit" / "a.tcl").write_text('test "t" {\n    assert_new\n}\n', encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    candidate = FixCandidate(
        action=CandidateAction.PATCH, patch=engine_mod.tree_patch(str(source)),
        changed_paths=("tests/unit/a.tcl", "value.txt"),
    )
    seen, checks = [], []

    def run(repo_dir, _command, _timeout):
        fixed = (Path(repo_dir) / "value.txt").read_text() == "right\n"
        seen.append((fixed, "assert_new" in (Path(repo_dir) / "tests" / "unit" / "a.tcl").read_text()))
        return TestRun(fixed, "", "[ok]: t (1 ms)" if fixed else "[err]: t in tests/unit/a.tcl")

    assert _REAL_VERIFY_PRODUCT_CHANGE(
        _task("a" * 40), candidate, str(source), _LOOPED, run, time.monotonic() + 600, checks, None,
    ) == ""

    # The test stays as the patch has it while the product change is out.
    assert seen[-engine_mod.EVIDENCE_RUNS:] == [(False, True)] * engine_mod.EVIDENCE_RUNS
    assert checks == [
        "A test the patch changes, `t`, fails without the change to `value.txt` (3 of 3 runs) and passes with it.",
    ]


def test_only_a_fix_written_here_for_a_failing_test_is_asked_for_a_test_of_its_product_change(tmp_path):
    """A merged commit was reviewed where it merged; a revision and a labelled issue's change have rules of their own."""
    from scripts.agent_fix.models import Revision

    task = _task("a" * 40)
    written = FixCandidate(action=CandidateAction.PATCH, changed_paths=("src/server.c", "tests/unit/a.tcl"))
    no_run = lambda *_args: pytest.fail("nothing is run")  # noqa: E731

    for exempt_task, candidate, plan in (
        (task, replace(written, adapts="d" * 40), _LOOPED),
        (task, replace(written, action=CandidateAction.PORT, changed_paths=()), _LOOPED),
        (task, replace(written, changed_paths=("tests/unit/a.tcl",)), _LOOPED),
        (replace(task, revision=Revision(title="t", body="", base_sha="b" * 40, threads=())), written, _LOOPED),
        (replace(task, request=IssueRequest(number=7, title="t", body="")), written, _LOOPED),
        # A job that failed in its build names no test, and its build is the check.
        (task, written, VerifyPlan(build="make", test="", build_only=True)),
    ):
        assert _REAL_VERIFY_PRODUCT_CHANGE(
            exempt_task, candidate, str(tmp_path), plan, no_run, time.monotonic() + 600, [], None,
        ) == ""


def test_existing_fixes_and_the_test_guide_reach_the_agent_and_the_report(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    searched = {}

    def find(repo_dir, tests, *, tested_sha, issue_number, paths):
        searched.update(tests=tests, tested_sha=tested_sha, issue_number=issue_number, paths=paths)
        return (PriorFix(sha="c" * 40, subject="Deflake value test (#9)", date="2026-10-01",
                         reasons=("names the test `value is right`",), named=True),)

    monkeypatch.setattr(engine_mod, "find_prior_fixes", find)
    monkeypatch.setattr(engine_mod, "render_prior_fixes", lambda repo_dir, fixes: "full detail")
    contexts = []

    def agent(task, repo_dir, job_log, **kwargs):
        contexts.append(kwargs["context"])
        return FixCandidate(action=CandidateAction.REFUSE, summary="Already fixed upstream.")

    task = _task(head_sha)
    task = replace(
        task,
        failure=replace(task.failure, repo_full_name="valkey-io/valkey", issue_number=12),
        target=replace(task.target, repo_full_name="valkey-io/valkey"),
    )
    candidate = engine_mod.prepare_fix(task, _LOG_WITH_FAILURE, agent_func=agent)

    assert searched == {
        "tests": (FailedTest("value is right", "tests/unit/value.tcl"),),
        "tested_sha": head_sha,
        "issue_number": 12,
        "paths": (),
    }
    context = contexts[0]
    assert context.prior_fixes_detail == "full detail"
    assert "tests/README.md" in context.guide  # points the agent at the checkout's own docs
    assert candidate.action is CandidateAction.REFUSE
    # The list is the agent's to read: nothing in it is a finding, and the report says nothing of it.
    assert "Deflake value test" not in candidate.verification and "fixes found" not in candidate.verification


def test_the_failures_record_in_ci_reaches_the_agent_with_the_commits_between_its_runs(tmp_path, monkeypatch):
    """The plan step has the runs and no checkout; the fix job has the checkout, and its agent may have no shell."""
    from scripts.agent_fix.models import CiHistory, CiRun

    source, passed_on = _source_repo(tmp_path)
    (source / "src").mkdir()
    (source / "src" / "value.c").write_text("changed\n", encoding="utf-8")
    git(source, "add", "src/value.c")
    git(source, "commit", "-qm", "Read the value once")
    failed_on = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    contexts = []

    def agent(task, repo_dir, job_log, **kwargs):
        contexts.append(kwargs["context"])
        return FixCandidate(action=CandidateAction.REFUSE, summary="no")

    history = CiHistory(
        workflow="daily", event="schedule", branch="main", job="tests", caller="",
        tests=(FailedTest("value is right", "tests/unit/value.tcl"),),
        runs=(
            CiRun(run_id=42, created="2026-03-02 00:10", sha=failed_on, job="failure", failed_in=(("tests",),)),
            CiRun(run_id=41, created="2026-03-01 00:10", sha=passed_on, job="success", failed_in=((),)),
        ),
    )

    engine_mod.prepare_fix(replace(_task(failed_on), ci_history=history), _LOG_WITH_FAILURE, agent_func=agent)
    engine_mod.prepare_fix(_task(failed_on), _LOG_WITH_FAILURE, agent_func=agent)

    record = contexts[0].ci_history
    assert f"run 42 (the failed run) on `{failed_on[:12]}`: `tests` ended as `failure`" in record
    assert "the commits between runs 41 and 42" in record and "Read the value once: changes `src/`" in record
    # A failure whose record could not be looked up is fixed without one.
    assert contexts[1].ci_history == ""


def test_a_fix_that_skips_the_failing_test_is_sent_back(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    built, ran = TestRun(True, ""), TestRun(True, "", "[ok]: value is right (1 ms)")
    calls = iter([
        built, TestRun(True, "", ""),  # with the fix: nothing ran
        built, ran,  # once, for the reviewer
        built, ran, ran,
        ran,  # the loops again, without the fix
    ])
    agent = _value_agent("skip it", "right")

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG_WITH_FAILURE, agent_func=agent,
        test_func=lambda *a: next(calls),
    )

    assert candidate.action is CandidateAction.PATCH
    assert "passed without running the failing test" in agent.feedback[1]
    # A skip is right for a test that cannot apply, and code cannot check one: that is a refusal, with the tag.
    assert "When the test cannot apply where it failed, refuse, and say which tag it needs and why." in agent.feedback[1]


def test_a_harness_error_with_the_fix_is_not_reported_as_the_same_failure(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    built, ran = TestRun(True, ""), TestRun(True, "", "[ok]: value is right (1 ms)")
    calls = iter([
        built, TestRun(False, "", "[exception]: Executing test client: broken pipe"),
        built, ran,  # once, for the reviewer
        built, ran, ran,
        ran,  # the loops again, without the fix
    ])
    agent = _value_agent("broken", "right")

    engine_mod.prepare_fix(
        _task(head_sha), _LOG_WITH_FAILURE, agent_func=agent,
        test_func=lambda *a: next(calls),
    )

    assert "could not run the tests" in agent.feedback[1]
    assert "still fails" not in agent.feedback[1]


def test_switching_from_a_patch_to_a_port_discards_the_patch(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    patch_then_port = iter([_value_agent("almost"), _port_agent(commit)])
    # Round 1's patch fails its own test, so only the port reaches review.
    verdicts = iter([(True, "the upstream fix")])

    def agent(*args, **kwargs):
        return next(patch_then_port)(*args, **kwargs)

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=agent,
        review_func=lambda *a, **k: next(verdicts),
        test_func=lambda repo_dir, command, timeout: TestRun("almost" not in (Path(repo_dir) / "value.txt").read_text(), ""),
    )

    assert candidate.action is CandidateAction.PORT
    assert candidate.port_commit == commit


def test_a_timed_out_command_leaves_no_process_behind(tmp_path):
    marker = tmp_path / "still-running"
    result = engine_mod.run_test_command(
        str(tmp_path), f"(sleep 3; touch {marker}) & sleep 30", timeout=1,
    )

    assert not result.passed and "timed out" in result.output
    import time

    time.sleep(3.5)
    assert not marker.exists()


def test_a_command_stopped_after_the_server_crashed_is_a_crash(tmp_path):
    """The run that follows ends an attempt at a crash nobody reported, with nothing said of it: stopped by the clock, it
    was a test that fails, and its output went on to the log."""
    result = engine_mod.run_test_command(str(tmp_path), "echo '=== VALKEY BUG REPORT START: Cut & paste'; sleep 30", 2)
    assert result.timed_out and result.crashed
    assert not engine_mod.run_test_command(str(tmp_path), "echo started; sleep 30", 2).crashed


def test_a_timed_out_command_reports_what_it_had_printed(tmp_path):
    """The loops a test finished before the clock ended them are counted from the report."""
    result = engine_mod.run_test_command(str(tmp_path), "echo '[ok]: t (1 ms)'; echo '[ok]: t (2 ms)'; sleep 30", timeout=1)

    assert result.timed_out and result.output == "timed out after 1s"
    assert result.report == "[ok]: t (1 ms)\n[ok]: t (2 ms)"


def test_a_timed_out_command_run_as_the_account_is_stopped_through_it(tmp_path, monkeypatch):
    """The command sits under root's sudo or runuser, which the runner may not signal."""
    from contextlib import contextmanager

    @contextmanager
    def handed_to(user, root):
        yield str(tmp_path)

    def no_signal(*_args):
        raise PermissionError("Operation not permitted")

    killed = []
    monkeypatch.setattr(engine_mod, "isolated_user", lambda: "agent-fix")
    monkeypatch.setattr(engine_mod, "handed_to", handed_to)
    monkeypatch.setattr(
        engine_mod,
        "as_user",
        lambda user, env, argv, home, cwd, network: SimpleNamespace(
            argv=["sh", "-c", "exec sleep 2"],
            env={},
        ),
    )
    monkeypatch.setattr(engine_mod.os, "killpg", no_signal)
    monkeypatch.setattr(engine_mod, "kill_all", killed.append)

    result = engine_mod.run_test_command(str(tmp_path), "make test", timeout=1)

    assert result.timed_out and not result.passed
    assert killed == ["agent-fix"]


def test_the_agent_leaves_time_to_verify_and_review(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    timeouts = []

    def agent(task, repo_dir, job_log, *, timeout, **_kwargs):
        timeouts.append(timeout)
        return FixCandidate(action=CandidateAction.REFUSE, summary="no")

    engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent)

    assert timeouts[0] <= engine_mod.PREPARE_BUDGET_S - engine_mod._VERIFY_RESERVE_S
    # Nor may one session use the whole budget: a candidate that fails its test gets another round.
    assert timeouts[0] == engine_mod._MAX_AGENT_ROUND_S
    assert engine_mod.PREPARE_BUDGET_S - engine_mod._MAX_AGENT_ROUND_S - engine_mod._VERIFY_RESERVE_S \
        >= engine_mod._MIN_ROUND_S


def test_the_review_reads_what_the_checks_found(tmp_path, monkeypatch):
    reviewed = []

    def review(candidate, *_args, **_kwargs):
        reviewed.append(candidate.verification)
        return True, "ok"

    candidate = _prepare(tmp_path, monkeypatch, _value_agent("right"), review=review)

    # One run of the test, before the review; what its loops showed after it is in the report.
    assert reviewed[0].endswith("passed 1 loop(s).")
    assert "passed, but its output does not count completed loops" in candidate.verification


# --- where a change already merged upstream comes first ------------------------

def _backport(task: FixTask) -> FixTask:
    return replace(task, policy=FixPolicy.BACKPORT)


def _adapting_agent(adapts: str, path: str = "value.txt", text: str = "fixed\nkept for this branch\n"):
    """An agent whose patch is the upstream commit's line ("fixed") and one of its own, unless ``text`` says otherwise."""
    def agent(task, repo_dir, job_log, *, feedback="", context=None, **_kwargs):  # noqa: ARG001
        agent.feedback.append(feedback)
        agent.contexts.append(context)
        (Path(repo_dir) / path).write_text(text, encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="value check", root_cause="the branch lacks the fix",
            reasoning="adapt the upstream fix", changed_paths=(path,), adapts=adapts, server_behaviour=_SERVER_IS_RIGHT,
        )

    agent.feedback, agent.contexts = [], []
    return agent


def test_a_backport_branch_takes_a_fix_of_its_own_where_none_is_upstream(tmp_path, monkeypatch):
    """A release branch's flake is fixed where it fails: 16 of 17 fixes people pushed there were hand-written.

    The report says the default branch does not have the fix.
    """
    source, head_sha = _source_repo(tmp_path)
    _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    (source / "tests").mkdir()
    agent = _adapting_agent("", "tests/value.tcl")

    candidate = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=agent)

    assert agent.contexts[0].upstream_first and agent.feedback == [""]
    assert candidate.action is CandidateAction.PATCH and candidate.adapts == ""
    assert "the default branch does not have it" in candidate.verification


def test_the_guide_for_a_failed_job_says_where_a_server_defect_is_fixed_and_how_much_a_comment_says():
    guide = " ".join(engine_mod.guide_for("valkey-io/valkey", failed_job=True).split())

    assert "fix the server and leave the test as its coverage" in guide
    # What only this repository can say: which programs the server is, and how its log marks a failure.
    assert "The server here is every program built from `src/`, a command-line tool that a test runs" in guide
    assert "The log marks a failed test `[err]` and a test client's failure `[exception]`" in guide
    assert "no correct test could pass without it" not in guide
    assert "Comments follow `DEVELOPMENT_GUIDE.md`" in guide and "one to three lines" not in guide
    # The rule as code holds it: every Tcl file under tests/, a helper's too, and not the two it leaves.
    assert "In a Tcl file under `tests/`, code sends back a comment of more than three lines that a fix or a new test adds" in guide
    assert "a helper's documentation too" in guide and "and a C function you add is documented" in guide
    assert "It leaves the comment a file you add opens with, and a revision's, which its reviewer decides." in guide
    assert "It does not mean leaving the same fault in the tests beside the one that failed" in guide
    # Three fixes put the wait in other files and missed the two tests beside the failing one.
    assert "A test has the same fault when it makes the same assumption the failing one did. Start with its own file." in guide
    assert "replace the approach with one that cannot race" in guide
    assert "A wait with no deadline hangs the suite" in guide and "helper goes beside the helpers it resembles" in guide
    assert "bring a test that reaches it on purpose" in guide


def test_the_guide_does_not_forbid_what_the_repositorys_own_guidelines_ask_for():
    """A session reads both. Where they disagreed it had two instructions, and code and the reviewer held it to
    the bot's: a log line and a `DEBUG` command only as a last resort, never a larger budget."""
    guide = " ".join(engine_mod.guide_for("valkey-io/valkey", failed_job=True).split())

    assert "Where a command reports the state (a reply, an `INFO` field), wait on that." in guide
    assert "Where none does, a log line and the `DEBUG` commands the checklist names are its ordinary tools." in guide
    assert "for a state no command shows" not in guide
    assert "A larger budget is the fix for a wait on real state that ran out of time" in guide
    assert "It is not the fix for a sleep, or for a bound on elapsed time that stands in for a state" in guide
    assert "Do not tune it" not in guide
    # Where the bot is stricter than the repository, it says so and why.
    assert "A skip is for a test that cannot apply, as the checklist says of platform features, never for a race." in guide
    assert "Do not skip the failing test: code checks a fix by running it." in guide
    # Its tests are not to depend on their order, so the guide does not say that they may: a name is kept for code.
    assert "Do not reorder" not in guide and "Leave a test's name as it is: code runs the failing test" in guide
    assert "`AGENTS.md` lets a task that clearly requires it change vendored code, and a fix the bot writes is not one" in guide
    assert "maintainers sent the bot's longer ones back" in guide


def test_the_guide_ends_with_the_repositorys_own_guidelines_from_its_default_branch(tmp_path, monkeypatch):
    """Naming their paths was not enough: 2% of sessions opened tests/README.md, 95% read the guide handed to them.

    And a release branch cut before a guideline was written does not have it.
    """
    source, head_sha = _source_repo(tmp_path)
    git(source, "checkout", "-q", "-b", "upstream")
    for path, text in (("AGENTS.md", "Keep changes minimal and easy to backport.\n"),
                       ("tests/README.md", "the default branch's test readme\n"),
                       (".github/instructions/integration-tests.instructions.md", "Tests should not depend on execution order.\n")):
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text(text, encoding="utf-8")
        git(source, "add", path)
    git(source, "commit", "-qm", "Write the guidelines")
    git(source, "checkout", "-q", head_sha)
    # The release branch has an older test readme of its own, and no AGENTS.md.
    (source / "tests").mkdir(exist_ok=True)
    (source / "tests" / "README.md").write_text("the release branch's older readme\n", encoding="utf-8")
    # And a guideline that the default branch does not have.
    (source / "DEVELOPMENT_GUIDE.md").write_text("written on the release branch alone\n", encoding="utf-8")
    git(source, "add", "tests/README.md", "DEVELOPMENT_GUIDE.md")
    git(source, "commit", "-qm", "An older readme")
    release_head = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "guide_for", lambda _repo, **_kwargs: "# The bot's policy\n")
    agent = _adapting_agent("", "tests/value.tcl")

    engine_mod.prepare_fix(_backport(_task(release_head)), _LOG, agent_func=agent)

    guide = agent.contexts[0].guide
    assert guide.startswith("# The bot's policy\n") and "# The repository's own guidelines" in guide
    assert "## The repository's `AGENTS.md`\n\nKeep changes minimal and easy to backport." in guide
    assert "the default branch's test readme" in guide and "the release branch's older readme" not in guide
    # What its automated review holds a pull request to, which the other documents do not all say.
    assert "`.github/instructions/integration-tests.instructions.md`\n\nTests should not depend on execution order." in guide
    assert "what it tells the repository's automated review to do on a pull request is not for you" in guide
    # One the default branch does not have is no authority, though the checkout has it.
    assert "DEVELOPMENT_GUIDE.md" not in guide and "written on the release branch alone" not in guide


def test_without_a_default_branch_to_read_the_checkouts_own_guidelines_stand_in(tmp_path, monkeypatch):
    (tmp_path / "AGENTS.md").write_text("from the checkout\n", encoding="utf-8")
    monkeypatch.setattr(engine_mod, "default_branch_ref", lambda _repo: "")

    assert "## The repository's `AGENTS.md`\n\nfrom the checkout" in engine_mod.repository_guidelines(str(tmp_path))
    assert engine_mod.repository_guidelines(str(tmp_path / "nowhere")) == ""


def test_a_backport_fix_is_shown_what_the_other_release_branches_changed(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    asked = []
    monkeypatch.setattr(engine_mod, "sibling_branch_changes",
                        lambda _repo, paths, **kwargs: asked.append((paths, kwargs)) or "# Release branch `9.1`\n")
    task = _backport(_task(head_sha))
    task = replace(task, target=replace(task.target, branch="agent/backport/sweep/main"))
    backport, general = _adapting_agent(""), _adapting_agent("")

    engine_mod.prepare_fix(task, _LOG, agent_func=backport)
    engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=general)

    assert backport.contexts[0].sibling_changes == "# Release branch `9.1`\n"
    assert asked[0][1] == {
        "own_branch": "agent/backport/sweep/main", "base_branch": "main", "compared_with": "", "skip": (),
    }
    assert len(asked) == 1
    assert general.contexts[0].sibling_changes == ""
    assert backport.contexts[0].pending_fixes == ""


def test_a_sweep_fix_is_shown_the_ci_sweep_prs_fixes_and_their_siblings(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    asked = []
    monkeypatch.setattr(engine_mod, "sibling_branch_changes",
                        lambda _repo, _paths, **kwargs: asked.append((kwargs["own_branch"], kwargs["compared_with"]))
                        or f"# {kwargs['own_branch']}\n")
    monkeypatch.setattr(engine_mod, "pending_fixes", lambda _repo, branch: f"# `{branch}`\n")
    task = _backport(_task(head_sha))
    task = replace(task, target=replace(
        task.target, branch="agent/backport/sweep/main", fix_branch="agent/backport/ci-sweep/main",
    ))
    agent = _adapting_agent("")

    engine_mod.prepare_fix(task, _LOG, agent_func=agent)

    # The other CI-sweep branches against their sweeps, so their backports are not shown twice.
    assert asked == [("agent/backport/sweep/main", ""), ("agent/backport/ci-sweep/main", "agent/backport/sweep")]
    context = agent.contexts[0]
    assert context.sibling_changes == "# agent/backport/sweep/main\n# agent/backport/ci-sweep/main\n"
    assert context.pending_fixes == "# `agent/backport/ci-sweep/main`\n"


def test_a_closed_ci_sweep_prs_fixes_are_neither_pending_nor_siblings(tmp_path, monkeypatch):
    """8.0's CI-sweep pull request was closed, yet its fix was read as pending and every 8.0 failure after it was refused."""
    source, head_sha = _source_repo(tmp_path)
    _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    skipped = []
    monkeypatch.setattr(engine_mod, "sibling_branch_changes",
                        lambda _repo, _paths, **kwargs: skipped.append(kwargs["skip"]) or "")
    monkeypatch.setattr(engine_mod, "pending_fixes", lambda *_a: pytest.fail("read a closed PR's fixes"))
    closed = ("agent/backport/ci-sweep/main", "agent/backport/ci-sweep/9.0")
    task = _backport(_task(head_sha))
    task = replace(task, target=replace(
        task.target, branch="agent/backport/sweep/main", fix_branch=closed[0], closed_fix_branches=closed,
    ))
    agent = _adapting_agent("")

    engine_mod.prepare_fix(task, _LOG, agent_func=agent)

    assert agent.contexts[0].pending_fixes == ""
    assert skipped == [closed, closed]


def test_a_backport_branch_takes_a_patch_that_adapts_a_merged_upstream_commit(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)

    candidate = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=_adapting_agent(commit))

    assert candidate.action is CandidateAction.PATCH
    assert candidate.adapts == commit and "+kept for this branch" in candidate.patch
    assert "the default branch does not have it" not in candidate.verification


def test_an_adaptation_may_write_other_lines_where_its_commit_writes_its_own(tmp_path, monkeypatch):
    """It replaces what the commit replaces: one that a reviewer accepted shared 12% of its added lines.

    Upstream asserted a listpack encoding within 16 bytes; the release branch has a hashtable there
    and three allocations, so its adaptation asserted that within 48, under a comment of its own.
    """
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    agent = _adapting_agent(commit, text="fixed the way this branch needs\n# and says why\n")

    candidate = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=agent)

    assert candidate.action is CandidateAction.PATCH and candidate.adapts == commit


@pytest.mark.parametrize(("path", "accepted"), [
    ("tests/unit/value.tcl", True), ("tests/support/server.tcl", True), ("src/unit/test_value.cpp", True),
    ("src/server.c", False), ("deps/libvalkey/src/net.c", False), ("Makefile", False),
])
def test_a_backport_branchs_own_fix_may_change_tests_and_the_harness_only(tmp_path, monkeypatch, path, accepted):
    """Product source changes on a release branch only by a commit merged upstream.

    Two replayed fixes rewrote how the server masks a signal around fork() on 8.0 and 7.2, with no
    upstream commit behind them and nothing here able to run the valgrind job that failed.
    """
    source, head_sha = _source_repo(tmp_path)
    _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        agent.feedback.append(feedback)
        target = Path(repo_dir) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("a fix of the branch's own\n", encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, failing_check="value check", root_cause="a race",
                            reasoning="fix it here", changed_paths=(path,), server_behaviour=_SERVER_IS_RIGHT)

    agent.feedback = []
    candidate = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=agent)

    if accepted:
        assert candidate.action is CandidateAction.PATCH and agent.feedback == [""]
    else:
        assert candidate.action is CandidateAction.REFUSE
        assert f"changes `{path}` without being one" in agent.feedback[1]
        assert "fix the test or the test harness" in agent.feedback[1]


def test_a_backport_branch_takes_product_source_from_an_upstream_commit(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    (source / "src").mkdir()
    (source / "src" / "server.c").write_text("before\n", encoding="utf-8")
    git(source, "add", "src/server.c")
    git(source, "commit", "-qm", "Add the server")
    head_sha = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", "-b", "upstream")
    (source / "src" / "server.c").write_text("fixed\n", encoding="utf-8")
    git(source, "commit", "-qam", "Fix the server")
    commit = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", "--detach", head_sha)
    _install_clone(monkeypatch, source)
    agent = _adapting_agent(commit, "src/server.c")

    candidate = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=agent)

    assert candidate.action is CandidateAction.PATCH and candidate.adapts == commit


@pytest.mark.parametrize(("adapts", "path", "text"), [
    # Every hand-written fix pushed to a backport branch changed a file that unported upstream commits
    # change too: naming one of them adapts nothing unless the patch is its change.
    ("upstream", "value.txt", "before\na fix of its own\nwith a longer wait\n"),
    ("upstream", "value.txt", "before\nfixed\nand two lines\nof its own\n"),  # a third of it is the commit's
    ("upstream", "other.txt", "fixed\n"),  # the commit changes value.txt
    ("head", "value.txt", "fixed\n"),  # already on this branch
    ("b" * 40, "value.txt", "fixed\n"),  # not merged upstream
])
def test_a_patch_to_product_source_must_be_the_upstream_commit_it_names(
    tmp_path, monkeypatch, adapts, path, text,
):
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    agent = _adapting_agent({"upstream": commit, "head": head_sha}.get(adapts, adapts), path, text)

    candidate = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=agent)

    assert candidate.action is CandidateAction.REFUSE
    assert f"changes `{path}` without being one" in agent.feedback[1]


def test_a_test_fix_that_adapts_nothing_is_published_as_the_branchs_own(tmp_path, monkeypatch):
    """A claim to adapt a commit is kept only when the patch is that commit's change."""
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)  # which changes value.txt, not the test
    _install_clone(monkeypatch, source)
    (source / "tests").mkdir()
    agent = _adapting_agent(commit, "tests/value.tcl")

    candidate = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=agent)

    assert candidate.action is CandidateAction.PATCH and candidate.adapts == "" and agent.feedback == [""]
    assert "the default branch does not have it" in candidate.verification


def test_a_backport_that_broke_the_build_may_be_repaired_by_hand(tmp_path, monkeypatch):
    """A backport used bool without <stdbool.h>: the fix adapts the backport, and no upstream commit is it."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    agent = _adapting_agent("")

    candidate = engine_mod.prepare_fix(
        _backport(_task(head_sha)), "make: *** [Makefile:6: all] Error 2", agent_func=agent,
        job=JobCommands(build="true", runtest="./runtest", failed_step="make"),
    )

    assert not agent.contexts[0].upstream_first
    assert candidate.action is CandidateAction.PATCH and candidate.adapts == ""


def test_a_release_branchs_own_build_failure_takes_no_product_change_written_for_it(tmp_path, monkeypatch):
    """The branch's scheduled run has no backport in it to repair: built with an option only the default
    branch's build files know, the branch was given that option by a change to its own."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    agent = _adapting_agent("")
    task = _backport(_task(head_sha))
    task = replace(task, failure=replace(task.failure, source=Source.DAILY))

    candidate = engine_mod.prepare_fix(
        task, "make: *** [Makefile:6: all] Error 2", agent_func=agent,
        job=JobCommands(build="true", runtest="./runtest", failed_step="make"),
    )

    assert agent.contexts[0].upstream_first
    assert candidate.action is CandidateAction.REFUSE
    assert "product source changes only by a commit merged upstream" in agent.feedback[1]


def test_a_failure_no_command_can_run_takes_an_upstream_change_first_and_is_only_built(tmp_path, monkeypatch):
    """A sanitizer leak or a sentinel test: nothing here runs it, but its fix may be upstream."""
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)
    contexts, commands = [], []

    def agent(task, repo_dir, job_log, *, context=None, **kwargs):
        contexts.append(context)
        return _port_agent(commit)(task, repo_dir, job_log, **kwargs)

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=agent,
        test_func=lambda _repo, command, _timeout: commands.append(command) or TestRun(True, ""),
    )

    assert contexts[0].upstream_first
    assert "No command here can run the failing check" in contexts[0].verification
    assert candidate.action is CandidateAction.PORT and candidate.port_commit == commit
    assert commands == ['make -j"$(getconf _NPROCESSORS_ONLN)"']
    assert "builds." in candidate.verification

    # A fix written here is built and reviewed too, and marked as not run: it is posted, not pushed.
    own = engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=_adapting_agent(""),
                                 test_func=lambda *_args: TestRun(True, ""))
    assert own.action is CandidateAction.PATCH and own.adapts == "" and own.not_run
    assert "the default branch does not have it" in own.verification
    assert "code only checks that the change builds" in own.verification


def test_a_failure_with_nothing_to_search_for_does_not_claim_a_search(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    contexts = []

    def agent(task, repo_dir, job_log, **kwargs):
        contexts.append(kwargs["context"])
        return FixCandidate(action=CandidateAction.REFUSE, summary="no")

    candidate = engine_mod.prepare_fix(_task(head_sha), "Process completed with exit code 2.",
                                       agent_func=agent)

    assert not contexts[0].prior_fixes_detail
    assert "No merged change" not in candidate.verification


def test_a_port_not_merged_on_the_default_branch_goes_back_before_testing(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    git(source, "checkout", "-q", "-b", "side")
    (source / "value.txt").write_text("unmerged\n", encoding="utf-8")
    git(source, "commit", "-qam", "Unmerged change")
    unmerged = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", head_sha)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    agent = _port_agent(unmerged, commit)

    candidate = engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent)

    assert candidate.port_commit == commit
    assert "it is not merged into origin/main" in agent.feedback[1]
    assert "reset to the working commit" in agent.feedback[1]


def test_a_session_that_died_on_a_model_api_error_is_run_once_more_on_a_clean_tree(tmp_path, monkeypatch):
    """The CLI gave up on the API mid-session: that is no verdict, and whatever it had edited is not the fix."""
    from scripts.agent_fix.agent import ModelUnavailable

    seen = []
    # Not time.sleep itself: the test command's own polling sleeps too.
    monkeypatch.setattr(engine_mod, "API_ERROR_PAUSE_S", 0)

    def agent(task, repo_dir, job_log, **_kwargs):  # noqa: ARG001
        value = Path(repo_dir) / "value.txt"
        seen.append(value.read_text(encoding="utf-8"))
        if len(seen) == 1:
            value.write_text("half an edit\n", encoding="utf-8")
            raise ModelUnavailable("the fix agent's session ended on a model API error (API Error: 503)")
        value.write_text("right\n", encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, failing_check="value check", root_cause="stale value",
                            reasoning="set the right value", changed_paths=("value.txt",))

    candidate = _prepare(tmp_path, monkeypatch, agent)

    assert seen == ["before\n", "before\n"]
    assert candidate.action is CandidateAction.PATCH and "+right" in candidate.patch
    assert "half an edit" not in candidate.patch


def test_a_session_sent_back_that_died_on_a_model_api_error_is_run_once_more_on_the_tree_it_was_told_of(tmp_path, monkeypatch):
    """The reviewer's failing test was deleted, and a change that did not pass it was approved."""
    from scripts.agent_fix.agent import ModelUnavailable

    monkeypatch.setattr(engine_mod, "API_ERROR_PAUSE_S", 0)
    writes, found = _value_agent("right", "right\nfor the case too"), []

    def review(_candidate, repo_dir, _job_log, **_kwargs):
        if len(found) > 1:
            return True, "fine"
        (Path(repo_dir) / "case.txt").write_text("the reviewer's test\n", encoding="utf-8")
        return False, "It is wrong for a case of mine."

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        case = Path(repo_dir) / "case.txt"
        found.append((git(Path(repo_dir), "diff", "--", "value.txt").splitlines()[-1:], case.exists(), feedback))
        if len(found) == 2:
            case.unlink()
            (Path(repo_dir) / "value.txt").write_text("half an edit\n", encoding="utf-8")
            raise ModelUnavailable("the fix agent's session ended on a model API error (API Error: 503)")
        return writes(task, repo_dir, job_log, feedback=feedback, **kwargs)

    candidate = _prepare(tmp_path, monkeypatch, agent, review=review)

    assert found[0] == ([], False, "") and found[1] == found[2]
    assert found[2][:2] == (["+right"], True) and found[2][2].endswith(engine_mod._KEPT_TREE)
    assert "+right\n+for the case too" in candidate.patch and "+the reviewer's test" in candidate.patch


def test_a_session_that_died_on_a_model_api_error_does_not_leave_its_conversation_to_be_taken_up(tmp_path, monkeypatch):
    """The tree was put back to the working commit: a conversation that remembers its edits would build on
    what is no longer there."""
    from scripts.agent_fix.agent import ModelUnavailable

    monkeypatch.setattr(engine_mod, "API_ERROR_PAUSE_S", 0)
    writes, taken_up = _value_agent("right"), []

    def agent(task, repo_dir, job_log, *, session=None, **kwargs):
        taken_up.append(session.id)
        session.id = "the conversation that died"
        if len(taken_up) == 1:
            raise ModelUnavailable("the fix agent's session ended on a model API error (API Error: 503)")
        return writes(task, repo_dir, job_log, **kwargs)

    candidate = _prepare(
        tmp_path, monkeypatch, agent, test=_fails_without_the_fix([], failed=0), log=_LOG_WITH_FAILURE,
    )

    assert candidate.action is CandidateAction.PATCH and taken_up == ["", ""]


def test_a_session_that_dies_on_a_model_api_error_twice_is_a_failed_attempt(tmp_path, monkeypatch):
    from scripts.agent_fix.agent import ModelUnavailable

    monkeypatch.setattr(engine_mod, "API_ERROR_PAUSE_S", 0)
    agent = MagicMock(side_effect=ModelUnavailable("API Error: 503"))

    with pytest.raises(ModelUnavailable):
        _prepare(tmp_path, monkeypatch, agent)

    assert agent.call_count == 2


def _valgrind_repo(tmp_path):
    """A checkout with a Tcl test file and runtest, whose CI log names no test: a valgrind report."""
    source, _head = _source_repo(tmp_path)
    (source / "runtest").write_text("#!/bin/sh\n", encoding="utf-8")
    (source / "tests" / "unit").mkdir(parents=True)
    (source / "tests" / "unit" / "save.tcl").write_text('test "Save with bgsave" {\n    r ping\n}\n', encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-qm", "A test")
    return source, git(source, "rev-parse", "HEAD")


def _naming_agent(*named):
    """An agent that fixes value.txt and names ``named`` as the tests the log shows failing."""
    def agent(task, repo_dir, job_log, **_kwargs):  # noqa: ARG001
        (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, failing_check="valgrind", root_cause="a race",
                            reasoning="fix it", changed_paths=("value.txt",), failing_tests=named)
    return agent


_VALGRIND_LOG = "[err]: Valgrind error: ==20204== Memcheck, a memory error detector\n"


def test_a_failure_no_test_was_named_for_runs_the_test_the_agent_named(tmp_path, monkeypatch):
    """Code could not read the test from the log; the agent did, and with it the fix is run, not posted."""
    from scripts.agent_fix.models import FailedTest

    source, head_sha = _valgrind_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    commands = []

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _VALGRIND_LOG, agent_func=_naming_agent(FailedTest("Save with bgsave", "tests/unit/save.tcl")),
        review_func=lambda *_a, **_k: (True, "the named test is the one in the report"),
        test_func=lambda _repo, command, _timeout: commands.append(command) or TestRun(
            True, "[ok]: Save with bgsave (1 ms)", report="[ok]: Save with bgsave (1 ms)"),
        job=JobCommands(build="make valgrind", runtest="./runtest --valgrind --clients 1 --timeout 2400"),
    )

    assert candidate.action is CandidateAction.PATCH and not candidate.not_run
    assert any("--valgrind" in c and "--only 'Save with bgsave'" in c and "unit/save" in c for c in commands)
    assert "ran the one the author named: `Save with bgsave` in `tests/unit/save.tcl`" in candidate.verification
    assert "reviewed, not run" not in candidate.verification


@pytest.mark.parametrize("logged_present", [False, True])
def test_a_logged_test_without_a_runner_cannot_be_cleared_by_another_suite(tmp_path, monkeypatch, logged_present):
    source, _ = _valgrind_repo(tmp_path)
    test = FailedTest("Restart sentinel", "tests/sentinel/tests/restart.tcl")
    if logged_present:
        path = source / test.file
        path.parent.mkdir(parents=True)
        path.write_text(f'test "{test.name}" {{}}\n', encoding="utf-8")
        git(source, "add", test.file)
        git(source, "commit", "-qm", "add sentinel test")
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    commands = []
    named = FailedTest("Save with bgsave", "tests/unit/save.tcl")
    candidate = engine_mod.prepare_fix(
        _task(git(source, "rev-parse", "HEAD")), f"[err]: {test.name} in {test.file}", _naming_agent(named),
        test_func=lambda _repo, cmd, _timeout: commands.append(cmd) or TestRun(True, "", f"[ok]: {named.name} (1 ms)"),
    )

    assert candidate.action is CandidateAction.PATCH and candidate.not_run == logged_present
    assert bool(commands) == (not logged_present)


@pytest.mark.parametrize("named", [
    ("Not a test in the file", "tests/unit/save.tcl"),
    ("Save with bgsave", "tests/unit/missing.tcl"),
    ("Save with bgsave", "../outside.tcl"),
])
def test_a_named_test_that_is_not_in_the_checkout_is_not_run(tmp_path, monkeypatch, named):
    from scripts.agent_fix.models import FailedTest

    source, head_sha = _valgrind_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    commands = []

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _VALGRIND_LOG, agent_func=_naming_agent(FailedTest(*named)),
        review_func=lambda *_a, **_k: (True, "fine"),
        test_func=lambda _repo, command, _timeout: commands.append(command) or TestRun(True, ""),
    )

    assert candidate.not_run and commands == []


def test_a_later_round_whose_agent_fails_is_a_failed_attempt_not_a_refusal(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    first = _value_agent("almost")

    def agent(task, repo_dir, job_log, **kwargs):
        if kwargs["feedback"]:
            raise RuntimeError("The fix agent failed with exit code 1")
        return first(task, repo_dir, job_log, **kwargs)

    with pytest.raises(RuntimeError, match="^The agent failed in round 2") as raised:
        engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent)

    assert "With your change" in str(raised.value)


@pytest.mark.parametrize("rounds", [1, 2])
def test_an_agent_that_runs_out_its_session_refuses_without_a_retry(tmp_path, monkeypatch, rounds):
    """A second session reads what the first read and times out the same way."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    first = _value_agent("almost")
    calls = []

    def agent(task, repo_dir, job_log, **kwargs):
        calls.append(kwargs["feedback"])
        if len(calls) == rounds:
            (Path(repo_dir) / "partial.txt").write_text("unfinished\n", encoding="utf-8")
            raise AgentTimeout("The fix agent failed with exit code 1: timeout after 1200s")
        return first(task, repo_dir, job_log, **kwargs)

    candidate = engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent)

    assert len(calls) == rounds
    assert candidate.action is CandidateAction.REFUSE
    assert "whole session without finding an evidence-backed fix" in candidate.summary
    assert ("An earlier attempt: With your change" in candidate.verification) is (rounds == 2)


def test_the_review_is_bounded_by_the_deadline(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    seen = []

    engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=_value_agent("right"),
        review_func=lambda *a, timeout, **k: seen.append(timeout) or (True, "ok"),
    )

    assert 0 < seen[0] <= engine_mod.PREPARE_BUDGET_S


def test_ignored_files_the_agent_left_are_removed_before_verification(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    (source / ".gitignore").write_text("*.o\n", encoding="utf-8")
    git(source, "add", ".gitignore")
    git(source, "commit", "-qm", "ignore build output")
    head_sha = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    seen = []

    def agent(task, repo_dir, job_log, **kwargs):
        (Path(repo_dir) / "server.o").write_text("prebuilt to skip the rebuild")
        return _value_agent("right")(task, repo_dir, job_log, **kwargs)

    def test(repo_dir, command, timeout):
        seen.append((Path(repo_dir) / "server.o").exists())
        return engine_mod.run_test_command(repo_dir, command, timeout)

    engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent, test_func=test)

    assert seen and not any(seen)


def test_a_merge_commit_port_is_refused_before_a_round_is_spent_on_it(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    git(source, "checkout", "-q", "-b", "upstream")
    git(source, "checkout", "-q", "-b", "topic")
    (source / "other.txt").write_text("x\n", encoding="utf-8")
    git(source, "add", "other.txt")
    git(source, "commit", "-qm", "topic change")
    git(source, "checkout", "-q", "upstream")
    (source / "third.txt").write_text("y\n", encoding="utf-8")
    git(source, "add", "third.txt")
    git(source, "commit", "-qm", "upstream change")
    git(source, "merge", "-q", "--no-ff", "-m", "Merge topic", "topic")
    merge = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", head_sha)
    _install_clone(monkeypatch, source)
    agent = _port_agent(*[merge] * engine_mod.MAX_ROUNDS)

    candidate = engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent)

    assert candidate.action is CandidateAction.REFUSE
    assert "merge commits require an explicit mainline parent" in agent.feedback[1]


def test_a_detector_issue_verifies_only_its_own_test(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    seen = {}
    _with_plan(monkeypatch, seen)
    own = FailedTest("value is right", "tests/unit/value.tcl")
    log = _LOG_WITH_FAILURE + "[err]: another flaky test in tests/unit/other.tcl\n"
    task = _task(head_sha)
    task = replace(task, failure=replace(task.failure, failed_tests=(own,), issue_number=7))

    engine_mod.prepare_fix(task, log, agent_func=_value_agent("right"),
                           test_func=_runs_value_check([]))

    assert seen["tests"] == (own,)


def test_a_verification_that_runs_out_of_time_is_a_failed_attempt(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    calls = iter([
        TestRun(False, "timed out after 60s", timed_out=True),
        TestRun(True, "", "[ok]: value is right (1 ms)"),
    ])
    agent = _value_agent("right", "right")

    # Nothing is known about the change: a failed attempt, retried, not feedback.
    with pytest.raises(RuntimeError, match="did not finish in the time left"):
        engine_mod.prepare_fix(_task(head_sha), _LOG_WITH_FAILURE, agent_func=agent,
                               test_func=lambda *a: next(calls))
    assert len(agent.feedback) == 1


# --- other detector issues the same patch fixes -----------------------------------

def _two_test_repo(tmp_path: Path) -> tuple[Path, str]:
    """A checkout whose one test file holds two failing tests, as Valkey's often do."""
    repo = tmp_path / "source"
    repo.mkdir()
    (repo / "runtest").write_text("#!/bin/sh\n")
    (repo / "runtest").chmod(0o755)
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "tests" / "unit" / "t.tcl").write_text("A=bad\nB=bad\n", encoding="utf-8")
    git(repo, "init")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "initial")
    return repo, git(repo, "rev-parse", "HEAD")


def _fix_both_agent(repo_dir_file="tests/unit/t.tcl"):
    def agent(task, repo_dir, job_log, **_kwargs):  # noqa: ARG001
        (Path(repo_dir) / repo_dir_file).write_text("A=good\nB=good\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="A", root_cause="A is bad",
            reasoning="fix both", changed_paths=(repo_dir_file,), server_behaviour=_SERVER_IS_RIGHT,
        )
    return agent


def _only_tests_pass(repo_dir, command, _timeout=None):
    """Pass when every test the command selects has a good line in the tree."""
    import re as _re

    from scripts.agent_fix.verification import TestRun

    names = _re.findall(r"--only (?:'([^']*)'|(\S+))", command)
    names = [quoted or bare for quoted, bare in names]
    text = (Path(repo_dir) / "tests" / "unit" / "t.tcl").read_text()
    lines, passed = [], True
    for name in names:
        good = f"{name}=good" in text
        passed = passed and good
        # runtest prints a pass as "[ok]: <name> (N ms)" and a failure as
        # "[err]: <name> in <file>".
        lines.append(f"[ok]: {name} (1 ms)" if good else f"[err]: {name} in tests/unit/t.tcl")
    report = "\n".join(lines)
    return TestRun(passed=passed, output=report, report=report)


def _prepare_with_others(tmp_path, monkeypatch, others):
    from scripts.agent_fix.models import FailedTest, OtherIssue

    source, head_sha = _two_test_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    task = replace(
        _task(head_sha, kind=TargetKind.DRAFT_PR),
        other_issues=tuple(OtherIssue(number=n, test=FailedTest(t, "tests/unit/t.tcl")) for n, t in others),
    )
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("A", "tests/unit/t.tcl"),),
                                         issue_number=10))
    return engine_mod.prepare_fix(
        task, _LOG, agent_func=_fix_both_agent(),
        review_func=lambda *a, **k: (True, "fixes both"),
        test_func=_only_tests_pass,
    )


def test_another_issue_whose_test_passes_with_the_patch_is_touched_not_claimed(tmp_path, monkeypatch):
    candidate = _prepare_with_others(tmp_path, monkeypatch, [(11, "B")])
    assert candidate.action is CandidateAction.PATCH
    assert candidate.also_touches == (11,)
    assert "The patch changes `B`, issue `#11`'s test, which passed with it." in candidate.verification


def test_an_issue_whose_test_does_not_pass_with_the_patch_is_only_mentioned(tmp_path, monkeypatch):
    # C is not in the file, so its test never runs.
    candidate = _prepare_with_others(tmp_path, monkeypatch, [(12, "C")])
    assert candidate.also_touches == (12,)
    assert "The patch changes `C`, issue `#12`'s test, which does not pass with it or without it." in candidate.verification
    # Unlinked: a bare #12 would let this PR keep #12 from a fix of its own.
    assert "#12" not in candidate.verification.replace("`#12`", "")


def _blocks_repo(tmp_path: Path, **tests: str) -> tuple[Path, str]:
    """A checkout whose one Tcl file holds a named test for each of ``tests``, each good or bad."""
    repo, _head = _two_test_repo(tmp_path)
    (repo / "tests" / "unit" / "t.tcl").write_text(
        "".join(f'test "{name}" {{\n    {state}\n}}\n\n' for name, state in tests.items()), encoding="utf-8",
    )
    git(repo, "commit", "-qam", "named tests")
    return repo, git(repo, "rev-parse", "HEAD")


def _blocks_pass(repo_dir, command, _timeout=None):
    """Each test the command selects passes when its block says good, once for every loop asked for."""
    import re as _re

    names = [quoted or bare for quoted, bare in _re.findall(r"--only (?:'([^']*)'|(\S+))", command)]
    asked = _re.search(r"--loops (\d+)", command)
    blocks = dict(_re.findall(r'test "(\w+)" \{\n\s+(\w+)', (Path(repo_dir) / "tests" / "unit" / "t.tcl").read_text()))
    lines: list[str] = []
    for name in names:
        good = blocks.get(name) == "good"
        lines += [f"[ok]: {name} (1 ms)"] * int(asked.group(1) if asked else 1) if good else [f"[err]: {name} in tests/unit/t.tcl"]
    return TestRun(all(blocks.get(name) == "good" for name in names), "\n".join(lines), "\n".join(lines))


def _blocks_fix(tmp_path, monkeypatch, tests, rounds, says=()):
    """A fix for test A whose rounds write ``rounds`` to the file in turn: the candidate, what each round was told, and the reviews made.

    ``says`` is what each round says the server does, where it is not ``_SERVER_IS_RIGHT``.
    """
    source, head_sha = _blocks_repo(tmp_path, **tests)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    task = replace(_task(head_sha, kind=TargetKind.DRAFT_PR))
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("A", "tests/unit/t.tcl"),)))
    told, reviews, written, said = [], [], iter(rounds), iter(says)

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        told.append(feedback)
        (Path(repo_dir) / "tests" / "unit" / "t.tcl").write_text(
            "".join(f'test "{name}" {{\n    {state}\n}}\n\n' for name, state in next(written).items()), encoding="utf-8",
        )
        return FixCandidate(action=CandidateAction.PATCH, failing_check="A", root_cause="A is bad", reasoning="fix A",
                            changed_paths=("tests/unit/t.tcl",), server_behaviour=next(said, _SERVER_IS_RIGHT))

    candidate = engine_mod.prepare_fix(
        task, _LOG, agent_func=agent, test_func=_blocks_pass,
        review_func=lambda candidate, *_a, **_k: reviews.append(candidate.verification) or (True, "fixes A"),
    )
    return candidate, told, reviews


def test_a_fix_that_breaks_the_test_beside_it_goes_back_before_the_review(tmp_path, monkeypatch):
    """A was fixed and B, which passed, was broken: B ran after the review had approved, and the fix was accepted
    with B's failure in its checks."""
    candidate, told, reviews = _blocks_fix(
        tmp_path, monkeypatch, {"A": "bad", "B": "good"},
        [{"A": "good", "B": "broken"}, {"A": "good", "B": "good"}],
    )

    assert told[1].startswith("Your patch changes `B`, which passes without your patch and does not pass with it.")
    # The review was made of the round that broke nothing, and of no other.
    assert candidate.action is CandidateAction.PATCH and len(reviews) == 1
    assert '-    bad' in candidate.patch and "broken" not in candidate.patch


def test_a_fix_in_the_tests_alone_says_why_the_server_is_right(tmp_path, monkeypatch, caplog):
    """A patch to tests alone says the server is right, and nothing asked its author why: told to look in the
    tests first, it changed tests for failures the server had caused."""
    caplog.set_level("INFO")
    candidate, told, reviews = _blocks_fix(
        tmp_path, monkeypatch, {"A": "bad"}, [{"A": "good"}] * 3, says=["", ""],
    )

    for again in told[1:]:
        assert again.startswith("Your patch leaves the server's code as it is, which says the server is right")
        assert "If the log shows the server breaking what a user could see, the fix is in the server." in again
    # How the account is written costs no round: the third answer is the first one checked, and the one reviewed.
    assert candidate.action is CandidateAction.PATCH and len(told) == 3 and len(reviews) == 1
    assert f"accepted, as round 1 of {engine_mod.MAX_ROUNDS}" in caplog.text
    assert candidate.server_behaviour == _SERVER_IS_RIGHT


def _handed_back(tmp_path, files, *, release=False, **fields):
    """What code makes of a patch that writes ``files``: the checked candidate, or what its author is sent back."""
    tmp_path.mkdir()
    repo, head = _blocks_repo(tmp_path, A="bad")
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    task = _task(head, kind=TargetKind.DRAFT_PR)
    candidate = FixCandidate(**{
        "action": CandidateAction.PATCH, "failing_check": "A", "root_cause": "A is bad", "reasoning": "fix A",
        "changed_paths": tuple(files), **fields,
    })
    try:
        return engine_mod._checked_candidate(
            _backport(task) if release else task, str(repo), head, candidate, upstream_first=release,
        )
    except engine_mod._Rejected as sent_back:
        return sent_back


def test_a_link_in_the_summary_that_opens_a_description_goes_back_with_what_else_is_wrong(tmp_path):
    """One answer can then put all of it right: sent back one at a time, the third fault cost a round."""
    run = "https://github.com/valkey-io/valkey/actions/runs/46616296383"
    commented = {"tests/unit/t.tcl": 'test "A" {\n    # one\n    # two\n    # three\n    # four\n    good\n}\n\n'}
    opening = f"`A` failed in `job` ([run]({run})).\n\nThe test waits for the state."

    sent = _handed_back(tmp_path / "both", commented, summary=opening, server_behaviour="The server is right.")

    assert isinstance(sent, engine_mod._Reworded)
    assert "Your patch adds a comment of 4 lines" in str(sent) and f"Your summary holds a link (`{run}`)." in str(sent)
    # An address the summary quotes from a log or a command is no link.
    plain = {"tests/unit/t.tcl": 'test "A" {\n    good\n}\n\n'}
    for quoted in ("`https://example.org/jemalloc-5.3.0.tar.bz2` returns 404.", 'It logged "refused: http://127.0.0.1:21111/".'):
        made = _handed_back(tmp_path / str(len(quoted)), plain, summary=quoted, server_behaviour="The server is right.")
        assert isinstance(made, FixCandidate) and made.summary == quoted


def test_a_patchs_notes_that_name_a_field_of_its_answer_go_back_for_the_wording(tmp_path):
    """Told to leave a field empty and to say why in its notes, a session wrote the field's name there, and the
    notes are published under the patch: a pull request's readers never saw the answer."""
    plain = {"tests/unit/t.tcl": 'test "A" {\n    good\n}\n\n'}
    account = {"server_behaviour": "The server is right."}

    notes = "The upstream commit could not be identified, so adapts_commit is empty."
    sent = _handed_back(tmp_path / "notes", plain, validation=notes, **account)
    assert isinstance(sent, engine_mod._Reworded)
    assert str(sent).startswith("Your `validation` names `adapts_commit`, a field of this answer.")
    # In any of what is published, and with whatever else is sent back.
    both = str(_handed_back(tmp_path / "both", plain, summary="See root_cause."))
    assert "`server_behaviour` does not say why" in both and "Your `summary` names `root_cause`" in both
    # The same thing said in words is what a maintainer reads; a word the repository uses is no field.
    said = "No upstream commit was found to adapt, and the failing check is the job's own `check allocator` step."
    made = _handed_back(tmp_path / "said", plain, validation=said, **account)
    assert isinstance(made, FixCandidate) and made.validation == said


def test_a_patch_that_leaves_the_servers_code_alone_owes_an_account_of_it(tmp_path):
    tests = {"tests/unit/t.tcl": 'test "A" {\n    good\n}\n\n'}

    alone = _handed_back(tmp_path / "alone", tests)
    assert isinstance(alone, engine_mod._Reworded) and str(alone).endswith("the fix is in the server.")
    # Documentation beside the tests is no change to the server.
    assert isinstance(_handed_back(tmp_path / "docs", {**tests, "README.md": "how\n"}), engine_mod._Reworded)
    # A release branch takes no server fix of its own: there the other answer is a refusal that says what is needed.
    release = _handed_back(tmp_path / "release", tests, release=True)
    assert str(release).endswith("choose `refuse` and say in `needs_upstream` what the default branch needs.")
    # With whatever else is sent back, so that one answer can put both right.
    commented = {"tests/unit/t.tcl": 'test "A" {\n    # one\n    # two\n    # three\n    # four\n    good\n}\n\n'}
    both = str(_handed_back(tmp_path / "both", commented))
    assert "adds a comment of 4 lines" in both and "`server_behaviour` does not say why" in both

    # Given, it is kept for the reviewer; and a patch that changes the server has none to read.
    assert _handed_back(tmp_path / "said", tests, server_behaviour=_SERVER_IS_RIGHT).server_behaviour == _SERVER_IS_RIGHT
    server = _handed_back(tmp_path / "server", {"src/a.c": "int a;\n"}, server_behaviour=_SERVER_IS_RIGHT)
    assert server.action is CandidateAction.PATCH and server.server_behaviour == ""


def _waits(*names: str, state: str = "good", wait: str = "wait_for_condition 50 100 {") -> str:
    """A Tcl file whose tests each wait for a save the same way, as tests copied from one another do."""
    return "".join(
        f'test "{name}" {{\n    {state}\n    {wait}\n        [s rdb_bgsave_in_progress] == 0\n    }} else {{\n'
        '        fail "the save did not end"\n    }\n}\n\n' for name in names
    )


def _rewritten(tmp_path, before, after):
    """A checkout that holds the files of ``before``, with a fix that leaves them as ``after``: it, its head and the fix."""
    tmp_path.mkdir()
    repo, _head = _two_test_repo(tmp_path)
    for files, commit in ((before, True), (after, False)):
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        if commit:
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "tests that wait the same way")
    return str(repo), git(repo, "rev-parse", "HEAD"), engine_mod.tree_patch(str(repo))


def test_a_fix_that_leaves_what_it_replaces_in_the_tests_beside_it_goes_back_once_with_each_place(tmp_path):
    """What reviewers asked for most: the fix for the test that failed, in the tests copied from it too. Asked
    for in the guide and the prompt, a fix still left them."""
    before = {"tests/unit/t.tcl": _waits("A", "B"), "tests/integration/o.tcl": _waits("C")}
    one = {"tests/unit/t.tcl": _waits("A", wait="wait_for_condition 500 100 {") + _waits("B")}
    fix = FixCandidate(
        action=CandidateAction.PATCH, failing_check="A", root_cause="A waits too short a time", reasoning="wait longer",
        changed_paths=("tests/unit/t.tcl",), server_behaviour=_SERVER_IS_RIGHT,
    )

    def handed_back(name, after, task=None, **asked):
        repo, head, _patch = _rewritten(tmp_path / name, before, after)
        try:
            return engine_mod._checked_candidate(task or _task(head, kind=TargetKind.DRAFT_PR), repo, head, fix, **asked)
        except engine_mod._Rejected as sent_back:
            return sent_back

    sent = handed_back("first", one)
    # Before anything is run, so no round is spent; each place by its file, its line and its test, in any directory.
    assert isinstance(sent, engine_mod._Reworded)
    assert str(sent) == (
        "Your patch replaces lines that still stand, next to the same line as where you replaced them, in other "
        "places:\n"
        '- `tests/integration/o.tcl` line 3, in `test "C"`: `wait_for_condition 50 100 {`\n'
        '- `tests/unit/t.tcl` line 12, in `test "B"`: `wait_for_condition 50 100 {`\n'
        "A test copied from the one that failed makes the same assumption. Make the same fix in each of these that "
        "has the fault, in this patch, and say in `validation` why each one you leave is different."
    )
    # Once: what a later answer leaves is the reviewer's to judge, told where it stands.
    left = handed_back("asked", one, asked=True)
    assert left.action is CandidateAction.PATCH and left.verification == (
        "The patch replaces lines that still stand, next to the same line, at `tests/integration/o.tcl:3`, "
        "`tests/unit/t.tcl:12`: check whether each has the fault the patch fixes, and what the author's notes say "
        "of it."
    )
    # A fix that reaches each of them leaves nothing to ask about.
    every = {path: text.replace("50 100", "500 100") for path, text in before.items()}
    assert handed_back("every", every).verification == ""
    # A release branch takes as little as the failure allows: there the copies are not the fix's to change.
    release = handed_back("release", one, task=_backport(_task("", kind=TargetKind.DRAFT_PR)))
    assert release.action is CandidateAction.PATCH and release.verification == ""


def test_what_a_fix_replaces_is_looked_for_with_the_line_that_stood_beside_it(tmp_path):
    """A needless question costs a turn: a line alone is in the tests many times over, and so is what the whole
    suite writes the same way."""
    def left(name, before, after):
        repo, _head, patch = _rewritten(tmp_path / name, {"tests/unit/t.tcl": before}, {"tests/unit/t.tcl": after})
        return [(number, text) for _file, number, _test, text in engine_mod._left_standing(repo, patch)]

    copies = _waits("A", "B")
    # The line that stood beside it still stands beside it in B, the header of whose wait is named.
    assert left("copied", copies, _waits("A", wait="wait_for_log_messages 0 {saved} 0 50 100 {") + _waits("B")) == [
        (12, "wait_for_condition 50 100 {"),
    ]
    # The same line with nothing beside it that says anything: a brace, an `else`.
    assert left("alone", copies, copies.replace('fail "the save did not end"', 'fail "A did not save"', 1)) == []
    # A patch that only adds lines replaces nothing, and one that moves a line has put it back.
    assert left("added", copies, copies.replace("    good\n", "    good\n    r bgsave\n", 1)) == []
    saved = _waits("A", "B", state="good\n    r config set appendonly yes")
    moved = saved.replace("    r config set appendonly yes\n", "", 1).replace(
        "    }\n}\n", "    }\n    r config set appendonly yes\n}\n", 1,
    )
    assert left("moved", saved, moved) == []
    # A comment is not what a test runs, whatever stands beside it.
    said = copies.replace("    good\n", "    # Wait for the save to end.\n")
    assert left("comment", said, said.replace("# Wait for the save to end.", "# Wait for the child.", 1)) == []
    # What stands together in more places than a copy accounts for is how the suite writes a wait.
    many = _waits(*(f"T{at}" for at in range(engine_mod._MAX_COPIES + 2)))
    assert left("idiom", many, many.replace("50 100", "500 100", 1)) == []
    # Nor is a patch asked about a test it takes out whole: each of its lines stands in every copy of it.
    state = "r config set appendonly yes\n    r config set appendfsync always"
    assert left("removed", _waits(*"ABCDEFG", state=state), _waits(*"BCDEFG", state=state)) == []
    # A place inside the test the patch changes is not another test: its author has just rewritten that one.
    wait = "".join(_waits("A").splitlines(keepends=True)[2:7])
    twice = _waits("A").replace("}\n\n", wait + "}\n\n") + _waits("B")
    assert left("own", twice, twice.replace("50 100", "500 100", 1)) == [(17, "wait_for_condition 50 100 {")]


def test_a_line_moved_within_its_file_is_not_new_whatever_hunk_it_lands_in(tmp_path):
    """A sleep moved twenty lines down its own test was sent back as one the patch adds, and cost a round: the hunk
    it landed in did not show which test it was in."""
    steps = [f"    r set key:{number} value\n" for number in range(30)]
    comment = "".join(f"    # line {number} of the diagnosis\n" for number in range(4))
    helper = "proc wait_for_save {} {\n"

    def sent_back(name, before, after):
        """What a patch to one file is sent back with, and what a revision that makes it is."""
        path = "tests/unit/t.tcl"
        _repo, _head, patch = _rewritten(tmp_path / name, {path: "".join(before)}, {path: "".join(after)})
        return engine_mod._test_lint(patch), engine_mod._fixed_sleep(patch)

    def a(*lines, at):
        """Test A, which is long, with ``lines`` after its first ``at`` steps."""
        return ['test "A" {\n', *steps[:at], *lines, *steps[at:], "}\n\n"]

    sleep = "    after 100\n"
    # From where the patch shows the test's first line, and from where it does not.
    for start in (1, 8):
        assert sent_back(f"down-{start}", a(sleep, at=start), a(sleep, at=25)) == ("", "")
        assert sent_back(f"up-{start}", a(sleep, at=25), a(sleep, at=start)) == ("", "")
    # A second one is new, wherever the first went.
    for found in sent_back("twice", a(sleep, at=8), a(sleep, *steps[:9], sleep, at=20)):
        assert found.startswith("Your patch adds a fixed sleep to `tests/unit/t.tcl` (`after 100`).")
    # A comment goes where its code goes, a helper too.
    proc = [helper, "    wait_for_condition 50 100 {[s loading] eq 0} else {fail x}\n", "}\n\n"]
    assert sent_back("helper", [*proc, *a(comment, at=1)], [helper, comment, *proc[1:], *a(at=1)]) == ("", "")
    assert sent_back("written", [*proc, *a(at=1)], [helper, comment, *proc[1:], *a(at=1)])[0].startswith(
        "Your patch adds a comment of 4 lines",
    )


def test_what_a_fix_was_asked_about_and_left_reaches_its_reviewer_with_its_answer(tmp_path, monkeypatch):
    """The author says why a copy is different, and the reviewer judges that: asked once, in the conversation
    that wrote the fix, and no round is spent on it."""
    source, _head = _two_test_repo(tmp_path)
    (source / "tests" / "unit" / "t.tcl").write_text(_waits("A", state="bad") + _waits("B"), encoding="utf-8")
    git(source, "commit", "-qam", "tests that wait the same way")
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    task = _task(git(source, "rev-parse", "HEAD"), kind=TargetKind.DRAFT_PR)
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("A", "tests/unit/t.tcl"),)))
    told, reviews = [], []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        told.append(feedback)
        (Path(repo_dir) / "tests" / "unit" / "t.tcl").write_text(
            _waits("A", wait="wait_for_condition 500 100 {") + _waits("B"), encoding="utf-8",
        )
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="A", root_cause="A is bad", reasoning="fix A",
            changed_paths=("tests/unit/t.tcl",), server_behaviour=_SERVER_IS_RIGHT,
            validation="B saves an empty dataset, which ends at once." if feedback else "",
        )

    candidate = engine_mod.prepare_fix(
        task, _LOG, agent_func=agent, test_func=_blocks_pass,
        review_func=lambda candidate, *_a, **_k: reviews.append(candidate) or (True, "fixes A"),
    )

    assert len(told) == 2 and told[1].startswith("Your patch replaces lines that still stand")
    assert '`tests/unit/t.tcl` line 12, in `test "B"`' in told[1]
    # The one review reads where the lines stand, from code, and why its author left them, from its notes.
    assert len(reviews) == 1 and reviews[0].validation == "B saves an empty dataset, which ends at once."
    assert "still stand, next to the same line, at `tests/unit/t.tcl:12`: check" in reviews[0].verification
    assert candidate.action is CandidateAction.PATCH and "Accepted on round" not in candidate.verification
    assert "still stand, next to the same line, at `tests/unit/t.tcl:12`" in candidate.verification


@pytest.mark.parametrize(("answers", "verdicts", "asked"), [
    # The conversation after a rejected diagnosis never saw what the first was asked.
    ("AAAA", [(False, "The log shows another cause.", WRONG_DIAGNOSIS), (True, "fixes A")], [2, 4]),
    # Nor was it asked when its first answer went back before code looked for the copies.
    ("-AA", [(True, "fixes A")], [3]),
    # Once in a conversation, whatever its later rounds are sent back for.
    ("AAA", [(False, "the wait is too long"), (True, "fixes A")], [2]),
    # The third of these questions would cost a round, and is the reviewer's instead.
    ("AAAAA", [(False, "Not that.", WRONG_DIAGNOSIS), (False, "Nor that.", WRONG_DIAGNOSIS), (True, "fixes A")], [2, 4]),
], ids=["new conversation", "nothing changed", "same conversation", "no rewording left"])
def test_a_conversation_is_asked_once_about_the_copies_its_patch_leaves(tmp_path, monkeypatch, answers, verdicts, asked):
    """Taken as asked from the second round on, whichever conversation that round was, a patch that left copies
    went to a review, which had no word of its author's on them."""
    source, _head = _two_test_repo(tmp_path)
    (source / "tests" / "unit" / "t.tcl").write_text(_waits("A", state="bad") + _waits("B"), encoding="utf-8")
    git(source, "commit", "-qam", "tests that wait the same way")
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    task = _task(git(source, "rev-parse", "HEAD"), kind=TargetKind.DRAFT_PR)
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("A", "tests/unit/t.tcl"),)))
    told, reviews, writes, verdict = [], [], iter(answers), iter(verdicts)

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        told.append(feedback)
        if next(writes) == "A":
            (Path(repo_dir) / "tests" / "unit" / "t.tcl").write_text(
                _waits("A", wait="wait_for_condition 500 100 {") + _waits("B"), encoding="utf-8",
            )
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="A", root_cause="A is bad", reasoning="fix A",
            changed_paths=("tests/unit/t.tcl",), server_behaviour=_SERVER_IS_RIGHT,
        )

    candidate = engine_mod.prepare_fix(
        task, _LOG, agent_func=agent, test_func=_blocks_pass,
        review_func=lambda candidate, *_a, **_k: reviews.append(candidate.verification) or next(verdict),
    )

    assert candidate.action is CandidateAction.PATCH and len(told) == len(answers) and len(reviews) == len(verdicts)
    assert [at for at, feedback in enumerate(told, 1) if feedback.startswith("Your patch replaces lines that still stand")] == asked
    # Whatever it was asked, its reviewer is told where the lines stand.
    assert all("still stand, next to the same line, at `tests/unit/t.tcl:12`" in checks for checks in reviews)


def _rounds_of_a_fix(tmp_path, monkeypatch, verdicts, *, proof="", build_s=60.0, hangs=lambda _command, _reviews: False):
    """A fix for test A that passes its test every round, reviewed as ``verdicts`` say in turn: the candidate and the reviews made.

    On a clock that a session moves by five minutes, a build by ``build_s``, a loop of the test by 20s and a
    review by ten minutes, or by all it was given when it runs out of time. A run that needs more than it is given
    is stopped when that is up, and leaves a file of its own in the tree. One that ``hangs`` never ends.
    """
    tmp_path.mkdir(exist_ok=True)
    source, head_sha = _blocks_repo(tmp_path, A="bad")
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    monkeypatch.setattr(engine_mod, "_verify_product_change", lambda *_args: proof)
    task = _task(head_sha, kind=TargetKind.DRAFT_PR)
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("A", "tests/unit/t.tcl"),)))
    rounds, reviews, answers, now = [], [], iter(verdicts), [1000.0]
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: now[0])

    def run(repo_dir, command, timeout):
        loops = re.search(r"--loops (\d+)", command)
        took = 20.0 * int(loops.group(1)) if loops else build_s
        if hangs(command, reviews):
            took = float("inf")
        now[0] += min(took, timeout)
        if took > timeout:
            (Path(repo_dir) / "half-built.txt").touch()
            return TestRun(False, f"timed out after {timeout}s", timed_out=True)
        return replace(_blocks_pass(repo_dir, command), seconds=took)

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        now[0] += 300.0
        rounds.append(feedback)
        (Path(repo_dir) / "tests" / "unit" / "t.tcl").write_text(
            f'test "A" {{\n    good\n}}\n\n# round {len(rounds)}\n', encoding="utf-8",
        )
        return FixCandidate(action=CandidateAction.PATCH, failing_check="A", root_cause="A is bad", reasoning="fix A",
                            changed_paths=("tests/unit/t.tcl",), server_behaviour=_SERVER_IS_RIGHT)

    def review(candidate, *_args, timeout, **_kwargs):
        reviews.append(candidate.patch)
        answer = next(answers)
        now[0] += timeout if isinstance(answer, AgentTimeout) else 600.0
        if isinstance(answer, Exception):
            raise answer
        return answer

    return engine_mod.prepare_fix(task, _LOG, agent_func=agent, test_func=run, review_func=review), reviews


def test_a_fix_that_passed_its_tests_is_a_draft_when_its_rounds_run_out(tmp_path, monkeypatch):
    """Three rounds that each passed the test and not the review ended in nothing: the last one was thrown away
    with what it had passed."""
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    rejected = (False, "It waits on the log, not on the state.")
    candidate, reviews = _rounds_of_a_fix(tmp_path, monkeypatch, [rejected] * 3)

    assert candidate.action is CandidateAction.PATCH and len(reviews) == 3
    assert candidate.draft_why == "Not approved by the bot's reviewer: It waits on the log, not on the state."
    # The last round's patch, with what was run on it: a candidate the review turns down is not looped.
    assert "+# round 3" in candidate.patch and "passed 1 loop(s)" in candidate.verification

    # A reviewer that gives no reason still names what stopped it.
    silent, _ = _rounds_of_a_fix(tmp_path / "silent", monkeypatch, [(False, "")] * 3)
    assert silent.draft_why == "Not approved by the bot's reviewer: it gave no reason."
    # A diagnosis the review turned down leaves no earlier patch standing, and a round that is accepted is no draft.
    wrong = (False, "The log shows another cause.", WRONG_DIAGNOSIS)
    refused, _ = _rounds_of_a_fix(tmp_path / "wrong", monkeypatch, [rejected, wrong, wrong])
    assert refused.action is CandidateAction.REFUSE and refused.draft_why == ""
    accepted, _ = _rounds_of_a_fix(tmp_path / "accepted", monkeypatch, [rejected, (True, "fine")])
    assert accepted.action is CandidateAction.PATCH and accepted.draft_why == ""


def test_a_fix_that_passed_its_tests_is_a_draft_when_its_review_runs_out_of_time(tmp_path, monkeypatch):
    """A round whose tests passed and whose review then used all the time that was left failed the attempt, and
    the next attempt wrote the same patch from the start."""
    ran_out = AgentTimeout("the review agent failed (exit 1): timeout after 900s")
    rejected = (False, "It waits on the log, not on the state.")
    candidate, reviews = _rounds_of_a_fix(tmp_path, monkeypatch, [rejected, ran_out])

    # No round follows a review that had all the time there was, and the patch is the one it did not read.
    assert candidate.action is CandidateAction.PATCH and len(reviews) == 2
    assert candidate.draft_why == (
        "Not approved by the bot's reviewer: its review did not finish in the time that was left, so nobody has"
        " read the change."
    )
    # The review had what the loops did not keep, and they followed it.
    assert "+# round 2" in candidate.patch and "passed 40 loop(s)" in candidate.verification

    # With less than its own half hour left, a review has all of it: no time follows for the build that comes before
    # the loops, and the draft stands on the one run the review was shown.
    with monkeypatch.context() as hour:
        hour.setattr(engine_mod, "PREPARE_BUDGET_S", 62 * 60)
        short, _ = _rounds_of_a_fix(tmp_path / "short", monkeypatch, [rejected, ran_out], build_s=300.0)
    assert short.action is CandidateAction.PATCH and short.draft_why == candidate.draft_why
    assert "+# round 2" in short.patch and re.findall(r"passed \d+ loop\(s\)", short.verification) == ["passed 1 loop(s)"]

    # A diagnosis turned down earlier leaves no draft, and a change to the server that nothing proves is not
    # opened unread: the attempt fails, as it did, and is made again.
    wrong = (False, "The log shows another cause.", WRONG_DIAGNOSIS)
    with pytest.raises(AgentTimeout):
        _rounds_of_a_fix(tmp_path / "wrong", monkeypatch, [wrong, ran_out])
    with pytest.raises(AgentTimeout):
        _rounds_of_a_fix(
            tmp_path / "unproven", monkeypatch, [ran_out],
            proof=engine_mod._NoProof("Your patch changes `src/a.c`, and nothing shows that change is the fix."),
        )
    # A review that crashed judged nothing and says nothing of the time: so does that attempt.
    with pytest.raises(RuntimeError, match="exit 2"):
        _rounds_of_a_fix(tmp_path / "crashed", monkeypatch, [RuntimeError("the review agent failed (exit 2): boom")])


@pytest.mark.parametrize("request_", [None, IssueRequest(number=7, title="t", body="")], ids=["CI fix", "labelled issue"])
def test_what_a_reviewer_wrote_before_its_time_was_up_is_no_part_of_the_draft(tmp_path, monkeypatch, request_):
    """A labelled issue's reviewer may write a test. With one left in the tree by a session that was cut off, a change
    that had passed its tests was no draft, and was refused as one that had failed every round."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    reviews = []

    def cut_off(_candidate, repo_dir, *_args, **_kwargs):
        reviews.append(repo_dir)
        (Path(repo_dir) / "counterexample.txt").write_text("half a test\n", encoding="utf-8")
        (Path(repo_dir) / "value.txt").write_text("changed by the reviewer\n", encoding="utf-8")
        raise AgentTimeout("the review agent failed (exit 1): timeout after 900s")

    candidate = engine_mod.prepare_fix(
        replace(_task(head_sha, kind=TargetKind.DRAFT_PR), request=request_), _LOG_WITH_FAILURE,
        agent_func=_value_agent("right"), review_func=cut_off, test_func=_fails_without_the_fix([]),
    )

    assert candidate.action is CandidateAction.PATCH and len(reviews) == 1
    assert candidate.draft_why.endswith("so nobody has read the change.") and "passed 40 loop(s)" in candidate.verification
    assert "+right" in candidate.patch and "reviewer" not in candidate.patch and "counterexample" not in candidate.patch


def test_an_unread_draft_needs_none_of_the_loops_a_fix_for_the_default_branch_requires(tmp_path, monkeypatch):
    """A draft its review turned down has no loops at all, so one nobody read is not lost for want of ten."""
    monkeypatch.setattr(engine_mod, "_fix_loop", partial(engine_mod._fix_loop, min_loops=engine_mod.UPSTREAM_MIN_LOOPS))
    # The review has its half hour, and leaves a little over four minutes for what follows it.
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 46 * 60)
    ran_out = AgentTimeout("the review agent failed (exit 1): timeout after 1800s")
    draft, _ = _rounds_of_a_fix(tmp_path / "unread", monkeypatch, [ran_out])

    assert draft.draft_why.endswith("so nobody has read the change.")
    assert "passed 9 loop(s)." in draft.verification

    # An approved one is not a draft, and is held to them.
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 20 * 60 + 40)
    with pytest.raises(RuntimeError, match="This fix requires 10"):
        _rounds_of_a_fix(tmp_path / "approved", monkeypatch, [(True, "fine")])


def test_an_earlier_rounds_draft_outlives_a_round_that_runs_out_of_time(tmp_path, monkeypatch):
    """With seven rounds the budget is what ends a fix that does not converge, and it ends in the middle of one:
    the build of the last round was stopped, and the drafts of the rounds before it went with the attempt."""
    rejected = (False, "It waits on the log, not on the state.")
    # The second round starts with ten minutes left: its session takes five, and its build needs more than the rest.
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 31 * 60 + 40)
    candidate, reviews = _rounds_of_a_fix(tmp_path / "second", monkeypatch, [rejected], build_s=400.0)

    assert candidate.action is CandidateAction.PATCH and len(reviews) == 1
    assert candidate.draft_why == "Not approved by the bot's reviewer: It waits on the log, not on the state."
    assert "+# round 1" in candidate.patch

    # With no draft to fall back on, nothing is known of the fix, and the attempt is made again.
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 10 * 60)
    with pytest.raises(RuntimeError, match="did not finish in the time left"):
        _rounds_of_a_fix(tmp_path / "first", monkeypatch, [], build_s=400.0)


def test_a_review_that_runs_out_of_time_on_a_patch_nothing_ran_still_fails_the_attempt(tmp_path, monkeypatch):
    """Only what passed its own tests is worth a draft nobody read."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)

    def ran_out(*_args, **_kwargs):
        raise AgentTimeout("the review agent failed (exit 1): timeout after 900s")

    with pytest.raises(AgentTimeout):
        engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=_adapting_agent(""),
                               test_func=lambda *_args: TestRun(True, ""), review_func=ran_out)


def _checking_fix(tmp_path, monkeypatch, steps, **loop):
    """A fix for test A by a session that, in turn, writes each of ``steps`` to the test and asks for a check,
    and answers with a patch once a check has shown it nothing more to do: the candidate, and what each of
    its runs was given."""
    source, head_sha = _blocks_repo(tmp_path, A="bad")
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    task = _task(head_sha, kind=TargetKind.DRAFT_PR)
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("A", "tests/unit/t.tcl"),)))
    runs, written = [], iter(steps)

    def run(repo_dir, command, _timeout=None):
        """The build passes; the test passes when its block says good, however much of the file is run."""
        if "runtest" not in command:
            return TestRun(True, "")
        good = "good" in (Path(repo_dir) / "tests" / "unit" / "t.tcl").read_text(encoding="utf-8")
        loops = re.search(r"--loops (\d+)", command)
        report = "\n".join(["[ok]: A (1 ms)"] * int(loops.group(1) if loops else 1)) if good else "[err]: A in tests/unit/t.tcl"
        return TestRun(good, report, report)

    def agent(task, repo_dir, job_log, *, session=None, checked="", timeout=None, **_kwargs):  # noqa: ARG001
        runs.append({"session": session, "checked": checked, "timeout": timeout})
        state = next(written, None)
        if state is None:
            return FixCandidate(action=CandidateAction.PATCH, failing_check="A", root_cause="A is bad", reasoning="fix A",
                                changed_paths=("tests/unit/t.tcl",), server_behaviour=_SERVER_IS_RIGHT)
        (Path(repo_dir) / "tests" / "unit" / "t.tcl").write_text(f'test "A" {{\n    {state}\n}}\n', encoding="utf-8")
        session.id = session.id or "s-1"
        return FixCandidate(action=CandidateAction.CHECK)

    candidate = engine_mod.prepare_fix(
        task, _LOG, agent_func=agent, test_func=run, review_func=lambda *a, **k: (True, "fine"), **loop,
    )
    return candidate, runs


def test_a_session_has_its_change_run_as_it_goes_and_answers_once_it_has_seen_it_pass(tmp_path, monkeypatch, caplog):
    """Two rounds went on a patch whose test still failed: the session could not have known."""
    caplog.set_level("INFO")
    candidate, runs = _checking_fix(tmp_path, monkeypatch, ["worse", "good"])

    # One round, and one session over its three runs: the first two each ended on a request for a check.
    assert candidate.action is CandidateAction.PATCH and f"accepted, as round 1 of {engine_mod.MAX_ROUNDS}" in caplog.text
    assert len({id(run["session"]) for run in runs}) == 1 and [bool(run["checked"]) for run in runs] == [False, True, True]
    # What a round's feedback would have said of the first, and what the final verification runs of the second.
    assert runs[1]["checked"].startswith("With your change, the failing test still fails within 1 loop(s): `make")
    assert "Its output:\n[err]: A in tests/unit/t.tcl" in runs[1]["checked"]
    assert "--only A --loops 1" in runs[2]["checked"]
    # With what the passing run printed, after what code says of it.
    assert runs[2]["checked"].endswith("` passed 1 loop(s).\n\nIts output:\n[ok]: A (1 ms)")
    # The time each has left is the session's and its runs' together.
    assert runs[0]["timeout"] >= runs[1]["timeout"] >= runs[2]["timeout"]
    # The loops and the review come after, as for any patch.
    assert "passed 40 loop(s)" in candidate.verification and "Review: fine" in candidate.verification


def test_a_session_and_its_runs_have_one_time_between_them():
    """Not a share each: a session that asks for a run with no time left to read it is not taken up again."""
    runs = []

    def session_run(**run):
        runs.append(run)
        return FixCandidate(action=CandidateAction.CHECK)

    with pytest.raises(engine_mod._OutOfTime, match="left it no time to answer"):
        engine_mod._written_with_checks(session_run, WritingSession("", ""), 30, lambda until: "It passed.")
    assert len(runs) == 1


def test_a_session_whose_runs_used_its_time_did_not_look_for_a_fix_and_find_none(tmp_path, monkeypatch):
    """Its attempt ended as a refusal, which is not tried again, with the patch it had asked to see run in the tree."""
    now = [1000.0]
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(engine_mod, "PREPARE_BUDGET_S", 800)

    def fix(name, *asks):
        """Each session writes the fix in 200s, and asks for a run of it or answers, as ``asks`` say in turn."""
        writes, asked = _value_agent(*["right"] * len(asks)), iter(asks)
        (tmp_path / name).mkdir()

        def agent(*args, session, **kwargs):  # noqa: ARG001
            now[0] += 200.0
            written = writes(*args, **kwargs)
            return FixCandidate(action=CandidateAction.CHECK) if next(asked) else written

        def run(_repo_dir, _command, _timeout):
            now[0] += 40.0
            return TestRun(True, "", "[ok]: value is right (1 ms)")

        return _prepare(
            tmp_path / name, monkeypatch, agent, kind=TargetKind.DRAFT_PR, test=run, log=_LOG_WITH_FAILURE,
            review=lambda *_args, **_kwargs: (False, "It hides the failure."),
        )

    # Nothing is known of what it wrote: a failed attempt, which is made again.
    with pytest.raises(RuntimeError, match="left it no time to answer"):
        fix("first", True, True)
    # What an earlier round left is the result, as where a session ran out of time.
    assert fix("second", False, True).draft_why == "Not approved by the bot's reviewer: It hides the failure."


def test_a_conversation_that_cannot_be_taken_up_again_gives_way_to_a_new_one():
    """The round's work is not lost with it: a session that starts is told what the conversation was to be told,
    as every round's was before the rounds shared one."""
    session, runs = WritingSession("", "", id="gone"), []

    def session_run(*, session, **run):
        runs.append(session.id)
        if session.id == "gone":
            raise RuntimeError("The fix agent failed with exit code 1: No conversation found with session ID: gone")
        return FixCandidate(action=CandidateAction.REFUSE, summary="Nothing to change.")

    candidate = engine_mod._written_with_checks(session_run, session, 600, lambda until: "It passed.")

    assert candidate.action is CandidateAction.REFUSE and runs == ["gone", ""]
    # A session that fails with no conversation to blame fails as it did, and so does one that ran out of time.
    for error in (RuntimeError("the CLI crashed"), AgentTimeout("timeout after 600s")):
        failing = MagicMock(side_effect=error)
        with pytest.raises(type(error)):
            engine_mod._written_with_checks(failing, WritingSession("", "", id="" if type(error) is RuntimeError else "kept"),
                                            600, lambda until: "It passed.")
        assert failing.call_count == 1


def test_a_check_is_offered_only_where_code_has_a_command_to_run(tmp_path, monkeypatch):
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)
    seen = {}

    def agent(task, repo_dir, job_log, **kwargs):  # noqa: ARG001
        seen.update(kwargs)
        return FixCandidate(action=CandidateAction.REFUSE, summary="Nothing to change.")

    engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=agent, test_func=lambda *_args: TestRun(True, ""))
    assert "session" not in seen


def test_a_check_leaves_the_tree_as_the_session_left_it(tmp_path):
    """The session has no tool to take a file out again: what a run wrote would be in its patch."""
    repo, _candidate = _fixed_checkout(tmp_path)
    (Path(repo) / "added-by-the-session.txt").write_text("a file the fix adds\n", encoding="utf-8")
    written = engine_mod.tree_patch(repo)

    def touching(repo_dir, command, timeout):  # noqa: ARG001
        (Path(repo_dir) / "value.txt").write_text("written by the test\n", encoding="utf-8")
        (Path(repo_dir) / "added-by-the-session.txt").unlink(missing_ok=True)
        (Path(repo_dir) / "left-by-the-test.txt").write_text("and a file of its own\n", encoding="utf-8")
        return TestRun(True, "", "[ok]: t (1 ms)\n")

    shown = engine_mod._shown(_task(""), _LOOPED, repo, touching, time.monotonic() + 600, job=None)

    assert shown == "With the fix, `make && only --fastfail --loops 1` passed 1 loop(s)."
    assert engine_mod.tree_patch(repo) == written and "added-by-the-session.txt" in written
    assert not (Path(repo) / "left-by-the-test.txt").exists()


def test_a_check_that_does_not_finish_is_shown_to_the_session(tmp_path):
    repo, candidate = _fixed_checkout(tmp_path)

    def stuck(repo_dir, command, timeout):  # noqa: ARG001
        (Path(repo_dir) / "value.txt").write_text("written before it hung\n", encoding="utf-8")
        return TestRun(False, "killed", "", timed_out=True)

    shown = engine_mod._shown(_task(""), _LOOPED, repo, stuck, time.monotonic() + 600, job=None)
    assert shown.startswith("The run did not finish:")
    assert engine_mod.tree_patch(repo) == candidate.patch


def test_a_check_runs_the_test_once_whichever_plan_runs_it(tmp_path):
    """A test that failed alone and passed in its block was run three times more, and called its whole file."""
    repo, _candidate = _fixed_checkout(tmp_path)
    block = replace(_LOOPED, test=f"block --loops {LOOPS}")
    plan = replace(_LOOPED, fallback=block)
    ran: list[str] = []

    def run(repo_dir, command, timeout):  # noqa: ARG001
        ran.append(command)
        if " only " in command:
            return TestRun(False, "", "[err]: t in tests/unit/a.tcl\n")
        return TestRun(True, "", "[ok]: t (1 ms)\n")

    shown = engine_mod._shown(_task(""), plan, repo, run, time.monotonic() + 600, job=None)

    assert ran == ["make", "make && only --fastfail --loops 1", "make && block --loops 1"]
    assert shown == (
        "Run without the rest of its file, the test failed with the fix: `make && only --fastfail --loops 1`. "
        "Check that it cannot run without the rest.\n"
        "With the fix, `make && block --loops 1` passed 1 loop(s)."
    )


def test_a_check_runs_the_tests_the_change_adds(tmp_path, monkeypatch):
    """A session that wrote a test with its fix saw that test run only after it had answered."""
    repo, _candidate = _fixed_checkout(tmp_path, "tests/unit/a.tcl")
    (Path(repo) / "tests" / "unit" / "a.tcl").write_text('right\ntest "New one" {\n    waits\n}\n', encoding="utf-8")
    written = engine_mod.tree_patch(repo)
    monkeypatch.setattr(
        engine_mod, "plan_for",
        lambda _repo, tests, **_kwargs: VerifyPlan(build="make", test=f"only {tests[0].name} --loops {LOOPS}", tests=tests),
    )
    ran: list[str] = []
    new_one = iter([TestRun(True, "", "[ok]: New one (1 ms)\n"), TestRun(False, "", "[err]: New one in tests/unit/a.tcl\n")])

    def run(repo_dir, command, timeout):  # noqa: ARG001
        ran.append(command)
        return next(new_one) if "New one" in command else TestRun(True, "", "[ok]: t (1 ms)\n")

    shown = engine_mod._shown(_task(""), _LOOPED, repo, run, time.monotonic() + 600, job=None)

    # The failing test first, then the new one, each once: by the verification that finds it after the answer.
    assert ran == ["make", "make && only --fastfail --loops 1", "make", "make && only New one --loops 1"]
    assert shown == (
        "With the fix, `make && only --fastfail --loops 1` passed 1 loop(s).\n"
        "With the fix, `make && only New one --loops 1` passed 1 loop(s)."
    )
    # One that does not pass is what the session is shown, as a round's feedback would have said it.
    shown = engine_mod._shown(_task(""), _LOOPED, repo, run, time.monotonic() + 600, job=None)
    assert shown.startswith("Your patch adds `New one` in `tests/unit/a.tcl`, which does not pass.")
    assert engine_mod.tree_patch(repo) == written


def test_a_check_that_passes_shows_what_the_test_run_printed(tmp_path):
    """Told only that its test passed, a session wrote what it wanted to see into the test, had it checked, and
    took it out again: seven checks."""
    repo, _candidate = _fixed_checkout(tmp_path)

    def run(repo_dir, command, timeout):  # noqa: ARG001
        if command == "make":
            return TestRun(True, "cc -o valkey-server\n")
        return TestRun(True, "the value is 3\n[ok]: t (1 ms)\n", "[ok]: t (1 ms)\n")

    shown = engine_mod._shown(_task(""), _LOOPED, repo, run, time.monotonic() + 600, job=None)

    # What code says comes first: the output is the checkout's, and could be written to read as more of it.
    # The build's is not a test's, and is left out.
    assert shown == (
        "With the fix, `make && only --fastfail --loops 1` passed 1 loop(s).\n\n"
        "Its output:\nthe value is 3\n[ok]: t (1 ms)\n"
    )


def test_a_change_that_a_patch_does_not_carry_whole_is_not_run_before_the_answer(tmp_path):
    """The put-back would have lost it: a carriage return does not survive the patch that is kept of the tree."""
    repo, _candidate = _fixed_checkout(tmp_path)
    (Path(repo) / "value.txt").write_bytes(b"right\r\n")
    ran: list[str] = []

    shown = engine_mod._shown(
        _task(""), _LOOPED, repo, lambda *run: ran.append(run[1]) or TestRun(True, ""), time.monotonic() + 600, job=None,
    )

    assert shown == engine_mod._NOT_CHECKABLE and not ran
    assert (Path(repo) / "value.txt").read_bytes() == b"right\r\n"


def test_a_check_builds_from_source_as_the_verification_does(tmp_path, monkeypatch):
    """A fix under deps/ checked against the library built without it would be shown not to work."""
    repo, _candidate = _fixed_checkout(tmp_path, "deps/lib/value.c")
    done: list[str] = []
    monkeypatch.setattr(engine_mod, "_remove_ignored", lambda repo_dir: done.append("ignored files removed"))
    monkeypatch.setattr(engine_mod, "_rebuild_dependencies", lambda repo_dir: done.append("deps rebuilt"))

    def run(repo_dir, command, timeout):  # noqa: ARG001
        done.append(command.split()[0])
        return TestRun(True, "", "[ok]: t (1 ms)\n")

    engine_mod._shown(_task(""), _LOOPED, repo, run, time.monotonic() + 600, job=None)
    assert done[:3] == ["ignored files removed", "deps rebuilt", "make"]


def test_a_run_gets_half_of_what_is_left_so_that_one_that_hangs_leaves_time_to_answer(tmp_path):
    """A hung test took the session's whole time, and the attempt ended as one that found no fix."""
    answers = iter([FixCandidate(action=CandidateAction.CHECK), FixCandidate(action=CandidateAction.REFUSE)])
    given: list[float] = []
    sessions: list[dict] = []

    def session_run(**kwargs):
        sessions.append(kwargs)
        return next(answers)

    def check(until):
        given.append(until - time.monotonic())
        return "The run did not finish: `make` did not finish in the time left (killed)."

    candidate = engine_mod._written_with_checks(session_run, WritingSession("", ""), 1200, check)

    assert candidate.action is CandidateAction.REFUSE and 590 < given[0] <= 600
    assert sessions[1]["checked"].startswith("The run did not finish:") and sessions[1]["timeout"] > 1190


def test_the_draft_is_the_last_round_that_passed_its_tests_whatever_the_later_ones_did(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)

    def prepared(agent, **kwargs):
        return engine_mod.prepare_fix(
            _task(head_sha), _LOG, agent_func=agent, review_func=lambda *a, **k: (False, "skips the assertion"),
            test_func=engine_mod.run_test_command, **kwargs,
        )

    # Rounds two and three fail their own test: the first, which passed it, is the draft, with its own patch.
    kept = prepared(_value_agent("right", "wrong", "wrong"))
    assert kept.draft_why.startswith("Not approved by the bot's reviewer") and "+right" in kept.patch
    assert "wrong" not in kept.patch

    # A later session that runs out of time loses nothing an earlier round passed.
    rounds = iter(["right"])
    first = _value_agent("right")

    def timed_out(task, repo_dir, job_log, **kwargs):
        if next(rounds, None) is None:
            raise AgentTimeout("the session ran out of time")
        return first(task, repo_dir, job_log, **kwargs)

    late = prepared(timed_out)
    assert late.action is CandidateAction.PATCH and late.draft_why.startswith("Not approved")


def test_a_patch_that_was_only_built_or_adapts_a_merged_commit_is_no_draft_when_it_is_rejected(tmp_path, monkeypatch):
    """Nothing ran such a patch's test, so "passed its tests" would be false of it; and a merged commit adapted
    is named to backport, which a rejected one is not."""
    source, head_sha = _source_repo(tmp_path)
    commit = _upstream_commit(source, head_sha)
    _install_clone(monkeypatch, source)
    rejected = dict(review_func=lambda *a, **k: (False, "not the change the failure needs"))

    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)
    built = engine_mod.prepare_fix(_task(head_sha), _LOG, agent_func=_adapting_agent(""),
                                   test_func=lambda *_args: TestRun(True, ""), **rejected)
    assert built.action is CandidateAction.REFUSE and built.draft_why == ""

    _with_plan(monkeypatch)
    adapted = engine_mod.prepare_fix(_backport(_task(head_sha)), _LOG, agent_func=_adapting_agent(commit),
                                     test_func=lambda *_args: TestRun(True, "", "[ok]: t (1 ms)\n" * 40), **rejected)
    assert adapted.action is CandidateAction.REFUSE and adapted.draft_why == ""


def test_a_server_fix_with_no_test_of_it_is_reviewed_on_its_last_round_and_opened_as_not_proven(tmp_path, monkeypatch):
    """A test that fails every run without the fix took a session more than three rounds: the fix itself, which
    passed, was then lost."""
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    candidate, reviews = _rounds_of_a_fix(
        tmp_path, monkeypatch, [(True, "fine")],
        proof=engine_mod._NoProof("Your patch changes `src/a.c`, and nothing shows that change is the fix."),
    )

    # The first two rounds go back for the test. The last has no next one, so it is reviewed, and said to be unproven.
    assert len(reviews) == 1 and "+# round 3" in reviews[0]
    assert candidate.action is CandidateAction.PATCH and candidate.draft_why.startswith("Not proven: no test here fails every run")
    # The reviewer was told what is missing, and approved knowing it.
    assert "Not shown: no test here fails every run" in candidate.verification
    assert candidate.verification.index("Not shown:") < candidate.verification.index("Review: fine")

    # Tests that do not pass with the patch are no missing proof, on the last round as on any other: no draft
    # is opened of a patch its own tests fail. One such answer begins with the words a missing proof does.
    for no_proof in (
        "The tests your patch adds or changes have to pass with it.",
        engine_mod._OTHER_COMMAND_WITHOUT_PRODUCT_CHANGE.format(paths="`src/a.c`", first="make && only", command="make && whole"),
    ):
        failing, reviews = _rounds_of_a_fix(tmp_path / str(len(no_proof)), monkeypatch, [(True, "fine")], proof=no_proof)
        assert failing.action is CandidateAction.REFUSE and failing.draft_why == "" and reviews == []


def test_a_test_beside_the_fix_that_failed_already_is_not_the_fixs_doing(tmp_path, monkeypatch):
    candidate, told, reviews = _blocks_fix(
        tmp_path, monkeypatch, {"A": "bad", "B": "bad"}, [{"A": "good", "B": "worse"}],
    )

    assert candidate.action is CandidateAction.PATCH and told == [""]
    # Said to the reviewer too, before it decides.
    line = "The patch changes `B`, which does not pass with it or without it."
    assert line in reviews[0] and line in candidate.verification


def test_a_fix_is_held_to_every_test_it_adds(tmp_path, monkeypatch):
    """The first three were run, and a patch whose fourth test failed was accepted."""
    names = ("B", "C", "D", "E")
    with_tests = {"A": "good", **dict.fromkeys(names, "good")}
    candidate, told, _reviews = _blocks_fix(
        tmp_path, monkeypatch, {"A": "bad"}, [{**with_tests, "E": "bad"}, with_tests],
    )

    assert told[1].startswith("Your patch adds `E` in `tests/unit/t.tcl`, which does not pass.")
    assert candidate.action is CandidateAction.PATCH


def _beside_checkout(tmp_path, before: str, after: str) -> tuple[str, SimpleNamespace]:
    """A checkout of tests/unit/t.tcl as ``before`` with ``after`` in its tree, and the candidate that patch is."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo, _head = _two_test_repo(tmp_path)
    path = repo / "tests" / "unit" / "t.tcl"
    path.write_text(before, encoding="utf-8")
    git(repo, "commit", "-qam", "before")
    path.write_text(after, encoding="utf-8")
    return str(repo), SimpleNamespace(patch=engine_mod.tree_patch(str(repo)))


_TWO = 'proc wait {} {\n    slow\n}\n\ntest "A" {\n    bad\n}\n\ntest "B" {\n    good\n}\n'
_T = "tests/unit/t.tcl"


def test_a_change_outside_every_named_test_is_a_change_to_the_whole_file(tmp_path):
    """A helper proc of the file, or its setup, is run by any test of it: a change to both the helper and the
    failing test named only the failing test, and nothing else ran."""
    repo, candidate = _beside_checkout(tmp_path, _TWO, _TWO.replace("slow", "fast").replace("bad", "good"))
    assert engine_mod._beside(repo, candidate.patch) == ((FailedTest("A", _T), FailedTest("", _T)), ())

    # A change inside named tests alone is those tests, and shared test code is nothing a file's run shows.
    repo, candidate = _beside_checkout(tmp_path / "named", _TWO, _TWO.replace("bad", "good"))
    assert engine_mod._beside(repo, candidate.patch) == ((FailedTest("A", _T),), ())
    shared, unit = (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-a\n+b\n"
        for path in ("tests/support/util.tcl", "src/unit/test_a.cpp")
    )
    assert engine_mod._beside(repo, shared + unit) == ((), ("tests/support/util.tcl", "src/unit/test_a.cpp"))


@pytest.mark.parametrize(("patched", "baseline", "breaks_b"), [
    (("B", "B"), ("ok", "ok"), True),
    (("B", "C"), ("ok", "ok"), False),
    (("B", "B"), ("ok", "err"), False),
    (("B", "B"), ("unreached", "unreached"), False),
])
def test_a_helper_change_that_trades_one_failing_test_for_another(tmp_path, monkeypatch, patched, baseline, breaks_b):
    source = _TWO + '\ntest "C" {\n    good\n}\n'
    repo, candidate = _beside_checkout(tmp_path, source, source.replace("slow", "fast"))
    Path(repo, "tests/test_helper.tcl").write_text("{--fastfail} {--durable}")
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    patched_runs, baseline_runs = iter(patched), iter(baseline)

    def run(repo_dir, command, _timeout):
        if "./runtest" not in command:
            return TestRun(True, "")
        assert "--single unit/t" in command and "--only" not in command
        if "fast" in Path(repo_dir, _T).read_text():
            report = f"[ok]: A (1 ms)\n[err]: {next(patched_runs)} in {_T}"
        else:
            report = f"[err]: A in {_T}"
            status = next(baseline_runs)
            if "--fastfail" not in command and status != "unreached":
                report += "\n[ok]: B (1 ms)" if status == "ok" else f"\n[err]: B in {_T}"
        return TestRun(False, report, report)

    feedback = engine_mod._verify_changed_tests(
        _task("a" * 40), candidate, repo, VerifyPlan("make", "A", tests=(FailedTest("A", _T),)),
        run, time.monotonic() + 7200, [], None,
    )
    if breaks_b:
        assert feedback.startswith(f"`B` in `{_T}` failed twice with your patch and passed without it.")
    else:
        assert feedback == ""


def _beside_run(tmp_path, monkeypatch, with_patch, without_patch, *, deadline=7200.0):
    """What the check of the tests beside a fix says of B, whose runs give ``with_patch`` and ``without_patch`` in turn."""
    repo, candidate = _beside_checkout(tmp_path, _TWO, _TWO.replace("bad", "fixed").replace("good", "changed"))
    monkeypatch.setattr(engine_mod, "plan_for", lambda _repo, tests, **_k: VerifyPlan(build="make", test="one", tests=tests))
    results = {True: iter(with_patch), False: iter(without_patch)}

    def run(repo_dir, command, _timeout):
        if command == "make":
            return TestRun(True, "")
        outcome = next(results["changed" in (Path(repo_dir) / _T).read_text(encoding="utf-8")])
        if outcome == "slow":
            return TestRun(False, "timed out", timed_out=True)
        if outcome == "dead":
            return TestRun(False, "", "[exception]: Executing test client: couldn't open socket")
        return TestRun(outcome, "", "[ok]: B (1 ms)" if outcome else f"[err]: B in {_T}")

    checks: list[str] = []
    plan = VerifyPlan(build="make", test="one", tests=(FailedTest("A", _T),))
    feedback = engine_mod._verify_changed_tests(
        _task("a" * 40), candidate, repo, plan, run, time.monotonic() + deadline, checks, None,
    )
    assert engine_mod.tree_patch(repo) == candidate.patch
    return feedback, checks


def test_a_test_beside_the_fix_is_blamed_on_it_only_when_it_passes_every_run_without_it(tmp_path, monkeypatch):
    broken, checks = _beside_run(tmp_path, monkeypatch, [False, False], [True, True])
    assert broken.startswith("Your patch changes `B`, which passes without your patch and does not pass with it.")

    # A flaky one that fails twice with the patch and once of two without it was failing before.
    flaky, checks = _beside_run(tmp_path / "flaky", monkeypatch, [False, False], [True, False])
    assert flaky == "" and checks == ["The patch changes `B`, which does not pass with it or without it."]
    once, checks = _beside_run(tmp_path / "once", monkeypatch, [False, True], [])
    assert once == "" and checks == ["The patch changes `B`, which did not pass once and passed once with it."]

    # A run without the patch that gave no result of the test's own, a worker that died before it, is no sign
    # that the test failed before the patch: B passed in the run that did give one.
    dead, checks = _beside_run(tmp_path / "dead", monkeypatch, [False, False], [True, "dead"])
    assert dead.startswith("Your patch changes `B`, which passes without your patch and does not pass with it.")
    # With no such result at all, nothing was compared, and the reviewer is told so.
    unknown, checks = _beside_run(tmp_path / "unknown", monkeypatch, [False, False], ["dead", "dead"])
    assert unknown == "" and checks == [
        "The patch changes `B`, which does not pass with it. Without it no run gave the test's own result, so the "
        "two were not compared: check that the patch does not break it."
    ]


def test_a_test_beside_the_fix_that_cannot_be_run_in_time_is_named_and_fails_no_attempt(tmp_path, monkeypatch):
    """Its run takes the time the review needs, or does not finish: the fix's own checks passed, and stand."""
    late, checks = _beside_run(tmp_path, monkeypatch, [], [], deadline=60.0)
    assert late == "" and checks == ["The patch also changes `B`, which could not be run here."]
    slow, checks = _beside_run(tmp_path / "slow", monkeypatch, ["slow"], [])
    assert slow == "" and checks == ["The patch also changes `B`, which could not be run here."]


def test_an_issue_in_another_file_is_not_considered(tmp_path, monkeypatch):
    from scripts.agent_fix.models import FailedTest, OtherIssue

    source, head_sha = _two_test_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    task = replace(
        _task(head_sha, kind=TargetKind.DRAFT_PR),
        other_issues=(OtherIssue(number=13, test=FailedTest("Z", "tests/unit/other.tcl")),),
    )
    task = replace(task, failure=replace(task.failure, failed_tests=(FailedTest("A", "tests/unit/t.tcl"),)))
    candidate = engine_mod.prepare_fix(
        task, _LOG, agent_func=_fix_both_agent(),
        review_func=lambda *a, **k: (True, "ok"), test_func=_only_tests_pass,
    )
    assert candidate.also_touches == ()


# --- inside the failed job: its checkout ----------------------------------------

def _job_checkout(tmp_path: Path, source: Path) -> Path:
    """The job's checkout after its setup: a build product, and a dependency checked out into it."""
    (source / ".gitignore").write_text("*.o\n", encoding="utf-8")
    git(source, "add", ".gitignore")
    git(source, "commit", "-qm", "ignore build output")
    job = tmp_path / "job"
    git(tmp_path, "clone", "-q", str(source), str(job))
    (job / "server.o").write_text("built by the job", encoding="utf-8")
    (job / "util.o").write_text("built by the job", encoding="utf-8")
    (job / "libbacktrace").mkdir()
    (job / "libbacktrace" / "configure").write_text("#!/bin/sh\n", encoding="utf-8")
    return job


def test_in_a_jobs_checkout_only_what_the_agent_left_is_removed_before_verification(tmp_path, monkeypatch):
    source, _ = _source_repo(tmp_path)
    job = _job_checkout(tmp_path, source)
    head_sha = git(job, "rev-parse", "HEAD")
    monkeypatch.setattr(engine_mod, "shallow_clone_at_sha", lambda *a, **k: pytest.fail("no clone"))
    seen = []

    def agent(task, repo_dir, job_log, **kwargs):
        (Path(repo_dir) / "server.o").write_text("prebuilt to skip the rebuild", encoding="utf-8")
        (Path(repo_dir) / "new.o").write_text("left behind", encoding="utf-8")
        return _value_agent("right")(task, repo_dir, job_log, **kwargs)

    def test(repo_dir, command, timeout):
        seen.append(sorted(path.name for path in Path(repo_dir).glob("*.o")))
        return engine_mod.run_test_command(repo_dir, command, timeout)

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=agent, test_func=test, repo_dir=str(job),
    )

    assert candidate.action is CandidateAction.PATCH
    assert candidate.changed_paths == ("value.txt",)  # not the job's libbacktrace
    assert seen and all(names == ["util.o"] for names in seen)
    assert (job / "libbacktrace" / "configure").exists()


def test_a_build_break_no_test_names_is_fixed_and_verified_by_the_jobs_build(tmp_path, monkeypatch):
    """The job failed in make. The job's build, from the step it failed in, is the check."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    build = 'test "$(cat value.txt)" = right || { echo "value.c:1:5: error: unknown type name bool"; exit 2; }'
    seen = []

    def agent(task, repo_dir, job_log, **kwargs):
        seen.append(kwargs["context"])
        return _value_agent("right")(task, repo_dir, job_log, **kwargs)

    candidate = engine_mod.prepare_fix(
        _task(head_sha), "make: *** [Makefile:6: all] Error 2", agent_func=agent,
        job=JobCommands(build=build, runtest="./runtest", failed_step="make"),
    )

    assert candidate.action is CandidateAction.PATCH
    assert f"`{build}`: it must pass." in seen[0].verification
    assert engine_mod._PRODUCT_NEEDS_TEST not in seen[0].verification  # the build is the check: no test fails
    assert "the job failed in its step `make`" in seen[0].verification
    assert f"With the fix, `{build}` passes." in candidate.verification


def test_a_job_that_did_not_fail_in_its_setup_gets_no_build_plan(tmp_path, monkeypatch):
    """A reply-schema validator failure names no test either, but its build passed."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)

    contexts = []

    def agent(task, repo_dir, job_log, *, context=None, **_kwargs):  # noqa: ARG001
        contexts.append(context)
        return FixCandidate(action=CandidateAction.REFUSE, summary="The validator is not a code fix.")

    candidate = engine_mod.prepare_fix(
        _task(head_sha), "make[1]: [Makefile:849: distclean] Error 2 (ignored)\nJSON schema validation error",
        agent_func=agent, job=JobCommands(build="false", runtest="./runtest"),
        test_func=lambda *_args: pytest.fail("the job's build is not the check"),
    )

    # No build plan: the fix would be reviewed, not run, and the agent may still decline.
    assert contexts[0].reviewed_only and not contexts[0].verified_by_code
    assert candidate.action is CandidateAction.REFUSE and not candidate.not_run
    # What the refusal is published with speaks of no fix as made: there is none.
    assert engine_mod._NOT_RUN in candidate.verification and "this fix" not in candidate.verification


def _chain():
    test = FailedTest("t", "tests/unit/a.tcl")
    whole = VerifyPlan(build="make", test="whole", tests=(test,), single_run=True, attributed=True)
    isolated = VerifyPlan(build="make", test="isolated", tests=(test,), fallback=whole, attributed=True)
    return VerifyPlan(build="make", test="only", tests=(test,), fallback=isolated)


def test_a_test_that_fails_under_only_is_verified_in_its_own_block(tmp_path):
    """With --only the setup is skipped and the test always fails; in its block it passes."""
    seen, checks = [], []
    results = {"make": TestRun(True, ""),
               "only": TestRun(False, "", "[err]: t in tests/unit/a.tcl"),
               "isolated": TestRun(True, "", "[ok]: t (1 ms)\n" * 40)}

    def run(_repo, command, _timeout):
        name = command.split(" && ")[-1].split()[0]
        seen.append(name)
        return results[name]

    feedback = engine_mod._verify_with_plan(_chain(), str(tmp_path), run, time.monotonic() + 600, checks)

    # The build, each plan once until one passes, then that one looped.
    assert feedback == "" and seen == ["make", "only", "isolated", "isolated"]
    assert "`make && isolated` passed 40 loop(s)" in checks[0]


def test_the_loops_a_run_shows_are_the_loops_reported(tmp_path):
    """A runner that ignores its loop count exits zero after one, and the check said 40 loops had passed."""
    plan = VerifyPlan(build="make", test=f"only --loops {LOOPS}", tests=(FailedTest("t", "tests/unit/a.tcl"),))
    checks: list[str] = []

    feedback = engine_mod._verify_with_plan(
        plan, str(tmp_path), lambda *_args: TestRun(True, "", "[ok]: t (1 ms)"), time.monotonic() + 600, checks,
    )

    assert feedback == "" and checks == [
        "With the fix, `make && only --loops 40` passed 1 loop(s): its output shows 1 of the 40 asked for.",
    ]
    # Where a fix has to pass more loops than the output shows, nothing is known of it.
    with pytest.raises(RuntimeError, match="shows 1 of its 40 loop"):
        engine_mod._verify_with_plan(
            plan, str(tmp_path), lambda *_args: TestRun(True, "", "[ok]: t (1 ms)"), time.monotonic() + 600, [],
            min_loops=10,
        )


@pytest.mark.parametrize("also_named", [False, True])
def test_a_whole_file_run_cannot_confirm_a_repeat_count(tmp_path, also_named):
    repo, candidate = _fixed_checkout(tmp_path)
    Path(repo, "runtest").touch()
    tests = (FailedTest("", "tests/unit/a.tcl"),)
    if also_named:
        tests += (FailedTest("t", "tests/unit/b.tcl"),)
    plan = _REAL_PLAN_FOR(repo, tests, scheduled=False)
    checks, unfixed = [], {}

    def run(_repo, _command, _timeout):
        return TestRun(True, "", "[ok]: t (1 ms)\n" * (40 if also_named else 1))

    assert engine_mod._verify(candidate, repo, plan, run, time.monotonic() + 7200, checks, unfixed=unfixed) == ""
    assert any("passed, but its output does not count completed loops" in check for check in checks)
    assert checks[-1] == "Without the fix, the command passed once too, so this run does not show that the fix works."
    assert len(unfixed) == 1 and "--loops 1" in next(iter(unfixed))
    with pytest.raises(RuntimeError, match="cannot confirm 10 loops"):
        engine_mod._verify(candidate, repo, plan, run, time.monotonic() + 7200, [], min_loops=10)


def test_the_loops_a_test_finished_are_counted_whatever_else_its_command_ran():
    """One result of the test among 1,999 of the tests beside it was reported as 40 loops passed: a report that
    was cut was taken to show every loop, and it was cut by lines, whichever test they were of."""
    from scripts.agent_fix.verification import failure_report

    plan = VerifyPlan(build="make", test="isolated", tests=(FailedTest("t", "tests/unit/a.tcl"),))
    once = TestRun(True, "", failure_report("\n".join(["[ok]: other (1 ms)"] * 1_999 + ["[ok]: t (1 ms)"])))
    assert engine_mod._loops_seen(plan, once, 40) == 1
    with pytest.raises(RuntimeError, match="shows 1 of its 40 loop"):
        engine_mod._verify_with_plan(plan, ".", lambda *_args: once, time.monotonic() + 600, [], min_loops=10)

    # A block of 60 tests looped 40 times prints 2,400 results, the last test's last: each test keeps its own.
    block = [f"[ok]: test {number} ({loop} ms)" for loop in range(40) for number in range(59)] + ["[ok]: t (1 ms)"] * 40
    assert engine_mod._loops_seen(plan, TestRun(True, "", failure_report("\n".join(block))), 40) == 40
    # gtest-parallel numbers each result, and the same test's results are still one test's.
    unit = failure_report("\n".join(f"[{number}/5000] Suite.Case ({number} ms)" for number in range(1, 5_001)))
    assert len(unit.splitlines()) == 400


def test_a_logged_test_whose_name_its_file_builds_is_in_the_checkout(tmp_path):
    """`test "Sync with $compression"` failed as `Sync with lz4`, a name that is nowhere in the file: read as
    missing, it let a test its author named, which passed, stand in for it."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "sync.tcl").write_text(
        'foreach compression {none lz4} {\n    test "Sync with $compression after [s role] restarts" {\n    }\n}\n'
        'test "$title" {\n}\ntest {Sync with $braces} {\n}\n', encoding="utf-8",
    )

    def here(*names):
        tests = tuple(FailedTest(name, "tests/sync.tcl") for name in names)
        return [test.name for test in engine_mod._logged_here(str(tmp_path), tests)]

    assert here("Sync with lz4 after master restarts", "Sync with zstd") == ["Sync with lz4 after master restarts"]
    assert here("") == [""]  # A timeout can name only the file.
    # A title that is all variable can build any name, and braces substitute nothing: neither says the test is here.
    assert here("Anything at all", "Sync with lz4") == []


def test_a_test_that_failed_alone_is_not_passed_by_one_run_of_its_whole_file(tmp_path):
    """A test that needs the tests before it fails alone and passes in its file. So does a flaky one whose fix does
    not hold, and one pass of the file accepted it."""
    def runner(whole):
        results = iter(whole)

        def run(_repo, command, _timeout):
            name = command.split(" && ")[-1].split()[0]
            if name == "whole":
                return next(results)
            return TestRun(name == "make", "", "" if name == "make" else "[err]: t in tests/unit/a.tcl")

        return run

    passed, failed = TestRun(True, "", "[ok]: t (1 ms)"), TestRun(False, "", "[err]: t in tests/unit/a.tcl")
    checks: list[str] = []

    assert engine_mod._verify_with_plan(_chain(), str(tmp_path), runner([passed] * 3), time.monotonic() + 600, checks) == ""
    assert checks[0] == (
        "Run without the rest of its file, the test failed with the fix, so the whole file was run 3 times, and the "
        "test passed each. Check that it cannot run without the rest."
    )
    with pytest.raises(RuntimeError, match="Only 1 loop"):
        engine_mod._verify_with_plan(_chain(), str(tmp_path), runner([passed] * 3), time.monotonic() + 600, [], min_loops=10)
    # Another test of the file failing in one of those runs is not this one failing.
    beside = TestRun(False, "", "[ok]: t (1 ms)\n[err]: u in tests/unit/a.tcl")
    assert engine_mod._verify_with_plan(_chain(), str(tmp_path), runner([passed, beside, passed]), time.monotonic() + 600, []) == ""
    feedback = engine_mod._verify_with_plan(_chain(), str(tmp_path), runner([passed, failed]), time.monotonic() + 600, [])
    assert feedback.startswith("With your change, the failing test still fails within 1 loop(s): `make && whole`.")


def test_a_test_that_passes_once_and_fails_in_its_loops_is_not_passed_by_a_fallback(tmp_path):
    """A fallback is for a test that cannot run alone, not for one that still fails now and then."""
    seen = []

    def run(_repo, command, _timeout):
        seen.append(command)
        if command == "make" or "--loops 1" in command:
            return TestRun(True, "", "[ok]: t (1 ms)")
        return TestRun(False, "boom", "[err]: t in tests/unit/a.tcl")

    test = FailedTest("t", "tests/unit/a.tcl")
    whole = VerifyPlan(build="make", test="whole", tests=(test,), single_run=True, attributed=True)
    plan = VerifyPlan(build="make", test=f"only --loops {LOOPS}", tests=(test,), fallback=whole)

    feedback = engine_mod._verify_with_plan(plan, str(tmp_path), run, time.monotonic() + 7200, [])

    assert seen == ["make", "make && only --loops 1", "make && only --loops 40"]
    assert "still fails within 40 loop(s): `make && only --loops 40`" in feedback


def test_a_slow_test_gets_the_loops_that_fit(tmp_path):
    """One 79s loop cannot run 40 times in the time kept for verification (run 42480180080)."""
    seen, checks = [], []

    def run(_repo, command, _timeout):
        seen.append(command)
        return TestRun(True, "", "[ok]: t (1 ms)\n" * 40, seconds=79.0)

    plan = VerifyPlan(build="make", test=f"only --loops {LOOPS}", tests=(FailedTest("t", "tests/unit/a.tcl"),))

    assert engine_mod._verify_with_plan(plan, str(tmp_path), run, time.monotonic() + 7200, checks) == ""
    assert seen[-1] == "make && only --loops 34"
    assert "passed 34 loop(s)" in checks[0] and checks[1] == "One loop takes 79s, so the command requested 34 of 40 loop(s)."

    # With no time for a second run, the one that passed is the check.
    seen.clear(), checks.clear()
    assert engine_mod._verify_with_plan(plan, str(tmp_path), run, time.monotonic() + 100, checks) == ""
    assert seen == ["make", "make && only --loops 1"] and "passed 1 loop(s)" in checks[0]


def _fixed_checkout(tmp_path: Path, path: str = "value.txt") -> tuple[str, FixCandidate]:
    """A checkout whose tree holds a fix to ``path``, and that fix as a candidate."""
    source, _ = _source_repo(tmp_path)
    (source / path).parent.mkdir(parents=True, exist_ok=True)
    (source / path).write_text("before\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "--allow-empty", "-qm", "the file to fix")
    (source / path).write_text("right\n", encoding="utf-8")
    return str(source), FixCandidate(action=CandidateAction.PATCH, patch=engine_mod.tree_patch(str(source)))


_LOOPED = VerifyPlan(
    build="make", test=f"only --fastfail --loops {LOOPS}", tests=(FailedTest("t", "tests/unit/a.tcl"),),
)


def test_the_run_without_the_fix_goes_to_the_end_of_its_loops(tmp_path):
    """Use the same runner options on both trees so the failure rates can be compared."""
    repo, candidate = _fixed_checkout(tmp_path)
    seen, checks = [], []

    def run(repo_dir, command, _timeout):
        value = (Path(repo_dir) / "value.txt").read_text().strip()
        seen.append((value, command))
        failed = 0 if value == "right" or command == "make" else 12
        report = ["[err]: t in tests/unit/a.tcl"] * failed + ["[ok]: t (1 ms)"] * (40 - failed) + ["[ok]: u (1 ms)"] * 40
        return TestRun(not failed, "", "\n".join(report))

    assert engine_mod._verify(candidate, repo, _LOOPED, run, time.monotonic() + 7200, checks, unfixed={}) == ""

    assert seen[-2:] == [("right", "make && only --loops 40"), ("before", "make && only --loops 40")]
    assert checks[-1] == "Without the fix, the test failed 12 of 40 loop(s); with it, 0 of 40."
    assert (Path(repo) / "value.txt").read_text() == "right\n"
    # Several tests are each named with their own count.
    both = replace(_LOOPED, tests=(*_LOOPED.tests, FailedTest("u", "tests/unit/a.tcl")))
    assert engine_mod._verify(candidate, repo, both, run, time.monotonic() + 7200, checks, unfixed={}) == ""
    assert checks[-1] == "Without the fix, `t` failed 12 of 40 loop(s) and `u` failed 0 of 40 loop(s); with it, 0 of 40."
    # Without the asking, as for a revision, whose patch is not the fix: nothing is taken out.
    seen.clear()
    assert engine_mod._verify(candidate, repo, _LOOPED, run, time.monotonic() + 7200, []) == ""
    assert [value for value, _command in seen] == ["right"] * 3


def test_the_run_without_the_fix_takes_the_loops_that_fit(tmp_path):
    """Under valgrind or a sanitizer one loop is slow: fewer loops run, and the count says how many. The review
    has read the fix by then, so none of the time is kept back for it."""
    repo, candidate = _fixed_checkout(tmp_path)
    seen, checks = [], []

    def run(_repo_dir, command, timeout):
        seen.append((command, timeout))
        return TestRun(True, "", "[ok]: t (1 ms)\n" * 40, seconds=79.0)

    # 30 loops of 79s fit in the 40 minutes left, with the fix and then without it.
    assert engine_mod._verify(candidate, repo, _LOOPED, run, time.monotonic() + 2400, checks, unfixed={}) == ""
    command, timeout = seen[-1]
    assert command == "make && only --loops 30" and timeout <= 2400
    assert "passed 30 loop(s)" in checks[0]
    assert checks[-1].startswith("Without the fix, the same 30 loop(s) did not fail either")

    # With no time for one loop, none is run, and that is said.
    seen.clear(), checks.clear()
    assert engine_mod._verify(candidate, repo, _LOOPED, run, time.monotonic() + 70, checks, unfixed={}) == ""
    assert [command for command, _timeout in seen] == ["make", "make && only --loops 1"]
    assert checks[-1] == "No time was left to run the same loops without the fix."


def _fix_on_a_clock(tmp_path, monkeypatch, *, loop_s=5.0, looped_s=None):
    """A fix that brings the test "New one", checked on a clock that its runs move: the checkout, the fix, what
    ran with the time each run was given, and the clock.

    A build takes 30s, a loop of the failing test ``loop_s``, or ``looped_s`` in a looped run, and a loop of the
    added test 90s. Without the fix the failing test hangs. A run that needs more time than it is given is stopped
    when that is up, with the loops it finished in its report.
    """
    repo, _candidate = _fixed_checkout(tmp_path, "tests/unit/a.tcl")
    (Path(repo) / "tests" / "unit" / "a.tcl").write_text('right\ntest "New one" {\n    waits\n}\n', encoding="utf-8")
    candidate = FixCandidate(action=CandidateAction.PATCH, patch=engine_mod.tree_patch(repo))
    now, seen = [1000.0], []
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        engine_mod, "plan_for",
        lambda _repo, tests, **_kwargs: VerifyPlan(build="make", test=f"only {tests[0].name} --loops {LOOPS}", tests=tests),
    )

    def run(repo_dir, command, timeout):
        seen.append((command, timeout))
        if command == "make":
            now[0] += 30.0
            return TestRun(True, "")
        name, loops = "New one" if "New one" in command else "t", int(command.rsplit(" ", 1)[1])
        one = 90.0 if name == "New one" else looped_s if looped_s and loops > 1 else loop_s
        fixed = (Path(repo_dir) / "tests" / "unit" / "a.tcl").read_text(encoding="utf-8").startswith("right")
        finished = min(loops, int(timeout // one)) if fixed else 0
        report = f"[ok]: {name} (1 ms)\n" * finished
        if finished < loops:
            now[0] += timeout
            return TestRun(False, f"timed out after {timeout}s", report, timed_out=True)
        now[0] += one * loops
        return TestRun(True, "", report, seconds=one * loops)

    return repo, candidate, run, seen, now


@pytest.mark.parametrize(("left_min", "added_s", "added_loops"), [(10, 300, 1), (40, 1200, 5), (90, 2465, 5)])
def test_what_follows_a_review_runs_on_time_that_nothing_after_it_needs(tmp_path, monkeypatch, left_min, added_s, added_loops):
    """The loops without the fix ran to the deadline, and the first run of the test the patch adds then had a
    minute: a fix that its review had approved, and that had passed its loops, failed the attempt."""
    repo, candidate, run, seen, now = _fix_on_a_clock(tmp_path, monkeypatch)
    deadline, checks = now[0] + left_min * 60, []

    assert engine_mod._passes(
        _task("a" * 40), candidate, repo, _LOOPED, run, deadline, checks, job=None, min_loops=1, unfixed={}, reviewed=True,
    ) == ""

    assert checks[0] == "With the fix, `make && only --loops 40` passed 40 loop(s)."
    assert checks[1].endswith("did not finish in the time for them, so nothing was compared.")
    # They are stopped where the time of the added test begins: half of a short time, else twenty minutes. With more
    # than they may take, they leave it the rest.
    assert seen[4] == ("make", added_s) and seen[5][0] == "make && only New one --loops 1"
    assert f"--loops {added_loops}` passed {added_loops} loop(s)." in checks[2]
    assert now[0] <= deadline


def test_an_added_test_that_there_is_no_time_to_run_again_costs_an_approved_fix_nothing(tmp_path, monkeypatch):
    """It passed once before the review: what is left to show of it is no reason to lose the fix."""
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch)
    checks: list[str] = []

    def passes(**follows):
        return engine_mod._passes(
            _task("a" * 40), candidate, repo, _LOOPED, run, now[0] + 100, checks, job=None, min_loops=1, unfixed=None, **follows,
        )

    assert passes(reviewed=True) == ""
    assert checks[-1] == "The patch adds `New one` in `tests/unit/a.tcl`, which passed once. No time was left to loop it."
    # Before the review it has not passed yet, and nothing is known of it.
    with pytest.raises(RuntimeError, match="only New one --loops 1` did not finish in the time left"):
        passes(once=True)


@pytest.mark.parametrize("command", ["make", "make && only --fastfail --loops 1"])
@pytest.mark.parametrize("left_min", [7, 30, 50])
def test_a_hang_that_ends_at_the_deadline_is_no_want_of_time(tmp_path, monkeypatch, command, left_min):
    """The build and a run had taken two minutes before the review: with more than three times that, whatever is left
    after it, one that does not end hangs."""
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch)

    def hangs(repo_dir, ran, timeout):
        if ran == command:
            now[0] += timeout
            return TestRun(False, f"timed out after {timeout}s", timed_out=True)
        return run(repo_dir, ran, timeout)

    with pytest.raises(engine_mod._Hung, match="it waits for something that does not come"):
        engine_mod._verify(candidate, repo, _LOOPED, hangs, now[0] + left_min * 60, [], took=120.0)
    # With less than that, nothing is known of it.
    with pytest.raises(engine_mod._OutOfTime) as short:
        engine_mod._verify(candidate, repo, _LOOPED, hangs, now[0] + 300, [], took=120.0)
    assert not isinstance(short.value, engine_mod._Hung)


def test_an_added_test_that_hangs_after_the_review_goes_back(tmp_path, monkeypatch):
    """It took all the hours that were left, and the report said that no time was left to loop it."""
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch)

    def hangs(repo_dir, command, timeout):
        if command == "make && only New one --loops 1":
            now[0] += timeout
            return TestRun(False, f"timed out after {timeout}s", timed_out=True)
        return run(repo_dir, command, timeout)

    deadline, checks = now[0] + 4 * 3600, []
    feedback = engine_mod._passes(
        _task("a" * 40), candidate, repo, _LOOPED, hangs, deadline, checks, job=None, min_loops=1, unfixed=None,
        reviewed=True, took=150.0,
    )
    assert feedback.startswith("Your patch adds `New one` in `tests/unit/a.tcl`, which does not pass. With your change, `make")
    assert "it waits for something that does not come" in feedback and deadline - now[0] > 2 * 3600


def test_the_loops_of_a_fix_leave_what_follows_its_time_unless_the_fix_requires_them(tmp_path, monkeypatch):
    """Sized to all the time that was left, the failing test's loops left a test the patch adds none."""
    repo, candidate, run, seen, now = _fix_on_a_clock(tmp_path, monkeypatch, loop_s=79.0)
    kept, checks = 1200.0, []

    # Of the 40 minutes 20 are kept: 13 loops of 79s fit in what the build and the first run leave of the rest.
    assert engine_mod._verify(candidate, repo, _LOOPED, run, now[0] + 2400, checks, kept=kept) == ""
    assert seen[-1][0] == "make && only --fastfail --loops 13" and now[0] <= 1000.0 + 1200
    assert checks[-1] == "One loop takes 79s, so the command requested 13 of 40 loop(s)."

    # With a quarter of an hour left, the ten loops a fix for the default branch requires are all run.
    assert engine_mod._verify(candidate, repo, _LOOPED, run, now[0] + 900, checks, min_loops=10, kept=kept) == ""
    assert seen[-1][0] == "make && only --fastfail --loops 10"
    # Where not even those fit, nothing is known of the fix.
    with pytest.raises(RuntimeError, match="Only 4 loop"):
        engine_mod._verify(candidate, repo, _LOOPED, run, now[0] + 480, [], min_loops=10, kept=kept)


def test_loops_that_the_clock_ends_count_as_far_as_they_got(tmp_path, monkeypatch):
    """Sized by the first run, loops on a busier machine took a little longer than the time that was left, and an
    approved fix that had passed 29 of its 30 loops failed the attempt."""
    repo, candidate, run, seen, now = _fix_on_a_clock(tmp_path, monkeypatch, loop_s=79.0, looped_s=82.0)
    checks: list[str] = []

    assert engine_mod._verify(candidate, repo, _LOOPED, run, now[0] + 2520, checks) == ""
    assert seen[-1][0] == "make && only --fastfail --loops 30"
    assert checks[0] == (
        "With the fix, `make && only --fastfail --loops 30` passed 29 loop(s) of the 30 asked for before its time was up."
    )
    # As many as the fix requires, or nothing is known of it.
    assert engine_mod._verify(candidate, repo, _LOOPED, run, now[0] + 2520, [], min_loops=10) == ""
    with pytest.raises(RuntimeError, match="did not finish in the time left: it passed 9 of its 10 loop"):
        engine_mod._verify(candidate, repo, _LOOPED, run, now[0] + 900, [], min_loops=10)

    # A loop that failed before the clock ended them is the test failing, and its author is shown it.
    def failing(repo_dir, command, timeout):
        if command.endswith("--loops 30"):
            return TestRun(False, "timed out after 2411s", "[err]: t in tests/unit/a.tcl\n[ok]: t (1 ms)", timed_out=True)
        return run(repo_dir, command, timeout)

    feedback = engine_mod._verify(candidate, repo, _LOOPED, failing, now[0] + 2520, [])
    assert feedback.startswith("With your change, the failing test still fails within 30 loop(s)")
    assert "[err]: t in tests/unit/a.tcl" in feedback


# What runtest --dump-logs prints when the server crashes in a loop, stopped before it says that the test failed.
_CRASHED_IN_A_LOOP = "[ok]: {name} (12 ms)\n" * 6 + """
===== Start of server log (pid 4242) =====

4242:M 30 Dec 2026 09:14:02.871 # === VALKEY BUG REPORT START: Cut & paste starting from here ===
4242:M 30 Dec 2026 09:14:02.871 # valkey 255.255.255 crashed by signal: 11, si_code: 1
===== End of server log (pid 4242) =====

Waiting for process 4243 to exit...
"""


@pytest.mark.parametrize("loops_of", ["the failing test", "a test the patch adds"])
def test_a_server_that_crashed_in_the_loops_did_not_pass_them(tmp_path, monkeypatch, loops_of):
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch, loop_s=79.0)
    name = "New one" if loops_of == "a test the patch adds" else "t"

    def crashes(repo_dir, command, timeout):
        if ("New one" in command) != (name == "New one") or command == "make" or command.endswith("--loops 1"):
            return run(repo_dir, command, timeout)
        output = _CRASHED_IN_A_LOOP.format(name=name)
        return TestRun(
            False, f"timed out after {timeout}s", failure_report(output), timed_out=True, crashed=shows_crash(output),
        )

    checks: list[str] = []
    feedback = engine_mod._passes(
        _task("a" * 40), candidate, repo, _LOOPED, crashes, now[0] + 2520, checks, job=None, min_loops=1, unfixed=None,
        reviewed=True,
    )

    assert not any("before its time was up" in line or "did not finish" in line for line in checks)
    assert "With your change, the server crashed within " in feedback and f"[ok]: {name} (12 ms)" in feedback


@pytest.mark.parametrize(("loop_s", "looped_s", "given_s", "passed"), [
    # Few loops fit, and each took a little longer than the first run: the last was cut off, and hangs no more
    # than the others.
    (850.0, 920.0, 1820, "1 loop(s) of the 2"), (400.0, 440.0, 870, "1 loop(s) of the 2"), (520.0, 720.0, 2150, "2 loop(s) of the 4"),
    # On a machine twice as busy as it was for the first.
    (60.0, 125.0, 2700, "21 loop(s) of the 40"),
])
def test_loops_slower_than_the_first_run_are_counted_and_do_not_hang(tmp_path, monkeypatch, loop_s, looped_s, given_s, passed):
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch, loop_s=loop_s, looped_s=looped_s)
    checks: list[str] = []
    # A build of 30s and the first run come before the loops.
    assert engine_mod._verify(candidate, repo, _LOOPED, run, now[0] + 30 + loop_s + given_s, checks) == ""
    assert f"passed {passed} asked for before its time was up." in checks[0]


def test_a_loop_that_hangs_is_the_test_failing_and_not_a_loop_the_clock_ended(tmp_path, monkeypatch):
    """Forty loops of five seconds had 39 minutes, and the fourth never ended: the fix was accepted with "passed 3
    loops before its time was up". Its harness calls a run hung only after longer than that."""
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch)

    def hangs(repo_dir, command, timeout):
        if command.endswith("--loops 40"):
            return TestRun(False, f"timed out after {timeout}s", "[ok]: t (1 ms)\n" * 3 + "[testing]: t", timed_out=True)
        return run(repo_dir, command, timeout)

    for min_loops in (1, 10):
        feedback = engine_mod._verify(candidate, repo, _LOOPED, hangs, now[0] + 2400, [], min_loops=min_loops)
        assert feedback.startswith(
            "With your change, `make && only --fastfail --loops 40` passed once in 5s, and then finished 3 of its 40 "
            "loop(s) in 39 minutes."
        )
        assert feedback.endswith("[testing]: t")


def test_a_run_stopped_after_its_test_failed_is_the_test_failing(tmp_path, monkeypatch):
    """It was taken for a run there was no time for, though what it had printed by then shows the failure."""
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch)
    checks: list[str] = []

    def fails(repo_dir, command, timeout):
        if command == "make && only New one --loops 1":
            return TestRun(False, "timed out", "[err]: New one in tests/unit/a.tcl", timed_out=True)
        return run(repo_dir, command, timeout)

    feedback = engine_mod._passes(
        _task("a" * 40), candidate, repo, _LOOPED, fails, now[0] + 2400, checks, job=None, min_loops=1, unfixed=None,
        reviewed=True,
    )
    assert feedback.startswith("Your patch adds `New one` in `tests/unit/a.tcl`, which does not pass.")
    assert "[err]: New one in tests/unit/a.tcl" in feedback and not any("No time was left" in line for line in checks)


def test_the_first_run_counts_where_the_loops_the_clock_ends_are_not_counted(tmp_path, monkeypatch):
    """A file prints no line for a loop: an approved fix that had just passed a run was lost for the loops it did
    not need."""
    repo, candidate, run, _seen, now = _fix_on_a_clock(tmp_path, monkeypatch, loop_s=79.0, looped_s=82.0)
    plan = replace(_LOOPED, tests=(FailedTest("", "tests/unit/a.tcl"),))
    checks: list[str] = []

    assert engine_mod._verify(candidate, repo, plan, run, now[0] + 2520, checks, unfixed={}) == ""
    assert checks == [
        "`make && only --loops 30` passed once, and its loops did not finish: they show nothing of it.",
        "One loop takes 79s, so the command requested 30 of 40 loop(s).",
        "No time was left to run the same loops without the fix.",
    ]
    # One run is not the ten loops that a fix for the default branch requires.
    with pytest.raises(RuntimeError, match="it passed 1 of its 30 loop"):
        engine_mod._verify(candidate, repo, plan, run, now[0] + 2520, [], min_loops=10)


@pytest.mark.parametrize(("valgrind", "result", "said"), [
    # A valgrind or sanitizer report is no one loop's.
    (True, TestRun(False, "", "*** [err]: Valgrind error in tests/unit/a.tcl\n[ok]: t (1 ms)"),
     "Without the fix, the same 4 loop(s) did not pass; with it, they did."),
    # Killed from outside, it says nothing, and is not the fix's failed attempt.
    (False, TestRun(False, "timed out after 2700s", timed_out=True),
     "Without the fix, the same 40 loop(s) did not finish in the time for them, so nothing was compared."),
    # A server that cannot start, or a build that breaks, is not the test failing.
    (False, TestRun(False, "", "[exception]: Executing test client: couldn't open socket"),
     "Without the fix, the same command could not run the failing test, so nothing was compared."),
    # Nor is a crash before any test gave a result.
    (False, TestRun(False, "crashed by signal: 11", "", crashed=True),
     "Without the fix, the same command could not run the failing test, so nothing was compared."),
    # One loop that passed without the fix is not 40 that did not fail: the run says what it shows.
    (False, TestRun(True, "", "[ok]: t (1 ms)"),
     "Without the fix, the same command shows 1 of its 40 loop(s), and none of them failed, so passing them does "
     "not show that the fix works."),
    # A run that passed counts no failure, whatever lines a retry left in its output.
    (False, TestRun(True, "", "[err]: t in tests/unit/a.tcl\n" + "[ok]: t (1 ms)\n" * 39),
     "Without the fix, the same 40 loop(s) did not fail either, so passing them does not show that the fix works."),
])
def test_a_run_without_the_fix_that_counts_no_loops_says_what_it_shows(tmp_path, valgrind, result, said):
    repo, candidate = _fixed_checkout(tmp_path)
    checks = []

    def run(repo_dir, _command, _timeout):
        fixed = (Path(repo_dir) / "value.txt").read_text() == "right\n"
        return TestRun(True, "", "[ok]: t (1 ms)\n" * 40) if fixed else result

    plan = replace(_LOOPED, valgrind=valgrind)
    assert engine_mod._verify(candidate, repo, plan, run, time.monotonic() + 7200, checks, unfixed={}) == ""
    assert checks[-1] == said
    assert (Path(repo) / "value.txt").read_text() == "right\n"


def test_a_fix_under_deps_is_taken_out_of_the_libraries_too(tmp_path):
    """The run without the fix must not link the library built with it, nor a later run the one built without."""
    repo, candidate = _fixed_checkout(tmp_path, "deps/libvalkey/src/net.c")
    settings = Path(repo, "src", ".make-settings")
    settings.parent.mkdir()
    seen = []

    def run(repo_dir, _command, _timeout):
        seen.append((Path(repo_dir, "deps/libvalkey/src/net.c").read_text().strip(), settings.exists()))
        settings.write_text("PREV_FINAL_CFLAGS=-O2\n", encoding="utf-8")  # as the build leaves it
        return TestRun(True, "", "[ok]: t (1 ms)")

    assert engine_mod._verify(candidate, repo, _LOOPED, run, time.monotonic() + 7200, [], unfixed={}) == ""

    assert seen == [("right", False), ("right", True), ("right", True), ("before", False)]
    assert not settings.exists()


def test_a_change_that_does_not_build_is_told_so(tmp_path):
    seen = []

    def run(_repo, command, _timeout):
        seen.append(command)
        return TestRun(False, "value.c:1:5: error: unknown type name bool")

    plan = VerifyPlan(build="make", test="only", tests=(FailedTest("t", "tests/unit/a.tcl"),))
    feedback = engine_mod._verify_with_plan(plan, str(tmp_path), run, time.monotonic() + 600, [])

    assert seen == ["make"]
    assert "`make` does not pass" in feedback and "unknown type name bool" in feedback


def test_a_fix_under_deps_makes_the_build_rebuild_them(tmp_path):
    """A fix in deps/libvalkey was verified against the library built without it."""
    (tmp_path / "src").mkdir()
    settings = tmp_path / "src" / ".make-settings"
    git(tmp_path, "init")
    plan = VerifyPlan(build="true", test="true", build_only=True)
    run = lambda *_args: TestRun(True, "")  # noqa: E731

    settings.write_text("PREV_FINAL_CFLAGS=-O2\n", encoding="utf-8")
    in_src = FixCandidate(action=CandidateAction.PATCH, patch="--- a/src/a.c\n+++ b/src/a.c\n@@ -1 +1 @@\n-a\n+b\n")
    engine_mod._verify(in_src, str(tmp_path), plan, run, time.monotonic() + 600, [])
    assert settings.exists()

    in_deps = replace(in_src, patch=in_src.patch.replace("src/a.c", "deps/libvalkey/src/net.c"))
    engine_mod._verify(in_deps, str(tmp_path), plan, run, time.monotonic() + 600, [])
    assert not settings.exists()


def test_a_patch_that_fails_every_way_gets_the_last_runs_feedback(tmp_path):
    seen = []

    def run(_repo, command, _timeout):
        seen.append(command.split(" && ")[-1].split()[0])
        return TestRun(True, "") if command == "make" else TestRun(False, "boom", "[err]: t in tests/unit/a.tcl")

    feedback = engine_mod._verify_with_plan(_chain(), str(tmp_path), run, time.monotonic() + 600, [])

    assert seen == ["make", "only", "isolated", "whole"]
    assert "still fails within 1 loop(s): `make && whole`" in feedback


def test_a_jobs_checkout_at_another_commit_is_refused(tmp_path):
    source, _ = _source_repo(tmp_path)
    job = _job_checkout(tmp_path, source)

    with pytest.raises(RuntimeError, match="checked out"):
        with engine_mod.checkout(_task("a" * 40), str(job)):
            pass


_TCL = """\
start_server {} {
    test {first value} {
        assert_equal 1 [r get a]
    }

    test {second value} {
        assert_equal 2 [r get b]
    }
}
"""


def _changed(before: str, after: str) -> dict:
    import difflib

    diff = difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                "a/tests/unit/t.tcl", "b/tests/unit/t.tcl")
    return engine_mod.changed_lines("".join(diff))


def test_an_issue_counts_as_touched_only_when_its_own_test_block_changed(tmp_path):
    from scripts.agent_fix.models import FailedTest

    after = _TCL.replace("assert_equal 1", "assert_equal 10")
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "t.tcl").write_text(after)
    changed = _changed(_TCL, after)

    assert engine_mod._changes_test(str(tmp_path), changed, FailedTest("first value", "tests/unit/t.tcl"))
    # The sibling three lines away is untouched, though inside the hunk's context.
    assert not engine_mod._changes_test(str(tmp_path), changed, FailedTest("second value", "tests/unit/t.tcl"))
    assert not engine_mod._changes_test(str(tmp_path), changed, FailedTest("first value", "tests/unit/other.tcl"))


def test_a_deleted_line_still_marks_the_test_it_was_in(tmp_path):
    from scripts.agent_fix.models import FailedTest

    after = _TCL.replace("        assert_equal 2 [r get b]\n", "")
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "t.tcl").write_text(after)

    assert engine_mod._changes_test(str(tmp_path), _changed(_TCL, after), FailedTest("second value", "tests/unit/t.tcl"))


def test_a_test_whose_name_is_built_at_run_time_counts_as_touched_by_any_change_to_its_file(tmp_path):
    from scripts.agent_fix.models import FailedTest

    source = _TCL + 'foreach cmd {incr decr} {\n    test "$cmd operation" {\n    }\n}\n'
    after = source.replace("assert_equal 1", "assert_equal 10")
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "t.tcl").write_text(after)

    assert engine_mod._changes_test(str(tmp_path), _changed(source, after), FailedTest("incr operation", "tests/unit/t.tcl"))


def test_a_test_that_rewrites_the_patched_file_does_not_get_its_patch_published(tmp_path, monkeypatch):
    """The tree is the candidate: a build or test that edits it during verification changes the candidate."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    feedback_seen = []

    def agent(task, repo_dir, job_log, feedback="", **_kwargs):  # noqa: ARG001
        feedback_seen.append(feedback)
        (Path(repo_dir) / "value.txt").write_text("bad\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="value", root_cause="wrong value",
            reasoning="set it", changed_paths=("value.txt",),
        )

    def test(repo_dir, command, timeout):  # noqa: ARG001
        value = Path(repo_dir) / "value.txt"
        if value.read_text() == "before\n":
            return TestRun(passed=False, output="[err]: value in tests/unit/value.tcl")
        value.write_text("right\n", encoding="utf-8")  # the command "fixes" the file itself
        return TestRun(passed=True, output="ok")

    candidate = engine_mod.prepare_fix(
        _task(head_sha), _LOG, agent_func=agent, review_func=lambda *a, **k: (True, "ok"), test_func=test,
    )

    assert candidate.action is CandidateAction.REFUSE
    assert "wrote to `value.txt`, so the tree no longer held the patch that was checked." in candidate.summary
    assert all(engine_mod._TREE_CHANGED in text for text in feedback_seen[1:])


@pytest.mark.parametrize("at", ["the build", "a test that fails", "the loops", "loops that fail"])
def test_what_a_run_writes_to_the_tree_is_taken_out_before_the_next_round(tmp_path, monkeypatch, at):
    """The next session was told that the tree held its own edits, and its patch then had the file in it: a build
    that writes the same bytes each time was accepted with them."""
    found, runs, reviews = [], [], []
    writes = _value_agent("right", "right")

    def agent(task, repo_dir, job_log, **kwargs):
        found.append(sorted(path.name for path in Path(repo_dir).glob("*.txt")))
        return writes(task, repo_dir, job_log, **kwargs)

    def run(repo_dir, command, _timeout):
        now = "the build" if "loops=" not in command else "the loops" if "loops=40" in command else "a test that fails"
        first = now not in runs
        runs.append(now)
        if first and now == {"loops that fail": "the loops"}.get(at, at):
            (Path(repo_dir) / "generated.txt").write_text("built\n", encoding="utf-8")
            if at.endswith("fail") or at.endswith("fails"):
                return TestRun(False, "", "[err]: value is right in tests/unit/value.tcl")
        return TestRun(True, "", "[ok]: value is right (1 ms)\n" * 40)

    candidate = _prepare(
        tmp_path, monkeypatch, agent, test=run, log=_LOG_WITH_FAILURE,
        review=lambda *_args, **_kwargs: reviews.append(at) or (True, "fine"),
    )

    assert candidate.action is CandidateAction.PATCH and candidate.changed_paths == ("value.txt",)
    assert found == [["value.txt"], ["value.txt"]] and "generated.txt" not in candidate.patch
    assert (engine_mod._TREE_CHANGED in writes.feedback[1]) is ("that fail" not in at)
    assert writes.feedback[1].endswith(engine_mod._KEPT_TREE) and writes.found[1] == "right\n"
    # A tree that is not the candidate's is found before a review is spent on it.
    assert len(reviews) == (2 if "loops" in at else 1)


def test_a_file_the_build_generates_from_the_fix_is_named_and_belongs_to_it_once_its_author_writes_it(tmp_path, monkeypatch):
    """Valkey's makefile writes the list of its C unit tests, a file of the repository's. Taken out of the tree every
    round with nothing said of which file it was, it refused a fix that adds such a test after its last round."""
    told = []

    def agent(task, repo_dir, job_log, feedback="", **_kwargs):  # noqa: ARG001
        told.append(feedback)
        (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
        if feedback:
            (Path(repo_dir) / "tests.h").write_text("right is tested\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, failing_check="value", root_cause="wrong value", reasoning="set it",
            changed_paths=("value.txt", *(["tests.h"] if feedback else [])),
        )

    def run(repo_dir, command, _timeout):  # noqa: ARG001
        value = (Path(repo_dir) / "value.txt").read_text(encoding="utf-8").strip()
        (Path(repo_dir) / "tests.h").write_text(f"{value} is tested\n", encoding="utf-8")
        return TestRun(True, "", "[ok]: value is right (1 ms)\n" * 40)

    candidate = _prepare(tmp_path, monkeypatch, agent, test=run, log=_LOG_WITH_FAILURE)

    assert told[1].startswith(f"{engine_mod._TREE_CHANGED}`tests.h`, so the tree") and "+right is tested" in told[1]
    assert candidate.action is CandidateAction.PATCH and len(told) == 2
    assert candidate.changed_paths == ("tests.h", "value.txt") and "+right is tested" in candidate.patch


def test_a_file_a_run_wrote_to_is_named_whatever_its_name(tmp_path):
    """Git quotes a name with a character it escapes."""
    source, _ = _source_repo(tmp_path)
    (source / "b").mkdir()
    for name in ("caf\u00e9.txt", "b/a b.txt"):
        (source / name).write_text("built\n", encoding="utf-8")

    said = engine_mod._put_back(str(source), "")

    assert said.startswith(f"{engine_mod._TREE_CHANGED}`b/a b.txt`, `caf\\303\\251.txt`, so the tree")
    assert said.count("+built") == 2 and engine_mod.tree_patch(str(source)) == ""


def test_a_fallback_copy_a_killed_run_left_never_reaches_the_patch(tmp_path):
    source, _ = _source_repo(tmp_path)
    engine_mod._ignore_generated_copies(str(source))
    engine_mod._ignore_generated_copies(str(source))  # idempotent
    (source / "tests" / "unit").mkdir(parents=True)
    (source / "tests" / "unit" / "a.agent-fix-isolated.tcl").write_text("left by a killed run", encoding="utf-8")

    assert engine_mod.tree_patch(str(source)) == ""
    exclude = (source / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert exclude.count("tests/**/*.agent-fix-isolated.tcl") == 1


def test_verification_may_use_the_rest_of_the_deadline_not_one_commands_default():
    """Two 40-loop checks died at 1800s with hours of the session left."""
    assert engine_mod._timeout(time.monotonic() + 3 * 3600) > 2 * 3600
    assert engine_mod._timeout(time.monotonic() - 5) == 60


_ADDS_TESTS = """\
diff --git a/tests/unit/a.tcl b/tests/unit/a.tcl
--- a/tests/unit/a.tcl
+++ b/tests/unit/a.tcl
@@ -1,2 +1,6 @@
+    test "New wait is right" {
+    test {Braced name} {
+    test "Built from $var" {
     test "Old one" {
diff --git a/src/a.c b/src/a.c
--- a/src/a.c
+++ b/src/a.c
@@ -1 +1,2 @@
+    test "not a test file" {
"""


def test_the_tests_a_patch_adds_are_found_by_name_and_file():
    assert engine_mod.added_tests(_ADDS_TESTS) == (
        FailedTest("New wait is right", "tests/unit/a.tcl"), FailedTest("Braced name", "tests/unit/a.tcl"),
    )


def test_a_test_the_patch_adds_is_looped_and_its_failure_goes_back_to_the_agent(tmp_path, monkeypatch):
    """A fix added a test it never ran, and it failed on the sweep PR. Another added one that passed its single run,
    and failed in the pull request's first CI run: a new test is looped like the failing one."""
    seen, checks = [], []

    def run(_repo, command, _timeout):
        seen.append(command)
        if "Braced" in command:
            return TestRun(False, "", "[err]: Braced name in tests/unit/a.tcl")
        return TestRun(True, "", "[ok]: New wait is right (1 ms)")

    def plan_for(_repo, tests, **_kwargs):
        return VerifyPlan(build="make", test=f"only {tests[0].name} --loops {LOOPS}", tests=tests)

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    feedback = engine_mod._verify_added_tests(
        _task("a" * 40), SimpleNamespace(patch=_ADDS_TESTS), str(tmp_path), run, time.monotonic() + 3600, checks, None,
    )

    assert seen == [
        "make", "make && only New wait is right --loops 1", "make && only New wait is right --loops 40",
        "make", "make && only Braced name --loops 1",
    ]
    assert feedback.startswith("Your patch adds `Braced name` in `tests/unit/a.tcl`, which does not pass.")
    # One that passes alone and fails within its loops goes back too.
    flaky = iter([TestRun(True, "", "[ok]: New wait is right (1 ms)"), TestRun(True, "", "[ok]: New wait is right (1 ms)"),
                  TestRun(False, "", "[err]: New wait is right in tests/unit/a.tcl")])
    feedback = engine_mod._verify_added_tests(
        _task("a" * 40), SimpleNamespace(patch=_ADDS_TESTS), str(tmp_path), lambda *_args: next(flaky),
        time.monotonic() + 3600, [], None,
    )
    assert feedback.startswith("Your patch adds `New wait is right` in `tests/unit/a.tcl`, which does not pass.")
    assert "within 40 loop(s)" in feedback


def _slow_added_tests(monkeypatch, *, loop_s=60.0, looped=None):
    """Run the tests ``_ADDS_TESTS`` adds on a clock that only their loops move, ``loop_s`` a loop: what ran, and
    the clock. ``looped`` stands in for the result of a looped run."""
    now, seen = [1000.0], []
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        engine_mod, "plan_for",
        lambda _repo, tests, **_kwargs: VerifyPlan(build="make", test=f"only {tests[0].name} --loops {LOOPS}", tests=tests),
    )

    def run(_repo, command, _timeout):
        seen.append(command)
        if "--loops" not in command:
            return TestRun(True, "", "")
        name, loops = command.removeprefix("make && only ").rsplit(" --loops ", 1)
        now[0] += loop_s * int(loops)
        if looped is not None and int(loops) > 1:
            return looped
        return TestRun(True, "", f"[ok]: {name} (1 ms)\n" * int(loops), seconds=loop_s * int(loops))

    return run, seen, now


def test_the_loops_of_added_tests_share_a_little_time_and_cannot_cost_a_fix_its_round(tmp_path, monkeypatch):
    """Each looped for as long as the failing test's own loops may take, two added tests left the review a minute
    and a half of the hour that was left, and a fix that was published before then failed for want of time."""
    run, seen, now = _slow_added_tests(monkeypatch)
    patch, checks = SimpleNamespace(patch=_ADDS_TESTS), []

    assert engine_mod._verify_added_tests(_task("a" * 40), patch, str(tmp_path), run, now[0] + 3 * 3600, checks, None) == ""

    # The first is looped for what is left of the ten minutes, and the second, with none left, is run once.
    assert [command for command in seen if "--loops" in command] == [
        "make && only New wait is right --loops 1", "make && only New wait is right --loops 9",
        "make && only Braced name --loops 1",
    ]
    assert now[0] - 1000.0 <= engine_mod._ADDED_LOOPS_S + 60
    # With only the review's time left in the round, each is run once, as it was before any was looped.
    run, seen, now = _slow_added_tests(monkeypatch)
    late = now[0] + engine_mod._REVIEW_RESERVE_S + engine_mod._ADDED_LOOPS_S + 30
    assert engine_mod._verify_added_tests(_task("a" * 40), patch, str(tmp_path), run, late, [], None) == ""
    assert [command.rsplit(" ", 1)[1] for command in seen if "--loops" in command] == ["1", "1"]
    # A test the round's own plan already looped is not run again.
    run, seen, now = _slow_added_tests(monkeypatch)
    planned = (FailedTest("New wait is right", "tests/unit/a.tcl"),)
    engine_mod._verify_added_tests(_task("a" * 40), patch, str(tmp_path), run, now[0] + 3 * 3600, [], None, planned)
    assert not any("New wait is right" in command for command in seen)


@pytest.mark.parametrize("left_min", [18, 24, 30, 35, 45, 60, 90])
def test_a_looped_run_of_an_added_test_that_stalls_leaves_the_review_its_time(tmp_path, monkeypatch, left_min):
    """Cut off only where the loops' window ended plus as much again, a stalled run in a round with half an hour
    left took all but a few minutes of it, and the review that came after timed out."""
    now, deadline = [1000.0], 1000.0 + left_min * 60
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        engine_mod, "plan_for",
        lambda _repo, tests, **_kwargs: VerifyPlan(build="make", test=f"only {tests[0].name} --loops {LOOPS}", tests=tests),
    )

    def run(_repo, command, timeout):
        if "--loops" not in command:
            return TestRun(True, "", "")
        name, loops = command.removeprefix("make && only ").rsplit(" --loops ", 1)
        if int(loops) > 1:
            # It never returns: the harness kills it when its time is up.
            now[0] += timeout
            return TestRun(False, "killed", "", timed_out=True)
        now[0] += 30.0
        return TestRun(True, "", f"[ok]: {name} (1 ms)\n", seconds=30.0)

    assert engine_mod._verify_added_tests(
        _task("a" * 40), SimpleNamespace(patch=_ADDS_TESTS), str(tmp_path), run, deadline, [], None,
    ) == ""
    # All of the review's time but the single runs of the two tests, which they took before any was looped.
    assert deadline - now[0] >= min(left_min * 60, engine_mod._REVIEW_RESERVE_S) - 2 * 30


@pytest.mark.parametrize("looped", [
    TestRun(False, "the harness died", "[exception]: Executing test client: couldn't open socket"),
    TestRun(False, "killed", "", timed_out=True),
], ids=["harness error", "out of time"])
def test_loops_of_an_added_test_that_did_not_finish_say_nothing_of_it(tmp_path, monkeypatch, looped):
    """Only the test's own failure in its loops sends the patch back: forty runs meet forty times the harness
    faults that one run met."""
    run, _seen, now = _slow_added_tests(monkeypatch, loop_s=1.0, looped=looped)
    checks: list[str] = []

    assert engine_mod._verify_added_tests(
        _task("a" * 40), SimpleNamespace(patch=_ADDS_TESTS), str(tmp_path), run, now[0] + 3 * 3600, checks, None,
    ) == ""
    assert "passed once, and its loops did not finish: they show nothing of it." in checks[0]


def test_a_test_the_patch_adds_that_nothing_here_runs_is_named_in_the_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)
    checks: list[str] = []

    assert engine_mod._verify_added_tests(
        _task("a" * 40), SimpleNamespace(patch=_ADDS_TESTS), str(tmp_path),
        lambda *_args: pytest.fail("nothing runs"), time.monotonic() + 600, checks, None,
    ) == ""
    assert checks[0] == "The patch adds `New wait is right` in `tests/unit/a.tcl`, which no command here can run."


def test_a_content_line_that_reads_as_a_file_header_hides_no_added_test():
    """``++ b/`` added inside a hunk is content, as ``changed_lines`` reads it: the tests after it are still found."""
    patch = "\n".join([
        "diff --git a/tests/unit/a.tcl b/tests/unit/a.tcl", "--- a/tests/unit/a.tcl", "+++ b/tests/unit/a.tcl",
        "@@ -1,2 +1,4 @@", "+++ b/src/evil.c", '+    test "after the header-like line" {', " a",
    ])

    assert engine_mod.added_tests(patch) == (FailedTest("after the header-like line", "tests/unit/a.tcl"),)


def test_a_patchs_c_unit_tests_are_found_like_its_tcl_tests():
    patch = "\n".join([
        "+++ b/src/unit/test_dict.cpp", "+TEST_F(DictTest, shrinks_after_delete) {", "+TEST_P(DictTest, parameterized) {",
        "+++ b/tests/unit/dict.tcl", '+    test "dict shrinks" {',
    ])

    assert engine_mod.added_tests(patch) == (
        FailedTest("DictTest.shrinks_after_delete", "src/unit/test_dict.cpp"), FailedTest("dict shrinks", "tests/unit/dict.tcl"),
    )


def test_a_command_can_be_kept_off_the_network_and_out_of_the_log(tmp_path, monkeypatch, caplog):
    seen = {}

    @contextmanager
    def handed_to(user, repo):  # noqa: ARG001
        yield str(tmp_path)

    def as_user(user, env, argv, home, cwd, network):  # noqa: ARG001
        seen["network"] = network
        return SimpleNamespace(argv=["sh", "-c", "echo '=== VALKEY BUG REPORT START'; exit 1"], env={})

    monkeypatch.setattr(engine_mod, "isolated_user", lambda: "agent-fix")
    monkeypatch.setattr(engine_mod, "handed_to", handed_to)
    monkeypatch.setattr(engine_mod, "as_user", as_user)
    with caplog.at_level("INFO"):
        result = engine_mod.run_test_command(str(tmp_path), "make test", timeout=30, offline=True, quiet=True)

    assert seen == {"network": False}
    assert result.crashed and not result.passed
    assert "BUG REPORT" not in caplog.text
    # Nor is the command, which can name the test that crashed the server.
    monkeypatch.setattr(
        engine_mod, "_run_in_own_group", MagicMock(side_effect=subprocess.TimeoutExpired("sh", 30, output=b"", stderr=b"")),
    )
    with caplog.at_level("INFO"):
        assert engine_mod.run_test_command(str(tmp_path), "make test", timeout=30, offline=True, quiet=True).timed_out
    assert "timed out after 30s" in caplog.text and "make test" not in caplog.text
    # Without the separate account nothing keeps a command off the network: it is not run at all.
    monkeypatch.setattr(engine_mod, "isolated_user", lambda: "")
    with pytest.raises(RuntimeError, match="off the network"):
        engine_mod.run_test_command(str(tmp_path), "make test", timeout=30, offline=True)


@pytest.mark.parametrize("line", [
    "=== VALKEY BUG REPORT START: Cut & paste starting from here ===",
    "Valkey 9.1.0 crashed by signal: 11, si_code: 1",
    "[1/1] DictTest.shrinks killed by signal 11",
    "=== ASSERTION FAILED ===",
    "------ STACK TRACE ------ Guru Meditation: \"panic\" #server.c:123",
    "==4242==ERROR: AddressSanitizer: heap-use-after-free on address 0x60200000",
])
def test_every_way_the_servers_code_reports_a_crash_is_one(line):
    from scripts.agent_fix.verification import shows_crash

    assert shows_crash(f"[ok]: before (1 ms)\n{line}\n")
    assert not shows_crash("[err]: value is right in tests/unit/value.tcl")


def test_only_a_failed_jobs_guide_says_how_to_tell_a_test_bug_from_a_server_bug():
    """A change made from a test written for it has a test that is right, and frozen: the source changes."""
    change, failed_job = engine_mod.guide_for("valkey-io/valkey"), engine_mod.guide_for("valkey-io/valkey", failed_job=True)

    assert change.startswith("# Making a change to Valkey\n")
    assert "## Writing the test" in change and "## How your change is run" in change and "Do not patch `deps/`" in change
    # The briefing names the command code runs: the guide gives none of its own.
    assert "```sh" not in change
    assert "First decide what failed" not in change and "start from neither" not in change
    # A failed job gets both: what the failure is, then the conventions every change follows.
    assert failed_job.startswith("# Fixing a failed CI job\n") and failed_job.endswith(change)
    # It is told to start from neither answer: told to look in the tests first, it changed tests the server had broken.
    assert "Decide which it is before choosing where to fix it, and start from neither\nanswer." in failed_job
    assert "fix first" not in failed_job and "Say in\n`server_behaviour` what the server did" in failed_job
    assert engine_mod.guide_for("nobody/nothing", failed_job=True) == ""


# --- revising the bot's own pull request for its review comments -------------

_REVISED_TEST = "tests/unit/wait.tcl"


def _reviewed_pr(tmp_path: Path, monkeypatch) -> FixTask:
    """A pull request whose one commit changes the test "child is killed", with a review thread on it.

    The default branch has a commit before the branch point ("add the tests")
    and one after it; the pull request's ``base.sha`` is the stale one GitHub
    reports, from before either.
    """
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment

    source, stale_base_sha = _source_repo(tmp_path)
    (source / "tests" / "unit").mkdir(parents=True)
    (source / _REVISED_TEST).write_text(
        'test "server starts" {\n    assert 1\n}\n\ntest "child is killed" {\n    after 100\n}\n', encoding="utf-8",
    )
    git(source, "add", "tests")
    git(source, "commit", "-m", "add the tests")
    base_sha = git(source, "rev-parse", "HEAD")
    (source / _REVISED_TEST).write_text(
        'test "server starts" {\n    assert 1\n}\n\ntest "child is killed" {\n    wait_for_child\n}\n', encoding="utf-8",
    )
    git(source, "commit", "-am", "Wait for the child")
    head_sha = git(source, "rev-parse", "HEAD")
    git(source, "branch", "upstream", base_sha)
    git(source, "checkout", "-q", "upstream")
    (source / "README.md").write_text("Landed on the base after the branch point.\n", encoding="utf-8")
    git(source, "add", "README.md")
    git(source, "commit", "-m", "A base commit after the branch point")
    git(source, "checkout", "-q", "--detach", head_sha)
    _install_clone(monkeypatch, source)
    thread = ReviewThread(
        node_id="T1", comment_id=11, path=_REVISED_TEST, line=6, diff_hunk="@@ -5,3 +5,3 @@",
        comments=(ThreadComment("alice", "Say why the wait matters."),),
    )
    return replace(
        _task(head_sha),
        revision=Revision(title="Wait for the child", body="", base_sha=stale_base_sha, threads=(thread,)),
    )


def _reviewed_pr_task(head_sha: str, base_sha: str) -> FixTask:
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment

    thread = ReviewThread(node_id="T1", comment_id=11, path="src/unit/test_value.cpp", line=1, diff_hunk="",
                          comments=(ThreadComment("alice", "Name the case."),))
    return replace(_task(head_sha), revision=Revision(title="t", body="", base_sha=base_sha, threads=(thread,)))


def _revising_agent(seen: dict, *, action=CandidateAction.PATCH):
    from scripts.agent_fix.models import ThreadReply

    def agent(task, repo_dir, job_log, *, context, **_kwargs):
        seen.update(job_log=job_log, context=context)
        if action is CandidateAction.PATCH:
            path = Path(repo_dir) / _REVISED_TEST
            path.write_text(path.read_text(encoding="utf-8").replace(
                "    wait_for_child", "    # The handler must be installed first.\n    wait_for_child",
            ), encoding="utf-8")
        return FixCandidate(
            action=action, title="Say why the test waits", reasoning="adds the comment",
            changed_paths=(_REVISED_TEST,) if action is CandidateAction.PATCH else (),
            replies=(ThreadReply("T1", True, "Added the reason."), ThreadReply("T9", True, "Not a thread shown.")),
        )

    return agent


def _ran(*_args) -> TestRun:
    return TestRun(passed=True, output="", report="[ok]: child is killed (3 ms)\n" * 40)


def test_a_revision_answers_every_thread_before_anything_is_pushed(tmp_path):
    """A thread the session left out was answered "does not say how it answers this comment", after the push."""
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment, ThreadReply

    tmp_path.mkdir(exist_ok=True)
    repo, head = _blocks_repo(tmp_path, A="bad")
    (repo / "tests" / "unit" / "t.tcl").write_text('test "A" {\n    good\n}\n\n', encoding="utf-8")
    threads = tuple(
        ReviewThread(node_id=name, comment_id=number, path="tests/unit/t.tcl", line=1, diff_hunk="",
                     comments=(ThreadComment("alice", "Why?"),))
        for number, name in enumerate(("T1", "T2", "review-9"), 1)
    )
    task = replace(_task(head), revision=Revision(title="t", body="", base_sha=head, threads=threads))

    def handed_back(action, *replies):
        candidate = FixCandidate(action=action, reasoning="r", changed_paths=("tests/unit/t.tcl",), replies=replies)
        return engine_mod._checked_candidate(task, str(repo), head, candidate)

    one = ThreadReply("T1", True, "Done.")
    for action in (CandidateAction.PATCH, CandidateAction.REFUSE):
        with pytest.raises(engine_mod._Reworded, match="has none for `T2`, `review-9`"):
            handed_back(action, one)
    every = tuple(ThreadReply(thread.node_id, True, "Done.") for thread in threads)
    assert handed_back(CandidateAction.PATCH, *every).replies == every


def test_a_revision_that_never_answers_a_thread_is_not_pushed(tmp_path, monkeypatch):
    """After its reminders the revision was pushed all the same, with the thread it left out."""
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: VerifyPlan(build="true", test="true", tests=tests))
    asked: list[str] = []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        asked.append(feedback)
        path = Path(repo_dir) / _REVISED_TEST
        path.write_text(path.read_text(encoding="utf-8").replace(
            "    wait_for_child", "    # The handler must be installed first.\n    wait_for_child",
        ), encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, title="t", reasoning="adds the comment",
                            changed_paths=(_REVISED_TEST,), replies=())

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=_ran)

    # Two reminders that cost no round, then three rounds: each was told, and nothing is pushed.
    assert candidate.action is CandidateAction.REFUSE and len(asked) == 5
    assert all("Every review thread needs a reply, and `replies` has none for `T1`." in told for told in asked[1:])
    assert "that you did not do it in this revision and why" in asked[1]
    # The report is for a maintainer: it says what was missing, without what was for the agent alone.
    assert candidate.summary.endswith("Last: Every review thread needs a reply, and `replies` has none for `T1`.")


def _checking_revision(tmp_path, monkeypatch, edit, verdicts=((True, "fine"),)):
    """A revision by a session that makes ``edit`` to the pull request's test file and asks for a check before it
    answers: the candidate, and for each of its runs the conversation it took up, what a check showed it, and
    whether it was sent feedback."""
    from scripts.agent_fix.models import ThreadReply

    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: VerifyPlan(
        build="true", test="run " + ", ".join(test.name or test.file for test in tests), tests=tests,
    ))
    runs, answers = [], iter(verdicts)

    def run(repo_dir, command, _timeout=None):
        """Every test the file names passes."""
        source = (Path(repo_dir) / _REVISED_TEST).read_text(encoding="utf-8")
        report = "\n".join(f"[ok]: {name} (1 ms)" for name in re.findall(r'test "([^"]+)"', source) * 40)
        return TestRun(True, report, report)

    def agent(task, repo_dir, job_log, *, session=None, checked="", feedback="", **_kwargs):  # noqa: ARG001
        runs.append((session.id, checked, bool(feedback)))
        session.id = session.id or "s-1"
        if len(runs) == 1:
            path = Path(repo_dir) / _REVISED_TEST
            path.write_text(edit(path.read_text(encoding="utf-8")), encoding="utf-8")
            return FixCandidate(action=CandidateAction.CHECK)
        return FixCandidate(action=CandidateAction.PATCH, title="t", reasoning="r", changed_paths=(_REVISED_TEST,),
                            replies=(ThreadReply("T1", True, "Done."),))

    candidate = engine_mod.prepare_revision(
        task, agent_func=agent, test_func=run, review_func=lambda *a, **k: next(answers),
    )
    return candidate, runs


def test_a_revision_has_its_change_run_and_is_taken_up_when_sent_back_as_a_ci_fix_is(tmp_path, monkeypatch):
    """A revision sent back by its review went to a new session, which read the threads and the change again."""
    candidate, runs = _checking_revision(
        tmp_path, monkeypatch, lambda source: source.replace('"child is killed"', '"child is reaped"'),
        verdicts=[(False, "The reply names no reason."), (True, "fine")],
    )

    assert candidate.action is CandidateAction.PATCH and "Review: fine" in candidate.verification
    asked, answered, sent_back = runs
    assert asked == ("", "", False)
    # The check runs the tests the pull request has with the patch on, as the round does: here the one it renamed.
    # What the run printed follows the line: a session reads there what its test did.
    assert answered[0] == "s-1" and answered[1].startswith("With the fix, `true && run child is reaped` passed 1 loop(s).")
    assert sent_back == ("s-1", "", True)


def test_a_revisions_check_says_when_its_patch_leaves_no_test_to_run(tmp_path, monkeypatch):
    """A round that left none was sent back for it; the session that asks first is told the same."""
    _candidate, runs = _checking_revision(
        tmp_path, monkeypatch, lambda source: source.partition('test "child is killed"')[0],
    )

    assert runs[1][1] == engine_mod.NO_TEST_LEFT


def test_only_the_tests_a_patch_changes_are_the_ones_to_run(tmp_path):
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / _REVISED_TEST).write_text(
        'proc helper {} {}\n\ntest "server starts" {\n    assert 1\n}\n\ntest {child is killed} {\n    wait\n}\n',
        encoding="utf-8",
    )
    patch = f"--- a/{_REVISED_TEST}\n+++ b/{_REVISED_TEST}\n@@ -7,3 +7,3 @@\n test {{child is killed}} {{\n-    after\n+    wait\n }}\n"

    assert engine_mod.changed_tests(str(tmp_path), patch) == (FailedTest("child is killed", _REVISED_TEST),)
    # A change outside every named test is run with its whole file; a file that is not a Tcl test names none.
    outside = f"--- a/{_REVISED_TEST}\n+++ b/{_REVISED_TEST}\n@@ -1 +1 @@\n-proc helper {{}} {{ }}\n+proc helper {{}} {{}}\n"
    assert engine_mod.changed_tests(str(tmp_path), outside) == (FailedTest("", _REVISED_TEST),)
    assert engine_mod.changed_tests(str(tmp_path), "--- a/src/a.c\n+++ b/src/a.c\n@@ -1 +1 @@\n-a\n+b\n") == ()


def test_a_changed_test_whose_name_is_built_at_run_time_is_run_with_its_whole_file(tmp_path):
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / _REVISED_TEST).write_text(
        'foreach mode {no lz4} {\n    test "child is killed (mode $mode)" {\n        wait\n    }\n}\n', encoding="utf-8",
    )
    patch = f"--- a/{_REVISED_TEST}\n+++ b/{_REVISED_TEST}\n@@ -3 +3 @@\n-        after\n+        wait\n"

    assert engine_mod.changed_tests(str(tmp_path), patch) == (FailedTest("", _REVISED_TEST),)


def test_a_revision_whose_review_runs_out_of_time_still_fails_the_attempt(tmp_path, monkeypatch):
    """A revision is pushed and its threads are answered: none of that is done with a change nobody read."""
    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: VerifyPlan(build="true", test="true", tests=tests))

    def ran_out(*_args, **_kwargs):
        raise AgentTimeout("the review agent failed (exit 1): timeout after 900s")

    with pytest.raises(AgentTimeout):
        engine_mod.prepare_revision(task, agent_func=_revising_agent({}), test_func=_ran, review_func=ran_out)


def test_the_pull_requests_diff_the_agent_is_given_has_a_cap_like_every_other_field(tmp_path, monkeypatch):
    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: VerifyPlan(build="true", test="true", tests=tests))
    monkeypatch.setattr(engine_mod, "_REVISION_DIFF_CHARS", 60)
    seen: dict = {}

    engine_mod.prepare_revision(task, agent_func=_revising_agent(seen), test_func=_ran)

    diff = seen["context"].revision_diff
    assert diff.startswith("diff --git") and len(diff) < 60 + 200
    # Said without a command: the session that reads it may have no shell.
    assert "more characters; the files in the checkout hold the whole change]" in diff and "git diff" not in diff
    # Cut on a line, so that what is shown is whole lines of the diff.
    assert "[cut here:" in diff.split("\n\n", 1)[1]
    assert engine_mod._capped_diff("short") == "short"


def test_the_pull_requests_diff_is_taken_from_the_branch_point_not_from_its_base_sha(tmp_path, monkeypatch):
    """The default branch's own commits, before the branch point or after it, are not the pull request's change."""
    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: VerifyPlan(build="true", test="true", tests=tests))
    seen: dict = {}

    engine_mod.prepare_revision(task, agent_func=_revising_agent(seen), test_func=_ran)

    diff = seen["context"].revision_diff
    assert "-    after 100\n+    wait_for_child" in diff
    # Neither the commit that added the test file nor the one that landed after the branch point.
    assert "new file mode" not in diff and '+test "server starts"' not in diff
    assert "README.md" not in diff and "after the branch point" not in diff


def test_a_revision_is_made_on_the_pull_requests_head_and_run_with_the_tests_it_changes(tmp_path, monkeypatch):
    task = _reviewed_pr(tmp_path, monkeypatch)
    planned: dict = {}
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: (
        planned.update(tests=tests, **kwargs) or VerifyPlan(build="true", test="true", tests=tests)
    ))
    seen: dict = {}

    candidate = engine_mod.prepare_revision(task, agent_func=_revising_agent(seen), test_func=_ran)

    # The agent and the reviewer are shown the pull request's change and its threads, and no job log.
    assert seen["job_log"] == ""
    assert "-    after 100\n+    wait_for_child" in seen["context"].revision_diff
    assert '"thread": "T1"' in seen["context"].revision_threads
    assert "Say why the wait matters." in seen["context"].revision_threads
    assert "the tests this pull request changes must run and pass" in seen["context"].verification
    # Only the test the pull request changes runs, with the plain commands: no job failed.
    assert planned == {
        "tests": (FailedTest("child is killed", _REVISED_TEST),), "scheduled": False, "job": engine_mod._REVISION_JOB,
    }
    # The patch is the revision alone, on top of the pull request's own change.
    assert candidate.action is CandidateAction.PATCH
    assert "+    # The handler must be installed first." in candidate.patch
    assert "after 100" not in candidate.patch
    assert "passed 40 loop(s)" in candidate.verification
    # The revision is not the fix, so nothing is run without it.
    assert "Without the fix" not in candidate.verification
    # Only a thread the agent was shown is answered.
    assert [(reply.node_id, reply.addressed) for reply in candidate.replies] == [("T1", True)]


def test_a_revision_that_renames_its_test_is_run_by_the_name_the_pull_request_has_now(tmp_path, monkeypatch):
    """A reviewer asked for a test to be renamed: every round was run by the old name, and failed as not run."""
    from scripts.agent_fix.models import ThreadReply

    task = _reviewed_pr(tmp_path, monkeypatch)
    planned: list = []
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: (
        planned.append(tests) or VerifyPlan(build="true", test="true", tests=tests)
    ))
    renamed = "child is killed once its handler is set"

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):
        agent.feedback.append(feedback)
        path = Path(repo_dir) / _REVISED_TEST
        path.write_text(path.read_text(encoding="utf-8").replace('"child is killed"', f'"{renamed}"'), encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, title="Wait for the child", reasoning="renames the test",
            changed_paths=(_REVISED_TEST,), replies=(ThreadReply("T1", True, "Renamed it."),),
        )

    agent.feedback = []

    def run(repo_dir, _command, _timeout):
        names = re.findall(r'test "([^"]+)"', (Path(repo_dir) / _REVISED_TEST).read_text(encoding="utf-8"))
        report = "\n".join(f"[ok]: {name} (3 ms)" for name in names)
        return TestRun(passed=True, output=report, report=report)

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=run)

    assert candidate.action is CandidateAction.PATCH and agent.feedback == [""]
    assert planned[0] == (FailedTest("child is killed", _REVISED_TEST),)
    assert planned[-1] == (FailedTest(renamed, _REVISED_TEST),)
    assert f"so code ran the ones it has now: `{renamed}` in `{_REVISED_TEST}`." in candidate.verification
    assert "the tests this pull request changes must run and pass" not in candidate.verification


def _planned_revision(tmp_path, monkeypatch, edit, *, authorized=False):
    """The tests each plan of a revision ran, for a pull request that changes the last of four tests and a round
    that ``edit`` makes in the tree. Its one comment is a request only when ``authorized``."""
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment, ThreadReply

    source, base = _source_repo(tmp_path)
    (source / "tests" / "unit").mkdir(parents=True)
    tests = "".join(f'test "{name}" {{\n    after 100\n}}\n\n' for name in ("a", "b", "c", "d"))
    (source / _REVISED_TEST).write_text(tests, encoding="utf-8")
    git(source, "add", "tests")
    git(source, "commit", "-m", "add the tests")
    git(source, "branch", "upstream")
    (source / _REVISED_TEST).write_text(tests.replace('"d" {\n    after 100', '"d" {\n    wait_for_child'), encoding="utf-8")
    git(source, "commit", "-am", "Wait for the child")
    _install_clone(monkeypatch, source)
    thread = ReviewThread(node_id="T1", comment_id=11, path=_REVISED_TEST, line=14, diff_hunk="",
                          comments=(ThreadComment("alice", "Fix the others the same way.", authorized),))
    task = replace(_task(git(source, "rev-parse", "HEAD")),
                   revision=Revision(title="Wait", body="", base_sha=base, threads=(thread,)))
    planned: list = []
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: (
        planned.append(tests) or VerifyPlan(build="true", test="true", tests=tests)
    ))

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):
        agent.feedback.append(feedback)
        changed = edit(Path(repo_dir))
        return FixCandidate(action=CandidateAction.PATCH, title="Wait", reasoning="r", changed_paths=changed,
                            replies=(ThreadReply("T1", True, "Done."),))

    agent.feedback = []

    def run(repo_dir, _command, _timeout):
        names = re.findall(r'test "([^"]+)"', (Path(repo_dir) / _REVISED_TEST).read_text(encoding="utf-8"))
        report = "\n".join(f"[ok]: {name} (3 ms)" for name in names)
        return TestRun(passed=True, output=report, report=report)

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=run)
    return candidate, agent.feedback, planned


def test_a_round_that_changes_other_tests_still_runs_the_one_its_pull_request_changes(tmp_path, monkeypatch):
    """Three tests are all a plan runs: a round fixing the same fault in three others put the pull request's own out."""
    def same_fault_in_the_others(repo: Path) -> tuple[str, ...]:
        path = repo / _REVISED_TEST
        path.write_text(path.read_text(encoding="utf-8").replace("after 100", "wait_for_child"), encoding="utf-8")
        return (_REVISED_TEST,)

    candidate, feedback, planned = _planned_revision(tmp_path, monkeypatch, same_fault_in_the_others)

    assert candidate.action is CandidateAction.PATCH and feedback == [""]
    assert planned[0] == (FailedTest("d", _REVISED_TEST),)
    assert planned[1][0] == FailedTest("d", _REVISED_TEST) and len(planned[1]) == 3


def test_a_round_that_moves_the_fix_out_of_the_test_is_still_run_by_it(tmp_path, monkeypatch):
    """A reviewer asked for the change to the test to go, and the harness to be fixed instead."""
    def into_the_harness(repo: Path) -> tuple[str, ...]:
        git(repo, "checkout", "upstream", "--", _REVISED_TEST)
        (repo / "tests" / "support").mkdir(parents=True, exist_ok=True)
        (repo / "tests" / "support" / "util.tcl").write_text("proc wait_for_child {} {}\n", encoding="utf-8")
        return (_REVISED_TEST, "tests/support/util.tcl")

    candidate, feedback, planned = _planned_revision(tmp_path, monkeypatch, into_the_harness)

    assert candidate.action is CandidateAction.PATCH and feedback == [""]
    # The harness file is run whole besides, as the change to it is a change to a file of tests.
    assert planned[0] == (FailedTest("d", _REVISED_TEST),) and planned[1][0] == FailedTest("d", _REVISED_TEST)


def test_a_revision_that_leaves_its_pull_request_no_test_goes_back_to_the_agent(tmp_path, monkeypatch):
    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: VerifyPlan(build="true", test="true", tests=tests))
    agent = _withdrawing_agent("Close it: the committer wants the redirect kept.")
    removing = _revising_agent({})

    def first_removes_then_withdraws(task, repo_dir, job_log, *, feedback="", **kwargs):
        if not feedback:
            agent.feedback.append(feedback)
            made = removing(task, repo_dir, job_log, **kwargs)
            Path(repo_dir, _REVISED_TEST).unlink()
            return made
        return agent(task, repo_dir, job_log, feedback=feedback, **kwargs)

    candidate = engine_mod.prepare_revision(
        task, agent_func=first_removes_then_withdraws, test_func=lambda *_args: pytest.fail("nothing runs"),
    )

    assert candidate.withdrawn
    assert agent.feedback[1].startswith(engine_mod.NO_TEST_LEFT)


def test_a_revision_that_takes_out_the_test_that_failed_is_not_checked_by_the_rest_of_its_file(tmp_path, monkeypatch):
    """With `child is killed` taken out, its file run whole passed by `server starts` alone."""
    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: VerifyPlan(build="true", test="true", tests=tests))
    agent = _withdrawing_agent("Close it: the test was all it fixed.")
    revising = _revising_agent({})

    def first_takes_the_test_out_then_withdraws(task, repo_dir, job_log, *, feedback="", **kwargs):
        if not feedback:
            agent.feedback.append(feedback)
            made = revising(task, repo_dir, job_log, **kwargs)
            path = Path(repo_dir, _REVISED_TEST)
            path.write_text(path.read_text(encoding="utf-8").split('test "child is killed"')[0], encoding="utf-8")
            return made
        return agent(task, repo_dir, job_log, feedback=feedback, **kwargs)

    candidate = engine_mod.prepare_revision(
        task, agent_func=first_takes_the_test_out_then_withdraws,
        test_func=lambda *_args: TestRun(passed=True, output="[ok]: server starts (3 ms)", report="[ok]: server starts (3 ms)"),
    )

    assert candidate.withdrawn
    assert agent.feedback[1].startswith(engine_mod.NO_TEST_LEFT)


def test_a_revision_that_takes_out_the_test_that_failed_is_not_checked_by_the_test_after_it(tmp_path, monkeypatch):
    """A deletion marks the line now in its place, the next test's first, as changed: with `d` taken out of the
    middle of its file, the test after it stood in for it and passed."""
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment, ThreadReply

    source, base = _source_repo(tmp_path)
    (source / "tests" / "unit").mkdir(parents=True)
    tests = "".join(f'test "{name}" {{\n    after 100\n}}\n\n' for name in ("c", "d", "e"))
    (source / _REVISED_TEST).write_text(tests, encoding="utf-8")
    git(source, "add", "tests")
    git(source, "commit", "-m", "add the tests")
    git(source, "branch", "upstream")
    (source / _REVISED_TEST).write_text(tests.replace('"d" {\n    after 100', '"d" {\n    wait_for_child'), encoding="utf-8")
    git(source, "commit", "-am", "Wait for the child")
    _install_clone(monkeypatch, source)
    thread = ReviewThread(node_id="T1", comment_id=11, path=_REVISED_TEST, line=6, diff_hunk="",
                          comments=(ThreadComment("alice", "Is this test needed?"),))
    task = replace(_task(git(source, "rev-parse", "HEAD")),
                   revision=Revision(title="Wait", body="", base_sha=base, threads=(thread,)))
    agent = _withdrawing_agent("Close it: the test was all it fixed.")

    def first_takes_the_test_out_then_withdraws(task, repo_dir, job_log, *, feedback="", **kwargs):
        if feedback:
            return agent(task, repo_dir, job_log, feedback=feedback, **kwargs)
        agent.feedback.append(feedback)
        path = Path(repo_dir, _REVISED_TEST)
        path.write_text(path.read_text(encoding="utf-8").replace('test "d" {\n    wait_for_child\n}\n\n', ""), encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, title="Wait", reasoning="r", changed_paths=(_REVISED_TEST,),
                            replies=(ThreadReply("T1", True, "Removed."),))

    candidate = engine_mod.prepare_revision(
        task, agent_func=first_takes_the_test_out_then_withdraws, test_func=lambda *_args: pytest.fail("nothing runs"),
    )

    assert candidate.withdrawn
    assert agent.feedback[1].startswith(engine_mod.NO_TEST_LEFT)


def test_a_revision_that_folds_its_test_into_the_one_after_it_is_checked_by_that_one(tmp_path, monkeypatch):
    """A reviewer asked for the test to go into the one after it: that one the round changed, and it stands in."""
    def folds_d_into_the_last(repo: Path) -> tuple[str, ...]:
        path = repo / _REVISED_TEST
        text = path.read_text(encoding="utf-8")
        assert 'test "c" {' in text and 'test "d" {\n    wait_for_child\n}\n\n' in text
        text = text.replace('test "c" {\n    after 100', 'test "c" {\n    wait_for_child')
        path.write_text(text.replace('test "d" {\n    wait_for_child\n}\n\n', ""), encoding="utf-8")
        return (_REVISED_TEST,)

    candidate, feedback, planned = _planned_revision(tmp_path, monkeypatch, folds_d_into_the_last)

    assert candidate.action is CandidateAction.PATCH and feedback == [""]
    assert planned[-1] == (FailedTest("c", _REVISED_TEST),)


def test_a_revision_that_takes_its_test_out_is_not_checked_by_one_it_only_gave_a_comment(tmp_path, monkeypatch):
    """A comment added to the test before it marked that one as changed by the round, and it stood in."""
    def takes_d_out_and_comments_c(repo: Path) -> tuple[str, ...]:
        path = repo / _REVISED_TEST
        text = path.read_text(encoding="utf-8").replace('test "d" {\n    wait_for_child\n}\n\n', "")
        path.write_text(text.replace('test "c" {\n    after', 'test "c" {\n    # Covers the child too.\n\n    after'), encoding="utf-8")
        return (_REVISED_TEST,)

    candidate, feedback, _planned = _planned_revision(tmp_path, monkeypatch, takes_d_out_and_comments_c)

    assert candidate.action is CandidateAction.REFUSE
    assert feedback[1].startswith(engine_mod.NO_TEST_LEFT)


def test_a_revision_of_a_fix_that_is_its_test_may_not_take_that_test_out_whoever_asks(tmp_path, monkeypatch):
    """A pull request that changes only tests has its fix in them: with the test gone nothing is left to merge,
    and the answer to a reviewer who wants that is to withdraw."""
    def takes_d_out(repo: Path) -> tuple[str, ...]:
        path = repo / _REVISED_TEST
        path.write_text(path.read_text(encoding="utf-8").replace('test "d" {\n    wait_for_child\n}\n\n', ""), encoding="utf-8")
        return (_REVISED_TEST,)

    candidate, feedback, _planned = _planned_revision(tmp_path, monkeypatch, takes_d_out, authorized=True)

    assert candidate.action is CandidateAction.REFUSE and feedback[1].startswith(engine_mod.NO_TEST_LEFT)


def test_a_line_is_only_a_comment_by_the_language_of_its_file():
    only = engine_mod._only_a_comment
    assert only("    # waits for the child", "tests/unit/a.tcl") and only("", "tests/unit/a.tcl")
    assert only("  // waits for the child", "src/unit/test_a.cpp")
    # A directive is not a comment, and a comment that ends in a backslash takes the next line with it.
    assert not only("#if 0", "src/unit/test_a.cpp") and not only("#endif", "src/unit/test_a.cpp")
    assert not only("    # the assert below is off \\", "tests/unit/a.tcl")
    assert not only("    *value = 0;", "src/unit/test_a.cpp") and not only("    assert_equal 1 1", "tests/unit/a.tcl")


def test_a_revision_that_changes_nothing_addresses_no_thread(tmp_path, monkeypatch):
    task = _reviewed_pr(tmp_path, monkeypatch)

    candidate = engine_mod.prepare_revision(
        task, agent_func=_revising_agent({}, action=CandidateAction.REFUSE),
        test_func=lambda *_args: pytest.fail("nothing runs"),
    )

    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused
    assert [(reply.node_id, reply.addressed) for reply in candidate.replies] == [("T1", False)]
    assert not candidate.withdrawn


def _withdrawing_agent(*instead: str):
    """An agent that gives the pull request up each round, naming each of ``instead`` in turn as what to do."""
    from scripts.agent_fix.models import ThreadReply

    rounds = iter(instead)
    feedback: list[str] = []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):
        agent.feedback.append(feedback)
        return FixCandidate(
            action=CandidateAction.REFUSE, withdrawn=True, instead=next(rounds),
            summary="The default branch already prevents the failure since #4092.",
            replies=(ThreadReply("T1", True, "You are right: this change is redundant here."),),
        )

    agent.feedback = feedback
    return agent


def test_a_revision_may_give_the_pull_request_up_and_say_what_should_happen_instead(tmp_path, monkeypatch):
    """The reviewer showed the fix is not needed, and the bot agreed and could only keep it."""
    task = _reviewed_pr(tmp_path, monkeypatch)
    agent = _withdrawing_agent("Backport #4092 to 8.0.")

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=lambda *_args: pytest.fail("nothing runs"))

    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused and candidate.withdrawn
    assert candidate.instead == "Backport #4092 to 8.0." and candidate.patch == ""
    assert candidate.summary == "The default branch already prevents the failure since #4092."
    # Nothing was changed, so no thread is addressed by a commit: each has its answer.
    assert [(reply.node_id, reply.addressed) for reply in candidate.replies] == [("T1", False)]
    assert agent.feedback == [""]


def test_giving_a_pull_request_up_without_saying_what_instead_goes_back_to_the_agent(tmp_path, monkeypatch):
    task = _reviewed_pr(tmp_path, monkeypatch)
    agent = _withdrawing_agent("", "Backport #4092 to 8.0.")

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=lambda *_args: pytest.fail("nothing runs"))

    assert candidate.withdrawn and candidate.instead == "Backport #4092 to 8.0."
    assert agent.feedback[1].startswith("You chose `withdraw` but `instead` does not say what should happen")


_AGAIN = {"title": "Wait for the child in both tests", "opening": "Two tests return early.\n\nBoth now wait."}


@pytest.mark.parametrize("text", [False, True], ids=["answer only", "requested metadata edit"])
def test_a_clean_metadata_revision_preserves_legacy_replies(tmp_path, monkeypatch, text):
    from scripts.agent_fix.models import ThreadReply

    task = _reviewed_pr(tmp_path, monkeypatch)
    reply = ThreadReply("T1", False, "The test already waits.")
    proposed = FixCandidate(action=CandidateAction.REFUSE, replies=(reply,), **(_AGAIN if text else {}))

    candidate = engine_mod.prepare_revision(task, agent_func=lambda *_a, **_k: proposed)

    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused
    assert (candidate.title, candidate.opening, candidate.replies) == (proposed.title, proposed.opening, (reply,))


@pytest.mark.parametrize(("previous_patch", "text"), [
    (True, True), (False, True), (True, False), (False, False),
], ids=["previous patch", "dirty tree", "empty fields after patch", "empty fields in dirty tree"])
def test_unpublished_changes_cannot_supply_the_pr_description(tmp_path, monkeypatch, previous_patch, text):
    from scripts.agent_fix.models import ThreadReply

    task = _reviewed_pr(tmp_path, monkeypatch)
    thread = task.revision.threads[0]
    task = replace(task, revision=replace(task.revision, threads=(thread, replace(thread, node_id="T2"))))
    stale = ThreadReply("T1", True, "A description for this branch.")
    answer = ThreadReply("T2", False, "The test already waits.", depends_on_pr_edit=False)
    proposed = FixCandidate(action=CandidateAction.REFUSE, summary=stale.reply, replies=(stale, answer), **(_AGAIN if text else {}))
    rounds = iter([replace(proposed, action=CandidateAction.PATCH), proposed] if previous_patch else [proposed])

    def agent(task, repo_dir, job_log, **_kwargs):
        if not previous_patch:
            (Path(repo_dir) / _REVISED_TEST).write_text("# unpublished\n", encoding="utf-8")
        return next(rounds)

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=lambda *_args: pytest.fail("nothing runs"))

    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused and not candidate.patch
    assert (candidate.title, candidate.opening) == (task.revision.title, "")
    assert "title and description were kept" in candidate.summary
    replaced, preserved = candidate.replies
    # Its own words stay, with what became of the edit after them.
    assert (replaced.node_id, replaced.reply, replaced.addressed) == (
        "T1", f"{candidate.summary} Written before the edit was tried: A description for this branch.", False,
    )
    assert preserved == answer


def test_a_reply_that_relies_on_an_edit_the_answer_does_not_give_goes_back_to_its_author(tmp_path, monkeypatch):
    """With no new title or opening no edit is made, and the reply was posted as it was: "I updated the description"."""
    from scripts.agent_fix.models import ThreadReply

    task = _reviewed_pr(tmp_path, monkeypatch)
    seen: list[str] = []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):
        seen.append(feedback)
        claims = not feedback
        return FixCandidate(action=CandidateAction.REFUSE, summary="No file has to change.", replies=(
            ThreadReply("T1", False, "The description is for this branch." if claims else "It waits 30 seconds.",
                        depends_on_pr_edit=claims),
        ))

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=lambda *_args: pytest.fail("nothing runs"))

    assert [reply.reply for reply in candidate.replies] == ["It waits 30 seconds."]
    assert seen[1].startswith("The reply for `T1` sets `depends_on_pr_edit`, and `title` and `opening` give no new title")


def test_a_revision_does_not_put_a_sleep_where_the_wait_was(tmp_path, monkeypatch):
    """A revision took a wait out and wrote a longer sleep than the base branch has. The sleep the base branch's
    test had is the one a reviewer can ask to have back."""
    from scripts.agent_fix.models import ThreadReply

    task = _reviewed_pr(tmp_path, monkeypatch)
    seen: list[str] = []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):
        seen.append(feedback)
        path = Path(repo_dir) / _REVISED_TEST
        text = path.read_text(encoding="utf-8").replace("after 500", "wait_for_child")
        path.write_text(text.replace("    wait_for_child", "    after 100" if feedback else "    after 500"), encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=(_REVISED_TEST,),
                            replies=(ThreadReply("T1", True, "The test is as it was."),))

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=_ran, review_func=lambda *_a, **_k: (True, "ok"))

    assert seen[1].startswith(f"Your patch adds a fixed sleep to `{_REVISED_TEST}` (`after 500`).")
    assert "a test the base branch has keeps the timing it has there" in seen[1]
    assert len(seen) == 2 and candidate.action is CandidateAction.PATCH and "+    after 100" in candidate.patch


def test_a_description_written_again_holds_no_link(tmp_path, monkeypatch):
    from scripts.agent_fix.models import ThreadReply

    task = _reviewed_pr(tmp_path, monkeypatch)
    run = "https://github.com/valkey-io/valkey/actions/runs/46616296383"
    seen: list[str] = []

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):
        seen.append(feedback)
        opening = "The test raced the fork.\n\nIt waits for the child." if feedback else f"It failed ([run]({run})).\n\nIt waits."
        return FixCandidate(action=CandidateAction.REFUSE, summary="No file has to change.", opening=opening,
                            replies=(ThreadReply("T1", False, "A description for this branch.", depends_on_pr_edit=True),))

    candidate = engine_mod.prepare_revision(task, agent_func=agent, test_func=lambda *_args: pytest.fail("nothing runs"))

    assert seen[1].startswith(f"Your opening holds a link (`{run}`).")
    assert candidate.opening == "The test raced the fork.\n\nIt waits for the child."


def test_a_c_unit_test_the_pull_request_adds_is_one_of_the_tests_a_revision_runs(tmp_path, monkeypatch):
    """A labelled issue's test may be a C unit test: its pull request is revised like any other."""
    source, base = _source_repo(tmp_path)
    git(source, "branch", "upstream", base)
    (source / "src" / "unit").mkdir(parents=True)
    (source / "src" / "unit" / "test_value.cpp").write_text("TEST_F(ValueTest, is_right) {\n}\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    _install_clone(monkeypatch, source)
    planned: list = []
    monkeypatch.setattr(engine_mod, "plan_for", lambda _repo, tests, **_kwargs: planned.append(tests))
    task = _reviewed_pr_task(git(source, "rev-parse", "HEAD"), base)

    engine_mod.prepare_revision(task, agent_func=_revising_agent({}, action=CandidateAction.REFUSE))

    assert planned == [(FailedTest("ValueTest.is_right", "src/unit/test_value.cpp"),)]


def test_a_pull_request_that_changes_no_test_the_bot_can_run_is_answered_and_not_changed(tmp_path, monkeypatch):
    task = _reviewed_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda *a, **k: None)
    seen: dict = {}

    candidate = engine_mod.prepare_revision(
        task, agent_func=_revising_agent(seen, action=CandidateAction.REFUSE),
        test_func=lambda *_args: pytest.fail("nothing runs"),
    )

    # The agent is told no change can be checked, and its answer to the thread is kept.
    assert "no change to it can be checked and none is pushed: choose `refuse`" in seen["context"].verification
    assert not seen["context"].verified_by_code
    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused
    assert [(reply.node_id, reply.addressed, reply.reply) for reply in candidate.replies] == [
        ("T1", False, "Added the reason."),
    ]
    # A patch all the same is sent back, never pushed unrun.
    patch = FixCandidate(action=CandidateAction.PATCH)
    assert engine_mod._no_change(patch, "", (), "") == engine_mod._UNCHECKED_REVISION
    assert engine_mod._no_change(candidate, "", (), "") == ""


def test_a_fix_that_changes_only_the_server_is_revised_with_the_tests_it_was_made_for(tmp_path, monkeypatch):
    """A CI-issue fix's pull request changes src/ alone: the revision runs its detector issue's test."""
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment

    source, _initial = _source_repo(tmp_path)
    (source / "tests" / "unit").mkdir(parents=True)
    (source / _REVISED_TEST).write_text('test "child is killed" {\n    wait_for_child\n}\n', encoding="utf-8")
    (source / "src").mkdir()
    (source / "src" / "server.c").write_text("int x = 1;\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the base")
    base_sha = git(source, "rev-parse", "HEAD")
    git(source, "branch", "upstream", base_sha)
    (source / "src" / "server.c").write_text("int x = 2;\n", encoding="utf-8")
    git(source, "commit", "-am", "Fix the server")
    head_sha = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    fixed = FailedTest("child is killed", _REVISED_TEST)
    thread = ReviewThread(node_id="T1", comment_id=11, path="src/server.c", line=1, diff_hunk="",
                          comments=(ThreadComment("alice", "Say why."),))
    task = replace(
        _task(head_sha), failure=replace(_task(head_sha).failure, failed_tests=(fixed,)),
        revision=Revision(title="Fix the server", body="", base_sha=base_sha, threads=(thread,)),
    )
    planned: dict = {}
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: (
        planned.update(tests=tests) or VerifyPlan(build="true", test="true", tests=tests)
    ))
    seen: dict = {}

    def agent(task, repo_dir, job_log, *, context, **_kwargs):
        seen.update(context=context)
        return FixCandidate(action=CandidateAction.REFUSE, reasoning="nothing to change", replies=())

    engine_mod.prepare_revision(task, agent_func=agent, test_func=_ran)

    assert planned == {"tests": (fixed,)}
    assert "the tests this pull request fixes must run and pass" in seen["context"].verification


def _harness_pr(tmp_path: Path, monkeypatch, *, changed: str, tests: dict[str, str], branch: str) -> FixTask:
    """A pull request from ``branch`` whose one commit changes ``changed`` alone, in a checkout that has ``tests``."""
    from scripts.agent_fix.models import ReviewThread, Revision, ThreadComment

    source, _initial = _source_repo(tmp_path)
    for path, text in {**tests, changed: "# before\n", "runtest": "#!/bin/sh\n"}.items():
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text(text, encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the base")
    base_sha = git(source, "rev-parse", "HEAD")
    git(source, "branch", "upstream", base_sha)
    (source / changed).write_text("# after\n", encoding="utf-8")
    git(source, "commit", "-am", "The fix")
    head_sha = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    thread = ReviewThread(node_id="T1", comment_id=11, path=changed, line=1, diff_hunk="",
                          comments=(ThreadComment("alice", "Say why."),))
    task = _task(head_sha)
    return replace(
        task, target=replace(task.target, branch=branch),
        revision=Revision(title="The fix", body="", base_sha=base_sha, threads=(thread,)),
    )


def test_a_fix_that_changes_only_the_test_harness_is_revised_with_the_test_its_branch_is_named_for(
    tmp_path, monkeypatch,
):
    """A pull request that changes tests/support/cluster_util.tcl alone, which no command runs, had its
    revision declined for want of a test. Its branch is named for the suite it was made for."""
    suite = "tests/unit/cluster/replica-migration.tcl"
    task = _harness_pr(
        tmp_path, monkeypatch, changed="tests/support/cluster_util.tcl", branch="agent/fix/upstream/741f1522e006f682",
        tests={suite: 'test "Migrated replica reports zero repl offset" {\n    assert 1\n}\n'},
    )
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    seen: dict = {}

    candidate = engine_mod.prepare_revision(
        task, agent_func=_revising_agent(seen, action=CandidateAction.REFUSE),
        test_func=lambda *_args: pytest.fail("nothing runs"),
    )

    # The real plan: the harness file is no test, and the suite the failure timed out in is run whole.
    assert seen["context"].verified_by_code
    assert "--single unit/cluster/replica-migration " in seen["context"].verification
    assert "--only" not in seen["context"].verification
    assert "the tests this pull request fixes must run and pass" in seen["context"].verification
    assert candidate.action is CandidateAction.REFUSE


def test_a_fix_that_changes_only_the_server_is_revised_with_the_test_its_branch_is_named_for(tmp_path, monkeypatch):
    """Another shape: a named test, written with braces, behind a fix to the server, from the branch's earlier name."""
    fixed = FailedTest("child is killed", _REVISED_TEST)
    branch = upstream_mod.branch_for((fixed,)).replace("agent/fix/", "agent/ci-fix/")
    task = _harness_pr(
        tmp_path, monkeypatch, changed="src/server.c", branch=branch,
        tests={_REVISED_TEST: 'test "server starts" {\n}\n\ntest {child is killed} {\n    wait_for_child\n}\n'},
    )
    planned: list = []
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **kwargs: (
        planned.append(tests) or VerifyPlan(build="true", test="true", tests=tests)
    ))
    seen: dict = {}

    engine_mod.prepare_revision(task, agent_func=_revising_agent(seen, action=CandidateAction.REFUSE), test_func=_ran)

    assert planned == [(fixed,)]
    assert "the tests this pull request fixes must run and pass" in seen["context"].verification


def test_a_branch_named_for_a_test_the_checkout_does_not_name_leaves_the_revision_unchecked(tmp_path, monkeypatch):
    """The test was renamed since, or its name is built at run time: nothing stands in, and nothing is pushed unrun."""
    gone = upstream_mod.branch_for((FailedTest("child is killed (mode lz4)", _REVISED_TEST),))
    task = _harness_pr(
        tmp_path, monkeypatch, changed="tests/support/util.tcl", branch=gone,
        tests={_REVISED_TEST: 'foreach mode {no lz4} {\n    test "child is killed (mode $mode)" {\n    }\n}\n'},
    )
    monkeypatch.setattr(engine_mod, "plan_for", _REAL_PLAN_FOR)
    seen: dict = {}

    engine_mod.prepare_revision(
        task, agent_func=_revising_agent(seen, action=CandidateAction.REFUSE),
        test_func=lambda *_args: pytest.fail("nothing runs"),
    )

    assert not seen["context"].verified_by_code
    assert seen["context"].verification == engine_mod._UNCHECKED_REVISION


def test_the_tests_a_checkout_names_are_its_tcl_files_and_tests_and_its_c_unit_tests(tmp_path):
    for path, text in {
        _REVISED_TEST: (
            'test "server starts" {\n}\nforeach m {a b} {\n    test "child $m" {\n    }\n}\ntest {child is killed} {\n}\n'
        ),
        "src/unit/test_value.cpp": "TEST_F(ValueTest, is_right) {\n}\n",
    }.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")

    assert list(engine_mod.checkout_tests(str(tmp_path))) == [
        FailedTest("", _REVISED_TEST), FailedTest("server starts", _REVISED_TEST),
        FailedTest("child is killed", _REVISED_TEST),
        # A log names a C unit test's file by its base name, the checkout by its path: a branch may be named for either.
        FailedTest("ValueTest.is_right", "src/unit/test_value.cpp"), FailedTest("ValueTest.is_right", "test_value.cpp"),
    ]


# --- a pull request that conflicts with its base branch -----------------------------------------


def _conflicting_pr(tmp_path: Path, monkeypatch, *, threads=(), ours="", theirs="") -> FixTask:
    """A pull request and its base branch that both rewrote the wait of the test "child is killed".

    The pull request also adds a file, and the base branch changed another test since. ``ours`` and ``theirs``
    are what the base branch and the pull request add at the end of the file.
    """
    from scripts.agent_fix.models import Revision

    source, _stale = _source_repo(tmp_path)
    test, extra = source / _REVISED_TEST, source / "wait.txt"
    test.parent.mkdir(parents=True)
    text = 'test "server starts" {\n    assert 1\n}\n\ntest "child is killed" {\n    after 100\n}\n'
    test.write_text(text, encoding="utf-8")
    git(source, "add", "tests")
    git(source, "commit", "-m", "add the tests")
    branched = git(source, "rev-parse", "HEAD")
    test.write_text(text.replace("after 100", "wait_for_child\n    after 5") + theirs, encoding="utf-8")
    extra.write_text("a file of the change\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "Wait for the child")
    head = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", "-b", "upstream", branched)
    test.write_text(text.replace("after 100", "after 300").replace("assert 1", "assert 2") + ours, encoding="utf-8")
    git(source, "commit", "-am", "Wait longer")
    tip = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    task = _task(tip)
    return replace(
        task, target=replace(task.target, conflicting_head=head),
        revision=Revision(title="Wait for the child", body="", base_sha=tip, threads=threads),
    )


def _resolving_agent(seen: list, *resolutions: str):
    """An agent that puts each of ``resolutions`` in turn in the place of what git marked."""
    def agent(task, repo_dir, job_log, *, context, feedback="", **_kwargs):
        path = Path(repo_dir) / _REVISED_TEST
        seen.append((path.read_text(encoding="utf-8"), context, feedback))
        resolved = resolutions[len(seen) - 1]
        if resolved:
            path.write_text(re.sub(r"<{7}.*>{7}[^\n]*\n", resolved, seen[0][0], flags=re.S), encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, title="Wait for the child", reasoning="keeps the wait on the child",
            changed_paths=(_REVISED_TEST,),
        )

    return agent


def test_a_conflict_is_resolved_on_the_base_branchs_tip_with_the_change_merged_in(tmp_path, monkeypatch):
    task = _conflicting_pr(tmp_path, monkeypatch)
    planned: list = []
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: (
        planned.append(tests) or VerifyPlan(build="true", test="true", tests=tests)
    ))
    seen: list = []

    candidate = engine_mod.prepare_revision(
        task, agent_func=_resolving_agent(seen, "    wait_for_child\n    after 5\n"), test_func=_ran,
        review_func=lambda *_args, **_kwargs: (True, "fine"),
    )

    marked, context, _feedback = seen[0]
    # The base branch's side first, and what git merged by itself already in place.
    assert re.search(r"<{7} [^\n]*\n    after 300\n={7}\n    wait_for_child\n    after 5\n>{7} ", marked)
    assert "assert 2" in marked
    assert context.conflicts == (_REVISED_TEST,)
    # What the base branch did to it, which a session without a shell could not look up.
    assert "Wait longer\n" in context.base_changes and "-    after 100\n+    after 300" in context.base_changes
    # The change it had, from where it branched.
    assert "-    after 100\n+    wait_for_child\n+    after 5" in context.revision_diff
    assert planned[0] == (FailedTest("child is killed", _REVISED_TEST),)
    # The patch is the whole change on the tip: the resolved test, and the file that did not conflict. A sleep
    # that the pull request had is not a new one.
    assert candidate.action is CandidateAction.PATCH
    assert candidate.changed_paths == (_REVISED_TEST, "wait.txt")
    assert "-    after 300\n+    wait_for_child\n+    after 5" in candidate.patch
    assert "assert 1" not in candidate.patch


def test_a_patch_that_leaves_a_conflict_marker_goes_back(tmp_path, monkeypatch):
    task = _conflicting_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: (
        VerifyPlan(build="true", test="true", tests=tests)
    ))
    seen: list = []

    candidate = engine_mod.prepare_revision(
        task, agent_func=_resolving_agent(seen, "", "    wait_for_child\n"), test_func=_ran,
        review_func=lambda *_args, **_kwargs: (True, "fine"),
    )

    assert seen[1][2].startswith(f"Your patch leaves conflict markers in `{_REVISED_TEST}`.")
    # What the first round left is still in the tree, the merge included.
    assert "<<<<<<<" in seen[1][0]
    assert candidate.action is CandidateAction.PATCH and "<<<<<<<" not in candidate.patch


def test_a_conflict_the_agent_does_not_resolve_is_refused_in_its_own_words(tmp_path, monkeypatch):
    task = _conflicting_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: (
        VerifyPlan(build="true", test="true", tests=tests)
    ))

    candidate = engine_mod.prepare_revision(
        task, agent_func=lambda *_args, **_kwargs: FixCandidate(
            action=CandidateAction.REFUSE, summary="The base branch dropped the test.", title="Wait for the child",
        ), test_func=_ran,
    )

    assert (candidate.action, candidate.summary, candidate.patch) == (
        CandidateAction.REFUSE, "The base branch dropped the test.", "",
    )


@pytest.mark.parametrize("cleaned", [False, True])
def test_a_conflict_given_up_still_says_why(tmp_path, monkeypatch, cleaned):
    """Nothing else on the pull request would: a conflict has no thread, and it is not tried again unasked."""
    task = _conflicting_pr(tmp_path, monkeypatch)
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: (
        VerifyPlan(build="true", test="true", tests=tests)
    ))
    resolving = _resolving_agent([], "    wait_for_child\n")
    rounds: list[str] = []

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        rounds.append(feedback)
        if len(rounds) == 1 and not cleaned:
            return resolving(task, repo_dir, job_log, feedback=feedback, **kwargs)
        if cleaned:
            engine_mod.restore(repo_dir)
        return FixCandidate(
            action=CandidateAction.REFUSE, summary="Both sides rewrote the wait.", title="Another title", opening="New.",
        )

    candidate = engine_mod.prepare_revision(
        task, agent_func=agent, test_func=_ran, review_func=lambda *_args, **_kwargs: (False, "the wait is gone"),
    )

    assert len(rounds) == (1 if cleaned else 2)
    # And describes no change that was not pushed.
    assert (candidate.action, candidate.summary, candidate.title, candidate.opening) == (
        CandidateAction.REFUSE, "Both sides rewrote the wait.", "Wait for the child", "",
    )


def test_a_test_the_base_branch_added_is_not_taken_for_the_pull_requests(tmp_path, monkeypatch):
    """Both added one at the end of the file, and git takes the brace they share out of the conflict."""
    task = _conflicting_pr(
        tmp_path, monkeypatch, ours='\ntest "base new" {\n    assert 3\n}\n', theirs='\ntest "pr new" {\n    assert 4\n}\n',
    )
    planned: list = []
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: (
        planned.append([test.name for test in tests]) or VerifyPlan(build="true", test="true", tests=tests)
    ))

    engine_mod.prepare_revision(
        task, agent_func=lambda *_args, **_kwargs: FixCandidate(action=CandidateAction.REFUSE, summary="s"), test_func=_ran,
    )

    assert planned == [["child is killed", "pr new"]]


def test_a_conflict_that_is_gone_when_the_fix_starts_is_merged_all_the_same(tmp_path, monkeypatch):
    """The base branch moved on meanwhile. The review comments of the run wait on it either way."""
    task = _conflicting_pr(tmp_path, monkeypatch)
    source = tmp_path / "source"
    git(source, "checkout", "-q", "upstream")
    git(source, "revert", "--no-edit", "HEAD")
    task = replace(task, target=replace(task.target, expected_sha=git(source, "rev-parse", "HEAD")))
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: (
        VerifyPlan(build="true", test="true", tests=tests)
    ))
    seen: list = []

    candidate = engine_mod.prepare_revision(
        task, agent_func=_resolving_agent(seen, ""), test_func=_ran, review_func=lambda *_args, **_kwargs: (True, "fine"),
    )

    assert seen[0][1].conflicts == () and "<<<<<<<" not in seen[0][0]
    assert candidate.action is CandidateAction.PATCH and "+    wait_for_child" in candidate.patch


def test_a_file_the_repository_ignores_is_not_lost_from_a_conflicting_pull_request(tmp_path, monkeypatch):
    """A patch is read from the tree without it, and the merge that was pushed would delete it."""
    task = _conflicting_pr(tmp_path, monkeypatch)
    source = tmp_path / "source"
    git(source, "checkout", "-q", "--detach", task.target.conflicting_head)
    (source / ".gitignore").write_text("*.out\n", encoding="utf-8")
    (source / "kept.out").write_text("added by hand\n", encoding="utf-8")
    git(source, "add", "-f", ".gitignore", "kept.out")
    git(source, "commit", "-m", "a person's commit")
    task = replace(task, target=replace(task.target, conflicting_head=git(source, "rev-parse", "HEAD")))
    git(source, "branch", "theirs")

    with pytest.raises(RuntimeError, match="adds files that the repository ignores: kept.out"):
        engine_mod.prepare_revision(task, agent_func=_resolving_agent([]), test_func=_ran)


def test_a_pull_requests_only_test_is_kept_when_the_base_branch_moved_it(tmp_path, monkeypatch):
    """The pull request's head has no such file, and without the test there was none to run."""
    task = _conflicting_pr(tmp_path, monkeypatch)
    source = tmp_path / "source"
    git(source, "checkout", "-q", "upstream")
    git(source, "mv", _REVISED_TEST, "tests/unit/moved.tcl")
    git(source, "commit", "-m", "Move the test")
    task = replace(task, target=replace(task.target, expected_sha=git(source, "rev-parse", "HEAD")))
    planned: list = []
    monkeypatch.setattr(engine_mod, "plan_for", lambda repo_dir, tests, **_kwargs: (
        planned.append([(test.name, test.file) for test in tests]) or VerifyPlan(build="true", test="true", tests=tests)
    ))
    shown: list = []

    engine_mod.prepare_revision(task, test_func=_ran, agent_func=lambda *_args, context, **_kwargs: (
        shown.append(context.base_changes) or FixCandidate(action=CandidateAction.REFUSE, summary="s")
    ))

    # What was done to the file before it was moved is shown with the move.
    assert "Move the test\n" in shown[0] and "+    after 300\n" in shown[0]

    assert planned and ("child is killed", "tests/unit/moved.tcl") in planned[0]
