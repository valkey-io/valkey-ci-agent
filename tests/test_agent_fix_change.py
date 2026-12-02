from __future__ import annotations

import shutil
import subprocess
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.agent_fix import change as change_mod
from scripts.agent_fix import engine as engine_mod
from scripts.agent_fix.agent import AgentTimeout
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
    TargetKind,
)
from scripts.agent_fix.verification import LOOPS, TestRun, VerifyPlan
from tests.git_helpers import git
from tests.test_agent_fix_engine import _install_clone, _source_repo, _value_agent


@pytest.fixture(autouse=True)
def _a_passing_plan_and_no_real_sessions(monkeypatch):
    """As in the engine's tests: every test gets a plan whose build and test pass, unless it plans its own."""
    monkeypatch.setattr(engine_mod, "review_candidate", lambda *a, **k: (True, "looks right"))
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
    issue = IssueRequest(number=7, title="value is wrong", body="It says before.", **request)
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
    assert "No test that fails on the unchanged code was written in 5 attempts" in candidate.summary
    assert len(writer.feedback) == 5
    assert "passes on the unchanged code" in writer.feedback[1]
    assert engine_mod._KEPT_TREE in writer.feedback[1]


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


def test_a_crash_reports_test_may_fail_by_the_server_crashing(tmp_path, monkeypatch):
    crash = TestRun(False, "=== VALKEY BUG REPORT START", "[exception]: Executing test client", crashed=True)
    fixed = _value_test()

    def test(repo_dir, command, timeout):
        if command == "true" or "right" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8"):
            return fixed(repo_dir, command, timeout)
        return crash

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("crash"), test=test, crash_report=True,
    )

    assert candidate.action is CandidateAction.PATCH
    assert "failed 3 of 3 runs with the server crashing, as the issue reports" in candidate.verification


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
    ("tests/unit/a.tcl", "    after 1000", "sleeps for a fixed time"),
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


def _counterexample(verdict, body=None, path="tests/unit/more.tcl", grounds=""):
    from scripts.agent_fix.agent import Review

    def reviewer(task, candidate, repo_dir, job_log, *, context, timeout):  # noqa: ARG001
        reviewer.context = context
        if body is not None:
            target = Path(repo_dir) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f'test "after a restart" {{\n    {body}\n}}\n', encoding="utf-8")
        return Review(
            verdict, "It is wrong after a restart.", (FailedTest("after a restart", path),) if body else (), grounds,
        )

    return reviewer


def _review(tmp_path, reviewer, result=None):
    source, task, candidate = _reviewed_tree(tmp_path)
    ran = []

    def run_test(_repo, command, _timeout):
        ran.append(command)
        return result

    review = change_mod._counterexample_review(task, run_test, time.monotonic() + 600, JobCommands("true", "true"), reviewer)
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


def test_without_a_test_a_case_is_a_note_and_a_rejection_stands(tmp_path):
    assert _review(tmp_path, _counterexample("approve"))[1] == (True, "It is wrong after a restart.")
    (tmp_path / "case").mkdir()
    assert _review(tmp_path / "case", _counterexample("counterexample"))[1] == (
        True, "A reviewer named a case and no test that fails on the change, so it is a note: It is wrong after a restart.",
    )
    # What a rejection is for, a weakened test or a symptom fixed, no test of the reviewer's shows.
    for grounds in ("weakens_test", "symptom_not_cause"):
        (tmp_path / grounds).mkdir()
        assert _review(tmp_path / grounds, _counterexample("reject", grounds=grounds))[1] == (
            False, "It is wrong after a restart.",
        )


@pytest.mark.parametrize("grounds", ["style", "changes_more_than_needed", ""])
def test_a_rejection_on_any_other_grounds_is_a_note(tmp_path, grounds):
    """Issue 573's third round: a reviewer that ran nothing rejected a correct change for its style."""
    approved, reasoning = _review(tmp_path, _counterexample("reject", grounds=grounds))[1]

    assert approved
    assert reasoning == (
        "A reviewer named a case and no test that fails on the change, so it is a note: It is wrong after a restart."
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

    assert verdict == (True, "It is wrong after a restart.")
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
        "It is wrong after a restart."
    ) in candidate.verification


def test_a_crash_in_the_reviewers_test_that_nobody_reported_ends_the_attempt(tmp_path, monkeypatch, caplog):
    _reviewed_by(monkeypatch, _counterexample("counterexample", "crash"))
    crash = TestRun(False, "=== VALKEY BUG REPORT START", "[exception]: Executing test client", crashed=True)

    with caplog.at_level("INFO"), pytest.raises(change_mod.UnexpectedCrash):
        _prepare_change(
            tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), review=None,
            test=_fails_the_reviewers_test(crash),
        )

    assert "BUG REPORT" not in caplog.text


def test_a_change_that_never_passes_is_reported_with_the_test_that_shows_the_issue(tmp_path, monkeypatch):
    agent = _value_agent("almost", "almost", "almost")

    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent,
    )

    assert candidate.action is CandidateAction.REFUSE and candidate.patch == ""
    assert candidate.summary.startswith("No candidate passed its test and review in 3 rounds. Last: ")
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


def test_a_change_that_fails_under_the_sanitizer_goes_back(tmp_path, monkeypatch):
    def plan_for(_repo, tests, *, job=None, **_kwargs):
        return VerifyPlan(build=job.build if job is not None else "true", test="true", tests=tests)

    monkeypatch.setattr(engine_mod, "plan_for", plan_for)
    monkeypatch.setattr(change_mod, "plan_for", plan_for)
    value = _value_test()
    leak = TestRun(False, "ERROR: AddressSanitizer: heap-use-after-free", f"[err]: {_TEST_NAME} in {_TEST_FILE}", crashed=True)

    def test(repo_dir, command, timeout):
        if "SANITIZER=address" not in command:
            return value(repo_dir, command, timeout)
        if "&&" not in command:
            return TestRun(True, "built")
        leaks = "leaks" in (Path(repo_dir) / "value.txt").read_text(encoding="utf-8")
        return leak if leaks else value(repo_dir, "true && true", timeout)

    agent = _value_agent("right, and leaks", "right")
    candidate, _head = _prepare_change(
        tmp_path, monkeypatch, test_writer=_test_writer("assert_equal right [value]"), agent=agent, test=test,
    )

    assert candidate.action is CandidateAction.PATCH
    assert agent.feedback[1].startswith("In a build with AddressSanitizer: ") and "heap-use-after-free" in agent.feedback[1]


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
    ("    after 100", [], "The change sleeps for a fixed time in a test."),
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
    padding = "\n".join(f"    # line {number} of a very long setup" for number in range(2_000))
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


def test_code_formats_what_the_agent_wrote_the_test_too(tmp_path, monkeypatch):
    monkeypatch.setattr(change_mod.shutil, "which", lambda name: f"/pinned/{name}")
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
        "/pinned/clang-format -i --lines=2:2 --lines=5:6 -- src/unit/test_value.cpp",
        "python3 utils/generate-command-code.py",
    ]


def test_a_neighbour_that_fails_in_the_whole_file_is_said_to_fail(tmp_path):
    source, _head = _source_repo(tmp_path)
    (source / _TEST_FILE).parent.mkdir(parents=True)
    (source / _TEST_FILE).write_text("", encoding="utf-8")
    failing = TestRun(False, "[err]: a neighbour in tests/unit/value.tcl", "[err]: a neighbour in tests/unit/value.tcl")

    failed = change_mod._change_checks(
        FixCandidate(action=CandidateAction.PATCH), str(source), (), (_TEST_FILE,), [], run_test=lambda *_a: failing,
        deadline=time.monotonic() + 60, job=None, sanitized=JobCommands("true", "true"),
    )

    assert failed.startswith("Every test file the change touches has to pass in full, and `true && true` does not.")
    assert "a neighbour" in failed
