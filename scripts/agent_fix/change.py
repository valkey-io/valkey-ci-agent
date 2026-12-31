"""Make the change an issue asks for.

An issue a committer labelled has no failed job, so the evidence a fix is
made from does not exist yet (:func:`prepare_change`). It is made first: the
agent writes a test, and code has to see it fail on the unchanged code, every
run, on its own assertion. That test is then frozen, and its failing run is
the log the change is made from, in the loop every fix is made in
(:func:`scripts.agent_fix.engine._fix_loop`), with more to pass: the test
looped and under AddressSanitizer, every changed test file in full, the rules
a committer would send a change back for (:func:`change_rejection`), and a
reviewer who looks for a case the change still gets wrong and writes it as a
test that code runs.
"""

from __future__ import annotations

import fnmatch
import logging
import re
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Callable

from scripts.agent_fix.agent import (
    API_ERROR_PAUSE_S,
    REJECT_GROUNDS,
    AgentTimeout,
    ModelUnavailable,
    Review,
    WritingSession,
    find_counterexample,
    run_fix_agent,
    write_change,
    write_failing_test,
    write_revision,
    writing_session,
)
from scripts.agent_fix.engine import (
    _COMMITTED,
    _KEPT_TREE,
    _LEAST_S,
    _MIN_ROUND_S,
    _RESET_TREE,
    _TEST_OUTPUT_CHARS,
    EVIDENCE_RUNS,
    NO_TEST_LEFT,
    PREPARE_BUDGET_S,
    AgentFunc,
    ReviewFunc,
    TestFunc,
    _changes_test,
    _digest,
    _earlier_diagnosis,
    _fix_loop,
    _from_source,
    _hunk_lines,
    _ignore_generated_copies,
    _in_tree,
    _log_failed_output,
    _OutOfTime,
    _passing,
    _put_back,
    _refusal,
    _retried,
    _run,
    _runs_before,
    _shows_failure,
    _taken_out,
    _test_lint,
    _tidy,
    _verify_with_plan,
    _written_with_checks,
    added_tests,
    branch_point,
    changed_lines,
    changed_tests,
    checkout,
    failing_without,
    full_guide,
    is_test_path,
    locate_unit_tests,
    own_change,
    own_range,
    prepare_fix,
    pull_request_change,
    pull_request_paths,
    restore,
    revise,
    round_tests,
    run_test_command,
    tree_patch,
)
from scripts.agent_fix.models import (
    MAX_TESTS,
    CandidateAction,
    FailedTest,
    FixCandidate,
    FixContext,
    FixTask,
    IssueRequest,
    TargetKind,
)
from scripts.agent_fix.policy import target_capabilities
from scripts.agent_fix.verification import (
    JobCommands,
    TestRun,
    VerifyPlan,
    crash_named,
    default_commands,
    lacks_memory,
    plan_for,
    to_the_end,
)
from scripts.ai.runtime import discard_kept_sessions
from scripts.backport.eligibility_evidence import DOC_PATTERNS
from scripts.common.proc import (
    EmptyPatch,
    build_approved_patch,
    git_output,
    git_paths,
    run_git,
    worktree_changed_paths,
)

logger = logging.getLogger(__name__)


# A labelled issue's evidence is a test written first. It has to fail
# ``EVIDENCE_RUNS`` runs in a row on the unchanged code, and the agent gets
# this many attempts at writing one, those at a test that the change then
# could not be made from among them.
EVIDENCE_ATTEMPTS = 5


# What establishing the evidence may use of the budget, and one session of it.
_EVIDENCE_BUDGET_S = 90 * 60
_MAX_EVIDENCE_SESSION_S = 30 * 60


# The most lines of product source a labelled issue's change may add and
# remove: what a reviewer reads in one sitting. Tests are not counted.
MAX_PRODUCT_LINES = 300


# A change has to pass its test this many loops, or every loop the test can run.
CHANGE_MIN_LOOPS = 10



class UnexpectedCrash(Exception):
    """A server crashed on code that is unchanged, or may be, in a run for an issue that says nothing of a crash.

    It may be a vulnerability, which is reported in private: the attempt
    ends, and nothing about it is published or logged. The request is
    answered all the same (``ResultKind.ENDED``): the issue gets a comment
    that says the attempt ended without a result, and loses its label. The
    exception carries nothing: its message is what the outcome records.
    An issue whose text does say the server crashes has disclosed it, and a
    test that crashes the unchanged code in a function it names shows what
    it reports: the run then goes on as a crash report's (:func:`prepare_change`).
    """

    def __init__(self) -> None:
        super().__init__("the run stopped before it had a result")


@dataclass(frozen=True)
class _Evidence:
    """The tests that code saw fail before any change was made."""

    tests: tuple[FailedTest, ...]
    # The plan that reached them, which the change is then checked with.
    plan: VerifyPlan
    # The tests as a patch on the base commit, their files, and one failing run's output.
    patch: str
    paths: tuple[str, ...]
    output: str
    # What code saw, for the report.
    check: str
    # The tests failed by the server crashing.
    crashed: bool
    # The session's own reading of the issue: a feature or a bug, and its acceptance criteria.
    written: FixCandidate


def prepare_change(
    task: FixTask,
    agent_func: AgentFunc = write_change,
    review_func: ReviewFunc | None = None,
    test_func: TestFunc | None = None,
    *,
    evidence_func: AgentFunc = write_failing_test,
    repo_dir: str = "",
    job: JobCommands | None = None,
) -> FixCandidate:
    """The change the labelled issue ``task.request`` asks for, or why there is none.

    No job failed, so the evidence comes first: the agent writes a test, for
    a feature from acceptance criteria it reads in the issue, and code has to
    see it fail ``EVIDENCE_RUNS`` runs in a row on the unchanged code
    (:func:`_establish_evidence`). The change is then made and checked like a
    CI fix, in the same loop, with that test frozen and its failing run as
    the log, and has to pass more (:func:`_change_checks`,
    :func:`_counterexample_review`). The candidate's patch is the test and
    the change together, on the base commit.

    Code sees that the test fails, not what it fails on. The session that
    makes the change reads its failing run, and may answer that the test
    does not show the issue (``FixCandidate.retest``): the test then goes
    back to the session that wrote it, as one that did not qualify does,
    within the attempts and the time there are, and the change is made from
    the test that comes back.

    A server that crashes on the unchanged code, where the issue says nothing
    of a crash, ends the attempt with nothing said about the crash
    (:class:`UnexpectedCrash`, which the caller answers the request with).
    Where the issue's text does say the server crashes
    (``IssueRequest.reports_crash``), the reporter disclosed it, and a test
    that crashes the unchanged code in a function the issue names, or
    anywhere when the issue names none (``crash_named``), shows what they
    reported: from there the run is a crash report's, as a ``[CRASH]``
    title's is from the start. A crash in code the issue does not name,
    where it names some, ends the attempt as above. Nothing the bot posts
    carries the crash report, the stack trace or a sanitizer's output
    (:func:`verification.without_crash_lines`); the test is in the change.
    """
    with checkout(task, repo_dir) as (repo_dir, base), _ending_at_a_crash(), writing_session(repo_dir) as author:
        deadline = time.monotonic() + PREPARE_BUDGET_S
        request = _request(task)
        guide = full_guide(task, repo_dir)
        attempts, sent_back = iter(range(1, EVIDENCE_ATTEMPTS + 1)), ""
        while True:
            run_test, stopping_at_crash = _runners(task, test_func)
            evidence = _establish_evidence(
                task, repo_dir, base, guide, author, attempts, sent_back, evidence_func=evidence_func,
                run_test=_runners(task, test_func, reported=True)[1] if request.reports_crash else stopping_at_crash,
                deadline=deadline, job=job,
            )
            if isinstance(evidence, FixCandidate):
                return evidence
            reported = task
            if evidence.crashed and not request.crash_report:
                reported = replace(task, request=replace(request, crash_report=True))
                run_test, stopping_at_crash = _runners(reported, test_func)
            made = _make_change(
                reported, repo_dir, guide, evidence, agent_func=agent_func, review_func=review_func,
                run_test=run_test, stopping_at_crash=stopping_at_crash, deadline=deadline, job=job,
            )
            if not made.retest:
                break
            # The session that was to make the change found that the test does not show the issue, which
            # code cannot see: a test can fail every run on an assertion of its own that is not the issue's.
            sent_back = _back_to_its_author(repo_dir, base, evidence, made)
            logger.info("The test goes back to its author: %s", made.summary)
        if made.action is not CandidateAction.PATCH:
            return made
        paths = tuple(sorted({*evidence.paths, *made.changed_paths}))
        return replace(made, patch=build_approved_patch(repo_dir, paths, strict=True, base=base), changed_paths=paths)


def prepare_review(
    task: FixTask,
    agent_func: AgentFunc = write_revision,
    review_func: ReviewFunc | None = None,
    test_func: TestFunc | None = None,
    *,
    repo_dir: str = "",
) -> FixCandidate:
    """The bot's pull request for a labelled issue, revised for its review threads (``task.revision``).

    As any pull request of the bot's is revised (:func:`scripts.agent_fix.engine.revise`),
    on its head, with what a labelled issue's change has to pass besides:
    its commands run off the network, the limits on a change hold for the
    revision, the test files it touches pass in full and its tests pass
    under AddressSanitizer. And because a review may change a test, the tests
    the pull request was checked by have to fail again with the product change
    taken out (:func:`_fails_without`): a test a round adds of a use that has
    to keep working passes either way.
    """
    request = _request(task)
    revision = task.revision
    if revision is None:
        raise ValueError("only a task with review comments is a revision")
    with checkout(task, repo_dir) as (repo_dir, head), _ending_at_a_crash():
        deadline = time.monotonic() + PREPARE_BUDGET_S
        with_change, stopping_at_crash = _runners(task, test_func)
        on_the_base = without_change = stopping_at_crash
        if request.reports_crash:
            on_the_base = _runners(task, test_func, reported=True)[1]
            # The pull request's tests crash the server without its product change. Here the crash cannot be told from
            # another by its trace: the bot's own build names fewer functions than the job the change was made in.
            without_change = _runners(task, test_func, unseen=True)[1]

        def run_test(repo_dir: str, command: str, timeout: int) -> TestRun:
            # As when the change was made (:func:`_make_change`): a tree that differs from the base branch in tests
            # alone has its server, whose crash may be nobody's.
            changed = any(not is_test_path(path) for path in pull_request_paths(repo_dir, start))
            return (with_change if changed else on_the_base)(repo_dir, command, timeout)

        start = git_output(repo_dir, "merge-base", revision.base_sha, "HEAD").strip()
        own = locate_unit_tests(repo_dir, added_tests(pull_request_change(repo_dir, start), limit=None))
        tests = own[:MAX_TESTS]
        plan = plan_for(repo_dir, tests, scheduled=False) if tests else None
        if plan is None:
            return _refusal(
                "This pull request adds no test that code can run, so a change to it could not be checked. "
                "No change was made."
            )
        sanitized = _with_sanitizer(None)

        def reject(candidate: FixCandidate, repo_dir: str, changed_paths: tuple[str, ...], patch: str) -> str:
            # A conflicting pull request's patch is its whole change: only what goes beyond the one it had is new.
            had = git_paths(
                repo_dir, "diff", "--no-renames", "--name-only", "-z", *own_range(task, repo_dir),
            ) if task.target.conflicting_head else ()
            paths = tuple(path for path in changed_paths if path not in had)
            new = patch if paths == changed_paths else build_approved_patch(repo_dir, paths, strict=True) if paths else ""
            # A committer may have pushed a binary file to it: that one is part of the patch, and not the author's.
            unreadable = "" if _unreadable(own_change(task, repo_dir)) else _unreadable(patch)
            return change_rejection(repo_dir, paths, new) or unreadable or _too_large(patch, _line_limit(task, repo_dir))

        def checks(candidate: FixCandidate, found: list[str]) -> str:
            # A review may rename, replace or take out a test: the round is held to the ones the pull request
            # adds with its patch on.
            now = round_tests(
                repo_dir, own, locate_unit_tests(repo_dir, added_tests(pull_request_change(repo_dir, start), limit=None)),
            )
            round_plan = plan if now == tests else plan_for(repo_dir, now, scheduled=False) if now else None
            if round_plan is None:
                return NO_TEST_LEFT
            # Each test it was checked by still fails without the product change. One a round adds, of a use a
            # committer wants kept, passes either way; where a round replaced them all, one of its tests has to.
            kept = tuple(test for test in tests if _in_tree(repo_dir, test))
            failing = plan if kept == tests else plan_for(repo_dir, kept, scheduled=False) if kept else None
            # The pull request's test files are run in full too, as the test a labelled issue's change was made from is.
            test_files = tuple(dict.fromkeys(test.file for test in now))
            return _fails_without(
                repo_dir, failing or round_plan, without_change, deadline, found, run_with=run_test,
                # On another base branch than the review saw, a test of a kept use cannot be told by its last run.
                every=failing is not None and not task.target.conflicting_head,
            ) or _change_checks(
                candidate, repo_dir, now, test_files, found,
                run_test=run_test, stopping_at_crash=stopping_at_crash, deadline=deadline, job=None, sanitized=sanitized,
            )

        return revise(
            task, repo_dir, head, deadline, agent_func=_tidied(agent_func, run_test, deadline), review_func=review_func,
            run_test=run_test, reject=reject, also=checks,
        )


def prepare_own_fix(
    task: FixTask,
    job_log: str,
    agent_func: AgentFunc = run_fix_agent,
    review_func: ReviewFunc | None = None,
    test_func: TestFunc | None = None,
    *,
    repo_dir: str = "",
    job: JobCommands | None = None,
) -> FixCandidate:
    """A fix for a failed CI job of the bot's own pull request for a labelled issue.

    Its head is a change nobody has reviewed yet. The fix is made as any CI
    fix is (:func:`scripts.agent_fix.engine.prepare_fix`), with its commands
    off the network, as they were when the change was made, and held to what
    that change was (:func:`change_rejection`), with the tests the pull
    request adds frozen: only a committer's review changes them
    (:func:`prepare_review`).
    """

    def reject(candidate: FixCandidate, repo_dir: str, changed_paths: tuple[str, ...], patch: str) -> str:
        if candidate.action is not CandidateAction.PATCH:
            return ""
        base = branch_point(repo_dir)
        added = tuple(
            path for path in git_paths(repo_dir, "diff", "--no-renames", "--name-only", "-z", base, "HEAD")
            if is_test_path(path)
        )
        frozen = git_output(
            repo_dir, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", base, "HEAD", "--", *added,
        ) if added else ""
        tests = locate_unit_tests(repo_dir, added_tests(frozen))
        return change_rejection(repo_dir, changed_paths, patch, frozen, tests)

    return prepare_fix(
        task, job_log, agent_func, review_func, test_func or partial(run_test_command, offline=True),
        repo_dir=repo_dir, job=job, reject=reject,
    )


def _request(task: FixTask) -> IssueRequest:
    if task.request is None:
        raise ValueError("a change is prepared for a labelled issue")
    return task.request


def _make_change(
    task: FixTask,
    repo_dir: str,
    guide: str,
    evidence: _Evidence,
    *,
    agent_func: AgentFunc,
    review_func: ReviewFunc | None,
    run_test: TestFunc,
    stopping_at_crash: TestFunc,
    deadline: float,
    job: JobCommands | None,
) -> FixCandidate:
    """The change that makes ``evidence``'s tests pass, checked and reviewed, on the checkout's HEAD.

    HEAD holds the tests already (the evidence is a commit of the checkout's
    own), so that every round's patch is the change alone.
    """
    # The test may have used the time there was, as one sent back to its author late does. Running out of time
    # says nothing about the issue: it is a failed attempt, which is retried, and not a session that found no fix.
    if deadline - time.monotonic() < _MIN_ROUND_S:
        raise RuntimeError("Ran out of time before the change could be made: its test took the time there was.")
    _ignore_generated_copies(repo_dir)
    head = git_output(repo_dir, "rev-parse", "HEAD").strip()
    sanitized = _with_sanitizer(job)
    # The command the test was seen failing by, and no later one: its whole file, say, can pass where
    # the test alone failed only for want of what the tests it skips set up.
    plan = replace(evidence.plan, fallback=None)
    criteria = "".join(f"- {criterion}\n" for criterion in evidence.written.criteria)
    context = FixContext(
        guide=guide,
        evidence_check=evidence.check,
        evidence_detail="\n\n".join(part for part in (
            evidence.check,
            f"The acceptance criteria the test was written from:\n\n{criteria}" if criteria else "",
            f"The test, which is in the working tree:\n\n```diff\n{evidence.patch}\n```\n",
        ) if part),
        verification=(
            f"Code checks your change with `{plan.command(plan.loops)}`: the build must pass and the test must "
            f"pass, once and then looped, at least {min(CHANGE_MIN_LOOPS, plan.loops)} times. It then runs "
            "every test file the change touches in full, and the test once in a build with AddressSanitizer."
        ),
        verified_by_code=True,
        open_changes="".join(
            # With its title and diff when the plan kept them: a committer's, or the bot's own.
            f"## #{fix.number}{f': {fix.title}' if fix.title else ''}\n\nIt changes {fix.where}.\n\n"
            + (f"```diff\n{fix.diff.rstrip()}\n```\n\n" if fix.diff else "")
            for fix in task.open_fixes
        ),
    )

    def reject(candidate: FixCandidate, repo_dir: str, changed_paths: tuple[str, ...], patch: str) -> str:
        if candidate.action is CandidateAction.PORT:
            return "A labelled issue's change is written here: choose `patch` or `refuse`."
        return change_rejection(
            repo_dir, changed_paths, patch, evidence.patch, evidence.tests,
            decision_approved=_request(task).decision_approved,
        ) or _unasked_documentation(repo_dir, changed_paths, _request(task), evidence.written.feature)

    def run(repo_dir: str, command: str, timeout: int) -> TestRun:
        """A run of the tree as it is: the change's own check only once the tree changes the product.

        A session may ask for a run before it has changed anything, and a
        change to tests alone leaves the server as it was: a crash there is
        the unchanged code's, as in the test's first runs.
        """
        changed = any(not is_test_path(path) for path in worktree_changed_paths(repo_dir, strict=True))
        return (run_test if changed else stopping_at_crash)(repo_dir, command, timeout)

    def checks(candidate: FixCandidate, found: list[str]) -> str:
        return _fails_as_it_was(candidate, repo_dir, plan, run, deadline) or _change_checks(
            candidate, repo_dir, evidence.tests, evidence.paths, found,
            run_test=run, stopping_at_crash=stopping_at_crash, deadline=deadline, job=job, sanitized=sanitized,
        )

    made = _fix_loop(
        task, repo_dir, head, evidence.output, context, plan,
        agent_func=_tidied(agent_func, run_test, deadline),
        review=review_func or _counterexample_review(task, run_test, stopping_at_crash, deadline, sanitized),
        run_test=run, deadline=deadline, job=job, min_loops=CHANGE_MIN_LOOPS, reject=reject, also=checks,
    )
    return replace(
        made, feature=evidence.written.feature, criteria=evidence.written.criteria, test_patch=evidence.patch,
    )


def _runners(
    task: FixTask, test_func: TestFunc | None, *, reported: bool = False, unseen: bool = False,
) -> tuple[TestFunc, TestFunc]:
    """How a labelled issue's commands run, both off the network: (run a check of the change, run and stop at a crash).

    The second is for a run whose crash may be the unchanged code's: the
    test's first runs, unless the issue says the server crashes
    (:func:`prepare_change`), the build with AddressSanitizer
    (:func:`_change_checks`), and a reviewer's test run without the change
    (:func:`_reviewers_run`). A server that crashes there, where the issue
    reports no crash, may be a vulnerability, and the attempt ends before
    anything about the run is logged. A crash in the change's other checks is
    that change failing them, and goes back to its author. With
    ``reported``, for the test's first runs on an issue whose text says the
    server crashes, a crash in a function the issue names, or any crash when
    the issue names none, is the reported one (``crash_named``), and the run
    goes on. With ``unseen``, for a caller that only counts failures, the run
    goes on after any crash, and nothing of the crash is logged.
    """
    request = _request(task)
    text = f"{request.title}\n{request.body}"
    run = test_func or partial(run_test_command, offline=True, quiet=True)

    def checking(repo_dir: str, command: str, timeout: int) -> TestRun:
        result = run(repo_dir, command, timeout)
        _log_run(command, result)
        return result

    def stopping_at_crash(repo_dir: str, command: str, timeout: int) -> TestRun:
        result = run(repo_dir, command, timeout)
        if unseen and result.crashed:
            return result
        if reported and result.crashed and result.timed_out:
            # Stopped before it had said which function crashed: the attempt is made again, with nothing said of it.
            result = TestRun(False, result.output, timed_out=True)
        # ``crash_named`` reads the output's excerpt (``engine._excerpt``): a trace past its end names no function,
        # and the attempt ends, which is the safe side.
        if result.crashed and not request.crash_report and not (reported and crash_named(result.output, text)):
            raise UnexpectedCrash
        _log_run(command, result)
        return result

    return checking, stopping_at_crash


def _log_run(command: str, result: TestRun) -> None:
    """Log a quiet command once its caller knows it may be shown."""
    logger.info("Ran `%s`", command)
    if not result.passed and not result.timed_out:
        _log_failed_output(result.output)


@contextmanager
def _ending_at_a_crash() -> Iterator[None]:
    """End the attempt at an :class:`UnexpectedCrash` with nothing kept of it.

    The sessions kept with the run's evidence records go: one of them wrote
    the test that crashes the server. The exception goes on as it is, without a cause, so
    that the caller can tell this ending from an error. A round after the
    first reports whatever stopped its session as that session failing
    (:func:`scripts.agent_fix.engine._fix_loop`): a crash in a run the
    session asked for is under such an error, and ends the attempt the same.
    """
    try:
        yield
    except (UnexpectedCrash, RuntimeError) as stopped:
        crash = stopped if isinstance(stopped, UnexpectedCrash) else stopped.__cause__
        if not isinstance(crash, UnexpectedCrash):
            raise
        discard_kept_sessions()
        raise crash from None


def _establish_evidence(
    task: FixTask,
    repo_dir: str,
    base: str,
    guide: str,
    session: WritingSession,
    attempts: Iterator[int],
    sent_back: str = "",
    *,
    evidence_func: AgentFunc,
    run_test: TestFunc,
    deadline: float,
    job: JobCommands | None,
) -> _Evidence | FixCandidate:
    """The test that shows the issue, committed in the checkout, or the refusal there is none.

    A refusal is the agent's own (a feature whose requirements the issue
    does not settle, an issue that is not a bug), or code's after
    ``EVIDENCE_ATTEMPTS`` tests that did not qualify. ``attempts`` are the
    ones that are left, and ``sent_back`` is why the last test, which did
    qualify, is in the working tree again (:func:`_back_to_its_author`).

    The attempts are one conversation (``session``): a test that does not
    qualify goes back to the session that wrote it, with what its run
    printed. That session may also have its test run before it answers
    (:func:`_test_shown`), and reads in the output what the test fails on.
    """
    context = FixContext(guide=guide)
    # Within the attempt's time, whenever the step starts, and less what a round of the change needs after it.
    until = min(deadline - _MIN_ROUND_S, time.monotonic() + _EVIDENCE_BUDGET_S)
    feedback, last = f"{sent_back}\n\n{_KEPT_TREE}" if sent_back else "", sent_back or "no test was written"

    def afresh() -> None:
        session.id = ""

    for attempt in attempts:
        # Running out of time says nothing about the issue: it is a failed attempt, which is retried.
        if until - time.monotonic() < _MIN_ROUND_S:
            raise RuntimeError(f"Ran out of time after {attempt - 1} attempt(s) at the test. Last: {last.splitlines()[0]}")
        try:
            written = _retried(
                lambda feedback, timeout: _written_with_checks(
                    lambda **run: evidence_func(task, repo_dir, "", feedback=feedback, context=context, **run),
                    session, timeout, partial(_test_shown, repo_dir, base, run_test, job),
                ),
                repo_dir, feedback,
                lambda: max(_LEAST_S, min(int(until - time.monotonic()) // 2, _MAX_EVIDENCE_SESSION_S)),
                f"Evidence attempt {attempt}", afresh,
            )
        except AgentTimeout:
            return _refusal(
                "The agent investigated for its whole session without writing a test that shows the issue. "
                "No change was made."
            )
        if git_output(repo_dir, "rev-parse", "HEAD").strip() != base:
            return _refusal(_COMMITTED)
        if written.action is CandidateAction.REFUSE:
            return replace(written, patch="", changed_paths=(), port_commit="", agent_refused=True)
        evidence, problem = _evidence_of(repo_dir, base, written, run_test=run_test, deadline=deadline, job=job)
        if evidence is not None:
            return evidence
        last = problem
        tree = _KEPT_TREE if worktree_changed_paths(repo_dir, strict=True) else _RESET_TREE
        feedback = f"{problem}\n\n{tree}"
        logger.info("Evidence attempt %d: %s", attempt, last.splitlines()[0])
    # What the last test was sent back with, and its run's output with it: what a maintainer can act on.
    return _refusal(
        f"No test that shows the issue on the unchanged code was written in {EVIDENCE_ATTEMPTS} attempts, so no "
        f"change was made. Last: {last}"
    )


def _back_to_its_author(repo_dir: str, base: str, evidence: _Evidence, made: FixCandidate) -> str:
    """Take ``evidence``'s commit back, its test left in the working tree: what its author is sent back with.

    ``made`` is the answer of the session that was to make the change
    (``FixCandidate.retest``), whose summary says what is wrong with the
    test. Whatever that session left in the tree goes.
    """
    restore(repo_dir)
    run_git(repo_dir, "reset", "--quiet", "--mixed", base)
    # The change's checks left a build with a sanitizer: the test is next run from source, as it first was.
    _from_source(repo_dir, "")
    return (
        "The test failed on the unchanged code, and the session that was to make the change from it found that it "
        f"does not show the issue: {made.summary}\n\nIts output:\n{evidence.output}"
    )


def _test_shown(repo_dir: str, base: str, run_test: TestFunc, job: JobCommands | None, until: float) -> str:
    """What the test in the working tree does on the unchanged code, for the session that is still writing it.

    What its answer would be sent back with, or the failing run that would
    make it the evidence, with its output: the session reads there whether
    the test fails on what the issue reports. Nothing is committed.
    """
    try:
        evidence, problem = _evidence_of(
            repo_dir, base, FixCandidate(CandidateAction.CHECK), run_test=run_test, deadline=until, job=job, commit=False,
        )
    except RuntimeError as exc:
        return f"The run did not finish: {exc}"
    return problem if evidence is None else f"{evidence.check}\n\nIts output:\n{evidence.output}"


def _evidence_of(
    repo_dir: str,
    base: str,
    written: FixCandidate,
    *,
    run_test: TestFunc,
    deadline: float,
    job: JobCommands | None,
    commit: bool = True,
) -> tuple[_Evidence | None, str]:
    """The test in the working tree as evidence, committed: (the evidence, ""), or (None, what is wrong with it).

    Only test files may have changed, and the test has to fail every run,
    on its own assertion: a build that breaks, a command that is missing or
    a server that does not start shows nothing about the issue. A test may
    fail by the server crashing: the issue reports the crash, or the run
    would have stopped at it (:func:`_runners`). Without ``commit``, the
    test stays as it is in the working tree: its author asked what it does.
    """
    paths = worktree_changed_paths(repo_dir, strict=True)
    product = [path for path in paths if not is_test_path(path)]
    if product:
        return None, (
            "This step writes the test alone, and you changed " + ", ".join(f"`{path}`" for path in product)
            + ": undo that. The change comes after code has seen the test fail."
        )
    # Formatted now, as the change will be: the change may not rewrite these lines later. Not for a check,
    # whose session is still writing the file and would find it other than it left it.
    if commit:
        _tidy(repo_dir, run_test)
    try:
        patch = build_approved_patch(repo_dir, paths, strict=True)
    except EmptyPatch:
        return None, "You wrote no test: no file changed."
    # What every fix's patch is held to where it is built (``engine._checked_candidate``): a test's author has
    # no patch built there.
    rejection = change_rejection(repo_dir, paths, patch) or _test_lint(patch)
    if rejection:
        return None, rejection
    # A refusal shows the test on the issue, in a comment.
    limit = target_capabilities(TargetKind.SUGGEST).patch_limit
    if len(patch) > limit:
        return None, f"Your test is too large to show on the issue ({len(patch)} > {limit} characters). Write a shorter one."
    # The tests the patch adds, as code reads them; else the ones the agent says it changed.
    added = added_tests(patch, limit=None)
    if len(added) > MAX_TESTS:
        return None, (
            f"You wrote {len(added)} tests, and code runs at most {MAX_TESTS}, each of which has to fail: "
            "write fewer, each checking more."
        )
    # Else the ones whose own blocks the patch changes: a test written into one that was there adds no
    # name, and a check has no answer to name it in.
    tests = locate_unit_tests(repo_dir, added or (
        tuple(test for test in written.failing_tests if test.name and test.file in paths)
        or tuple(test for test in changed_tests(repo_dir, patch, limit=None) if test.name)
    )[:MAX_TESTS])
    plan = plan_for(repo_dir, tests, scheduled=False, job=job) if tests else None
    if plan is None:
        memory = lacks_memory(repo_dir, tests)
        return None, (
            f"{memory} A change is made only from a test that code saw fail. If the issue shows with a test small "
            "enough to need no tag, 100MB or less by the repository's rule, write that; if it does not, refuse, "
            "and say what memory a test of it needs."
            if memory else
            "No command here can run the test you wrote. Write a Tcl test with a literal name under `tests/unit/` "
            "or `tests/integration/`, or a C unit test under `src/unit/`"
            + (", and name it in `failing_tests`." if commit else ".")
        )
    unrun = sorted({test.file for test in tests} - {test.file for test in plan.tests})
    if unrun:
        return None, (
            f"`{plan.quoted(1)}` does not run the test you wrote in " + ", ".join(f"`{path}`" for path in unrun)
            + ": one command runs one suite's tests. Write the tests where that command runs them all."
        )
    built = _run(run_test, repo_dir, plan.build, deadline)
    if not built.passed:
        return None, f"With your test, `{plan.build}` does not build.\n\nIts output:\n{built.output}"
    # To the end, not to the first failure: every test has to be seen failing.
    plan, runs = _runs_before(to_the_end(plan, repo_dir), repo_dir, run_test, deadline)
    problem = _not_failing(plan, runs, patch)
    if problem:
        return None, problem
    changed = _put_back(repo_dir, patch)
    if changed:
        return None, changed
    if commit:
        run_git(repo_dir, "add", "--", *paths)
        run_git(
            repo_dir, "-c", "commit.gpgsign=false", "commit", "--quiet", "--no-verify",
            "-m", "Add the test that shows the issue",
        )
    crashed = any(run.crashed for run in runs)
    command = plan.quoted(1)
    return _Evidence(
        tests=tests, plan=plan, patch=patch, paths=paths, output=runs[0].output, written=written, crashed=crashed,
        check=f"Before any change, on `{base[:12]}`, `{command}` failed {EVIDENCE_RUNS} of {EVIDENCE_RUNS} runs"
        + (" with the server crashing, as the issue reports." if crashed else "."),
    ), ""


def _not_failing(plan: VerifyPlan, runs: list[TestRun], patch: str) -> str:
    """The agent's feedback for runs that are not evidence, or "" when every test failed every run.

    ``runs`` is :func:`_runs_before`'s: one run when it did not show the
    tests failing. ``patch`` is the test's.
    """
    command, first = plan.quoted(1), runs[0]
    if first.passed and plan.ran(first):
        return (
            f"Your test passes on the unchanged code (`{command}`), so it does not show the issue.{_how_it_ran(plan)}"
            f"\n\nIts output:\n{first.output}"
        )
    if first.passed:
        return (
            f"`{command}` passed without running your test: its name has to be one the command can select.\n\n"
            f"Its output:\n{first.output}"
        )
    if not _shows_failure(plan, first):
        return (
            f"`{command}` failed, but not on your test's own assertion. A build that breaks, a missing command, "
            f"or a server that does not start is not the issue.{_how_it_ran(plan)}\n\nIts output:\n{first.output}"
        )
    failed = sum(_shows_failure(plan, run) for run in runs)
    if failed < EVIDENCE_RUNS:
        return (
            f"Your test failed {failed} of {EVIDENCE_RUNS} runs of `{command}` on the unchanged code. It has to "
            "fail every run: make it deterministic, by waiting for the state it depends on."
        )
    passing = _passing(plan, runs)
    if passing:
        return (
            "Every test you write has to fail on the unchanged code, and "
            + ", ".join(f"`{test.name}`" for test in passing) + f" did not, in every run of `{command}`. "
            f"A test that passes already shows nothing about the issue: drop it.\n\nIts output:\n{first.output}"
        )
    dropped = _dropped_client(first.output)
    if dropped and not first.crashed and not _asserts_on_the_log(patch):
        return (
            f"`{command}` failed {EVIDENCE_RUNS} of {EVIDENCE_RUNS} runs, but the server log in its output says the "
            f"server dropped a client:\n{dropped}\nAn assertion that then sees the connection go fails on the drop, "
            "not on what the issue reports, and a change that passes it need not fix the issue. Assert what the "
            "issue reports; if the server drops the client before that can be seen, refuse and say so.\n\n"
            f"Its output:\n{first.output}"
        )
    return ""


def _how_it_ran(plan: VerifyPlan) -> str:
    """How a fallback ran the test, for an agent that reads the command alone; "" for the plan code made first.

    A fallback runs other tests too (``attributed``), and its last note says
    why and how: in its own top-level block of the file, or the whole file.
    """
    return f" {plan.notes[-1]}" if plan.attributed and plan.notes else ""


# What the server logs when it drops a client: a replica that replied (the
# reply guard in networking.c), a protocol error, a client over a buffer
# limit, a replica that timed out. A test once asserted an error
# reply over a replica link, which the guard drops before any reply is read:
# it failed every run, and showed nothing about the issue.
_DROPPED_CLIENT_RE = re.compile(
    r"disconnecting it: |Protocol error \(.*\) from client: |Closing client that reached max query buffer length|"
    r"scheduled to be closed ASAP for overcoming of output buffer limits|Disconnecting timedout replica"
)
_MAX_LOG_LINE_CHARS = 200


def _dropped_client(output: str) -> str:
    """The first server log line in ``output`` that says the server dropped a client, or ""."""
    for line in output.splitlines():
        if _DROPPED_CLIENT_RE.search(line):
            return line.strip()[:_MAX_LOG_LINE_CHARS]
    return ""


# The test framework's assertions on the server log.
_LOG_ASSERTION_RE = re.compile(r"wait_for_log_messages|verify_log_message")


def _asserts_on_the_log(patch: str) -> bool:
    """Whether a line ``patch`` adds asserts on the server log: a test about a drop, which a drop is then evidence for."""
    return any(sign == "+" and _LOG_ASSERTION_RE.search(line) for _path, sign, line in _changes(patch))


def _passed_before(
    repo_dir: str, plan: VerifyPlan, product: str, run_test: TestFunc, deadline: float, runs: list[TestRun],
) -> list[FailedTest]:
    """The tests of ``plan`` that passed without ``product``, the product change, before the round's patch too.

    ``runs`` are the runs without it with the patch on. Where the patch
    changes no test file, the tests are the ones the pull request has, and
    those runs say it. Otherwise the patch's own changes to the tests are
    taken out as well, for runs of the pull request's tests as they were: a
    line anywhere in them can change what a test does. None, when those runs
    do not show a test failing.
    """
    tests = tuple(
        path for path in git_paths(repo_dir, "diff", "--no-renames", "--name-only", "-z", "HEAD") if is_test_path(path)
    )
    if tests:
        with _taken_out(repo_dir, product), _taken_out(repo_dir, build_approved_patch(repo_dir, tests, strict=True)):
            plan, runs = _runs_before(to_the_end(plan, repo_dir), repo_dir, run_test, deadline)
    if sum(_shows_failure(plan, run) for run in runs) < EVIDENCE_RUNS:
        return []
    return _passing(plan, runs)


def _fails_without(
    repo_dir: str, plan: VerifyPlan, run_test: TestFunc, deadline: float, checks: list[str], *, run_with: TestFunc,
    every: bool,
) -> str:
    """Whether the pull request's tests still fail once its product change is taken out; feedback when not.

    A review may ask for the test to change, and a test is evidence only
    while it fails without the change it comes with. The product change, from
    the default branch to the working tree, is taken out for the runs and put
    back after them. ``run_test`` runs the code without it, ``run_with`` the
    code with it, where the command the tests failed by has to pass too.
    Each of ``plan``'s tests has to fail, or with ``every`` false one of them,
    and the reviewer is told which did not.
    One that passed without the change before the round too, while another
    failed, is a test of a kept use that an earlier review took: the round
    is not sent back for it (:func:`_passed_before`).
    """
    base = branch_point(repo_dir)
    paths = tuple(path for path in pull_request_paths(repo_dir, base) if not is_test_path(path))
    if not paths:
        return ""
    product = build_approved_patch(repo_dir, paths, strict=True, base=base)
    # To the end, as when the tests were first seen failing: each of them has to fail.
    plan, runs, failing = failing_without(
        repo_dir, product, to_the_end(plan, repo_dir), run_test, deadline, crashes=True,
    )
    failed = sum(_shows_failure(plan, run) for run in runs)
    if failed < EVIDENCE_RUNS:
        return (
            f"Without the product change, the pull request's tests failed {failed} of {EVIDENCE_RUNS} runs of "
            f"`{plan.quoted(1)}`. A test has to fail every run without the change it comes with."
        )
    passing = [test for test in plan.tests if test not in failing]
    named = ", ".join(f"`{test.name}`" for test in passing)
    if passing and len(passing) < len(plan.tests):
        before = _passed_before(repo_dir, plan, product, run_test, deadline, runs) if every else passing
        passing = [test for test in passing if test not in before]
    if passing:
        return (
            "Without the product change, " + ", ".join(f"`{test.name}`" for test in passing)
            + f" did not fail in every run of `{plan.quoted(1)}`. A test has to fail every run without the "
            "change it comes with."
        )
    # By the same command: another, the test alone where only its file passes, can fail without the
    # change for want of what the tests it skips set up.
    with_change = _run(run_with, repo_dir, plan.command(1), deadline)
    if not (with_change.passed and plan.ran(with_change)):
        return (
            f"Without the product change the pull request's tests failed every run of `{plan.quoted(1)}`, and with "
            "it that command does not pass either, so it shows nothing about the change. A test has to fail without "
            f"the change and pass with it by the same command.\n\nIts output with the change:\n{with_change.output}"
        )
    checks.append(f"Without the product change, `{plan.quoted(1)}` failed {EVIDENCE_RUNS} of {EVIDENCE_RUNS} runs.")
    if named and not every:
        checks.append(f"{named} did not fail in every run there: check that this is a use the change keeps working.")
    return ""


def _change_checks(
    candidate: FixCandidate,
    repo_dir: str,
    tests: tuple[FailedTest, ...],
    test_paths: tuple[str, ...],
    checks: list[str],
    *,
    run_test: TestFunc,
    stopping_at_crash: TestFunc,
    deadline: float,
    job: JobCommands | None,
    sanitized: JobCommands,
) -> str:
    """What a labelled issue's change has to pass besides its own test; "" when it does, else feedback.

    Every Tcl test file it touches, in full: a change that fixes one test can
    break its neighbours. Then the test once in a build with
    AddressSanitizer, last, because the build stays as it leaves it. A crash
    there may be the unchanged code's, which was in no such build: it ends
    the attempt.
    """
    files = tuple(dict.fromkeys(
        path for path in (*test_paths, *candidate.changed_paths)
        if path.endswith(".tcl") and Path(repo_dir, path).is_file()
    ))
    whole = plan_for(repo_dir, tuple(FailedTest("", path) for path in files), scheduled=False, job=job)
    if whole is not None:
        command = whole.command(1)
        result = _run(run_test, repo_dir, command, deadline)
        if not result.passed:
            return (
                f"Every test file the change touches has to pass in full, and `{command}` does not.\n\n"
                f"Its output:\n{result.output}"
            )
        checks.append(f"With the fix, `{command}` passed.")
    under = plan_for(repo_dir, tests, scheduled=False, job=sanitized)
    if under is None:
        raise RuntimeError("the tests the change was checked with cannot be planned in a sanitizer build")
    # Valkey's src/Makefile reads its saved settings after SANITIZER sets CFLAGS and MALLOC, so a tree
    # built without it is rebuilt as it was. Without them, make cleans and builds with the sanitizer.
    Path(repo_dir, "src", ".make-settings").unlink(missing_ok=True)
    failed = _verify_with_plan(replace(under, single_run=True), repo_dir, stopping_at_crash, deadline, checks)
    return f"In a build with AddressSanitizer: {failed}" if failed else ""


def _fails_as_it_was(
    candidate: FixCandidate, repo_dir: str, plan: VerifyPlan, run_test: TestFunc, deadline: float,
) -> str:
    """Why the test does not pass with the test files as they were when it failed; "" when it does.

    The change may edit the rest of the test's file and the harness under
    it, and an ``assert_equal`` that checks nothing passes any test. So the
    test files it changed are put back for one run, and what it changed in
    the product has to make the test pass.
    """
    paths = tuple(path for path in candidate.changed_paths if is_test_path(path) and _in_head(repo_dir, path))
    if not paths:
        return ""
    with _taken_out(repo_dir, build_approved_patch(repo_dir, paths, strict=True)):
        failed = _verify_with_plan(replace(plan, single_run=True), repo_dir, run_test, deadline, [])
    named = ", ".join(f"`{path}`" for path in paths)
    return failed and (
        f"With {named} as it was when the test failed, the test does not pass, so what you changed there is what "
        f"makes it pass. The change to the product has to.\n\n{failed}"
    )


_MAKE_RE = re.compile(r"^(\s*make)(?=\s|$)", re.MULTILINE)


def _with_sanitizer(job: JobCommands | None) -> JobCommands:
    """``job``'s commands, built with AddressSanitizer; plain ones where no job hosts the change."""
    if job is None:
        job = replace(default_commands(scheduled=False), unittest="make test-unit")
    return replace(
        job, build=_MAKE_RE.sub(r"\1 SANITIZER=address", job.build),
        unittest=f"{job.unittest} SANITIZER=address" if job.unittest else "",
    )


def _tidied(agent_func: AgentFunc, run_test: TestFunc, deadline: float) -> AgentFunc:
    """``agent_func``, with what it changed formatted and its generated files regenerated.

    What failed is the issue, when the agent does not say: the job named in
    the task only hosts the change.
    """

    def author(
        task: FixTask, repo_dir: str, job_log: str, *, session: WritingSession | None = None, **options: object,
    ) -> FixCandidate:
        candidate = agent_func(task, repo_dir, job_log, session=session, **options)
        if candidate.action is CandidateAction.PATCH:
            _tidy(repo_dir, run_test)
            checked = tree_patch(repo_dir)
            too_large = _too_large(checked, _line_limit(task, repo_dir))
            if too_large:
                # The author is not left to count (one tallied by hand, and lost two rounds to the
                # cap): code tells it the number once, in the same round, before change_rejection costs it the round.
                logger.info("Agent-fix correction: %s", too_large.splitlines()[0])
                trim = partial(agent_func, task, repo_dir, job_log, **{
                    # Not what a run it asked for showed: its session is taken up with the count.
                    **{name: value for name, value in options.items() if name != "checked"},
                    "feedback": "\n\n".join(part for part in (too_large, _earlier_diagnosis(candidate), _KEPT_TREE) if part),
                })
                trim_s = _trim_timeout(options.get("timeout"), deadline)
                try:
                    # Its answer is for the change as it trimmed it, also where it asks for a run first: the one
                    # before tells the pull request's readers of what the trim may have taken out. No session is
                    # kept where there is nothing to run for one (``engine.agent_round``).
                    candidate = trim(timeout=trim_s) if session is None else _written_with_checks(
                        trim, session, trim_s, lambda _until: _TRIM_NOT_RUN,
                    )
                except (AgentTimeout, _OutOfTime):
                    # The trim ran out: the change goes back as it was, and the rule costs the round as before.
                    logger.info("Agent-fix correction: the session ran out; the change goes back as it is")
                    _reset_to(repo_dir, checked)
                else:
                    if candidate.action is CandidateAction.PATCH:
                        _tidy(repo_dir, run_test)
        return candidate if candidate.failing_check else replace(candidate, failing_check=f"issue #{_request(task).number}")

    return author


# What trimming a change to the cap may take: a session that starts from a change made, not from the issue.
_TRIM_S = 30 * 60
# What a session that asks for a run of its trimmed change is told: the trim has time of its own, and none of the
# round's for a run to be made in.
_TRIM_NOT_RUN = (
    "Code makes no run of a change sent back for its size before your answer. Give your final answer, for the change "
    "as it is now, and code verifies it then."
)


def _trim_timeout(timeout: object, deadline: float) -> int:
    """The correction session's budget: within the round's, ``_TRIM_S``, and half of what is left before ``deadline``.

    The round's session may have used its whole budget, and verification
    still needs its reserve after the correction.
    """
    rounds = int(timeout) if isinstance(timeout, int) else _TRIM_S
    return max(_LEAST_S, min(rounds, _TRIM_S, int(deadline - time.monotonic()) // 2))



# In place of the case, where a review that is kept as a note wrote nothing for the pull request's readers: its
# reasoning is for the author and the next reviewer, and is not published.
_NO_NOTE = "the reviewer wrote nothing about it for maintainers."


def _counterexample_review(
    task: FixTask,
    run_test: TestFunc,
    stopping_at_crash: TestFunc,
    deadline: float,
    job: JobCommands,
    reviewer: Callable[..., Review] = find_counterexample,
) -> ReviewFunc:
    """A review that looks for a case the change still gets wrong, and proves it with a test.

    The reviewer may write that case as a test, which code runs with the
    change (in ``job``'s build, the one the checks left). A test that fails
    stays in the tree and sends the change back with its output; a server
    that crashes with the change in the tree is the change failing it, once
    the unchanged code has been seen not to crash (:func:`_reviewers_run`).
    A test that passes showed nothing wrong and is dropped, as are edits
    that are not a test. A case without a test that fails is a note in what
    the bot checked, in the words the reviewer wrote for the pull request's
    readers: its reasoning, which says what cases it examined and what it
    could not run, goes to the author and the next reviewer, and is not
    published.
    A rejection stands on the reviewer's word only for what no test shows, a
    weakened test or a symptom fixed in place of its cause, which it has to
    name in ``grounds`` (``REJECT_GROUNDS``); it then stands whether or not
    the reviewer also wrote a test. A rejection on any other grounds is a
    note like a case without a test, however the reviewer argues it.
    Each round's reviewer is a new session, shown the earlier rounds'
    verdicts: the author was sent back with them, and followed them.
    """
    verdicts: list[str] = []

    def review(
        candidate: FixCandidate, repo_dir: str, job_log: str, *, context: FixContext, timeout: int,
    ) -> tuple[bool, str]:
        context = replace(context, past_reviews="\n\n".join(verdicts))
        approved, reasoning, said = judge(candidate, repo_dir, job_log, context=context, timeout=timeout)
        verdicts.append(f"## Review {len(verdicts) + 1}: {'approved' if approved else 'sent back'}\n\n{reasoning}")
        return approved, said if approved else reasoning

    def judge(
        candidate: FixCandidate, repo_dir: str, job_log: str, *, context: FixContext, timeout: int,
    ) -> tuple[bool, str, str]:
        """The verdict, its reasoning for the author and the next reviewer, and what an approval is published with."""
        checked = tree_patch(repo_dir)
        before = _digests(repo_dir)
        context = replace(context, past_changes=_recent_changes(repo_dir, candidate.changed_paths))
        try:
            found = reviewer(task, candidate, repo_dir, job_log, context=context, timeout=timeout)
        except ModelUnavailable as exc:
            # The review changes nothing but its own test, and the change it judges has passed its checks.
            logger.warning("The review: %s; running it once more", exc)
            _reset_to(repo_dir, checked)
            time.sleep(API_ERROR_PAUSE_S)
            found = reviewer(task, candidate, repo_dir, job_log, context=context, timeout=timeout)
        after = _digests(repo_dir)
        wrote = sorted(path for path in {*before, *after} if before.get(path) != after.get(path))
        note = ""
        if wrote:
            tests = tuple(test for test in locate_unit_tests(repo_dir, found.tests) if test.name and test.file in wrote)
            plan = None
            if tests and all(is_test_path(path) for path in wrote):
                plan = plan_for(repo_dir, tests, scheduled=False, job=job)
            if plan is None:
                note = " The reviewer's edits were not a test that code could run, and were dropped."
            else:
                plan = to_the_end(replace(plan, single_run=True), repo_dir)
                result = _reviewers_run(plan, repo_dir, checked, wrote, run_test, stopping_at_crash, deadline)
                if _shows_failure(plan, result):
                    return False, (
                        f"A reviewer wrote a test for a case the change gets wrong, and it fails: {found.reasoning}\n\n"
                        "The test is in the working tree, in " + ", ".join(f"`{path}`" for path in wrote) + ". Make "
                        "the change handle that case. If the test itself expects the wrong behaviour, correct the "
                        "test and say why in `validation`.\n\nIts output:\n"
                        + (result.report if result.timed_out else result.output)
                    ), ""
                note = (
                    " The reviewer wrote a test for a case it expected the change to get wrong, and it passed."
                    if result.passed and plan.ran(result)
                    else " The reviewer's test did not finish in the time that was left, and was dropped."
                    if result.timed_out
                    else " The reviewer's test did not fail on its own assertion, and was dropped."
                )
            _reset_to(repo_dir, checked)
            logger.info("Counterexample review:%s", note)
        if found.verdict == "approve":
            return True, found.reasoning + note, (found.for_maintainers + note).strip()
        if found.verdict == "reject" and found.grounds in REJECT_GROUNDS:
            return False, found.reasoning + note, ""
        # A third round once sent a correct change back on style, by a reviewer that ran nothing.
        logger.info("Counterexample review: a %s with no test that fails, kept as a note", found.verdict)
        kept = "A reviewer named a case and no test that fails on the change, so it is a note: "
        return True, f"{kept}{found.reasoning}{note}", f"{kept}{found.for_maintainers or _NO_NOTE}{note}"

    return review


def _reviewers_run(
    plan: VerifyPlan,
    repo_dir: str,
    checked: str,
    wrote: list[str],
    run_test: TestFunc,
    stopping_at_crash: TestFunc,
    deadline: float,
) -> TestRun:
    """Run the reviewer's test once with the change; a crash is the change's, or ends the attempt.

    The reviewer's case is one nobody has tried, so a server that crashes on
    it with the change in the tree (``checked``) may be crashing the
    unchanged code too. The test is run once more with the change taken
    out and the reviewer's files (``wrote``) kept: a crash there, where the
    issue reports none, ends the attempt with nothing logged, as the test's
    first runs would (``stopping_at_crash``). None there pins the crash on
    the change, which is put back and run again, logged this time, so that
    its output goes back to the change's author. A first run that is stopped
    before it shows a failure says nothing of the change, whose own tests have
    passed. A crash whose test gives no result without the change ends the
    attempt too.
    """
    command = plan.command(1)
    try:
        return _run(stopping_at_crash, repo_dir, command, deadline, plan)
    except _OutOfTime:
        return TestRun(False, "", timed_out=True)
    except UnexpectedCrash:
        pass
    kept = {path: _contents(repo_dir, path) for path in wrote}
    _reset_to(repo_dir, "")
    _write_contents(repo_dir, kept)
    try:
        without = _run(stopping_at_crash, repo_dir, command, deadline)
        if not (plan.failed(without) or plan.ran(without)):
            raise UnexpectedCrash
    except _OutOfTime:
        raise UnexpectedCrash from None
    finally:
        _reset_to(repo_dir, checked)
        _write_contents(repo_dir, kept)
    crashed = "the server crashed with the change and not without it"
    logger.info("Counterexample review: %s", crashed)
    try:
        return _run(run_test, repo_dir, command, deadline, plan)
    except _OutOfTime:
        return TestRun(False, f"In this test {crashed}. No time was left to run it again for its output.", crashed=True)


def _contents(repo_dir: str, path: str) -> bytes | None:
    """``path``'s bytes in the working tree, or None where there is no such file."""
    file = Path(repo_dir, path)
    return file.read_bytes() if file.is_file() else None


def _write_contents(repo_dir: str, contents: dict[str, bytes | None]) -> None:
    """Put each path of ``contents`` back as it was: its bytes, or gone."""
    for path, data in contents.items():
        file = Path(repo_dir, path)
        if data is None:
            file.unlink(missing_ok=True)
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)


def _reset_to(repo_dir: str, patch: str) -> None:
    """Put the working tree back to the working commit with ``patch`` applied: the change, without a reviewer's edits."""
    restore(repo_dir)
    if patch:
        run_git(repo_dir, "apply", "--whitespace=nowarn", "-", input=patch)


def _digests(repo_dir: str) -> dict[str, str]:
    """Every changed file of the working tree, by content."""
    return {path: _digest(Path(repo_dir, path)) for path in worktree_changed_paths(repo_dir, strict=True)}


def _recent_changes(repo_dir: str, paths: tuple[str, ...]) -> str:
    """The last merged commits to the product files in ``paths``, with their diffs; "" when they cannot be read."""
    product = [path for path in paths if not is_test_path(path)]
    if not product:
        return ""
    try:
        log = git_output(
            repo_dir, "log", "-3", "--no-merges", "--no-ext-diff", "--no-textconv", "--format=## %h %s%n%n%b",
            "--patch", "HEAD", "--", *product,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return ""
    if len(log) > _TEST_OUTPUT_CHARS:
        log = log[:_TEST_OUTPUT_CHARS] + "\n[... truncated ...]"
    return f"# The last commits to the files this change touches\n\n{log}" if log.strip() else ""


def _changes(patch: str) -> list[tuple[str, str, str]]:
    """Each line ``patch`` adds or removes: its file, ``+`` or ``-``, and the line."""
    return [(path, line[0], line[1:]) for path, line in _hunk_lines(patch) if line[:1] in ("+", "-")]


def change_rejection(
    repo_dir: str,
    changed_paths: tuple[str, ...],
    patch: str,
    frozen_patch: str = "",
    frozen_tests: tuple[FailedTest, ...] = (),
    *,
    decision_approved: bool = False,
) -> str:
    """Why a labelled issue's change cannot be published as it is, or "".

    What a committer would send back before reading the change: CI
    configuration or vendored code, a file git shows no lines of, a new
    command (the project's own decision, unless it made it:
    ``decision_approved``, the issue's ``major-decision-approved`` label),
    the test that code saw fail rewritten, and more product source than one
    sitting reviews. The test is rewritten by removing a line that
    ``frozen_patch`` added, or by any change inside a test of
    ``frozen_tests``: a line added there can make it pass without the issue
    being fixed. The rest of its file is the change's to edit, as an older
    test of the behaviour may have to be. What a patch adds to a Tcl test is
    checked where the patch is built (``engine._checked_candidate``), a
    revision's as a revision's.
    """

    def named(paths: list[str]) -> str:
        return ", ".join(f"`{path}`" for path in paths)

    ci = [path for path in changed_paths if path.startswith(".github/")]
    if ci:
        return f"The change touches CI configuration ({named(ci)}), which a labelled issue's change never does."
    vendored = [path for path in changed_paths if path.startswith("deps/")]
    if vendored:
        return (
            f"The change touches vendored code ({named(vendored)}), which changes only by an update from the "
            "project it comes from. Say which project needs the fix instead."
        )
    commands = [
        path for path in changed_paths
        if fnmatch.fnmatch(path, "src/commands/*.json") and not _in_head(repo_dir, path)
    ]
    if commands and not decision_approved:
        return (
            f"The change adds a command ({named(commands)}). A new command is the project's to decide: refuse, "
            "and say what the issue needs."
        )
    # The checks below read the patch's lines, and so does a reviewer: a file git shows no lines of is neither's.
    attributes = [path for path in changed_paths if Path(path).name == ".gitattributes"]
    if attributes:
        return (
            f"The change touches {named(attributes)}, which decides whether git shows a file's lines. A labelled "
            "issue's change never does."
        )
    unreadable = _unreadable(patch)
    if unreadable:
        return unreadable
    lines = _changes(patch)
    # A lone brace or blank is in every test: only a line that says something identifies the frozen one.
    frozen = {(path, line.strip()) for path, sign, line in _changes(frozen_patch) if sign == "+" and len(line.strip()) > 3}
    rewritten = sorted(
        {path for path, sign, line in lines if sign == "-" and (path, line.strip()) in frozen}
        | {test.file for test in frozen_tests if _changes_test(repo_dir, changed_lines(patch), test)}
    )
    if rewritten:
        return (
            f"The change rewrites the test that code saw fail before it, in {named(rewritten)}. You may add tests "
            "to that file, and change its other tests. That test stays as it is."
        )
    return _too_large(patch)


def _unasked_documentation(
    repo_dir: str, changed_paths: tuple[str, ...], request: IssueRequest, feature: bool = False,
) -> str:
    """Why a labelled issue's change may not edit the documentation it edits, or "".

    Documentation changes where the change makes it wrong. A ``feature``
    changes behaviour, and the repository asks for its pages in the same pull
    request: they are the change's to edit. A bug's fix brings the code to
    what is documented, so which page is wrong is the issue's to say, by
    naming the file in its text or in a committer's comment on it. The fix
    otherwise leaves the pages as they are, however much more precise it
    could make them. A page the change adds is its own. A revision is not
    held to this: a committer's review may ask for a page
    (:func:`prepare_review`).
    """
    if feature:
        return ""
    asked = "\n".join((request.title, request.body, *request.comments))
    pages = [
        path for path in changed_paths
        if any(fnmatch.fnmatch(path, pattern) for pattern in DOC_PATTERNS)
        and Path(path).name not in asked and _in_head(repo_dir, path)
    ]
    if not pages:
        return ""
    return (
        "The change edits documentation the issue does not name (" + ", ".join(f"`{path}`" for path in pages) + "). "
        "A bug's fix brings the code to what is documented, and code cannot tell a page the fix makes wrong from "
        "one reworded to be more precise, which maintainers send back: leave it as it is, and say in `validation` "
        "what a person should correct in it, if anything."
    )


def _unreadable(patch: str) -> str:
    if any(line == "GIT binary patch" or line.startswith("Binary files ") for line in patch.splitlines()):
        return "The change adds or changes a binary file, which nobody can read in a diff. Make the change in text."
    return ""


def _product_lines(patch: str) -> int:
    return sum(1 for path, _sign, _line in _changes(patch) if not is_test_path(path))


def _line_limit(task: FixTask, repo_dir: str) -> int:
    """How much product source ``task``'s patch may change: beyond the change it had, for a conflicting pull request."""
    if not task.target.conflicting_head:
        return MAX_PRODUCT_LINES
    return MAX_PRODUCT_LINES + _product_lines(own_change(task, repo_dir))


def _too_large(patch: str, limit: int = MAX_PRODUCT_LINES) -> str:
    """Why ``patch`` changes more product source than one sitting reviews, with code's count of it, or ""."""
    product = _product_lines(patch)
    if product <= limit:
        return ""
    return (
        f"The change adds and removes {product} lines of product source, by code's count of its diff, and more than "
        f"{limit} is more than a reviewer reads in one sitting. Make the smallest change that makes the "
        "test pass, or refuse and say what a person should do."
    )


def _in_head(repo_dir: str, path: str) -> bool:
    try:
        git_output(repo_dir, "cat-file", "-e", f"HEAD:{path}")
    except subprocess.CalledProcessError:
        return False
    return True
