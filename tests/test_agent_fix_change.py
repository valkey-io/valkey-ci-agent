from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.agent_fix import agent as agent_mod
from scripts.agent_fix import change as change_mod
from scripts.agent_fix import engine as engine_mod
from scripts.agent_fix import verification as verification_mod
from scripts.agent_fix.agent import AgentTimeout, WritingSession
from scripts.agent_fix.ci_job import JobCommands
from scripts.agent_fix.models import (
    CandidateAction,
    FailedTest,
    Failure,
    FixCandidate,
    FixContext,
    FixPolicy,
    FixTarget,
    FixTask,
    IssueRequest,
    OpenFix,
    ReviewThread,
    Revision,
    TargetKind,
    ThreadComment,
    ThreadReply,
)
from scripts.agent_fix.verification import LOOPS, TestRun, VerifyPlan
from tests.git_helpers import git
from tests.test_agent_fix_engine import _LOG, _install_clone, _source_repo, _task, _value_agent, _with_plan


@pytest.fixture(autouse=True)
def _a_passing_plan_and_no_real_sessions(monkeypatch):
    """As in the engine's tests: every test gets a plan whose build and test pass, unless it plans its own.

    And, as there, a CI fix that changes one product file and brings no test is not asked for one.
    The runners here print one result however many loops are asked for, so the loops a run shows are
    taken as the loops asked for: the engine's tests count them.
    """
    monkeypatch.setattr(engine_mod, "review_candidate", lambda *a, **k: (True, "looks right"))
    monkeypatch.setattr(engine_mod, "_loops_seen", lambda _plan, _result, loops: loops)
    monkeypatch.setattr(engine_mod, "_verify_product_change", lambda *_args: "")
    monkeypatch.setattr(engine_mod, "isolated_user", lambda: "")
    for module in (engine_mod, change_mod):
        monkeypatch.setattr(
            module, "plan_for", lambda repo_dir, tests, **_kwargs: VerifyPlan(build="true", test="true", tests=tests),
        )


# --- a labelled issue: the test first, then the change ------------------------------

_TEST_FILE = "tests/unit/value.tcl"
_TEST_NAME = "value is right"


def _issue_task(head_sha: str, **request) -> FixTask:
    failure = Failure(
        repo_full_name="owner/repo", run_id=0, head_sha=head_sha, job_id=0, job_name="test-ubuntu-latest",
        base_branch="main", issue_number=7, workflow="ci",
    )
    target = FixTarget(
        kind=TargetKind.DRAFT_PR, repo_full_name="owner/repo", base_repo_full_name="owner/repo",
        branch="agent/fix/issue-7-1", expected_sha=head_sha,
    )
    issue = IssueRequest(**{"number": 7, "title": "value is wrong", "body": "It says before.", **request})
    return FixTask(failure, target, FixPolicy.GENERAL, request=issue)


def _test_writer(*bodies, path=_TEST_FILE, **fields):
    """An agent writing the issue's test with each of ``bodies`` in turn, recording the feedback it got."""
    rounds = iter(bodies)

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        agent.feedback.append(feedback)
        target = Path(repo_dir) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f'test "{_TEST_NAME}" {{\n    {next(rounds)}\n}}\n', encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, root_cause="the value is stale", changed_paths=(path,),
            failing_tests=(FailedTest(_TEST_NAME, path),), **fields,
        )

    agent.feedback = []
    return agent


def _value_test(results=None):
    """A test runner: the issue's test passes when value.txt says right; ``results`` override the runs in turn."""
    forced = iter(results or ())

    def run(repo_dir, command, _timeout):
        run.commands.append(command)
        if command == "true":
            return TestRun(True, "built")
        passed = next(forced, None)
        if passed is None:
            passed = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        report = f"[ok]: {_TEST_NAME} (1 ms)" if passed else f"[err]: {_TEST_NAME} in {_TEST_FILE}"
        return TestRun(passed, f"output\n{report}", report)

    run.commands = []
    return run


def _approves(*_args, **_kwargs):
    return True, "examined an empty value and a restart"


def _prepare_change(tmp_path, monkeypatch, *, test_writer, agent=None, review=_approves, test=None, **request):
    """``review=None`` leaves the engine its own review, the search for a counterexample."""
    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    return change_mod.prepare_change(
        _issue_task(head_sha, **request),
        agent_func=agent or _value_agent("right"),
        review_func=review,
        test_func=test or _value_test(),
        evidence_func=test_writer,
    ), head_sha


def test_the_session_that_makes_a_labelled_issues_change_has_it_run_and_is_taken_up_when_sent_back(tmp_path, monkeypatch):
    """One issue's change took four rounds and four hours: each round was a session of its own, which read the
    issue, the guide and the code again, and none could have its change run before it answered."""
    runs, values = [], iter(["wrong", "right", "right"])
    verdicts = iter([(False, "It leaves the old value in the comment."), (True, "fine")])

    def agent(task, repo_dir, job_log, *, session=None, checked="", feedback="", **_kwargs):  # noqa: ARG001
        runs.append({"conversation": session.id, "checked": checked, "feedback": feedback})
        session.id = session.id or "s-1"
        (Path(repo_dir) / "value.txt").write_text(f"{next(values)}\n", encoding="utf-8")
        if len(runs) == 1:
            return FixCandidate(action=CandidateAction.CHECK)
        return FixCandidate(action=CandidateAction.PATCH, root_cause="stale value", changed_paths=("value.txt",))

    candidate, _head_sha = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
        review=lambda *a, **k: next(verdicts),
    )

    assert candidate.action is CandidateAction.PATCH and "Review: fine" in candidate.verification
    first, checked, sent_back = runs
    # The session starts once. It is shown what its first change does by the command its test failed by.
    assert (first["conversation"], first["checked"], first["feedback"]) == ("", "", "")
    assert checked["conversation"] == "s-1"
    assert checked["checked"].startswith("With your change, the failing test still fails within 1 loop(s): `true && true`.")
    # And the round the review sent back goes on in that conversation, with what the review said.
    assert sent_back["conversation"] == "s-1" and not sent_back["checked"]
    assert "A reviewer rejected the patch: It leaves the old value in the comment." in sent_back["feedback"]


def test_the_count_of_a_change_over_the_cap_is_not_taken_for_what_a_run_showed(tmp_path, monkeypatch):
    """The session that asked for a run and then answered over the cap is told the count, not the run again."""
    source, head_sha = _source_repo(tmp_path)
    monkeypatch.setattr(change_mod, "_tidy", lambda *_args: None)
    monkeypatch.setattr(change_mod, "_too_large", lambda _patch, _limit: "The change adds and removes 400 lines.")
    told = []

    def agent(task, repo_dir, job_log, **options):  # noqa: ARG001
        told.append(options)
        (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=("value.txt",))

    author = change_mod._tidied(agent, lambda *_run: TestRun(True, ""), time.monotonic() + 3600)
    session = WritingSession("", "")
    author(_issue_task(head_sha), str(source), "", session=session, checked="It passed.", feedback="", timeout=600)

    asked, corrected = told
    assert asked["checked"] == "It passed."
    assert "checked" not in corrected and corrected["session"] is session
    assert corrected["feedback"].startswith("The change adds and removes 400 lines.")


def test_a_labelled_issue_gets_its_test_first_and_then_the_change(tmp_path, monkeypatch):
    seen = {}
    author = _value_agent("right")

    def agent(task, repo_dir, job_log, **kwargs):
        seen.update(log=job_log, context=kwargs["context"], test=(Path(repo_dir) / _TEST_FILE).read_text())
        return author(task, repo_dir, job_log, **kwargs)

    writer = _test_writer("assert_equal right [value]", feature=True, criteria=("It says right.",))
    candidate, head_sha = _prepare_change(tmp_path, monkeypatch, test_writer=writer, agent=agent)

    assert candidate.action is CandidateAction.PATCH
    # The published patch is the test and the change, on the commit the issue was labelled at.
    assert candidate.changed_paths == (_TEST_FILE, "value.txt")
    assert f"+++ b/{_TEST_FILE}" in candidate.patch and "+right" in candidate.patch
    assert f"Before any change, on `{head_sha[:12]}`, `true && true` failed 3 of 3 runs." in candidate.verification
    assert "passed 40 loop(s)" in candidate.verification
    assert candidate.feature and candidate.criteria == ("It says right.",)
    assert f"+++ b/{_TEST_FILE}" in candidate.test_patch and "value.txt" not in candidate.test_patch
    # The change is made from the failing run, with the test in the tree and frozen.
    assert f"[err]: {_TEST_NAME}" in seen["log"]
    assert f"+++ b/{_TEST_FILE}" in seen["context"].evidence_detail
    assert "It says right." in seen["context"].evidence_detail
    assert "assert_equal right" in seen["test"]


def test_an_open_pull_request_to_the_same_code_is_shown_to_the_change_and_never_stops_it(tmp_path, monkeypatch):
    """A person's pull request to the same function was open, and the session was not shown it."""
    seen = {}
    author = _value_agent("right")

    def agent(task, repo_dir, job_log, **kwargs):
        seen.update(context=kwargs["context"])
        return author(task, repo_dir, job_log, **kwargs)

    source, head_sha = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    shown = OpenFix(number=5778, title="Fix MIGRATE", diff="+++ b/value.txt\n+other\n", where="`value.txt`")
    # A stranger's: the plan kept its number and the place, and nothing its author wrote.
    strangers = OpenFix(number=5779, title="", where="`value.txt`")
    task = replace(_issue_task(head_sha), open_fixes=(shown, strangers))

    candidate = change_mod.prepare_change(
        task, agent_func=agent, review_func=_approves, test_func=_value_test(),
        evidence_func=_test_writer("assert_equal right [value]"),
    )

    assert seen["context"].open_changes == (
        "## #5778: Fix MIGRATE\n\nIt changes `value.txt`.\n\n```diff\n+++ b/value.txt\n+other\n```\n\n"
        "## #5779\n\nIt changes `value.txt`.\n\n"
    )
    assert candidate.action is CandidateAction.PATCH and "value.txt" in candidate.changed_paths


def test_the_evidence_is_committed_in_the_scrubbed_environment(tmp_path, monkeypatch):
    """The commit is made in the tree the test's session wrote: run_git's default gives it the App's identity on a
    scrubbed environment, and the call passes no environment of its own, which would be this process's."""
    envs = []
    run_git = change_mod.run_git

    def recording(repo_dir, *args, **kwargs):
        if "commit" in args:
            envs.append(kwargs.get("env"))
        return run_git(repo_dir, *args, **kwargs)

    monkeypatch.setattr(change_mod, "run_git", recording)

    candidate, _head_sha = _prepare_change(tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"))

    assert candidate.action is CandidateAction.PATCH
    assert envs == [None]


def test_a_test_that_passes_on_the_unchanged_code_is_no_evidence(tmp_path, monkeypatch):
    writer = _test_writer(*["assert_equal before [value]"] * change_mod.EVIDENCE_ATTEMPTS)
    made = []
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=writer, test=_value_test([True] * change_mod.EVIDENCE_ATTEMPTS),
        agent=lambda *a, **k: made.append(a),
    )

    assert candidate.action is CandidateAction.REFUSE and not made
    assert "No test that shows the issue on the unchanged code was written in 5 attempts" in candidate.summary
    # What the last one showed is in the report: a maintainer reads why there is no change, and the run under it.
    assert "Last: Your test passes on the unchanged code (`true && true`)" in candidate.summary
    assert f"\n\nIts output:\noutput\n[ok]: {_TEST_NAME}" in candidate.summary
    assert len(writer.feedback) == 5
    assert "passes on the unchanged code" in writer.feedback[1]
    assert engine_mod._KEPT_TREE in writer.feedback[1]


def _gives_the_test_up(times, summary="It reads another database than the one it writes to."):
    """A session that, given the test to make the change from, answers ``retest`` ``times`` times and then makes
    the change; ``given`` is the failing run each was handed."""
    author = _value_agent("right")

    def agent(task, repo_dir, job_log, **kwargs):
        agent.given.append(job_log)
        if len(agent.given) <= times:
            return FixCandidate(action=CandidateAction.REFUSE, retest=True, summary=summary)
        return author(task, repo_dir, job_log, **kwargs)

    agent.given = []
    return agent


def test_a_test_that_does_not_show_the_issue_goes_back_to_the_session_that_wrote_it(tmp_path, monkeypatch):
    """A test failed every run on an assertion of its own that was not the issue's, which code cannot see. The
    session that was to make the change saw it, could not touch the frozen test, and refused: the issue was
    answered with a request that a person correct a test the bot had written."""
    taken_up = []
    honest = _test_writer("assert_equal right [other]", "assert_equal right [value]")

    def writer(task, repo_dir, job_log, *, session, **kwargs):
        test = Path(repo_dir) / _TEST_FILE
        taken_up.append({
            "session": session, "head": git(Path(repo_dir), "rev-parse", "HEAD"),
            "tree": test.read_text(encoding="utf-8") if test.is_file() else "",
        })
        return honest(task, repo_dir, job_log, **kwargs)

    candidate, head_sha = _prepare_change(tmp_path, monkeypatch, test_writer=writer, agent=_gives_the_test_up(1))

    assert candidate.action is CandidateAction.PATCH and not candidate.retest
    # Its author is taken up in the conversation it wrote the test in, on the commit it started from, with the
    # test in the tree to correct, what was found wrong with it and what its run printed.
    first, second = taken_up
    assert first["session"] is second["session"] and second["head"] == head_sha
    assert "assert_equal right [other]" in second["tree"]
    told = honest.feedback[1]
    assert "found that it does not show the issue: It reads another database than the one it writes to." in told
    assert f"\n\nIts output:\noutput\n[err]: {_TEST_NAME}" in told and told.endswith(engine_mod._KEPT_TREE)
    # The change is made from the test that came back, and is published with that one.
    assert "assert_equal right [value]" in candidate.test_patch
    assert "+right" in candidate.patch and "[other]" not in candidate.patch


def test_a_test_that_went_back_is_run_on_a_build_of_the_unchanged_code(tmp_path, monkeypatch):
    """The session that found the test wrong had its change built first. make keeps what is built, so the corrected
    test would run against that change, and pass on what is called the unchanged code."""
    changes = _value_agent("right")
    asked = []

    def agent(task, repo_dir, job_log, *, session, checked="", **kwargs):
        asked.append(checked)
        session.id = session.id or "s-1"
        if len(asked) == 1:
            (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
            return FixCandidate(action=CandidateAction.CHECK)
        if len(asked) == 2:
            return FixCandidate(action=CandidateAction.REFUSE, retest=True, summary="It asserts another key.")
        return changes(task, repo_dir, job_log, **kwargs)

    def test(repo_dir, command, _timeout):
        built = Path(repo_dir, "value.o")
        if not built.exists():
            with Path(repo_dir, ".git", "info", "exclude").open("a", encoding="utf-8") as exclude:
                exclude.write("/value.o\n")
            built.write_bytes(Path(repo_dir, "value.txt").read_bytes())
        passed = command == "true" or "right" in built.read_text(encoding="utf-8")
        report = f"[ok]: {_TEST_NAME} (1 ms)" if passed else f"[err]: {_TEST_NAME} in {_TEST_FILE}"
        return TestRun(passed, report, report)

    writer = _test_writer("assert_equal right [other]", "assert_equal right [value]")
    candidate, head_sha = _prepare_change(tmp_path, monkeypatch, test_writer=writer, agent=agent, test=test)

    assert candidate.action is CandidateAction.PATCH and "+right" in candidate.patch
    # The change was built and passed the first test, and the second failed without it all the same.
    assert "passed" in asked[1] and len(writer.feedback) == 2
    assert f"Before any change, on `{head_sha[:12]}`, `true && true` failed 3 of 3 runs." in candidate.verification


def test_a_test_that_never_shows_the_issue_is_reported_with_what_it_showed(tmp_path, monkeypatch):
    """Sending a test back is one of the attempts at it, and the report of the last is for a maintainer: what the
    test showed and why that is not the issue, never a request to correct a test nobody else has seen."""
    writer = _test_writer(*["assert_equal right [other]"] * change_mod.EVIDENCE_ATTEMPTS)
    agent = _gives_the_test_up(change_mod.EVIDENCE_ATTEMPTS)

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=writer, agent=agent)

    assert candidate.action is CandidateAction.REFUSE and not candidate.agent_refused and not candidate.retest
    assert len(writer.feedback) == len(agent.given) == change_mod.EVIDENCE_ATTEMPTS
    assert candidate.summary.startswith(
        "No test that shows the issue on the unchanged code was written in 5 attempts, so no change was made. "
        "Last: The test failed on the unchanged code, and the session that was to make the change from it found "
        "that it does not show the issue: It reads another database than the one it writes to."
    )
    assert f"\n\nIts output:\noutput\n[err]: {_TEST_NAME}" in candidate.summary
    # A test that does not show the issue is not what the next person starts from.
    assert not candidate.test_patch


def test_the_session_that_writes_the_test_may_have_it_run_on_the_unchanged_code(tmp_path, monkeypatch):
    """A test was frozen as the evidence the moment it failed three runs: the session that wrote it never saw how
    it failed, and could not have told that it failed before it reached what the issue reports."""
    runs, formatted = [], []
    honest = _test_writer("assert_equal right [value]", "assert_equal right [value]")
    monkeypatch.setattr(change_mod, "_tidy", lambda *_args: formatted.append(len(runs)))

    def writer(task, repo_dir, job_log, *, session, checked="", **kwargs):
        runs.append({"checked": checked, "commits": git(Path(repo_dir), "rev-list", "--count", "HEAD")})
        session.id = session.id or "s-1"
        written = honest(task, repo_dir, job_log, **kwargs)
        return written if checked else FixCandidate(action=CandidateAction.CHECK)

    candidate, head_sha = _prepare_change(tmp_path, monkeypatch, test_writer=writer)

    assert candidate.action is CandidateAction.PATCH
    asked, answered = runs
    assert answered["checked"] == (
        f"Before any change, on `{head_sha[:12]}`, `true && true` failed 3 of 3 runs.\n\n"
        f"Its output:\noutput\n[err]: {_TEST_NAME} in {_TEST_FILE}"
    )
    # A check commits nothing: the test is the evidence once its author answers with it.
    assert asked["commits"] == answered["commits"]
    # Nor does it format the file under the session that is still writing it: the answer is what is formatted.
    assert formatted and min(formatted) == 2


def test_a_test_written_into_one_that_was_there_is_run_by_the_name_the_tree_gives_it(tmp_path, monkeypatch):
    """The issue's assertion went into a test the file already had, so the patch added no test's name. The answer
    can name the test and a request for a check names nothing: the check was told that no command here can run
    the test, and to name it in a field it does not have, while the answer on the same tree was taken."""
    source, _ = _source_repo(tmp_path)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n    assert_equal before [value]\n}}\n', encoding="utf-8")
    git(source, "add", _TEST_FILE)
    git(source, "commit", "-m", "a test that passes")
    head_sha = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    shown = []

    def writer(task, repo_dir, job_log, *, session, checked="", **_kwargs):  # noqa: ARG001
        shown.append(checked)
        session.id = session.id or "s-1"
        (Path(repo_dir) / _TEST_FILE).write_text(
            f'test "{_TEST_NAME}" {{\n    assert_equal right [value]\n}}\n', encoding="utf-8",
        )
        # Its answer names no test either: the tree says which one it wrote into.
        return FixCandidate(action=CandidateAction.PATCH if checked else CandidateAction.CHECK, changed_paths=(_TEST_FILE,))

    candidate = change_mod.prepare_change(
        _issue_task(head_sha), agent_func=_value_agent("right"), review_func=_approves, test_func=_value_test(),
        evidence_func=writer,
    )

    assert shown[1].startswith(f"Before any change, on `{head_sha[:12]}`, `true && true` failed 3 of 3 runs.")
    assert candidate.action is CandidateAction.PATCH and "failed 3 of 3 runs" in candidate.verification


def test_a_test_sent_back_late_ends_the_attempt_as_out_of_time(tmp_path, monkeypatch):
    """A session found its test wrong late in the attempt. The test's author and its runs took most of what was
    left, and the next change session started with a few minutes, with no look at the time: it ran out of them,
    and the issue was answered that a session had investigated and found no fix, which is not tried again."""
    clock = {"now": 10_000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    honest = _test_writer("assert_equal right [other]", "assert_equal right [value]")
    value = _value_test()
    given, started = [], []

    def writer(task, repo_dir, job_log, *, timeout, **kwargs):
        given.append(timeout)
        clock["now"] += 5 * 60 if honest.feedback else 0
        return honest(task, repo_dir, job_log, **kwargs)

    def agent(task, repo_dir, job_log, **_kwargs):  # noqa: ARG001
        started.append(clock["now"])
        if len(started) > 1:
            raise AgentTimeout("the session ran out")
        # All but twenty minutes of the attempt have gone when it finds the test wrong.
        clock["now"] += engine_mod.PREPARE_BUDGET_S - 20 * 60
        return FixCandidate(action=CandidateAction.REFUSE, retest=True, summary="It asserts another key.")

    def test(repo_dir, command, timeout):
        # The second test's runs on the unchanged code take three minutes each.
        clock["now"] += 3 * 60 if started and command != "true" else 0
        return value(repo_dir, command, timeout)

    with pytest.raises(RuntimeError, match="^Ran out of time before the change could be made"):
        _prepare_change(tmp_path, monkeypatch, test_writer=writer, agent=agent, test=test)

    # The test's author is given its share of what the attempt has left, less a round of the change.
    assert given[1] == (20 * 60 - engine_mod._MIN_ROUND_S) // 2
    # Six minutes are no round: the session that would have made the change is not started on them.
    assert len(started) == 1


def test_a_check_that_runs_nothing_asks_for_nothing_its_answer_cannot_carry(tmp_path):
    """A session whose change holds no test that code can run asked for a check and was told to name the test in
    a field of its answer: the answer that asks for a check is that one action and nothing else."""
    source, head = _source_repo(tmp_path)
    (source / "tests" / "unit").mkdir(parents=True)
    (source / "tests" / "unit" / "helper.tcl").write_text("proc value_is_right {} {\n    return 1\n}\n", encoding="utf-8")
    nothing_runs = lambda *_args: pytest.fail("nothing is run")  # noqa: E731

    _evidence, shown = change_mod._evidence_of(
        str(source), head, FixCandidate(action=CandidateAction.CHECK), run_test=nothing_runs,
        deadline=time.monotonic() + 600, job=None, commit=False,
    )

    assert shown.startswith("No command here can run the test you wrote.") and "failing_tests" not in shown
    assert shown.endswith("or a C unit test under `src/unit/`.")
    # The final answer has the field, and is asked for it.
    _evidence, problem = change_mod._evidence_of(
        str(source), head, FixCandidate(action=CandidateAction.PATCH), run_test=nothing_runs,
        deadline=time.monotonic() + 600, job=None,
    )
    assert problem.endswith("or a C unit test under `src/unit/`, and name it in `failing_tests`.")

def test_a_test_has_to_fail_every_run_on_its_own_assertion(tmp_path, monkeypatch):
    writer = _test_writer("assert_equal right [value]", "assert_equal right [value]", "assert_equal right [value]")
    harness = TestRun(False, "could not start", "[exception]: Executing test client: connection refused")
    runs = iter([False, True, False, harness])

    def test(repo_dir, command, timeout):
        if command == "true":
            return TestRun(True, "built")
        forced = next(runs, None)
        return forced if isinstance(forced, TestRun) else _value_test([forced] if forced is not None else None)(
            repo_dir, command, timeout)

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=writer, test=test)

    assert candidate.action is CandidateAction.PATCH
    assert "failed 2 of 3 runs" in writer.feedback[1]
    assert "not on your test's own assertion" in writer.feedback[2]


def test_the_test_step_may_not_change_the_source(tmp_path, monkeypatch):
    def writer(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        writer.feedback.append(feedback)
        if not feedback:
            (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
        else:
            git(Path(repo_dir), "checkout", "--", "value.txt")
        return honest(task, repo_dir, job_log, feedback=feedback)

    writer.feedback = []
    honest = _test_writer("assert_equal right [value]", "assert_equal right [value]")
    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=writer)

    assert candidate.action is CandidateAction.PATCH
    assert "This step writes the test alone, and you changed `value.txt`" in writer.feedback[1]


def test_a_feature_the_issue_does_not_settle_is_refused_with_its_questions(tmp_path, monkeypatch):
    refusal = FixCandidate(
        action=CandidateAction.REFUSE, summary="The issue does not say what the reply is.",
        questions=("What does the command reply for a missing key?",), feature=True,
    )
    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=lambda *a, **k: refusal)

    assert candidate.action is CandidateAction.REFUSE and candidate.agent_refused
    assert candidate.questions == ("What does the command reply for a missing key?",)


def _session_writing_the_test(monkeypatch, **stated):
    """The real test-writing step, with a session that writes the issue's test and says what its fix would end."""

    def run_agent(_profile, _prompt, *, cwd, **_kwargs):
        target = Path(cwd) / _TEST_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f'test "{_TEST_NAME}" {{\n    assert_equal right [value]\n}}\n', encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
            "action": "test", "kind": "bug", "summary": "Wrote the test.", "changed_paths": [_TEST_FILE],
            "failing_tests": [{"file": _TEST_FILE, "name": _TEST_NAME}], **stated,
        }))

    monkeypatch.setattr(agent_mod, "run_agent", run_agent)
    monkeypatch.setattr(agent_mod, "has_shell", lambda _profile: True)
    return agent_mod.write_failing_test


def test_a_fix_that_would_end_a_use_nobody_decided_is_one_question_and_no_change(tmp_path, monkeypatch):
    """The test fixed in place a rule the issue proposed, that a redirect which works today is refused."""
    writer = _session_writing_the_test(monkeypatch, ends="A redirect to another user's client works today.", decided="")
    author = _value_agent("right")

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=writer, agent=author)

    assert candidate.action is CandidateAction.REFUSE and not candidate.patch and not candidate.changed_paths
    assert candidate.questions == ("Does this have to keep working? A redirect to another user's client works today.",)
    # The test was never run as evidence, and no change was made from it.
    assert author.feedback == []


def test_a_plain_bug_fix_whose_only_behaviour_change_is_the_bug_still_gets_its_change(tmp_path, monkeypatch):
    writer = _session_writing_the_test(monkeypatch, ends="", decided="")

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=writer)

    assert candidate.action is CandidateAction.PATCH and candidate.changed_paths == (_TEST_FILE, "value.txt")
    assert not candidate.questions


def test_a_crash_nobody_reported_stops_the_run_and_publishes_nothing(tmp_path, monkeypatch, caplog):
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    (evidence_dir / "session.stream.jsonl").write_text("the test that crashes the server", encoding="utf-8")
    (evidence_dir / "session.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CI_AGENT_EVIDENCE_DIR", str(evidence_dir))
    crash = TestRun(False, "=== VALKEY BUG REPORT START", "[exception]: Executing test client", crashed=True)

    # The attempt ends as its own kind of ending, which the run answers the request with, and nothing
    # is said of the crash, here or on the issue: not the command, not the output, not a cause.
    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash) as ended:
        _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("crash"),
            test=lambda _repo, command, _timeout: TestRun(True, "") if command == "true" else crash,
        )

    assert str(ended.value) == "the run stopped before it had a result"
    assert ended.value.__cause__ is None and ended.value.__suppress_context__
    assert [path.name for path in evidence_dir.iterdir()] == ["session.json"]
    assert "BUG REPORT" not in caplog.text and "true && true" not in caplog.text


def test_a_crash_with_the_bots_own_change_goes_back_to_it(tmp_path, monkeypatch):
    """That is the change failing its check, not the unchanged code crashing."""
    crash = TestRun(False, "ERROR: AddressSanitizer: heap-use-after-free", f"[err]: {_TEST_NAME} in {_TEST_FILE}", crashed=True)
    value = _value_test()

    def test(repo_dir, command, timeout):
        if "almost" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8") and command != "true":
            return crash
        return value(repo_dir, command, timeout)

    agent = _value_agent("almost right", "right")
    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=_test_writer("x"), agent=agent, test=test)

    assert candidate.action is CandidateAction.PATCH
    assert "heap-use-after-free" in agent.feedback[1]


@pytest.mark.parametrize("round_asked_in", [1, 2])
def test_a_crash_in_a_run_the_session_asks_for_of_the_unchanged_code_ends_the_attempt(
    tmp_path, monkeypatch, caplog, round_asked_in,
):
    """A session may ask to see the test run before it has changed anything, or with its change taken back. That
    run was made as a check of the change, where a crash is the change failing: the crash report was logged and
    handed to a session that is logged, and the attempt went on to a pull request."""
    crash = TestRun(False, "=== VALKEY BUG REPORT START", "[exception]: Executing test client", crashed=True)
    value = _value_test()
    told = []
    sent_back = iter([(False, "It fixes the symptom.")] * (round_asked_in - 1))

    def test(repo_dir, command, timeout):
        unchanged = "before" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        # A race the test's first three runs did not lose.
        return crash if told and unchanged and command != "true" else value(repo_dir, command, timeout)

    def agent(task, repo_dir, job_log, *, session=None, checked="", **_kwargs):  # noqa: ARG001
        told.append(checked)
        session.id = session.id or "s-1"
        asks = len(told) == round_asked_in
        (Path(repo_dir) / "value.txt").write_text("before\n" if asks else "right\n", encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.CHECK if asks else CandidateAction.PATCH, changed_paths=("value.txt",),
        )

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash) as ended:
        _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("x"), agent=agent, test=test,
            review=lambda *a, **k: next(sent_back),
        )

    # As at the test's first runs: nothing of the run is logged, and no session is handed it.
    assert ended.value.__cause__ is None and "BUG REPORT" not in caplog.text
    assert told == [""] * round_asked_in


def _crashes_until_fixed(report="=== VALKEY BUG REPORT START"):
    """A runner: the issue's test crashes the server, with ``report``, until value.txt says right."""
    crash = TestRun(False, report, "[exception]: Executing test client", crashed=True)
    fixed = _value_test()

    def test(repo_dir, command, timeout):
        if command == "true" or "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8"):
            return fixed(repo_dir, command, timeout)
        return crash

    return test


def test_a_crash_reports_test_may_fail_by_the_server_crashing(tmp_path, monkeypatch):
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("crash"), test=_crashes_until_fixed(), crash_report=True,
    )

    assert candidate.action is CandidateAction.PATCH
    assert "failed 3 of 3 runs with the server crashing, as the issue reports" in candidate.verification


def test_a_crash_the_issues_text_reports_is_the_evidence_and_the_run_goes_on_as_a_crash_reports(tmp_path, monkeypatch):
    """A [BUG] issue whose text says the server crashes has disclosed it: the test that crashes the unchanged code
    shows what it reports, and from there the change is made as for a [CRASH] title."""
    author = _value_agent("right")
    seen = []

    def agent(task, repo_dir, job_log, **kwargs):
        seen.append(task.request.crash_report)
        return author(task, repo_dir, job_log, **kwargs)

    report = "=== VALKEY BUG REPORT START\n------ STACK TRACE ------\n#3 0x55d0c3a1f2b2 streamTrim at src/t_stream.c:821"
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("crash"), test=_crashes_until_fixed(report), agent=agent,
        reports_crash=True, body="XTRIM after RESTORE aborts the server in streamTrim().",
    )

    assert candidate.action is CandidateAction.PATCH
    assert "failed 3 of 3 runs with the server crashing, as the issue reports" in candidate.verification
    # The author is told the test may fail by a crash, as a crash report's author is.
    assert seen == [True]


def test_a_crash_an_issue_reports_without_naming_a_function_is_the_one_its_words_report(tmp_path, monkeypatch):
    """The plain user-filed crash bug: "crashes the server", no trace, no function. Its words are all the issue has,
    and they are enough: the crash in the first evidence runs is the one it reports, wherever the trace puts it."""
    report = "=== VALKEY BUG REPORT START\n#3 0x55d0c3a1f2b2 lpValidateNext at src/listpack.c:1501"

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("crash"), test=_crashes_until_fixed(report),
        reports_crash=True, body="XTRIM MAXLEN 0 after RESTORE crashes the server.",
    )

    assert candidate.action is CandidateAction.PATCH
    assert "failed 3 of 3 runs with the server crashing, as the issue reports" in candidate.verification


def test_a_crash_in_code_the_issue_does_not_name_is_nobodys_whatever_its_text_says(tmp_path, monkeypatch, caplog):
    """The issue's repro is what the reporter disclosed: a test that crashes the server somewhere else found a crash
    nobody reported, and the attempt ends with nothing said, as for an issue that says nothing of a crash."""
    report = "=== VALKEY BUG REPORT START\n#3 0x55d0c3a1f2b2 lpValidateNext at src/listpack.c:1501"

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash):
        _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("crash"), test=_crashes_until_fixed(report),
            reports_crash=True, body="XTRIM after RESTORE aborts the server in streamTrim().",
        )

    assert "BUG REPORT" not in caplog.text and "lpValidateNext" not in caplog.text


def test_a_crash_the_issues_text_reports_is_still_nobodys_when_the_test_did_not_crash_the_unchanged_code(
    tmp_path, monkeypatch, caplog,
):
    """Only the evidence runs may turn the run into a crash report's. A reviewer's test that crashes the unchanged
    code, where the test showing the issue did not, ends the attempt as before, whatever the issue's text says."""
    _reviewed_by(monkeypatch, _counterexample("counterexample", "crash"))
    crash = TestRun(False, "=== VALKEY BUG REPORT START", "[exception]: Executing test client", crashed=True)

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash):
        _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), review=None,
            test=_fails_the_reviewers_test(crash), reports_crash=True,
        )

    assert "BUG REPORT" not in caplog.text


def test_what_failed_is_the_issue_when_the_agent_does_not_say(tmp_path, monkeypatch):
    """The job the task names only hosts the change."""
    author = _value_agent("right")

    def agent(task, repo_dir, job_log, **options):
        return replace(author(task, repo_dir, job_log, **options), failing_check="")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
    )

    assert candidate.action is CandidateAction.PATCH and candidate.failing_check == "issue #7"


def test_a_change_may_add_to_the_test_it_was_given_and_never_rewrite_it(tmp_path, monkeypatch):
    def rewriting(task, repo_dir, job_log, *, feedback="", **kwargs):
        rewriting.feedback.append(feedback)
        test_file = Path(repo_dir) / _TEST_FILE
        if not feedback:
            test_file.write_text(f'test "{_TEST_NAME}" {{\n    assert_equal before [value]\n}}\n', encoding="utf-8")
        else:
            git(Path(repo_dir), "checkout", "--", _TEST_FILE)
            # A test of its own after the frozen one; its name is built at run time, so code does not run it alone.
            test_file.write_text(test_file.read_text() + 'test "another $case" {\n}\n', encoding="utf-8")
        candidate = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(candidate, changed_paths=(_TEST_FILE, "value.txt"))

    rewriting.feedback = []
    author = _value_agent("right", "right")
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=rewriting,
    )

    assert candidate.action is CandidateAction.PATCH and "another $case" in candidate.patch
    assert f"The change rewrites the test that code saw fail before it, in `{_TEST_FILE}`." in rewriting.feedback[1]


def test_a_line_added_inside_the_frozen_test_is_a_rewrite_and_a_test_added_after_it_is_not(tmp_path):
    """A line added to its body can make it pass without the issue being fixed."""
    source, _head = _source_repo(tmp_path)
    test_file = source / _TEST_FILE
    test_file.parent.mkdir(parents=True)
    test_file.write_text(f'test "{_TEST_NAME}" {{\n    assert_equal right [value]\n}}\n', encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the test")
    frozen_patch = git(source, "show", "--format=", "HEAD")
    frozen = (FailedTest(_TEST_NAME, _TEST_FILE),)

    def rejection(text):
        test_file.write_text(text, encoding="utf-8")
        return change_mod.change_rejection(
            str(source), (_TEST_FILE,), engine_mod.tree_patch(str(source)), frozen_patch, frozen,
        )

    neutered = f'test "{_TEST_NAME}" {{\n    return\n    assert_equal right [value]\n}}\n'
    shortened = f'test "{_TEST_NAME}" {{\n}}\n'
    another = f'test "{_TEST_NAME}" {{\n    assert_equal right [value]\n}}\ntest "another" {{\n}}\n'

    assert "rewrites" in rejection(neutered)
    assert "rewrites" in rejection(shortened)
    assert rejection(another) == ""
    # The test ends where its braces close: a blank line and a new test after it are not inside it.
    assert rejection(another.replace('}\ntest "another"', '}\n\ntest "another"')) == ""
    # A line of content that reads as a file's header does not hand what follows it to another file.
    assert "rewrites" in rejection("if 0 {\n++ b/tests/unit/other.tcl\n}\n" + neutered)
    # Each rule holds without the other: a line added inside removes none, and a removed line is known by the patch.
    test_file.write_text(neutered, encoding="utf-8")
    assert "rewrites" in change_mod.change_rejection(
        str(source), (_TEST_FILE,), engine_mod.tree_patch(str(source)), frozen_tests=frozen,
    )
    test_file.write_text(shortened, encoding="utf-8")
    assert "rewrites" in change_mod.change_rejection(
        str(source), (_TEST_FILE,), engine_mod.tree_patch(str(source)), frozen_patch,
    )


def test_the_test_has_to_pass_with_the_test_files_as_they_were_when_it_failed(tmp_path, monkeypatch):
    """A helper loosened next to the frozen test makes it pass with the issue as it was."""
    loosened = "proc assert_equal args {}\n"

    def loosening(task, repo_dir, job_log, *, feedback="", **kwargs):
        test_file = Path(repo_dir) / _TEST_FILE
        if not feedback:
            loosening.feedback.append(feedback)
            test_file.write_text(loosened + test_file.read_text(), encoding="utf-8")
            return FixCandidate(action=CandidateAction.PATCH, root_cause="r", changed_paths=(_TEST_FILE,))
        git(Path(repo_dir), "checkout", "--", _TEST_FILE)
        return author(task, repo_dir, job_log, feedback=feedback, **kwargs)

    def test(repo_dir, command, _timeout):
        fixed = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        passed = command == "true" or fixed or loosened in (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8")
        report = f"[ok]: {_TEST_NAME} (1 ms)" if passed else f"[err]: {_TEST_NAME} in {_TEST_FILE}"
        return TestRun(passed, f"output\n{report}", report)

    author = _value_agent("right")
    loosening.feedback = author.feedback
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=loosening, test=test,
    )

    assert candidate.action is CandidateAction.PATCH and loosened not in candidate.patch
    assert f"With `{_TEST_FILE}` as it was when the test failed" in loosening.feedback[1]


def test_a_frozen_c_unit_test_is_not_changed_inside_either(tmp_path):
    source, _head = _source_repo(tmp_path)
    path = "src/unit/test_value.cpp"
    test_file = source / path
    test_file.parent.mkdir(parents=True)
    test_file.write_text("TEST_F(ValueTest, is_right) {\n    ASSERT_EQ(value(), 1);\n}\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the test")
    frozen = (FailedTest("ValueTest.is_right", path),)

    def rejection(text):
        test_file.write_text(text, encoding="utf-8")
        return change_mod.change_rejection(str(source), (path,), engine_mod.tree_patch(str(source)), frozen_tests=frozen)

    assert "rewrites" in rejection("TEST_F(ValueTest, is_right) {\n    return;\n    ASSERT_EQ(value(), 1);\n}\n")
    assert rejection(
        "TEST_F(ValueTest, is_right) {\n    ASSERT_EQ(value(), 1);\n}\nTEST_F(ValueTest, is_still_right) {\n}\n"
    ) == ""


def test_a_line_added_inside_the_frozen_test_is_sent_back_by_the_loop(tmp_path, monkeypatch):
    author = _value_agent("right", "right")

    def neutering(task, repo_dir, job_log, *, feedback="", **kwargs):
        test_file = Path(repo_dir) / _TEST_FILE
        if feedback:
            git(Path(repo_dir), "checkout", "--", _TEST_FILE)
        else:
            test_file.write_text(test_file.read_text().replace("    assert_equal", "    return\n    assert_equal"))
        return replace(author(task, repo_dir, job_log, feedback=feedback, **kwargs), changed_paths=(_TEST_FILE, "value.txt"))

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=neutering,
    )

    assert candidate.action is CandidateAction.PATCH and "+    return" not in candidate.patch
    assert f"The change rewrites the test that code saw fail before it, in `{_TEST_FILE}`." in author.feedback[1]


def test_the_change_passes_its_touched_test_files_whole_and_under_a_sanitizer(tmp_path, monkeypatch):
    planned = []

    def plan_for(repo_dir, tests, *, job=None, **_kwargs):  # noqa: ARG001
        planned.append((tests, job))
        build = job.build if job is not None else "true"
        return VerifyPlan(build=build, test="true", tests=tests)

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)
    test = _value_test()
    run = lambda repo_dir, command, timeout: test(repo_dir, "true" if command.startswith("make") and "&&" not in command else command, timeout)  # noqa: E731
    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), test=run)

    assert candidate.action is CandidateAction.PATCH
    assert ((FailedTest("", _TEST_FILE),), None) in planned
    sanitized = planned[-1][1]
    assert sanitized.build == "make SANITIZER=address" and sanitized.unittest == "make test-unit SANITIZER=address"
    assert "With the fix, `make SANITIZER=address && true` passed 1 loop(s)." in candidate.verification


def test_a_job_is_built_with_the_sanitizer_by_its_own_make_line():
    job = JobCommands(build="sudo true\nmake -j4 all-with-unit-tests SERVER_CFLAGS='-Werror'", runtest="./runtest")

    assert change_mod._with_sanitizer(job).build == (
        "sudo true\nmake SANITIZER=address -j4 all-with-unit-tests SERVER_CFLAGS='-Werror'"
    )


def test_the_sanitizer_build_starts_without_the_plain_builds_saved_settings(tmp_path, monkeypatch):
    # src/Makefile reads .make-settings after SANITIZER sets CFLAGS: with them, the plain build is kept.
    def plan_for(_repo, tests, *, job=None, **_kwargs):
        return VerifyPlan(build=job.build if job is not None else "make", test="true", tests=tests)

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)
    value = _value_test()
    saved_when_sanitized = []

    def test(repo_dir, command, timeout):
        settings = Path(repo_dir, "src", ".make-settings")
        if "SANITIZER=address" in command:
            saved_when_sanitized.append(settings.exists())
        elif command.startswith("make"):
            settings.parent.mkdir(exist_ok=True)
            settings.write_text("CFLAGS=\nMALLOC=jemalloc\n", encoding="utf-8")
            with Path(repo_dir, ".git", "info", "exclude").open("a", encoding="utf-8") as exclude:
                exclude.write("/src/.make-settings\n")
        return value(repo_dir, "true" if "&&" not in command else command, timeout)

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), test=test)

    assert candidate.action is CandidateAction.PATCH
    assert saved_when_sanitized[0] is False


def _change_repo(tmp_path):
    source, head_sha = _source_repo(tmp_path)
    (source / "src" / "commands").mkdir(parents=True)
    (source / "src" / "commands" / "get.json").write_text("{}\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "a command")
    return source


@pytest.mark.parametrize(("path", "added", "problem"), [
    (".github/workflows/ci.yml", "x", "touches CI configuration"),
    ("deps/jemalloc/a.c", "x", "touches vendored code"),
    ("src/commands/new.json", "{}", "adds a command"),
    ("src/commands/get.json", "{ }", ""),
    # A file git shows no lines of: none of the checks below would see what it holds.
    ("tests/unit/.gitattributes", "a.tcl -diff", "decides whether git shows a file's lines"),
    ("tests/assets/a.rdb", "REDIS\0", "a binary file"),
    ("tests/unit/a.tcl", "    wait_for_condition 50 100 {[s rdb_bgsave_in_progress] == 0}", ""),
    ("src/a.c", "\n".join(f"int v{n};" for n in range(change_mod.MAX_PRODUCT_LINES + 1)), "more than a reviewer reads"),
    ("tests/unit/a.tcl", "\n".join(f"# {n}" for n in range(change_mod.MAX_PRODUCT_LINES + 1)), ""),
])
def test_what_a_labelled_issues_change_may_not_be(tmp_path, path, added, problem):
    source = _change_repo(tmp_path)
    target = source / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(added + "\n", encoding="utf-8")
    patch = engine_mod.tree_patch(str(source))

    assert problem in change_mod.change_rejection(str(source), (path,), patch)
    assert bool(change_mod.change_rejection(str(source), (path,), patch)) == bool(problem)


def _reviewed_tree(tmp_path):
    """A checkout holding a change, as the counterexample review finds it."""
    source, head_sha = _source_repo(tmp_path)
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    task = _issue_task(head_sha)
    candidate = FixCandidate(action=CandidateAction.PATCH, patch=engine_mod.tree_patch(str(source)), changed_paths=("value.txt",))
    return source, task, candidate


def _counterexample(verdict, body=None, path="tests/unit/more.tcl", grounds="", for_maintainers=""):
    from scripts.agent_fix.agent import Review

    def reviewer(task, candidate, repo_dir, job_log, *, context, timeout):  # noqa: ARG001
        reviewer.context = context
        if body is not None:
            target = Path(repo_dir) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f'test "after a restart" {{\n    {body}\n}}\n', encoding="utf-8")
        return Review(
            verdict, "It is wrong after a restart.", (FailedTest("after a restart", path),) if body else (), grounds,
            for_maintainers,
        )

    return reviewer


def _review(tmp_path, reviewer, result=None):
    source, task, candidate = _reviewed_tree(tmp_path)
    ran = []

    def run_test(_repo, command, _timeout):
        ran.append(command)
        return result

    review = change_mod._counterexample_review(
        task, run_test, run_test, time.monotonic() + 600, JobCommands("true", "true"), reviewer,
    )
    verdict = review(candidate, str(source), "log", context=FixContext(), timeout=60)
    return source, verdict, ran


@pytest.mark.parametrize("verdict", ["counterexample", "reject"])
def test_a_counterexample_that_fails_goes_back_with_its_test(tmp_path, verdict):
    failing = TestRun(False, "the output", "[err]: after a restart in tests/unit/more.tcl")
    reviewer = _counterexample(verdict, "assert_equal right [value_after_restart]")

    source, (approved, reasoning), ran = _review(tmp_path, reviewer, failing)

    assert not approved and ran == ["true && true"]
    assert "A reviewer wrote a test for a case the change gets wrong, and it fails: It is wrong after a restart." in reasoning
    assert "`tests/unit/more.tcl`" in reasoning and "the output" in reasoning
    assert (source / "tests/unit/more.tcl").is_file()
    # The reviewer is shown how the files the change touches were changed before.
    assert "# The last commits to the files this change touches" in reviewer.context.past_changes
    assert "initial" in reviewer.context.past_changes and "+before" in reviewer.context.past_changes


def test_a_counterexample_that_passes_showed_nothing_and_is_dropped(tmp_path):
    passing = TestRun(True, "", "[ok]: after a restart (1 ms)")

    source, (approved, reasoning), ran = _review(tmp_path, _counterexample("counterexample", "assert_equal 1 1"), passing)

    assert approved and ran and "it passed" in reasoning
    assert reasoning.startswith("A reviewer named a case and no test that fails on the change, so it is a note: ")
    assert not (source / "tests/unit/more.tcl").exists()
    assert (source / "value.txt").read_text() == "right\n"


def test_a_reviewers_test_that_does_not_run_showed_nothing_and_is_dropped(tmp_path):
    """A test broken by a typo or a missing helper fails before its own assertion. It is dropped like one that
    passes, with no second attempt: the reviewer's own mistake costs the author no round."""
    broken = TestRun(False, "", "")

    source, (approved, reasoning), ran = _review(tmp_path, _counterexample("counterexample", "assert_equal 1 1"), broken)

    assert approved and ran and "The reviewer's test did not fail on its own assertion, and was dropped." in reasoning
    assert reasoning.startswith("A reviewer named a case and no test that fails on the change, so it is a note: ")
    assert not (source / "tests/unit/more.tcl").exists()
    assert (source / "value.txt").read_text() == "right\n"


def test_a_reviewer_may_only_write_tests(tmp_path):
    reviewer = _counterexample("counterexample", "rewritten", path="value.txt")

    source, (approved, reasoning), ran = _review(tmp_path, reviewer)

    # Its edit to the change is dropped, and a case with no test that runs is a note: the round passes.
    assert approved and not ran
    assert reasoning.startswith("A reviewer named a case and no test that fails on the change, so it is a note: ")
    assert "were not a test that code could run, and were dropped" in reasoning
    assert (source / "value.txt").read_text() == "right\n"


def test_what_is_published_of_a_review_is_what_it_wrote_for_the_pull_requests_readers(tmp_path):
    """Its reasoning says which cases it examined and what it could not run, to the bot: a maintainer is told neither."""
    said = "HLEN counts an expired field until the save reaches its hash."
    assert _review(tmp_path, _counterexample("approve", for_maintainers=said))[1] == (True, said)
    (tmp_path / "nothing").mkdir()
    assert _review(tmp_path / "nothing", _counterexample("approve"))[1] == (True, "")
    # A case with no test that fails is a note, in the words written for them where there are some.
    (tmp_path / "case").mkdir()
    assert _review(tmp_path / "case", _counterexample("counterexample", for_maintainers=said))[1] == (
        True, f"A reviewer named a case and no test that fails on the change, so it is a note: {said}",
    )
    # A rejection goes back to the author, with the reasoning written for it.
    (tmp_path / "rejected").mkdir()
    assert _review(tmp_path / "rejected", _counterexample("reject", grounds="weakens_test", for_maintainers=said))[1] == (
        False, "It is wrong after a restart.",
    )


def test_without_a_test_a_case_is_a_note_and_a_rejection_stands(tmp_path):
    (tmp_path / "case").mkdir()
    assert _review(tmp_path / "case", _counterexample("counterexample"))[1] == (
        True, "A reviewer named a case and no test that fails on the change, so it is a note: the reviewer wrote "
        "nothing about it for maintainers.",
    )
    # What a rejection is for, a weakened test or a symptom fixed, no test of the reviewer's shows.
    for grounds in ("weakens_test", "symptom_not_cause"):
        (tmp_path / grounds).mkdir()
        assert _review(tmp_path / grounds, _counterexample("reject", grounds=grounds))[1] == (
            False, "It is wrong after a restart.",
        )


@pytest.mark.parametrize("grounds", ["style", "changes_more_than_needed", ""])
def test_a_rejection_on_any_other_grounds_is_a_note(tmp_path, grounds):
    """In a third round, a reviewer that ran nothing rejected a correct change for its style."""
    approved, reasoning = _review(tmp_path, _counterexample("reject", grounds=grounds))[1]

    # Its reasoning argues with the author and says what it could not run: none of it is published.
    assert approved
    assert reasoning == (
        "A reviewer named a case and no test that fails on the change, so it is a note: the reviewer wrote nothing "
        "about it for maintainers."
    )


def test_a_rejection_for_a_weakened_test_stands_when_the_reviewers_test_passes(tmp_path):
    """The grounds are what no test shows, so the reviewer's own test passing does not answer them."""
    passing = TestRun(True, "", "[ok]: after a restart (1 ms)")
    reviewer = _counterexample("reject", "assert_equal 1 1", grounds="weakens_test")

    source, (approved, reasoning), ran = _review(tmp_path, reviewer, passing)

    assert not approved and ran and reasoning.startswith("It is wrong after a restart.") and "it passed" in reasoning
    assert not (source / "tests/unit/more.tcl").exists()


def test_a_rejection_on_style_with_a_test_that_passes_is_a_note(tmp_path):
    passing = TestRun(True, "", "[ok]: after a restart (1 ms)")
    reviewer = _counterexample("reject", "assert_equal 1 1", grounds="style")

    source, (approved, reasoning), ran = _review(tmp_path, reviewer, passing)

    assert approved and ran and "it passed" in reasoning
    assert reasoning.startswith("A reviewer named a case and no test that fails on the change, so it is a note: ")
    assert not (source / "tests/unit/more.tcl").exists()


def test_each_rounds_reviewer_is_shown_the_earlier_verdicts(tmp_path):
    """Reviewer 2 named the shape it would approve, the author made it, and reviewer 3 rejected it."""
    source, task, candidate = _reviewed_tree(tmp_path)
    reviewers = iter([
        _counterexample("reject", grounds="symptom_not_cause"), _counterexample("approve"), _counterexample("approve"),
    ])
    contexts = []

    def reviewer(*args, **kwargs):
        contexts.append(kwargs["context"].past_reviews)
        return next(reviewers)(*args, **kwargs)

    review = change_mod._counterexample_review(
        task, lambda *_a: None, lambda *_a: None, time.monotonic() + 600, JobCommands("true", "true"), reviewer,
    )
    verdicts = [review(candidate, str(source), "log", context=FixContext(), timeout=60) for _ in range(3)]

    assert [approved for approved, _text in verdicts] == [False, True, True]
    assert contexts[0] == ""
    assert contexts[1] == "## Review 1: sent back\n\nIt is wrong after a restart."
    assert contexts[2] == contexts[1] + "\n\n## Review 2: approved\n\nIt is wrong after a restart."


def test_a_review_cut_short_by_an_outage_is_run_once_more_on_the_tree_it_was_given(tmp_path, monkeypatch):
    from scripts.agent_fix.agent import ModelUnavailable

    monkeypatch.setattr(engine_mod, "API_ERROR_PAUSE_S", 0)
    monkeypatch.setattr(change_mod, "API_ERROR_PAUSE_S", 0)
    approving = _counterexample("approve")
    trees = []

    def reviewer(task, candidate, repo_dir, job_log, **kwargs):
        half_written = Path(repo_dir) / "tests/unit/half.tcl"
        trees.append(half_written.exists())
        if len(trees) == 1:
            half_written.parent.mkdir(parents=True)
            half_written.write_text("test {half", encoding="utf-8")
            raise ModelUnavailable("the review ended on a model API error (API Error: 503)")
        return approving(task, candidate, repo_dir, job_log, **kwargs)

    source, verdict, _ran = _review(tmp_path, reviewer)

    assert verdict == (True, "")
    # What the first session left is gone before the second starts, and the change is still there.
    assert trees == [False, False]
    assert (source / "value.txt").read_text() == "right\n"

    def down(*_args, **_kwargs):
        raise ModelUnavailable("503")

    (tmp_path / "again").mkdir()
    with pytest.raises(ModelUnavailable):
        _review(tmp_path / "again", down)


def _reviewed_by(monkeypatch, *reviewers):
    """Give the engine's own review ``reviewers`` in turn as its session."""
    real, rounds = change_mod._counterexample_review, iter(reviewers)
    monkeypatch.setattr(
        change_mod, "_counterexample_review", lambda *args: real(*args, lambda *a, **k: next(rounds)(*a, **k)),
    )


def _fails_the_reviewers_test(result):
    """A runner: the issue's test follows value.txt, and the reviewer's fails with ``result`` until it says loudly."""
    value = _value_test()

    def run(repo_dir, command, timeout):
        ran = value(repo_dir, command, timeout)
        if command == "true" or not (Path(repo_dir) / "tests/unit/more.tcl").exists():
            return ran
        if "loudly" not in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8"):
            return result
        return TestRun(True, ran.output, f"{ran.report}\n[ok]: after a restart (1 ms)")

    return run


def test_a_labelled_issues_change_is_reviewed_by_the_search_for_a_counterexample(tmp_path, monkeypatch):
    _reviewed_by(monkeypatch, _counterexample("counterexample", "assert_equal loudly [value]"), _counterexample("approve"))
    failing = TestRun(False, "the output", "[err]: after a restart in tests/unit/more.tcl")
    agent = _value_agent("right", "right, loudly")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent, review=None,
        test=_fails_the_reviewers_test(failing),
    )

    assert candidate.action is CandidateAction.PATCH and "+right, loudly" in candidate.patch
    assert "A reviewer wrote a test for a case the change gets wrong, and it fails" in agent.feedback[1]
    # The reviewer's test is part of the change now.
    assert "+++ b/tests/unit/more.tcl" in candidate.patch


def test_a_case_with_no_test_does_not_cost_a_round(tmp_path, monkeypatch):
    _reviewed_by(monkeypatch, _counterexample("counterexample"))
    agent = _value_agent("right")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent, review=None,
    )

    assert candidate.action is CandidateAction.PATCH and "+right" in candidate.patch
    assert agent.feedback == [""]
    assert (
        "Review: A reviewer named a case and no test that fails on the change, so it is a note: "
        "the reviewer wrote nothing about it for maintainers."
    ) in candidate.verification
    assert "It is wrong after a restart." not in candidate.verification


def test_a_crash_in_the_reviewers_test_that_nobody_reported_ends_the_attempt(tmp_path, monkeypatch, caplog):
    """The reviewer's test crashes the server with the change taken out too: that is the unchanged code's crash."""
    _reviewed_by(monkeypatch, _counterexample("counterexample", "crash"))
    crash = TestRun(False, "=== VALKEY BUG REPORT START", "[exception]: Executing test client", crashed=True)

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash):
        _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), review=None,
            test=_fails_the_reviewers_test(crash),
        )

    assert "BUG REPORT" not in caplog.text


def test_a_crash_in_the_reviewers_test_that_the_change_causes_goes_back_to_it(tmp_path, monkeypatch, caplog):
    """The docs: a crash with the bot's own change in the tree is that change failing its check."""
    _reviewed_by(monkeypatch, _counterexample("counterexample", "assert_equal loudly [value]"), _counterexample("approve"))
    crash = TestRun(False, "=== VALKEY BUG REPORT START\nchange.c:12", "[exception]: Executing test client", crashed=True)
    value = _value_test()
    trees = []

    def run(repo_dir, command, timeout):
        ran = value(repo_dir, command, timeout)
        text = (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        if command == "true" or not (Path(repo_dir) / "tests/unit/more.tcl").exists():
            return ran
        trees.append(text.strip())
        if "loudly" in text:
            return TestRun(True, ran.output, f"{ran.report}\n[ok]: after a restart (1 ms)")
        # The reviewer's case crashes the server only with the change ("right") in the tree.
        return crash if "right" in text else TestRun(False, "the output", "[err]: after a restart in tests/unit/more.tcl")

    agent = _value_agent("right", "right, loudly")
    with caplog.at_level("INFO"):
        candidate, _head = _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent, review=None,
            test=run,
        )

    assert candidate.action is CandidateAction.PATCH and "+right, loudly" in candidate.patch
    # With the change, without it (the base's value.txt), and with it again, logged this time.
    assert trees[:3] == ["right", "before", "right"]
    assert "A reviewer wrote a test for a case the change gets wrong, and it fails" in agent.feedback[1]
    assert "change.c:12" in agent.feedback[1]
    assert "the server crashed with the change and not without it" in caplog.text


def test_a_change_that_never_passes_is_reported_with_the_test_that_shows_the_issue(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    agent = _value_agent("almost", "almost", "almost")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
    )

    assert candidate.action is CandidateAction.REFUSE and candidate.patch == ""
    assert candidate.summary.startswith("None of 3 attempts passed its test and review. Last: ")
    # What the next person starts from.
    assert f"+++ b/{_TEST_FILE}" in candidate.test_patch and "assert_equal right" in candidate.test_patch


def test_a_labelled_issues_change_is_never_a_port(tmp_path, monkeypatch):
    author = _value_agent("right")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        agent.feedback.append(feedback)
        if not feedback:
            return FixCandidate(action=CandidateAction.PORT, port_commit="c" * 40)
        return author(task, repo_dir, job_log, feedback=feedback, **kwargs)

    agent.feedback = []
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
    )

    assert candidate.action is CandidateAction.PATCH
    assert "A labelled issue's change is written here: choose `patch` or `refuse`." in agent.feedback[1]


def test_a_file_the_change_creates_is_in_the_published_patch(tmp_path, monkeypatch):
    author = _value_agent("right")

    def agent(task, repo_dir, job_log, **kwargs):
        (Path(repo_dir) / "notes.txt").write_text("why\n", encoding="utf-8")
        return replace(author(task, repo_dir, job_log, **kwargs), changed_paths=("notes.txt", "value.txt"))

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
    )

    assert candidate.changed_paths == ("notes.txt", _TEST_FILE, "value.txt")
    assert "+++ b/notes.txt\n@@ -0,0 +1 @@\n+why" in candidate.patch


def _planned_with_the_sanitizer(monkeypatch):
    def plan_for(_repo, tests, *, job=None, **_kwargs):
        return VerifyPlan(build=job.build if job is not None else "true", test="true", tests=tests)

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)


_OVERFLOW = TestRun(
    False, "ERROR: AddressSanitizer: heap-buffer-overflow\n    #0 0x55d0 in setValue /src/value.c:3\n    #1 0x55d1 in call",
    f"[err]: {_TEST_NAME} in {_TEST_FILE}", crashed=True,
)


def _overflows(where, trees):
    """A runner whose server overflows under AddressSanitizer when value.txt is one of ``where``; ``trees`` records each."""
    value = _value_test()

    def test(repo_dir, command, timeout):
        if "SANITIZER=address" not in command:
            return value(repo_dir, command, timeout)
        if "&&" not in command:
            return TestRun(True, "built")
        text = (Path(repo_dir) / "value.txt").read_text(encoding="utf-8").strip()
        trees.append(text)
        return _OVERFLOW if text in where else value(repo_dir, "true && true", timeout)

    return test


@pytest.mark.parametrize("asked_by", ["the issue", "a review of the pull request"])
def test_a_crash_in_the_sanitizer_build_ends_the_attempt(tmp_path, monkeypatch, caplog, asked_by):
    """It may be an overflow the server had all along."""
    _planned_with_the_sanitizer(monkeypatch)
    trees = []
    test = _overflows({"right", "right, loudly"}, trees)

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash):
        if asked_by == "the issue":
            _prepare_change(
                tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=_value_agent("right"),
                test=test,
            )
        else:
            change_mod.prepare_review(
                _reviewed_pull_request(tmp_path, monkeypatch), agent_func=_value_agent("right, loudly"),
                review_func=_approves, test_func=test,
            )

    assert len(trees) == 1 and "AddressSanitizer" not in caplog.text and "SANITIZER=address &&" not in caplog.text


def test_a_crash_reports_change_that_crashes_in_the_sanitizer_build_goes_back(tmp_path, monkeypatch, caplog):
    _planned_with_the_sanitizer(monkeypatch)
    trees = []
    agent = _value_agent("right, and leaks", "right")

    with caplog.at_level("INFO"):
        candidate, _head = _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
            test=_overflows({"right, and leaks"}, trees), crash_report=True,
        )

    assert trees == ["right, and leaks", "right"] and candidate.action is CandidateAction.PATCH
    assert agent.feedback[1].startswith("In a build with AddressSanitizer: ") and "heap-buffer-overflow" in agent.feedback[1]


def test_a_labelled_issues_commands_run_off_the_network_and_unlogged_unless_a_test_runs_them(monkeypatch):
    seen = []

    def run_test_command(_repo, _command, _timeout, **kwargs):
        seen.append(kwargs)
        return TestRun(True, "")

    monkeypatch.setattr(change_mod, "run_test_command", run_test_command)
    for run in change_mod._runners(_issue_task("a" * 40), None):
        run("repo", "make", 60)

    assert seen == [{"offline": True, "quiet": True}] * 2


@pytest.mark.parametrize(("write", "runs", "problem"), [
    (None, [], "You wrote no test: no file changed."),
    ("return FixCandidate(action=CandidateAction.PATCH)", [], "No command here can run the test you wrote."),
    ("", [TestRun(False, "cc: error")], "With your test, `true` does not build."),
    ("", [TestRun(True, ""), TestRun(True, "", "[ok]: another test (1 ms)")], "passed without running your test"),
    ("", [TestRun(True, ""), TestRun(False, "", "[exception]: Executing test client: connection refused")],
     "failed, but not on your test's own assertion"),
    # What every fix's patch is held to, a new test is held to: a fixed sleep, and a comment over three lines.
    ("    after 100", [], "Your patch adds a fixed sleep to"),
    ("    # one\n    # two\n    # three\n    # four\n    assert_equal right [value]", [],
     f"Your patch adds a comment of 4 lines to `{_TEST_FILE}`."),
])
def test_what_is_not_evidence_goes_back_to_the_agent_with_the_reason(tmp_path, monkeypatch, write, runs, problem):
    forced = iter(runs)
    honest = _test_writer("assert_equal right [value]", "assert_equal right [value]")

    def writer(task, repo_dir, job_log, *, feedback="", **kwargs):
        writer.feedback.append(feedback)
        if feedback or write == "":
            return honest(task, repo_dir, job_log, feedback=feedback, **kwargs)
        if write is None:
            return FixCandidate(action=CandidateAction.PATCH)
        target = Path(repo_dir) / _TEST_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        if write.startswith("return"):
            # A name built at run time, which the agent does not give either.
            target.write_text('test "value of $kind" {\n}\n', encoding="utf-8")
            return FixCandidate(action=CandidateAction.PATCH)
        target.write_text(f'test "{_TEST_NAME}" {{\n{write}\n}}\n', encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, failing_tests=(FailedTest(_TEST_NAME, _TEST_FILE),))

    writer.feedback = []
    value = _value_test()
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=writer,
        test=lambda repo_dir, command, timeout: next(forced, None) or value(repo_dir, command, timeout),
    )

    assert candidate.action is CandidateAction.PATCH
    assert problem in writer.feedback[1]


_DROPPED_REPLICA_RUN = (Path(__file__).parent / "fixtures" / "agent_fix" / "dropped_replica_run.txt").read_text()


def test_a_test_whose_client_the_server_dropped_failed_on_the_drop_not_on_the_issue(tmp_path, monkeypatch):
    """A test asserted an error reply to REPLCONF over a replica link. It failed every run, and the
    server log in the same output says why: the reply guard dropped the replica before any reply was read."""
    # The run's output as it was; its report names this test's name and file, as the plan reads them.
    dropped = TestRun(False, _DROPPED_REPLICA_RUN, f"[err]: {_TEST_NAME} in {_TEST_FILE}")
    runs = iter([dropped] * change_mod.EVIDENCE_RUNS)
    value = _value_test()
    writer = _test_writer("assert_match {-*} $reply", "assert_equal right [value]")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=writer,
        test=lambda repo_dir, command, timeout: value(repo_dir, command, timeout) if command == "true"
        else next(runs, None) or value(repo_dir, command, timeout),
    )

    assert candidate.action is CandidateAction.PATCH
    feedback = writer.feedback[1]
    assert "failed 3 of 3 runs, but the server log in its output says the server dropped a client:" in feedback
    assert "# Replica generated a reply to command 'replconf', disconnecting it: id=5" in feedback
    assert "refuse and say so" in feedback and "Expected '' to match '-*'" in feedback


def test_a_test_about_the_drop_itself_asserts_on_the_server_log_and_the_drop_is_its_evidence(tmp_path, monkeypatch):
    """An issue about a wrongful disconnect: the test waits for the log line, or for its absence, and the drop in
    the output is what it shows. The other shape, an asserted reply, is still sent back."""
    dropped = TestRun(False, _DROPPED_REPLICA_RUN, f"[err]: {_TEST_NAME} in {_TEST_FILE}")
    runs = iter([dropped] * change_mod.EVIDENCE_RUNS)
    value = _value_test()
    writer = _test_writer('wait_for_log_messages 0 {"*disconnecting it*"} 0 100 10')

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=writer,
        test=lambda repo_dir, command, timeout: value(repo_dir, command, timeout) if command == "true"
        else next(runs, None) or value(repo_dir, command, timeout),
    )

    assert candidate.action is CandidateAction.PATCH and "wait_for_log_messages" in candidate.test_patch
    assert writer.feedback == [""]
    assert "failed 3 of 3 runs." in candidate.verification


def test_a_crash_reports_drop_is_its_crash(tmp_path, monkeypatch):
    """A server that crashed dropped its clients too: the crash is what the test shows."""
    crash = TestRun(False, f"{_DROPPED_REPLICA_RUN}\n=== VALKEY BUG REPORT START", "[exception]: Executing test client", crashed=True)
    fixed = _value_test()

    def test(repo_dir, command, timeout):
        if command == "true" or "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8"):
            return fixed(repo_dir, command, timeout)
        return crash

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=_test_writer("crash"), test=test, crash_report=True)

    assert candidate.action is CandidateAction.PATCH and "with the server crashing" in candidate.verification


def _needs_its_files_setup(monkeypatch):
    """Plans for a test that fails alone for want of what earlier tests in its file set up, whatever the change.

    Run in its whole file it passes once value.txt says right; a file run in full, as the checks of the files a
    change touches run it, is that too. Returns the test runner.
    """
    test = FailedTest(_TEST_NAME, _TEST_FILE)
    whole = VerifyPlan(build="true", test="whole", tests=(test,), single_run=True, attributed=True)
    isolated = VerifyPlan(build="true", test="isolated", tests=(test,), attributed=True, fallback=whole)
    first = VerifyPlan(build="true", test="only", tests=(test,), fallback=isolated)

    def plan_for(_repo, tests, **_kwargs):
        return VerifyPlan(build="true", test="file", tests=tests) if all(not t.name for t in tests) else first

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)
    value = _value_test()

    def run(repo_dir, command, timeout):
        if command.split(" && ")[-1].split()[0] in ("only", "isolated"):
            return TestRun(False, f"[err]: {_TEST_NAME} in {_TEST_FILE}", f"[err]: {_TEST_NAME} in {_TEST_FILE}")
        return value(repo_dir, command, timeout)

    return run


def test_a_change_has_to_pass_the_command_its_test_was_seen_failing_by(tmp_path, monkeypatch):
    """Alone the test fails whatever the change: the whole file passing with it shows nothing, as the test was
    never seen failing there."""
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    run = _needs_its_files_setup(monkeypatch)
    author = _value_agent("right", "right", "right")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=author, test=run,
    )

    assert candidate.action is CandidateAction.REFUSE
    assert author.feedback[1].startswith("With your change, the failing test still fails within 1 loop(s): `true && only`")


def test_a_review_rounds_tests_have_to_pass_by_the_command_they_fail_by_without_the_change(tmp_path, monkeypatch):
    """Without the product change the test fails alone, as it does with it: only its whole file passes with it."""
    monkeypatch.setattr(engine_mod, "MAX_ROUNDS", 3)
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    run = _needs_its_files_setup(monkeypatch)
    author = _value_agent("right, loudly", "right, loudly", "right, loudly")

    candidate = change_mod.prepare_review(task, agent_func=author, review_func=_approves, test_func=run)

    assert candidate.action is not CandidateAction.PATCH
    assert "the pull request's tests failed every run of `true && only`, and with it that command does not pass" in (
        author.feedback[1]
    )


def test_the_agent_is_told_how_a_fallback_ran_its_test(tmp_path, monkeypatch):
    """With --only the file failed before the test, the test ran in its own block and passed, and
    the agent read a command it did not write. The fallback's own note says what ran."""
    whole = VerifyPlan(
        build="true", test="whole", tests=(FailedTest(_TEST_NAME, _TEST_FILE),), single_run=True, attributed=True,
        notes=("The test could not run alone, so its whole file runs once, without loops.",),
    )
    isolated = VerifyPlan(
        build="true", test="isolated", tests=(FailedTest(_TEST_NAME, _TEST_FILE),), attributed=True, fallback=whole,
        notes=("With --only, tests/unit/value.tcl failed before reaching the test, so the test runs in its own "
               "top-level block of the file, whole.",),
    )
    first = VerifyPlan(build="true", test="only", tests=(FailedTest(_TEST_NAME, _TEST_FILE),), fallback=isolated)
    monkeypatch.setattr(change_mod, "plan_for", lambda repo_dir, tests, **_kwargs: first)
    setup_failed = TestRun(False, "", "[exception]: Executing test client: replica didn't sync in time")
    passed = TestRun(True, "", f"[ok]: {_TEST_NAME} (1 ms)")
    # Attempt 1: --only fails before the test, its own block passes. Attempt 2: all three fail before the test.
    runs = iter([setup_failed, passed, setup_failed, setup_failed, setup_failed])
    value = _value_test()
    writer = _test_writer("assert_equal right [value]", "assert_equal right [value]", "assert_equal right [value]")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=writer,
        test=lambda repo_dir, command, timeout: value(repo_dir, command, timeout) if command == "true"
        else next(runs, None) or value(repo_dir, command, timeout),
    )

    assert candidate.action is CandidateAction.PATCH
    assert writer.feedback[1].startswith(
        "Your test passes on the unchanged code (`true && isolated`), so it does not show the issue. With --only, "
        "tests/unit/value.tcl failed before reaching the test, so the test runs in its own top-level block"
    )
    assert writer.feedback[2].startswith("`true && whole` failed, but not on your test's own assertion.")
    assert "is not the issue. The test could not run alone, so its whole file runs once, without loops." in writer.feedback[2]


@pytest.mark.parametrize(("added", "removed", "allowed"), [(300, 0, True), (301, 0, False), (200, 101, False)])
def test_three_hundred_lines_of_product_source_added_and_removed_is_the_most(tmp_path, added, removed, allowed):
    source, _head = _source_repo(tmp_path)
    (source / "src").mkdir()
    (source / "src" / "x.c").write_text("".join(f"old {n};\n" for n in range(removed)) + "kept;\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "a source file")
    (source / "src" / "x.c").write_text("kept;\n" + "".join(f"new {n};\n" for n in range(added)), encoding="utf-8")

    rejection = change_mod.change_rejection(str(source), ("src/x.c",), engine_mod.tree_patch(str(source)))

    assert (rejection == "") == allowed
    assert allowed or f"adds and removes {added + removed} lines of product source" in rejection


def test_a_change_over_the_cap_is_told_the_count_once_before_it_costs_the_round(tmp_path, monkeypatch, caplog):
    """An author counted by hand, and lost two of three rounds to the cap. Code counts,
    in the same round; a second change still over it goes back as before, and that one costs the round."""
    caplog.set_level("INFO")
    large = "\n".join(["right", *(f"line {n};" for n in range(change_mod.MAX_PRODUCT_LINES))])
    agent = _value_agent(large, large, "right")
    timeouts = []
    author = agent

    def timed(task, repo_dir, job_log, **options):
        timeouts.append(options.get("timeout"))
        return author(task, repo_dir, job_log, **options)

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=timed,
    )

    assert candidate.action is CandidateAction.PATCH and "+right\n" in candidate.patch and "line 0;" not in candidate.patch
    # Removes "before" and adds 301 lines: 302, which the author is told in the same round, with what it concluded.
    assert agent.feedback[0] == ""
    assert agent.feedback[1].startswith("The change adds and removes 302 lines of product source, by code's count of its diff")
    assert "The answer that was sent back concluded" in agent.feedback[1] and engine_mod._KEPT_TREE in agent.feedback[1]
    # Still over: the rule costs the round, as before.
    assert agent.feedback[2].startswith("The change adds and removes 302 lines of product source")
    assert f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text
    # Trimming a change is bounded, the round's session is not.
    assert timeouts[1] == change_mod._TRIM_S and timeouts[0] > change_mod._TRIM_S and timeouts[2] > change_mod._TRIM_S


def test_a_correction_session_that_runs_out_costs_the_round_not_the_run(tmp_path, monkeypatch, caplog):
    """The trim is one session inside the round. When it runs out, the change goes back as it was before the trim,
    the cap costs the round as before, and the run goes on to the next round: a timeout there ended the run."""
    caplog.set_level("INFO")
    large = "\n".join(["right", *(f"line {n};" for n in range(change_mod.MAX_PRODUCT_LINES))])
    agent = _value_agent(large, "right")
    seen = []

    def author(task, repo_dir, job_log, *, feedback="", **options):
        value = Path(repo_dir) / "value.txt"
        if feedback.startswith("The change adds and removes"):
            seen.append(value.read_text(encoding="utf-8"))
            if len(seen) == 1:
                # The trim, half done when the session runs out.
                value.write_text("half trimmed\n", encoding="utf-8")
                raise AgentTimeout("the session ran out")
        return agent(task, repo_dir, job_log, feedback=feedback, **options)

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=author,
    )

    assert candidate.action is CandidateAction.PATCH and "+right\n" in candidate.patch
    assert f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text
    # Round 1 is lost to the cap, as before the correction; round 2 starts from the change as it was before the trim.
    assert agent.feedback[1].startswith("The change adds and removes 302 lines of product source")
    assert engine_mod._KEPT_TREE in agent.feedback[1]
    assert seen == [f"{large}\n", f"{large}\n"]


def test_a_correction_that_asks_for_a_run_is_kept_and_answered_for_as_the_session_trimmed_it(tmp_path, monkeypatch, caplog):
    """The trim has time of its own, and none of the round's for a run. A session that trimmed its change and
    asked for one had the trim taken out of the tree. Kept beside what the session first answered, the change
    was published with a title and a summary of what the trim had taken out."""
    caplog.set_level("INFO")
    large = "\n".join(["right", *(f"line {n};" for n in range(change_mod.MAX_PRODUCT_LINES))])
    calls = []

    def author(task, repo_dir, job_log, *, session=None, checked="", feedback="", **_kwargs):  # noqa: ARG001
        value = Path(repo_dir) / "value.txt"
        calls.append({"checked": checked, "feedback": feedback, "tree": value.read_text(encoding="utf-8")})
        session.id = session.id or "s-1"
        if len(calls) < 3:
            value.write_text(f"{large}\n" if len(calls) == 1 else "right\n", encoding="utf-8")
        return [
            FixCandidate(CandidateAction.PATCH, "Says right, and adds the lines.", title="Say right and add the lines",
                         changed_paths=("value.txt",)),
            FixCandidate(CandidateAction.CHECK),
            FixCandidate(CandidateAction.PATCH, "Says right.", title="Say right", changed_paths=("value.txt",)),
        ][len(calls) - 1]

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=author,
    )

    assert candidate.action is CandidateAction.PATCH and "+right\n" in candidate.patch and "line 0;" not in candidate.patch
    assert (candidate.title, candidate.summary) == ("Say right", "Says right.")
    # No run was made for the trim, and the session was told so, on the tree as it had trimmed it.
    assert calls[1]["feedback"].startswith("The change adds and removes 302 lines of product source")
    assert [call["checked"] for call in calls] == ["", "", change_mod._TRIM_NOT_RUN]
    assert calls[2]["tree"] == "right\n"
    assert f"accepted, as round 1 of {engine_mod.MAX_ROUNDS}" in caplog.text


def test_the_correction_is_bounded_by_the_time_left(monkeypatch):
    """The round's session may have used its whole budget: the trim leaves verification its reserve."""
    monkeypatch.setattr(change_mod, "time", SimpleNamespace(monotonic=lambda: 0.0))

    assert change_mod._trim_timeout(2 * 60 * 60, 10 * 60 * 60) == change_mod._TRIM_S
    assert change_mod._trim_timeout(10 * 60, 10 * 60 * 60) == 10 * 60
    assert change_mod._trim_timeout(2 * 60 * 60, 40 * 60) == 20 * 60
    assert change_mod._trim_timeout(None, 40 * 60) == 20 * 60
    assert change_mod._trim_timeout(2 * 60 * 60, 30) == 60


def test_a_new_command_is_allowed_once_the_project_decided_it(tmp_path):
    source, _head = _source_repo(tmp_path)
    (source / "src" / "commands").mkdir(parents=True)
    (source / "src" / "commands" / "xnack.json").write_text('{"XNACK": {}}\n', encoding="utf-8")
    patch = engine_mod.tree_patch(str(source))

    assert change_mod.change_rejection(str(source), ("src/commands/xnack.json",), patch).startswith(
        "The change adds a command (`src/commands/xnack.json`). A new command is the project's to decide",
    )
    assert change_mod.change_rejection(str(source), ("src/commands/xnack.json",), patch, decision_approved=True) == ""


def test_the_decision_the_project_approved_reaches_the_changes_rules(tmp_path, monkeypatch):
    seen = []

    def agent(task, repo_dir, job_log, **_kwargs):
        (Path(repo_dir) / "src" / "commands").mkdir(parents=True)
        (Path(repo_dir) / "src" / "commands" / "xnack.json").write_text('{"XNACK": {}}\n', encoding="utf-8")
        (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=("src/commands/xnack.json", "value.txt"))

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
        test=lambda repo_dir, command, timeout: seen.append(command) or _value_test()(repo_dir, command, timeout),
        decision_approved=True,
    )

    assert candidate.action is CandidateAction.PATCH and "src/commands/xnack.json" in candidate.changed_paths
    # The command table is regenerated from the change's JSON, as Valkey's CI checks it.
    assert "python3 utils/generate-command-code.py" in seen


def _documented_repo(tmp_path):
    """A source repository with two pages of documentation, as its default branch has them."""
    source, _head = _source_repo(tmp_path)
    for path in ("docs/commands/client-tracking.md", "README.md"):
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text("A redirect sends invalidations to another client.\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the documentation")
    return source, git(source, "rev-parse", "HEAD")


@pytest.mark.parametrize(("path", "issue", "sent_back"), [
    # Two pages reworded for a change the issue asked of the server. They were not wrong.
    ("docs/commands/client-tracking.md", {}, True),
    # Documentation wherever the repository keeps it, not one repository's layout.
    ("README.md", {}, True),
    # The issue names the page, or a committer does on it: the page is then the issue's to have changed.
    ("docs/commands/client-tracking.md", {"body": "docs/commands/client-tracking.md says the opposite."}, False),
    ("docs/commands/client-tracking.md", {"comments": ("alice: correct client-tracking.md too",)}, False),
    # A page the change adds is its own: nothing that was right is reworded.
    ("docs/commands/client-caching.md", {}, False),
    ("value.txt", {}, False),
])
def test_a_labelled_issues_change_leaves_documentation_the_issue_does_not_name(tmp_path, path, issue, sent_back):
    source, head_sha = _documented_repo(tmp_path)
    (source / path).write_text("A redirect has to be to a client of the same user.\n", encoding="utf-8")
    request = _issue_task(head_sha, **issue).request

    problem = change_mod._unasked_documentation(str(source), (path, "value.txt"), request)

    assert bool(problem) == sent_back
    if sent_back:
        assert problem == (
            f"The change edits documentation the issue does not name (`{path}`). A bug's fix brings the code to "
            "what is documented, and code cannot tell a page the fix makes wrong from one reworded to be more "
            "precise, which maintainers send back: leave it as it is, and say in `validation` what a person should "
            "correct in it, if anything."
        )


def _documenting_agent(*pages):
    """An agent that makes the change, rewording each of ``pages`` on its first round only."""

    def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        agent.feedback.append(feedback)
        (Path(repo_dir) / "value.txt").write_text("right\n", encoding="utf-8")
        reworded = pages if len(agent.feedback) == 1 else ()
        for page in pages:
            text = "Reworded.\n" if page in reworded else "A redirect sends invalidations to another client.\n"
            (Path(repo_dir) / page).write_text(text, encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=("value.txt", *reworded))

    agent.feedback = []
    return agent


def test_documentation_the_issue_does_not_ask_for_goes_back_to_the_agent_and_the_change_is_still_made(
    tmp_path, monkeypatch,
):
    source, head_sha = _documented_repo(tmp_path)
    _install_clone(monkeypatch, source)
    agent = _documenting_agent("docs/commands/client-tracking.md")

    candidate = change_mod.prepare_change(
        _issue_task(head_sha), agent_func=agent, review_func=_approves, test_func=_value_test(),
        evidence_func=_test_writer("assert_equal right [value]"),
    )

    assert "The change edits documentation the issue does not name (`docs/commands/client-tracking.md`)." in agent.feedback[1]
    assert candidate.action is CandidateAction.PATCH and candidate.changed_paths == (_TEST_FILE, "value.txt")


def test_documentation_the_issue_names_is_changed_with_the_fix(tmp_path, monkeypatch):
    source, head_sha = _documented_repo(tmp_path)
    _install_clone(monkeypatch, source)
    agent = _documenting_agent("docs/commands/client-tracking.md")

    candidate = change_mod.prepare_change(
        _issue_task(head_sha, body="It says before, and docs/commands/client-tracking.md says so too."),
        agent_func=agent, review_func=_approves, test_func=_value_test(),
        evidence_func=_test_writer("assert_equal right [value]"),
    )

    assert agent.feedback == [""]
    assert candidate.changed_paths == ("docs/commands/client-tracking.md", _TEST_FILE, "value.txt")


def test_a_features_change_updates_the_page_that_documents_what_it_changes(tmp_path, monkeypatch):
    """The repository asks for the documentation of changed behaviour in the same pull request. A bug's fix
    changes none: the code is brought to what the page says."""
    source, head_sha = _documented_repo(tmp_path)
    _install_clone(monkeypatch, source)
    agent = _documenting_agent("docs/commands/client-tracking.md")

    candidate = change_mod.prepare_change(
        _issue_task(head_sha), agent_func=agent, review_func=_approves, test_func=_value_test(),
        evidence_func=_test_writer("assert_equal right [value]", feature=True, criteria=("It says right.",)),
    )

    assert agent.feedback == [""]
    assert candidate.changed_paths == ("docs/commands/client-tracking.md", _TEST_FILE, "value.txt")


def test_an_outage_or_the_time_running_out_is_a_failed_attempt_not_an_answer(tmp_path, monkeypatch):
    """Neither says anything about the issue: the run fails, and is retried."""
    from scripts.agent_fix.agent import ModelUnavailable

    monkeypatch.setattr(engine_mod, "API_ERROR_PAUSE_S", 0)
    monkeypatch.setattr(change_mod, "API_ERROR_PAUSE_S", 0)
    calls = []

    def down(*_args, **_kwargs):
        calls.append(1)
        raise ModelUnavailable("503")

    with pytest.raises(ModelUnavailable):
        _prepare_change(tmp_path, monkeypatch, test_writer=down)
    assert len(calls) == 2  # the session is run once more, then the attempt fails

    monkeypatch.setattr(change_mod, "_EVIDENCE_BUDGET_S", 0)
    (tmp_path / "again").mkdir()
    with pytest.raises(RuntimeError, match="Ran out of time after 0 attempt"):
        _prepare_change(tmp_path / "again", monkeypatch, test_writer=_test_writer("assert_equal right [value]"))


def test_every_test_the_agent_writes_has_to_fail_before_the_change(tmp_path, monkeypatch):
    def two_tests(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        two_tests.feedback.append(feedback)
        extra = "" if feedback else 'test "already true" {\n}\n'
        target = Path(repo_dir) / _TEST_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f'test "{_TEST_NAME}" {{\n}}\n{extra}', encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=(_TEST_FILE,))

    two_tests.feedback = []
    value = _value_test()

    def test(repo_dir, command, timeout):
        result = value(repo_dir, command, timeout)
        if command == "true" or "already true" not in (Path(repo_dir) / _TEST_FILE).read_text():
            return result
        report = f"{result.report}\n[ok]: already true (1 ms)"
        return TestRun(result.passed, report, report)

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=two_tests, test=test)

    assert candidate.action is CandidateAction.PATCH
    assert "Every test you write has to fail on the unchanged code, and `already true` did not" in two_tests.feedback[1]


def test_more_tests_than_code_runs_are_sent_back(tmp_path, monkeypatch):
    def many(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        many.feedback.append(feedback)
        names = [_TEST_NAME] if feedback else [_TEST_NAME, "b", "c", "d"]
        target = Path(repo_dir) / _TEST_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(f'test "{name}" {{\n}}\n' for name in names), encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=(_TEST_FILE,))

    many.feedback = []
    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=many)

    assert candidate.action is CandidateAction.PATCH
    assert "You wrote 4 tests, and code runs at most 3" in many.feedback[1]


def test_a_test_too_large_for_a_comment_is_written_again(tmp_path, monkeypatch):
    """A refusal shows the test on the issue, and a comment that is too long is never posted."""
    padding = "\n".join(f'    r set key:{number} "a very long setup"' for number in range(2_000))
    writer = _test_writer(f"{padding}\n    assert_equal right [value]", "assert_equal right [value]")

    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=writer)

    assert candidate.action is CandidateAction.PATCH and "a very long setup" not in candidate.test_patch
    assert "Your test is too large to show on the issue" in writer.feedback[1]


def test_three_tests_are_as_many_as_code_runs(tmp_path, monkeypatch):
    planned = []

    def plan_for(_repo, tests, **_kwargs):
        planned.append(tests)
        return VerifyPlan(build="true", test="true", tests=tests)

    def three(task, repo_dir, job_log, **_kwargs):  # noqa: ARG001
        target = Path(repo_dir) / _TEST_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(f'test "{name}" {{\n}}\n' for name in ("a", "b", "c")), encoding="utf-8")
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=(_TEST_FILE,))

    def test(repo_dir, command, _timeout):
        fixed = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        report = "\n".join((f"[ok]: {name} (1 ms)" if fixed else f"[err]: {name} in {_TEST_FILE}") for name in "abc")
        return TestRun(fixed or command == "true", report, report)

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)
    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=three, test=test)

    assert candidate.action is CandidateAction.PATCH
    assert [test.name for test in planned[0]] == ["a", "b", "c"]


def test_a_test_the_command_does_not_run_is_not_evidence(tmp_path, monkeypatch):
    """One command runs one suite: a test in a second one would be reported as failing with nothing having run it."""
    other = "tests/integration/value.tcl"

    def plan_for(_repo, tests, **_kwargs):
        return VerifyPlan(build="true", test="true", tests=tuple(test for test in tests if test.file == _TEST_FILE))

    def writer(task, repo_dir, job_log, *, feedback="", **_kwargs):  # noqa: ARG001
        writer.feedback.append(feedback)
        for path in (_TEST_FILE, other):
            target = Path(repo_dir) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f'test "{_TEST_NAME}" {{\n    assert_equal right [value]\n}}\n', encoding="utf-8")
        if feedback:
            (Path(repo_dir) / other).unlink()
        return FixCandidate(action=CandidateAction.PATCH, changed_paths=(_TEST_FILE, other))

    writer.feedback = []
    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)
    candidate, _head = _prepare_change(tmp_path, monkeypatch, test_writer=writer)

    assert candidate.action is CandidateAction.PATCH and other not in candidate.test_patch
    assert f"does not run the test you wrote in `{other}`" in writer.feedback[1]


def _large_memory_test(tmp_path, monkeypatch, gib):
    """A checkout with a test of the issue written under the large-memory tag, on a machine with ``gib`` GiB: what
    code makes of it as evidence, and the commands it ran. runtest skips the test unless it is given the option."""
    source, head_sha = _source_repo(tmp_path)
    (source / "runtest").write_text("#!/bin/sh\n", encoding="utf-8")
    git(source, "add", "runtest")
    git(source, "commit", "-m", "the test runner")
    (source / "tests" / "unit").mkdir(parents=True)
    (source / _TEST_FILE).write_text(
        'run_solo {value-large-memory} {\nstart_server [list overrides [list save ""] tags {"large-memory"}] {\n'
        f'    test "{_TEST_NAME}" {{\n        assert_equal right [value]\n    }}\n}}\n}}\n', encoding="utf-8",
    )
    monkeypatch.setattr(change_mod, "plan_for", verification_mod.plan_for)
    monkeypatch.setattr(verification_mod, "_memory_gib", lambda: gib)
    commands = []

    def run(_repo_dir, command, _timeout):
        commands.append(command)
        if "runtest" not in command:
            return TestRun(True, "built")
        ran = "--large-memory" in command
        report = f"[err]: {_TEST_NAME} in {_TEST_FILE}" if ran else "[ok]: another test (1 ms)"
        return TestRun(not ran, report, report)

    written = FixCandidate(action=CandidateAction.PATCH, changed_paths=(_TEST_FILE,))
    made = change_mod._evidence_of(
        str(source), git(source, "rev-parse", "HEAD"), written, run_test=run, deadline=time.monotonic() + 600, job=None,
    )
    return made, commands


def test_a_test_under_the_large_memory_tag_is_seen_failing_by_a_command_that_runs_it(tmp_path, monkeypatch):
    """A bug that shows only with a member over 4 GiB was refused: its test, tagged as the repository's tests of
    that size are, was skipped by the command that was to see it fail, and sent back as a name no command selects."""
    (evidence, problem), commands = _large_memory_test(tmp_path, monkeypatch, 15.6)

    assert not problem and evidence.check.endswith("--timeout 600 --large-memory --clients 1` failed 3 of 3 runs.")
    assert all("--large-memory" in command for command in commands if "runtest" in command)
    # The change is then checked by that command.
    assert "--large-memory" in evidence.plan.command(evidence.plan.loops)


def test_a_test_this_machine_has_no_memory_to_run_is_never_taken_for_one_it_saw_fail(tmp_path, monkeypatch):
    """Nothing unrun is evidence: the session is told why code did not run its test, and no change is made from it."""
    (evidence, problem), commands = _large_memory_test(tmp_path, monkeypatch, 7.0)

    assert evidence is None and not commands
    assert problem.startswith(
        f"`{_TEST_NAME}` runs only with `--large-memory`, and this machine has 7 GiB of memory, less than the 15 GiB"
    )
    assert "A change is made only from a test that code saw fail." in problem
    assert "No command here can run the test you wrote" not in problem
    # The repository tags a test over 100MB: a smaller test of the issue needs no tag, and a large one keeps it.
    assert "If the issue shows with a test small enough to need no tag, 100MB or less by the repository's rule" in problem
    assert "without the tag" not in problem and problem.endswith("refuse, and say what memory a test of it needs.")


def test_code_formats_what_the_agent_wrote_the_test_too(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod.shutil, "which", lambda name: f"/pinned/{name}")
    source, _head = _source_repo(tmp_path)
    (source / "src" / "unit").mkdir(parents=True)
    (source / "src" / "unit" / "test_value.cpp").write_text("int a;\nint b;\nint c;\nint d;\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "a unit test file")
    (source / "src" / "unit" / "test_value.cpp").write_text("int a;\nint  B;\nint c;\nint d;\nint  e;\nint  f;\n", encoding="utf-8")
    (source / "src" / "commands").mkdir()
    (source / "src" / "commands" / "get.json").write_text("{}\n", encoding="utf-8")
    (source / "tests").mkdir()
    (source / "tests" / "x.tcl").write_text("", encoding="utf-8")
    ran = []

    change_mod._tidy(str(source), lambda _repo, command, _timeout: ran.append(command) or TestRun(True, ""))

    # By its path, so that a user switch's PATH cannot pick another release; only the C sources, and of
    # those only the lines that changed.
    assert ran == [
        "/pinned/clang-format -i --fallback-style=none --lines=2:2 --lines=5:6 -- src/unit/test_value.cpp",
        "python3 utils/generate-command-code.py",
    ]


def test_a_neighbour_that_fails_in_the_whole_file_is_said_to_fail(tmp_path):
    source, _head = _source_repo(tmp_path)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text("", encoding="utf-8")
    failing = TestRun(False, "[err]: a neighbour in tests/unit/value.tcl", "[err]: a neighbour in tests/unit/value.tcl")

    failed = change_mod._change_checks(
        FixCandidate(action=CandidateAction.PATCH), str(source), (), (_TEST_FILE,), [], run_test=lambda *_a: failing,
        stopping_at_crash=lambda *_a: failing, deadline=time.monotonic() + 60, job=None, sanitized=JobCommands("true", "true"),
    )

    assert failed.startswith("Every test file the change touches has to pass in full, and `true && true` does not.")
    assert "a neighbour" in failed


def _review_task(head: str, base: str) -> FixTask:
    """The task of revising the labelled issue's pull request at ``head``, opened from ``base``, for one thread."""
    thread = ReviewThread(
        node_id="T1", comment_id=11, path="value.txt", line=1, diff_hunk="",
        comments=(ThreadComment("reviewer", "say right, loudly"),),
    )
    return replace(
        _issue_task(head),
        revision=Revision(title="Say right", body="", base_sha=base, threads=(thread,)),
    )


def test_a_pull_requests_tests_have_to_fail_again_without_its_product_change(tmp_path, monkeypatch):
    """A review round: the checkout is the pull request's head, and its own tests are the evidence."""
    source, base = _source_repo(tmp_path)
    git(source, "branch", "upstream", base)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n}}\n', encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    head = git(source, "rev-parse", "HEAD")
    task = _review_task(head, base)
    _install_clone(monkeypatch, source)
    test = _value_test()

    candidate = change_mod.prepare_review(
        task, agent_func=_value_agent("right, loudly"), review_func=lambda *a, **k: (True, "examined it"), test_func=test,
    )

    assert candidate.action is CandidateAction.PATCH
    # Only this round's change, on the pull request's head.
    assert candidate.changed_paths == ("value.txt",) and "+right, loudly" in candidate.patch
    assert "Without the product change, `true && true` failed 3 of 3 runs." in candidate.verification


def _reviewed_pull_request(tmp_path, monkeypatch):
    """The review task of a pull request whose head holds a test and the product change that passes it."""
    source, base = _source_repo(tmp_path)
    git(source, "branch", "upstream", base)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n}}\n', encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    head = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    return _review_task(head, base)


def test_a_review_round_that_leaves_the_test_passing_without_the_change_goes_back(tmp_path, monkeypatch):
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    author = _value_agent("right, loudly", "right, loudly")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        test_file = Path(repo_dir) / _TEST_FILE
        if feedback:
            git(Path(repo_dir), "checkout", "--", _TEST_FILE)
        else:
            test_file.write_text(test_file.read_text().replace("{\n", "{\n    skip\n"), encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=(_TEST_FILE, "value.txt"))

    value = _value_test()

    def test(repo_dir, command, timeout):
        if command != "true" and "skip" in (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8"):
            return TestRun(True, "", f"[ok]: {_TEST_NAME} (1 ms)")
        return value(repo_dir, command, timeout)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and "skip" not in candidate.patch
    assert "Without the product change, the pull request's tests failed 0 of 3 runs" in author.feedback[1]


def test_a_review_round_may_put_back_the_sleep_the_base_branch_had_and_no_other(tmp_path, monkeypatch):
    """A reviewer who asks for a test to go back to what it was gets it, on a labelled issue's pull request as on
    any other: the limits on a labelled change ran first and sent the base branch's own sleep back."""
    source, _initial = _source_repo(tmp_path)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text('test "older" {\n    after 100\n}\n', encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "a test that sleeps")
    base = git(source, "rev-parse", "HEAD")
    git(source, "branch", "upstream", base)
    waits = f'test "older" {{\n    wait_for_value\n}}\ntest "{_TEST_NAME}" {{\n}}\n'
    (source / _TEST_FILE).write_text(waits, encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "commit", "-am", "the pull request")
    task = _review_task(git(source, "rev-parse", "HEAD"), base)
    _install_clone(monkeypatch, source)
    author = _value_agent("right, loudly", "right, loudly")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        sleep = "after 100" if feedback else "after 500"
        (Path(repo_dir) / _TEST_FILE).write_text(waits.replace("wait_for_value", sleep), encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=(_TEST_FILE, "value.txt"))

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        right = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        report = "\n".join(f"[ok]: {name} (1 ms)" if right else f"[err]: {name} in {_TEST_FILE}" for name in ("older", _TEST_NAME))
        return TestRun(right, report, report)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert author.feedback[1].startswith(f"Your patch adds a fixed sleep to `{_TEST_FILE}` (`after 500`).")
    assert len(author.feedback) == 2 and candidate.action is CandidateAction.PATCH
    assert "+    after 100" in candidate.patch


def test_a_review_round_may_change_the_test_and_the_product_together(tmp_path, monkeypatch):
    """A committer asked for other behaviour: the test as it was would fail with it, and is not what is run."""
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    author = _value_agent("right, loudly")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        test_file = Path(repo_dir) / _TEST_FILE
        test_file.write_text(test_file.read_text().replace("{\n", "{\n    # loudly\n"), encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=(_TEST_FILE, "value.txt"))

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        wanted = "right, loudly\n" if "loudly" in (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8") else "right\n"
        passed = (Path(repo_dir) / "value.txt").read_text(encoding="utf-8") == wanted
        report = f"[ok]: {_TEST_NAME} (1 ms)" if passed else f"[err]: {_TEST_NAME} in {_TEST_FILE}"
        return TestRun(passed, f"output\n{report}", report)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and author.feedback == [""]
    assert candidate.changed_paths == (_TEST_FILE, "value.txt")


def test_every_test_of_the_pull_request_has_to_fail_without_its_product_change(tmp_path, monkeypatch):
    """One that still fails does not answer for another that a review round left passing."""
    other = "value is still right"
    source, base = _source_repo(tmp_path)
    git(source, "branch", "upstream", base)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n}}\ntest "{other}" {{\n}}\n', encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    head = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    task = _review_task(head, base)
    author = _value_agent("right, loudly", "right, loudly")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        test_file = Path(repo_dir) / _TEST_FILE
        if feedback:
            git(Path(repo_dir), "checkout", "--", _TEST_FILE)
        else:
            test_file.write_text(test_file.read_text().replace(f'"{other}" {{\n', f'"{other}" {{\n    skip\n'), encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=("value.txt",) if feedback else (_TEST_FILE, "value.txt"))

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        right = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        skipped = "skip" in (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8")
        report = "\n".join(
            f"[ok]: {name} (1 ms)" if passed else f"[err]: {name} in {_TEST_FILE}"
            for name, passed in ((_TEST_NAME, right), (other, right or skipped))
        )
        return TestRun(right, report, report)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and "skip" not in candidate.patch
    assert author.feedback[1].startswith(f"Without the product change, `{other}` did not fail in every run of `true && true`.")


def test_a_review_round_may_take_out_a_test_of_what_a_committer_wants_kept(tmp_path, monkeypatch):
    """A committer answered that a use the fix ended has to keep working. The round that took out
    the test asserting its ending was still run by that test, and every round failed as not having run it."""
    other = "a redirect to another user is refused"
    source, base = _source_repo(tmp_path)
    git(source, "branch", "upstream", base)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n}}\ntest "{other}" {{\n}}\n', encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    head = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    task = _review_task(head, base)
    author = _value_agent("right, and the redirect kept")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        (Path(repo_dir) / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n}}\n', encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=(_TEST_FILE, "value.txt"))

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        right = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        names = re.findall(r'test "([^"]+)"', (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8"))
        report = "\n".join(f"[ok]: {name} (1 ms)" if right else f"[err]: {name} in {_TEST_FILE}" for name in names)
        return TestRun(right, report, report)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and author.feedback == [""]
    assert f'-test "{other}" {{' in candidate.patch
    assert "Without the product change, `true && true` failed 3 of 3 runs." in candidate.verification


def test_a_review_round_may_add_a_test_of_a_use_that_has_to_keep_working(tmp_path, monkeypatch):
    """A committer asked for a test that an input which works today still does: it passes with the product change
    and without it, as it should, and was held to failing without it."""
    kept = "an empty value is still read"
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    author = _value_agent("right, and empty values kept", "right, and empty values kept")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        test_file = Path(repo_dir) / _TEST_FILE
        if f'"{kept}"' not in test_file.read_text(encoding="utf-8"):
            test_file.write_text(test_file.read_text(encoding="utf-8") + f'test "{kept}" {{\n}}\n', encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=(_TEST_FILE, "value.txt"))

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        right = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        names = re.findall(r'test "([^"]+)"', (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8"))
        report = "\n".join(
            f"[ok]: {name} (1 ms)" if right or name == kept else f"[err]: {name} in {_TEST_FILE}" for name in names
        )
        return TestRun(right, report, report)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and author.feedback == [""]
    assert f'+test "{kept}" {{' in candidate.patch
    assert "Without the product change, `true && true` failed 3 of 3 runs." in candidate.verification


def test_a_test_of_a_kept_use_that_one_review_took_does_not_send_the_next_one_back(tmp_path, monkeypatch):
    """The pull request now has that test too, and it passes without the product change as it did when it was
    taken: the next review's round was sent back for it every time."""
    second, kept = "value is right, twice", "an empty value is still read"
    source, base = _source_repo(tmp_path)
    git(source, "branch", "upstream", base)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text(
        "".join(f'test "{name}" {{\n}}\n' for name in (_TEST_NAME, second, kept)), encoding="utf-8",
    )
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request, after its first review")
    _install_clone(monkeypatch, source)
    task = _review_task(git(source, "rev-parse", "HEAD"), base)

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        right = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        disarmed = "proc assert" in (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8")
        passes = {_TEST_NAME: right, second: right or disarmed, kept: True}
        report = "\n".join(f"[ok]: {name} (1 ms)" if ok else f"[err]: {name} in {_TEST_FILE}" for name, ok in passes.items())
        return TestRun(all(passes.values()), report, report)

    author = _value_agent("right, loudly", "right, loudly")
    candidate = change_mod.prepare_review(task, agent_func=author, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and author.feedback == [""]

    # A round that edits the test of the kept use is not sent back for it either: it passed before the round too.
    def edits(text):
        def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
            if feedback:
                git(Path(repo_dir), "checkout", "--", _TEST_FILE)
            else:
                with (Path(repo_dir) / _TEST_FILE).open("a", encoding="utf-8") as tests:
                    tests.write(text)
            made = agent.author(task, repo_dir, job_log, feedback=feedback, **kwargs)
            return replace(made, changed_paths=("value.txt",) if feedback else (_TEST_FILE, "value.txt"))

        agent.author = _value_agent("right, loudly", "right, loudly")
        return agent

    tidies = edits("# The empty value is the one clients send first.\n")
    candidate = change_mod.prepare_review(task, agent_func=tidies, review_func=_approves, test_func=test)
    assert candidate.action is CandidateAction.PATCH and tidies.author.feedback == [""]

    # One that failed before the round and passes after it was disarmed, by a line outside its own block.
    disarms = edits("proc assert_equal {args} {}\n")
    candidate = change_mod.prepare_review(task, agent_func=disarms, review_func=_approves, test_func=test)
    assert candidate.action is CandidateAction.PATCH and "proc assert" not in candidate.patch
    assert f"Without the product change, `{second}` did not fail in every run" in disarms.author.feedback[1]
    assert kept not in disarms.author.feedback[1]


def test_a_review_round_that_renames_its_test_and_adds_one_of_a_kept_use_is_held_to_the_renamed_one(
    tmp_path, monkeypatch,
):
    renamed, kept = "value is right, loudly", "an empty value is still read"
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    author = _value_agent("right, loudly", "right, loudly")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        (Path(repo_dir) / _TEST_FILE).write_text(f'test "{renamed}" {{\n}}\ntest "{kept}" {{\n}}\n', encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=(_TEST_FILE, "value.txt"))

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        right = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        names = re.findall(r'test "([^"]+)"', (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8"))
        report = "\n".join(
            f"[ok]: {name} (1 ms)" if right or name == kept else f"[err]: {name} in {_TEST_FILE}" for name in names
        )
        return TestRun(right, report, report)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and author.feedback == [""]


def test_a_review_round_that_takes_out_every_test_the_pull_request_adds_goes_back(tmp_path, monkeypatch):
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    author = _value_agent("right, loudly", "right, loudly")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        if feedback:
            git(Path(repo_dir), "checkout", "--", _TEST_FILE)
        else:
            (Path(repo_dir) / _TEST_FILE).write_text("# no test\n", encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=("value.txt",) if feedback else (_TEST_FILE, "value.txt"))

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=_value_test())

    assert candidate.action is CandidateAction.PATCH and "no test" not in candidate.patch
    assert author.feedback[1].startswith(engine_mod.NO_TEST_LEFT)


def test_a_review_round_may_take_the_tests_out_when_a_reviewer_asks_for_only_that(tmp_path, monkeypatch):
    """The reviewer wanted the key spec change alone, and both new tests dropped. Code sent back any
    patch that left the pull request no test, so three revisions kept the tests and argued for them."""
    task = _reviewed_pull_request(tmp_path, monkeypatch)

    def asked(comment: ThreadComment, path: str = _TEST_FILE) -> FixTask:
        thread = ReviewThread(node_id="T1", comment_id=11, path=path, line=1, diff_hunk="", comments=(comment,))
        return replace(task, revision=replace(task.revision, threads=(thread,)))

    def drops(*also: str, addressed: bool = True):
        def agent(task, repo_dir, job_log, *, feedback="", **_kwargs):
            agent.feedback.append(feedback)
            (Path(repo_dir) / _TEST_FILE).write_text("# no test\n", encoding="utf-8")
            for path in also:
                (Path(repo_dir) / path).write_text("right, loudly\n", encoding="utf-8")
            return FixCandidate(action=CandidateAction.PATCH, title="Say right", reasoning="Drop the test.",
                                changed_paths=(_TEST_FILE, *also), replies=(ThreadReply("T1", addressed, "Dropped."),))

        agent.feedback = []
        return agent

    def revised(task: FixTask, agent) -> FixCandidate:
        return change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=_value_test())

    committer = ThreadComment("committer", "Please drop the new test.", True)
    agent = drops()
    candidate = revised(asked(committer), agent)

    # The product change is what the test passed with, and the file still runs.
    assert candidate.action is CandidateAction.PATCH and agent.feedback == [""]
    assert candidate.changed_paths == (_TEST_FILE,) and engine_mod._TESTS_TAKEN_OUT in candidate.verification

    # Not for a comment from someone whose word the bot does not take, nor for one left on another file, nor
    # for a thread the author does not say it addresses, nor with anything else changed.
    for refused_task, agent in (
        (asked(ThreadComment("stranger", "Please drop the new test.")), drops()),
        (asked(committer, path="value.txt"), drops()),
        (asked(committer), drops(addressed=False)),
        (asked(committer), drops("value.txt")),
    ):
        assert revised(refused_task, agent).action is CandidateAction.REFUSE
        assert agent.feedback[1].startswith(engine_mod.NO_TEST_LEFT)


def test_a_review_round_runs_the_pull_requests_test_files_in_full(tmp_path, monkeypatch):
    # A round that changes only product code can still break a neighbour of the pull request's test.
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    planned = []

    def plan_for(_repo, tests, *, job=None, **_kwargs):  # noqa: ARG001
        planned.append(tests)
        return VerifyPlan(build="true", test="true", tests=tests)

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)
    candidate = change_mod.prepare_review(
        task, agent_func=_value_agent("right, loudly"), review_func=_approves, test_func=_value_test(),
    )

    assert candidate.action is CandidateAction.PATCH and candidate.changed_paths == ("value.txt",)
    assert (FailedTest("", _TEST_FILE),) in planned


def test_a_pull_request_with_no_test_code_can_run_is_not_changed_on_review(tmp_path, monkeypatch):
    source, base = _source_repo(tmp_path)
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "commit", "-am", "the pull request")
    _install_clone(monkeypatch, source)

    candidate = change_mod.prepare_review(
        _review_task(git(source, "rev-parse", "HEAD"), base),
        agent_func=lambda *_a, **_k: pytest.fail("no session runs"), review_func=_approves,
        test_func=_value_test(),
    )

    assert candidate.action is CandidateAction.REFUSE
    assert candidate.summary.startswith("This pull request adds no test that code can run")


def test_a_checkout_that_cannot_tell_the_pull_requests_change_from_the_branch_is_an_error(tmp_path):
    """Read as no product change, the tests would pass for evidence without having been run."""
    source, head = _source_repo(tmp_path)

    with pytest.raises(RuntimeError, match="no default branch to take the pull request's change from"):
        change_mod._fails_without(
            str(source), VerifyPlan(build="true", test="true"), lambda *_a: TestRun(True, ""),
            time.monotonic() + 60, [], run_with=lambda *_a: TestRun(True, ""), every=True,
        )


def test_a_ci_fix_on_the_bots_own_pull_request_leaves_its_tests_as_they_are(tmp_path, monkeypatch):
    """Its tests are what the change was made from: only a committer's review changes them."""
    source, base = _source_repo(tmp_path)
    git(source, "branch", "upstream", base)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n}}\n', encoding="utf-8")
    (source / "value.txt").write_text("nearly\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    author = _value_agent("right", "right")

    def agent(task, repo_dir, job_log, *, feedback="", **kwargs):
        if feedback:
            git(Path(repo_dir), "checkout", "--", _TEST_FILE)
        else:
            (Path(repo_dir) / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n    skip\n}}\n', encoding="utf-8")
        made = author(task, repo_dir, job_log, feedback=feedback, **kwargs)
        return replace(made, changed_paths=("value.txt",) if feedback else (_TEST_FILE, "value.txt"))

    candidate = change_mod.prepare_own_fix(
        _task(git(source, "rev-parse", "HEAD")), _LOG, agent_func=agent, review_func=_approves,
        test_func=engine_mod.run_test_command,
    )

    assert candidate.action is CandidateAction.PATCH and candidate.changed_paths == ("value.txt",)
    assert author.feedback[1].startswith("The change rewrites the test that code saw fail before it, in `tests/unit/value.tcl`.")


@pytest.mark.parametrize(("own", "how"), [(False, {}), (True, {"offline": True})])
def test_a_ci_fix_on_the_bots_own_pull_request_runs_off_the_network(tmp_path, monkeypatch, own, how):
    """Its head is a change nobody has reviewed, made from an issue anyone can write."""
    source, head = _source_repo(tmp_path)
    _install_clone(monkeypatch, source)
    _with_plan(monkeypatch)
    seen = []

    def run_test_command(_repo, _command, _timeout, **kwargs):
        seen.append(kwargs)
        return TestRun(True, "")

    monkeypatch.setattr(engine_mod, "run_test_command", run_test_command)
    monkeypatch.setattr(change_mod, "run_test_command", run_test_command)

    prepare = change_mod.prepare_own_fix if own else engine_mod.prepare_fix
    candidate = prepare(_task(head), _LOG, agent_func=_value_agent("right"), review_func=_approves)

    assert candidate.action is CandidateAction.PATCH
    assert seen and all(kwargs == how for kwargs in seen)


def test_a_review_is_answered_where_none_of_the_tests_the_pull_request_changes_can_be_run(tmp_path, monkeypatch):
    """The tests a revision is run with are the first ones the pull request changes. Where no command here runs
    those, its session has nothing to ask a run of: the reviewer is answered all the same."""
    source, _head = _source_repo(tmp_path)
    git(source, "branch", "upstream")
    base = git(source, "rev-parse", "HEAD")
    (source / _TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (source / _TEST_FILE).write_text(f'test "{_TEST_NAME}" {{\n}}\n', encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    _install_clone(monkeypatch, source)
    # The engine's own plan, of the tests the pull request changes: none of them can be run.
    monkeypatch.setattr(engine_mod, "plan_for", lambda *_args, **_kwargs: None)
    asked = []

    def answers(_task, _repo_dir, _job_log, **options):
        asked.append(options)
        return FixCandidate(
            CandidateAction.REFUSE, "It is right as it is.",
            replies=(ThreadReply(node_id="T1", addressed=False, reply="It is right as it is."),),
        )

    candidate = change_mod.prepare_review(
        _review_task(git(source, "rev-parse", "HEAD"), base), agent_func=answers, review_func=_approves,
        test_func=_value_test(),
    )

    assert candidate.action is CandidateAction.REFUSE
    assert [reply.reply for reply in candidate.replies] == ["It is right as it is."]
    assert [options.get("session") for options in asked] == [None]


def _on_a_clock(monkeypatch, values):
    """A clock for the engine and the change flow, and an agent that writes ``values`` in turn, five minutes each. A
    value that is an error is a session cut off with its file half written."""
    now, left = [1000.0], iter(values)
    for module in (engine_mod, change_mod):
        monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    def agent(_task, repo_dir, _job_log, **_options):
        now[0] += 300.0
        value = next(left)
        (Path(repo_dir) / "value.txt").write_text(f"{value}\n" if isinstance(value, str) else "half\n", encoding="utf-8")
        if isinstance(value, Exception):
            raise value
        return FixCandidate(CandidateAction.PATCH, f"Says {value}.", root_cause="stale", changed_paths=("value.txt",))

    return now, agent


@pytest.mark.parametrize("ends", ["its rounds", "its session", "its build"])
def test_a_draft_is_opened_with_its_own_change_and_not_a_later_rounds(tmp_path, monkeypatch, ends):
    """What is opened is read from the tree, which held what the last round had left: a patch that failed its test,
    or half of one, under the summary and the checks of the round that passed."""
    later = {"its rounds": ["wrong"] * 9, "its session": [AgentTimeout("ran out")], "its build": ["right, half wrong"]}
    now, agent = _on_a_clock(monkeypatch, ["right one", *later[ends]])
    rounds, passes = [], _value_test()

    def counted(*args, **kwargs):
        rounds.append(args)
        return agent(*args, **kwargs)

    def run(repo_dir, command, timeout):
        if ends == "its build" and len(rounds) == 2:
            now[0] += timeout
            return TestRun(False, f"timed out after {timeout}s", timed_out=True)
        return passes(repo_dir, command, timeout)

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=counted, test=run,
        review=lambda *_args, **_kwargs: (False, "It hides the failure."),
    )

    assert candidate.action is CandidateAction.PATCH and candidate.draft_why.endswith("It hides the failure.")
    assert candidate.summary == "Says right one."
    assert "+right one\n" in candidate.patch and "half" not in candidate.patch and "wrong" not in candidate.patch
    assert _TEST_NAME in candidate.patch


def test_a_reviewers_test_that_there_is_no_time_to_run_shows_nothing_of_the_change(tmp_path, monkeypatch):
    """The review had approved the change, which was then lost with the run of a test of the reviewer's own."""
    now, agent = _on_a_clock(monkeypatch, ["right"])
    passes, wrote = _value_test(), []

    def reviewer(_task, _candidate, repo_dir, _job_log, **_options):
        with (Path(repo_dir) / _TEST_FILE).open("a", encoding="utf-8") as tests:
            tests.write('test "a case nobody checked" {\n    reviewer\n}\n')
        wrote.append(repo_dir)
        return agent_mod.Review("approve", "Every caller is covered.", tests=(FailedTest("a case nobody checked", _TEST_FILE),))

    def run(repo_dir, command, timeout):
        if wrote and "reviewer" in (Path(repo_dir) / _TEST_FILE).read_text(encoding="utf-8"):
            now[0] += timeout
            return TestRun(False, f"timed out after {timeout}s", timed_out=True)
        return passes(repo_dir, command, timeout)

    monkeypatch.setattr(change_mod._counterexample_review, "__defaults__", (reviewer,))
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent, test=run, review=None,
    )

    assert candidate.action is CandidateAction.PATCH and candidate.draft_why == "" and wrote
    assert "+right\n" in candidate.patch and "reviewer" not in candidate.patch


def test_a_trim_whose_session_asks_for_a_run_as_its_time_ends_costs_the_round_not_the_run(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    now, _agent = _on_a_clock(monkeypatch, [])
    large = "\n".join(["right", *(f"line {n};" for n in range(change_mod.MAX_PRODUCT_LINES))])
    calls = []

    def author(_task, repo_dir, _job_log, *, session=None, timeout=0, **_options):
        calls.append(timeout)
        session.id = session.id or "s-1"
        (Path(repo_dir) / "value.txt").write_text(f"{large if len(calls) == 1 else 'right'}\n", encoding="utf-8")
        if len(calls) == 2:
            now[0] += timeout - 30
            return FixCandidate(CandidateAction.CHECK)
        return FixCandidate(CandidateAction.PATCH, "Says right.", changed_paths=("value.txt",))

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=author,
    )

    assert candidate.action is CandidateAction.PATCH and "line 0;" not in candidate.patch and calls[1] == change_mod._TRIM_S
    assert f"accepted, as round 2 of {engine_mod.MAX_ROUNDS}" in caplog.text


@pytest.mark.parametrize("stopped", [
    "shows its failure", "without the change", "cannot be built without it", "cannot start without it", "for its output",
])
def test_what_the_reviewers_test_showed_before_a_run_was_stopped_is_not_dropped(tmp_path, monkeypatch, stopped):
    """Any run of it that was stopped counted as one that had shown nothing, a crash of the change's among them."""
    plan = VerifyPlan(build="make", test="case --loops 1", tests=(FailedTest("a case", "tests/unit/more.tcl"),))
    out_of_time = TestRun(False, "timed out after 60s", timed_out=True)
    runs = {
        "shows its failure": [replace(out_of_time, report="[err]: a case in tests/unit/more.tcl")],
        "without the change": [change_mod.UnexpectedCrash(), out_of_time],
        "cannot be built without it": [change_mod.UnexpectedCrash(), TestRun(False, "make: *** No rule to make target")],
        "cannot start without it": [change_mod.UnexpectedCrash(), TestRun(False, "", "[err]: Can't start src/valkey-server")],
        "for its output": [change_mod.UnexpectedCrash(), TestRun(True, "", "[ok]: a case (1 ms)"), out_of_time],
    }[stopped]
    for name in ("_reset_to", "_write_contents"):
        monkeypatch.setattr(change_mod, name, lambda *_args: None)

    def run(*_args):
        ran = runs.pop(0)
        if isinstance(ran, Exception):
            raise ran
        return ran

    def reviewers_run():
        return change_mod._reviewers_run(plan, str(tmp_path), "", [], run, run, time.monotonic() + 600)

    if "without" in stopped:
        with pytest.raises(change_mod.UnexpectedCrash):
            reviewers_run()
    else:
        assert change_mod._shows_failure(plan, reviewers_run())
    assert runs == []


def test_a_reported_crash_whose_run_the_clock_stopped_is_run_again_and_not_given_up(tmp_path):
    """What it had printed names no function, so whether it is the crash the issue reports cannot be told. Nothing of it
    is handed on either. Where the issue reports none, the attempt ends as at any crash."""
    stopped = TestRun(False, "timed out after 60s", "[exception]: Executing test client", timed_out=True, crashed=True)
    task = _issue_task("a" * 40)
    task = replace(task, request=replace(task.request, body="The server crashes in streamTrim()."))

    _run, reported = change_mod._runners(task, lambda *_args: stopped, reported=True)
    assert reported(str(tmp_path), "case", 60) == TestRun(False, "timed out after 60s", timed_out=True)
    _run, stopping_at_crash = change_mod._runners(task, lambda *_args: stopped)
    with pytest.raises(change_mod.UnexpectedCrash):
        stopping_at_crash(str(tmp_path), "case", 60)


def test_a_crash_there_is_no_time_to_run_without_the_change_ends_the_attempt(tmp_path, monkeypatch, caplog):
    """The draft of an earlier round was opened, with the command logged."""
    _planned_with_the_sanitizer(monkeypatch)
    now, agent = _on_a_clock(monkeypatch, ["right", "right one"])
    symptom = _counterexample("reject", grounds="symptom_not_cause")
    _reviewed_by(monkeypatch, symptom, _counterexample("counterexample", "crash"))
    passes = _value_test()

    def run(repo_dir, command, timeout):
        text = (Path(repo_dir) / "value.txt").read_text(encoding="utf-8").strip()
        by_the_reviewer = (Path(repo_dir) / "tests/unit/more.tcl").exists()
        if "&&" not in command or "SANITIZER=address" not in command:
            return passes(repo_dir, "true" if "&&" not in command else command, timeout)
        if text == "before":
            now[0] += timeout
            return TestRun(False, f"timed out after {timeout}s", timed_out=True)
        return _OVERFLOW if text == "right one" and by_the_reviewer else (
            passes(repo_dir, command, timeout)
        )

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash) as ended:
        _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent, test=run,
            review=None,
        )

    assert "review rejected the patch" in caplog.text and ended.value.__suppress_context__
    assert "did not finish in the time left" not in caplog.text and "AddressSanitizer" not in caplog.text


def _conflicting_change(tmp_path, monkeypatch, *, tests=(_TEST_NAME,), files=(), **request):
    """The task of a labelled issue's pull request that wrote value.txt, ``tests`` and ``files``, and conflicts."""
    source, base = _source_repo(tmp_path)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text("".join(f'test "{name}" {{\n}}\n' for name in tests), encoding="utf-8")
    (source / "value.txt").write_text("right\n", encoding="utf-8")
    for path, text in dict(files).items():
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text(text, encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "the pull request")
    head = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", "-b", "upstream", base)
    (source / "value.txt").write_text("landed since\n", encoding="utf-8")
    git(source, "commit", "-am", "a base commit")
    tip = git(source, "rev-parse", "HEAD")
    _install_clone(monkeypatch, source)
    task = _review_task(tip, tip)
    return replace(
        task, target=replace(task.target, conflicting_head=head), revision=replace(task.revision, threads=()),
        request=replace(task.request, **request),
    )


def test_a_labelled_change_that_conflicts_is_resolved_and_held_to_its_test_again(tmp_path, monkeypatch):
    """The working commit is the base branch's tip: the product change, a new file included, is in the tree alone."""
    task = _conflicting_change(tmp_path, monkeypatch, files={"new.txt": "a new file of the change\n"})
    without: list[bool] = []
    value = _value_test()

    def test(repo_dir, command, timeout):
        text = (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        assert "<<<<<<<" not in text
        if text == "landed since\n":
            without.append((Path(repo_dir) / "new.txt").exists())
        return value(repo_dir, command, timeout)

    candidate = change_mod.prepare_review(
        task, agent_func=_value_agent("right, landed since"), review_func=lambda *a, **k: (True, "fine"), test_func=test,
    )

    assert candidate.action is CandidateAction.PATCH
    assert candidate.changed_paths == ("new.txt", _TEST_FILE, "value.txt")
    assert "-landed since\n+right, landed since" in candidate.patch
    # The tests were seen to fail on the base branch as it is, without any part of the change.
    assert without and not any(without)
    assert "Without the product change, `true && true` failed 3 of 3 runs." in candidate.verification


def test_the_reviewer_is_told_which_tests_of_a_conflicting_change_pass_without_it(tmp_path, monkeypatch):
    """One may be of a use the change keeps working, which an earlier review took, and code cannot tell."""
    other = "value is still right"
    task = _conflicting_change(tmp_path, monkeypatch, tests=(_TEST_NAME, other))
    told = []

    def test(repo_dir, command, _timeout):
        if command == "true":
            return TestRun(True, "built")
        right = "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        report = "\n".join((
            f"[ok]: {_TEST_NAME} (1 ms)" if right else f"[err]: {_TEST_NAME} in {_TEST_FILE}", f"[ok]: {other} (1 ms)",
        ))
        return TestRun(right, report, report)

    candidate = change_mod.prepare_review(
        task, agent_func=_value_agent("right, landed since"), test_func=test,
        review_func=lambda candidate, *_args, **_kwargs: told.append(candidate.verification) or (True, "fine"),
    )

    assert candidate.action is CandidateAction.PATCH
    assert f"`{other}` did not fail in every run there: check that this is a use the change keeps working." in told[0]


def test_what_a_conflicting_change_had_is_not_held_against_it(tmp_path, monkeypatch):
    """Its patch is the whole change: one a review let grow, a binary file, one under deps/ and a command."""
    grown = "".join(f"line {n};\n" for n in range(change_mod.MAX_PRODUCT_LINES + 1))
    files = {"grown.c": grown, "deps/a.c": "x\n", "src/commands/new.json": "{}\n", "tests/assets/x.rdb": "REDIS\0\n"}
    task = _conflicting_change(tmp_path, monkeypatch, files=files)

    def resolved(agent):
        return change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=_value_test())

    candidate = resolved(_value_agent("right, landed since"))
    assert candidate.action is CandidateAction.PATCH and set(files) < set(candidate.changed_paths)

    # What the resolution adds to it is.
    author = _value_agent(*["right, landed since"] * 8)

    def vendoring(task, repo_dir, job_log, **kwargs):
        (Path(repo_dir) / "deps" / "b.c").write_text("y\n", encoding="utf-8")
        return author(task, repo_dir, job_log, **kwargs)

    assert resolved(vendoring).action is CandidateAction.REFUSE
    assert "The change touches vendored code (`deps/b.c`)" in author.feedback[1]


@pytest.mark.parametrize("reports_crash", [True, False])
def test_a_revision_for_a_reported_crash_takes_it_for_its_tests_failing_without_the_change(
    tmp_path, monkeypatch, caplog, reports_crash,
):
    """Its tests crash the server without the product change: each revision of such a pull request ended there. The
    bot's own build may not name the function the issue names, so nothing of the crash is logged or shown."""
    crash = "=== VALKEY BUG REPORT START\n------ STACK TRACE ------\n#3 0x55d0c3a1f2b2 streamTrim at src/t_stream.c:821"
    task = _reviewed_pull_request(tmp_path, monkeypatch)
    task = replace(task, request=replace(
        task.request, reports_crash=reports_crash, body="XTRIM crashes the server in anotherFunction().",
    ))
    value = _value_test()

    def test(repo_dir, command, timeout):
        result = value(repo_dir, command, timeout)
        return result if result.passed else replace(result, output=crash, crashed=True)

    def revise():
        return change_mod.prepare_review(
            task, agent_func=_value_agent("right, loudly"), review_func=_approves, test_func=test,
        )

    with caplog.at_level("INFO"):
        if reports_crash:
            candidate = revise()
            assert candidate.action is CandidateAction.PATCH
            assert "Without the product change, `true && true` failed 3 of 3 runs." in candidate.verification
            assert "BUG REPORT" not in str(candidate) and "streamTrim" not in str(candidate)
        else:
            # A crash the issue says nothing of is nobody's.
            with pytest.raises(change_mod.UnexpectedCrash):
                revise()

    assert "BUG REPORT" not in caplog.text and "streamTrim" not in caplog.text


@pytest.mark.parametrize("reported", [{}, {"reports_crash": True, "body": "It crashes the server in anotherFunction()."}])
def test_a_crash_of_the_base_branchs_own_server_ends_a_conflicts_revision(tmp_path, monkeypatch, caplog, reported):
    """Resolved to the base branch's side, the tree has its server as it is, and a crash there is nobody's."""
    task = _conflicting_change(tmp_path, monkeypatch, **reported)
    value = _value_test()

    def test(repo_dir, command, timeout):
        result = value(repo_dir, command, timeout)
        return result if result.passed else replace(result, output="=== VALKEY BUG REPORT START", crashed=True)

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash):
        change_mod.prepare_review(
            task, agent_func=_value_agent("landed since"), review_func=_approves, test_func=test,
        )

    assert "BUG REPORT" not in caplog.text


def test_a_review_round_may_take_the_whole_product_change_out(tmp_path, monkeypatch):
    """A committer finds the server right and the test wrong: no product change is left for the test to fail without."""
    task = _reviewed_pull_request(tmp_path, monkeypatch)

    def agent(task, repo_dir, job_log, **_kwargs):
        (Path(repo_dir) / "value.txt").write_text("before\n", encoding="utf-8")
        test_file = Path(repo_dir) / _TEST_FILE
        test_file.write_text(test_file.read_text().replace("{\n", "{\n    # The server is right.\n"), encoding="utf-8")
        return FixCandidate(
            action=CandidateAction.PATCH, changed_paths=(_TEST_FILE, "value.txt"),
            replies=(ThreadReply("T1", True, "Took the change out."),),
        )

    def test(_repo_dir, command, _timeout):
        return TestRun(True, "", "" if command == "true" else f"[ok]: {_TEST_NAME} (1 ms)")

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=test)

    assert candidate.action is CandidateAction.PATCH and "-right\n+before" in candidate.patch


def test_a_conflicts_resolution_puts_nothing_unreadable_into_a_file_the_change_had(tmp_path, monkeypatch):
    task = _conflicting_change(tmp_path, monkeypatch, files={"src/server.c": "int a;\n"})
    author = _value_agent(*["right, landed since"] * 8)

    def agent(task, repo_dir, job_log, **kwargs):
        (Path(repo_dir) / "src/server.c").write_bytes(b"int a;\n\0" + b"int b;\n" * 5_000)
        return author(task, repo_dir, job_log, **kwargs)

    candidate = change_mod.prepare_review(task, agent_func=agent, review_func=_approves, test_func=_value_test())

    assert candidate.action is CandidateAction.REFUSE
    assert author.feedback[1].startswith("The change adds or changes a binary file")
