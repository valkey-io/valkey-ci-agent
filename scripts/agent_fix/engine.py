"""Prepare one fix.

Preparation runs in this order, every step on one checkout: a disposable
clone, or the checkout of the failed CI job the fix is prepared in, after
that job's own setup and build (``scripts/agent_fix/job.sh``):

1. **Find existing fixes**: search history for a merged change that names the
   failing test, changes its file, or references its issue
   (:mod:`scripts.agent_fix.prior_fixes`).
2. **Fix**: the CI job's log is the evidence of what fails. One agent
   session, told what step 1 found, the job log and the repository's test
   conventions, ports an existing fix or writes a patch.
3. **Verify and review**: the candidate (a port is cherry-picked into the
   checkout first) must build and pass the failing test, once and then
   looped, the way its CI job runs it (:mod:`scripts.agent_fix.verification`
   plans the command; when the test cannot run alone, its own block, then
   its whole file), and a separate read-only review must approve it: before
   the loops, where the review only reads.
   Otherwise the result goes back to the agent, up to ``MAX_ROUNDS`` times:
   to revise its patch, or, when the review rejects the diagnosis under it,
   to start again from the log on a clean tree. The loops it passed are
   then run without it, and the report says how many failed there. A patch
   that changes product source also needs a test that fails every run
   without that change.

On a backport branch, and for a failure no command here can run, a change
already merged upstream comes first: a port, or a patch that adapts one
(``FixContext.upstream_first``). Where none fixes the failure, a fix to the
test or the test harness is written on the branch, and reported as one the
default branch does not have; product source changes there only by a commit
merged upstream.

An issue a committer labelled has no failed job. Its evidence is made first,
a test that code sees fail, and steps 2 and 3 then run on that with more to
pass (:mod:`scripts.agent_fix.change`).
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Protocol, TypeVar

from scripts.agent_fix import upstream
from scripts.agent_fix.agent import (
    ANSWER_FIELDS,
    API_ERROR_PAUSE_S,
    WRONG_DIAGNOSIS,
    AgentTimeout,
    ModelUnavailable,
    WritingSession,
    review_candidate,
    review_threads_json,
    run_fix_agent,
    write_revision,
    writing_session,
)
from scripts.agent_fix.ci_history import render_ci_history
from scripts.agent_fix.models import (
    MAX_TESTS,
    CandidateAction,
    FailedTest,
    FixCandidate,
    FixContext,
    FixPolicy,
    FixTarget,
    FixTask,
    TargetKind,
    UpstreamRun,
)
from scripts.agent_fix.policy import target_capabilities
from scripts.agent_fix.prior_fixes import (
    FUNCTION_COMMITS,
    FunctionChange,
    failing_test_history,
    find_prior_fixes,
    function_changes,
    paths_in_log,
    pending_fixes,
    render_function_changes,
    render_prior_fixes,
    sibling_branch_changes,
    unported_changes,
    unported_index,
)
from scripts.agent_fix.push import PushFailed, PushRefused, check_port, cherry_pick_refusal
from scripts.agent_fix.verification import (
    ISOLATED_COPY_PATTERN,
    MAX_RUNTEST_TIMEOUT_S,
    JobCommands,
    TestRun,
    VerifyPlan,
    build_plan,
    default_commands,
    failure_report,
    loop_counts,
    plan_for,
    ran_tests,
    shows_crash,
    shows_failure_of,
    to_the_end,
    upstream_plan,
)
from scripts.common.git_clone import is_full_sha, shallow_clone_at_sha
from scripts.common.isolation import as_user, handed_to, isolated_user, kill_all
from scripts.common.logging_utils import log_group
from scripts.common.proc import (
    PROCESS_BASICS,
    EmptyPatch,
    build_approved_patch,
    default_branch_ref,
    filter_env,
    git_output,
    git_paths,
    is_ancestor,
    run_git,
    worktree_changed_paths,
)
from scripts.common.text_utils import strip_ansi
from scripts.common.valkey_ci import FAILURE_MARKERS, failed_instance_tests_in_log, failed_tests_in_log

logger = logging.getLogger(__name__)

# A candidate that fails its test or its review goes back to the agent with
# the result, this many times in all. A server fix sent back to cover every
# caller grows with each round, and has still been one fault short of approval
# after three; the budget below is what ends a fix that does not converge.
MAX_ROUNDS = 7
# Besides those, the times a patch goes back only for how it is written: a
# comment too long, a link in the summary; or for the copies of the
# fault that it leaves. Nothing was run or reviewed, so no round is spent.
MAX_REWORDINGS = 2
# The whole preparation, review included. It must end inside the model's AWS
# session (agent-fix-job.yml's role-duration-seconds), so rounds stop when the
# budget runs low.
PREPARE_BUDGET_S = 4 * 60 * 60 + 30 * 60
_MIN_ROUND_S = 8 * 60
# The least time anything is started with, a session, a command or a review: less is no time to do it in.
_LEAST_S = 60
# Of each round's time, what the agent may not use: the candidate's
# verification (looped tests, possibly under valgrind) and review come after it.
_VERIFY_RESERVE_S = 75 * 60
# The same for a fix that is reviewed but not run, what the loops of the tests a patch adds leave for a
# review that follows them, and what a review that comes first keeps of the time the loops would take from
# it. A review of a patch with its log and its results has taken more than a quarter of an hour.
_REVIEW_RESERVE_S = 30 * 60
# One agent session's share of the budget, so that a first round cannot use
# all of it: a candidate that fails its test still gets a second round.
_MAX_AGENT_ROUND_S = 2 * 60 * 60
# What the looped run of a verification may take. A slow test gets as many
# loops as fit (a 79s test cannot loop 40 times in the time kept back).
_LOOP_BUDGET_S = 45 * 60
# What the loops of all the tests a patch adds may take together. They come after the failing test's
# own loops, and are not what a fix is for: a little of the round, never its rest.
_ADDED_LOOPS_S = 10 * 60
_TEST_OUTPUT_CHARS = 40_000

# Where the bot's guide for each repository lives.
_GUIDES_DIR = Path(__file__).resolve().parent / "guides"
# The repository's own guidelines, given to the agent and the reviewer at the
# end of the bot's guide. With what its automated review is told to hold a
# pull request to (.github/instructions/), which asks for some things the
# other documents do not: a pull request is reviewed by it before a
# maintainer reads it. Not CONTRIBUTING.md, which is about process (the DCO,
# design documents, installing the formatter): nothing in it is a session's
# to do.
_REPO_DOCS = (
    "AGENTS.md",
    "DEVELOPMENT_GUIDE.md",
    "tests/README.md",
    "src/unit/README.md",
    ".github/instructions/core-engine.instructions.md",
    ".github/instructions/integration-tests.instructions.md",
    ".github/instructions/utils.instructions.md",
)

AgentFunc = Callable[..., FixCandidate]


class ReviewFunc(Protocol):
    """Whether a candidate is approved, and what the review says of it; with ``WRONG_DIAGNOSIS`` third when its
    diagnosis is what is rejected.

    Of a rejection, why, which goes back to the author. Of an approval, what
    the reviewer wrote for the pull request's readers, which is published.
    """

    def __call__(
        self, candidate: FixCandidate, repo_dir: str, job_log: str, *, context: FixContext, timeout: int,
    ) -> tuple[bool, str] | tuple[bool, str, str]: ...


TestFunc = Callable[[str, str, int], TestRun]
# What one run of the tree as it is shows, for the session that asked for it, made before the time given.
CheckFunc = Callable[[float], str]
# A caller's own rule for a candidate: its checkout, changed paths and patch (none for a port) to feedback, or "".
RejectFunc = Callable[[FixCandidate, str, tuple[str, ...], str], str]


def prepare_fix(
    task: FixTask,
    job_log: str,
    agent_func: AgentFunc = run_fix_agent,
    review_func: ReviewFunc | None = None,
    test_func: TestFunc | None = None,
    *,
    repo_dir: str = "",
    job: JobCommands | None = None,
    reject: RejectFunc | None = None,
) -> FixCandidate:
    """Build a patch or port candidate from the exact failed job and its log.

    A candidate for a branch the bot pushes to is verified and reviewed in a
    feedback loop (see the module docstring). A suggestion is reviewed but
    never run: it is for a PR whose code the bot does not execute. With
    ``repo_dir``, the fix is prepared in that checkout (the failed CI job's),
    built and tested with that ``job``'s commands; otherwise in a clone.
    ``reject`` is the caller's own rule for what a candidate may not be.
    """
    failure = task.failure
    if failure.job_id <= 0:
        return _refusal("The failed job has no valid job id.")

    if not job_log:
        return _refusal("The exact failed-job log is unavailable. No change was made.")

    with checkout(task, repo_dir) as (repo_dir, original_head):
        deadline = time.monotonic() + PREPARE_BUDGET_S
        runs_tests = task.target.kind is not TargetKind.SUGGEST
        run_test = test_func or run_test_command
        tests = locate_unit_tests(repo_dir, failed_tests(task, job_log))
        context, plan = _establish(
            task, repo_dir, tests, paths_in_log(repo_dir, job_log),
            runs_tests=runs_tests, job=job, job_log=job_log,
        )
        if runs_tests and not context.reviewed_only:
            refusal = _unverifiable_refusal(context, plan)
            if refusal is not None:
                return refusal
        return _fix_loop(
            task, repo_dir, original_head, job_log, context, plan,
            agent_func=agent_func, review=review_func or review_candidate,
            run_test=run_test if runs_tests else None, deadline=deadline, job=job, reject=reject, logged_tests=tests,
        )


# A fix for the default branch has to pass this many loops there, or every
# loop its test can run.
UPSTREAM_MIN_LOOPS = 10


def upstream_task(task: FixTask, sha: str) -> FixTask:
    """The task of making ``task``'s fix for ``task.target.upstream_branch``, at its commit ``sha``.

    It runs in that branch's own CI job, the one named like the failed job in
    the same workflow file at ``sha`` (``scripts/agent_fix/run.py`` ``plan_upstream``).
    The open pull requests into that branch that planning found go with it:
    the fix written there is the one a pull request is opened with.
    """
    branch, release = task.target.upstream_branch, task.failure.base_branch
    return replace(
        task,
        failure=replace(task.failure, base_branch=branch, head_sha=sha, workflow_sha="", description=(
            f"{task.failure.description} It failed on release branch `{release}`, where the fix below was made. "
            f"The working tree is the default branch, `{branch}`, which has the failing test: fix it here, "
            f"or refuse and show why this branch needs none."
        )),
        target=FixTarget(
            kind=TargetKind.DRAFT_PR, repo_full_name=task.target.repo_full_name,
            base_repo_full_name=task.target.base_repo_full_name, branch=f"{branch}-fix", expected_sha=sha,
        ),
        policy=FixPolicy.GENERAL,
    )


def prepare_upstream(
    task: FixTask,
    job_log: str,
    release: FixCandidate,
    agent_func: AgentFunc = run_fix_agent,
    review_func: ReviewFunc | None = None,
    test_func: TestFunc | None = None,
    *,
    sha: str,
    repo_dir: str = "",
    job: JobCommands | None = None,
) -> FixCandidate:
    """``release``, the release branch's fix for ``task``, made for ``task.target.upstream_branch`` at ``sha``.

    A sweep's failure in a test the default branch shares is fixed there
    once, and backported. ``repo_dir`` is the default branch's own CI job's
    checkout, after that job's setup and build, or, when that job cannot
    host a fix, a clone is made on the bot's runner. The agent writes the
    fix there with the release branch's as evidence, not as the change to
    make: that one was held to tests and to the release branch's helpers. It
    is checked and reviewed like any other, looped at least
    ``UPSTREAM_MIN_LOOPS`` times unless it is a draft
    (``FixCandidate.draft_why``), and is ``release.upstream``. When
    the agent shows from the default branch's code that it needs none
    (``FixCandidate.unaffected``), ``release`` is the release branch's own
    fix, and says why in its verification, unless the agent names as the
    reason a commit here that changed a function the release branch's
    diagnosis names (:func:`function_changes`): then the release branch
    needs that commit (``release.backport_commit``), and its pull request
    is the fix to backport. A ``release`` that is a refusal, because the fix
    is a product change the release branch cannot take
    (``FixCandidate.needs_upstream``), becomes a patch when one is made
    here, with no patch of the release branch's beside it, and stays the
    refusal it was when none is. A commit the agent names that is not one of
    those holds the fix, as any other refusal does:
    ``release.upstream_refusal`` says why and nothing is published. When
    the agent finds here that an open pull request it was shown already
    fixes the failure, ``release`` is the refusal a session makes for one
    (``FixCandidate.open_fix``): that pull request is the fix to backport.
    """
    branch = task.target.upstream_branch
    on_branch = upstream_task(task, sha)
    with checkout(on_branch, repo_dir) as (repo_dir, _head):
        deadline = time.monotonic() + PREPARE_BUDGET_S
        tests = locate_unit_tests(repo_dir, failed_tests(task, job_log)) or release.failing_tests
        refs = (task.failure.head_sha, f"origin/{task.failure.base_branch}")
        changes = function_changes(
            repo_dir, refs, "\n".join(filter(None, (release.root_cause, release.reasoning, release.needs_upstream))),
        )
        # Then by the functions the session was asked for: a diagnosis of a test names them only by chance.
        # After what the diagnosis found, so that those commits are shown as they were before.
        seen = {change.sha for change in changes}
        asked = function_changes(repo_dir, refs, release.server_functions, listed=True) if len(changes) < FUNCTION_COMMITS else ()
        changes = (*changes, *(change for change in asked if change.sha not in seen))[:FUNCTION_COMMITS]
        made = _made_upstream(
            on_branch, task.failure.base_branch, repo_dir, release, tests, job_log,
            agent_func=agent_func, review=review_func or review_candidate, run_test=test_func or run_test_command,
            deadline=deadline, job=job, changes=changes,
        )
    if made.agent_refused and made.open_fix:
        # As when the release branch's session finds it: no second pull request is opened for one defect.
        return replace(release, action=CandidateAction.REFUSE, open_fix=made.open_fix)
    needs_none = made.agent_refused and made.unaffected and not made.undiagnosed
    # The release branch could take no fix of its own: what the default branch gets is the only one.
    refused = release.action is CandidateAction.REFUSE
    backport = _named_change(made.unaffected_since, changes) if needs_none and made.unaffected_since else None
    if backport is not None:
        return replace(release, backport_commit=backport.sha, upstream_refusal=(
            f"`{branch}` does not have the failure since `{backport.sha[:12]}` {backport.subject}, which "
            f"`{task.failure.base_branch}` lacks: backport it{'' if refused else ' in place of this fix'}. {made.unaffected}"
        ))
    if refused and (made.action is not CandidateAction.PATCH or made.not_run):
        why = "the one written could not be run there." if made.action is CandidateAction.PATCH else made.unaffected or made.summary
        return replace(release, summary=" ".join(filter(None, (release.summary, f"No fix was made on `{branch}` either: {why}"))))
    if needs_none and made.unaffected_since:
        # A commit code cannot find is no reason it can check, nor one to name for a backport: a person decides.
        return replace(release, upstream_refusal=(
            f"The agent gave `{made.unaffected_since}` as why `{branch}` does not have the failure, but that is "
            f"not one of the changes found to the functions the diagnosis names, so this fix waits. {made.unaffected}"
        ))
    if needs_none:
        # The agent showed that the default branch needs no fix: the release
        # branch's is its own. Not knowing, or a diagnosis the review turned
        # down, is not that.
        return replace(release, verification="\n".join(filter(None, (
            release.verification,
            f"On `{branch}`, which has the failing test, the agent found that it needs no fix: {made.unaffected}",
        ))))
    if made.action is not CandidateAction.PATCH or made.not_run:
        # Unaffected or not, the release branch's own fix waits: a person decides.
        return replace(release, upstream_refusal=(
            f"`{branch}` has the failing test, but no fix for it could be made there. {made.summary}"
        ))
    if refused:
        # A patch now, and the default branch's: the release branch gets it by backport.
        release = replace(release, action=CandidateAction.PATCH, agent_refused=False, needs_upstream="")
    return replace(release, upstream=UpstreamRun(
        sha=sha, tests=tests, verification=made.verification, patch=made.patch, changed_paths=made.changed_paths,
        title=made.title or release.title, summary=made.summary, root_cause=made.root_cause,
        reasoning=made.reasoning, validation=made.validation, draft_why=made.draft_why,
    ))


def _made_upstream(
    task: FixTask,
    release_branch: str,
    repo_dir: str,
    candidate: FixCandidate,
    tests: tuple[FailedTest, ...],
    job_log: str,
    *,
    agent_func: AgentFunc,
    review: ReviewFunc,
    run_test: TestFunc,
    deadline: float,
    job: JobCommands | None,
    changes: tuple[FunctionChange, ...],
) -> FixCandidate:
    """The agent's fix for ``task``, the default branch's, shown ``candidate``, the release branch's, and ``changes``."""
    sha = task.failure.head_sha
    context, plan = _establish(
        task, repo_dir, tests, paths_in_log(repo_dir, job_log), runs_tests=True, job=job, job_log=job_log,
    )
    refusal = _unverifiable_refusal(context, plan)
    if refusal is not None:
        return refusal
    shown = "\n\n".join(part for part in (
        f"The fix made on `{release_branch}`, which passed its tests there, and no more than that: {candidate.draft_why}"
        if candidate.draft_why else f"The fix made on `{release_branch}`, which passed there:",
        f"Root cause: {candidate.root_cause}" if candidate.root_cause else "",
        f"The fix: {candidate.reasoning}" if candidate.reasoning else "",
        f"```diff\n{candidate.patch}\n```",
    ) if part) if candidate.action is CandidateAction.PATCH else "\n\n".join(part for part in (
        f"No fix was made on `{release_branch}`: it has to change product source, which a release branch takes only "
        "from a commit merged here. What its author found:",
        f"Root cause: {candidate.root_cause}" if candidate.root_cause else "",
        candidate.summary,
        f"What it needs here: {candidate.needs_upstream}",
    ) if part)
    return _fix_loop(
        task, repo_dir, sha, job_log,
        replace(context, release_fix=shown, function_changes=render_function_changes(changes)), plan,
        agent_func=agent_func, review=review, run_test=run_test, deadline=deadline, job=job,
        min_loops=UPSTREAM_MIN_LOOPS, logged_tests=tests,
    )


# The shortest hash that names one of the commits.
_MIN_HASH_CHARS = 7


def _named_change(named: str, changes: tuple[FunctionChange, ...]) -> FunctionChange | None:
    """The one of ``changes`` whose hash ``named`` is, or starts, or None."""
    named = named.strip().lower()
    if len(named) < _MIN_HASH_CHARS:
        return None
    return next((change for change in changes if change.sha.startswith(named)), None)


# A revision is made on the bot's own runner: no failed job names its commands.
_REVISION_JOB = default_commands(scheduled=False)


def prepare_revision(
    task: FixTask,
    agent_func: AgentFunc = write_revision,
    review_func: ReviewFunc | None = None,
    test_func: TestFunc | None = None,
    *,
    repo_dir: str = "",
) -> FixCandidate:
    """The bot's own pull request, revised for the review comments in ``task.revision``."""
    with checkout(task, repo_dir) as (repo_dir, original_head):
        return revise(
            task, repo_dir, original_head, time.monotonic() + PREPARE_BUDGET_S,
            agent_func=agent_func, review_func=review_func, run_test=test_func or run_test_command,
        )


def revise(
    task: FixTask,
    repo_dir: str,
    original_head: str,
    deadline: float,
    *,
    agent_func: AgentFunc,
    review_func: ReviewFunc | None,
    run_test: TestFunc,
    reject: RejectFunc | None = None,
    also: Callable[[FixCandidate, list[str]], str] | None = None,
) -> FixCandidate:
    """The checked-out pull request, revised for the review threads in ``task.revision``.

    The working commit is the pull request's head, which already holds the
    fix. The agent makes what the reviewers ask for on top of it, and answers
    each thread. The revision has to build and pass the tests the pull
    request changes or adds, looped, and a separate review, like any fix.
    Where it has none that can be run, the tests it was made for stand in. A
    pull request with no test the bot can run is not revised: a change that
    was not run is never pushed. ``reject`` and ``also`` are the caller's own
    rules for the revision (:func:`_fix_loop`).

    A pull request that conflicts with its base branch is revised on that
    branch's tip, with its change merged into the working tree
    (:func:`checkout`): the agent resolves what git could not merge, and the
    patch is then the pull request's whole change.

    When the review shows that the pull request is not needed, or that its
    approach is wrong, the agent gives it up (``FixCandidate.withdrawn``):
    nothing is changed, and the report says what should happen in its place.

    A review may ask for a test to be renamed, replaced or taken out. Each
    round is checked by the tests the pull request has with that round's
    patch on, not the ones it had before.
    """
    revision = task.revision
    if revision is None:
        raise ValueError("only a task with review comments is a revision")
    base = branch_point(repo_dir)
    diff = own_change(task, repo_dir)
    conflicting = task.target.conflicting_head
    conflicts = _merged(repo_dir, conflicting)[1] if conflicting else None
    own = _pull_request_tests(repo_dir, base)
    if conflicting:
        # A marker that stands inside a Tcl test of the base branch's makes it look changed.
        own = tuple(
            test for test in own
            if not test.file.endswith(".tcl") or test.name in _file_at(repo_dir, conflicting, test.file)
        ) or own  # the base branch may have renamed the test, or its file
    tests = own[:MAX_TESTS]
    plan = plan_for(repo_dir, tests, scheduled=False, job=_REVISION_JOB) if tests else None
    what = "changes"
    replan: Callable[[], VerifyPlan | None] | None = None
    if plan is not None:
        def replan() -> VerifyPlan | None:
            now = round_tests(repo_dir, own, _pull_request_tests(repo_dir, base))
            if now == tests:
                return plan
            return plan_for(repo_dir, now, scheduled=False, job=_REVISION_JOB) if now else None
    if plan is None:
        # A fix that changes only the server, or the test harness, has no test of its own that can be run: the
        # tests it was made for stand in, a detector issue's or the one its branch is named for.
        made_for = locate_unit_tests(
            repo_dir, task.failure.failed_tests or upstream.fixed_tests(task.target.branch, checkout_tests(repo_dir)),
        )
        if made_for:
            plan, what = plan_for(repo_dir, made_for[:MAX_TESTS], scheduled=False, job=_REVISION_JOB), "fixes"
    if plan is None:
        # A change that was not run is never pushed, but a reviewer is still answered.
        checked = _UNCHECKED_REVISION
    else:
        _ignore_generated_copies(repo_dir)
        loops = plan.loops
        logger.info("Verification plan: %s", plan.command(loops))
        checked = " ".join([
            f"Code checks your change with `{plan.command(loops)}`: the build must pass and the tests this "
            f"pull request {what} must run and pass, once and then looped (up to {loops} loop(s), fewer "
            "when one loop is slow).",
            *plan.notes,
        ])
    context = FixContext(
        revision_diff=_capped_diff(diff),
        revision_threads=review_threads_json(revision),
        conflicts=conflicts,
        base_changes=_since_branching(repo_dir, own_range(task, repo_dir)[0], conflicts) if conflicts else "",
        verification=checked,
        verified_by_code=plan is not None,
        guide=full_guide(task, repo_dir),
    )
    candidate = _fix_loop(
        task, repo_dir, original_head, "", context, plan,
        agent_func=agent_func, review=review_func or review_candidate,
        run_test=run_test if plan else None, deadline=deadline, job=_REVISION_JOB,
        reject=reject if plan else _no_change, also=also if plan else None, replan=replan,
    )
    # Only a thread the agent was shown is answered, and only a patch addresses one.
    shown = {thread.node_id for thread in revision.threads}
    patched = candidate.action is CandidateAction.PATCH
    return replace(candidate, replies=tuple(
        replace(reply, addressed=reply.addressed and patched) for reply in candidate.replies if reply.node_id in shown
    ))


# For a pull request with no test code can run: it changes none, and none it was made for is found.
_UNCHECKED_REVISION = (
    "No command here can run a test this pull request changes, so no change to it can be checked and none is "
    "pushed: choose `refuse`, or `withdraw` when the pull request should not merge. Answer every thread all the "
    "same: a question with its answer, and a request with the change you would make, saying that a maintainer "
    "has to make it."
)


def own_range(task: FixTask, repo_dir: str) -> tuple[str, str]:
    """The two commits between which the pull request made its change, as its head has it.

    From the branch point, not the base branch's tip: its commits since are not the pull request's change.
    """
    head = task.target.conflicting_head or "HEAD"
    return git_output(repo_dir, "merge-base", branch_point(repo_dir), head).strip(), head


def own_change(task: FixTask, repo_dir: str) -> str:
    """The diff of the pull request's change, as its head has it."""
    return git_output(repo_dir, "diff", "--no-ext-diff", "--no-textconv", *own_range(task, repo_dir))


def _since_branching(repo_dir: str, start: str, paths: tuple[str, ...]) -> str:
    """The working commit's commits to ``paths`` since ``start``, each with its diff, also from before a file was moved."""
    return _capped_diff("".join(
        git_output(
            repo_dir, "log", "--follow", "--no-merges", "--patch", "--no-ext-diff", "--no-textconv", "--format=%h %s",
            f"{start}..HEAD", "--", path,
        ) for path in paths
    ))


def _file_at(repo_dir: str, commit: str, path: str) -> str:
    """``path`` as ``commit`` has it, or "" when it has no such file."""
    try:
        return git_output(repo_dir, "show", f"{commit}:{path}")
    except subprocess.CalledProcessError:
        return ""


def pull_request_paths(repo_dir: str, base: str) -> tuple[str, ...]:
    """The files in which the working tree differs from ``base``: not one that a revision put back."""
    return (
        *git_paths(repo_dir, "diff", "--no-renames", "--name-only", "-z", base),
        *git_paths(repo_dir, "ls-files", "--others", "--exclude-standard", "-z"),
    )


def pull_request_change(repo_dir: str, base: str) -> str:
    """The pull request's whole change from ``base`` as the tree holds it, a revision's patch on it included."""
    try:
        return build_approved_patch(repo_dir, pull_request_paths(repo_dir, base), strict=True, base=base)
    except EmptyPatch:
        return ""


def _pull_request_tests(repo_dir: str, base: str) -> tuple[FailedTest, ...]:
    """Every test the pull request changes or adds, as the tree holds them."""
    change = pull_request_change(repo_dir, base)
    return locate_unit_tests(repo_dir, tuple(dict.fromkeys((
        *changed_tests(repo_dir, change, limit=None), *added_tests(change, limit=None),
    ))))


def _only_a_comment(line: str, path: str) -> bool:
    """Whether ``line`` of the test file ``path`` is blank or a comment, and nothing a test runs.

    ``#`` opens a comment in Tcl and a directive in C++. A line that ends in
    a backslash takes the next one with it, so it is not judged alone.
    """
    text = line.strip()
    return not text or (not text.endswith("\\") and text.startswith("#" if path.endswith(".tcl") else "//"))


def round_tests(repo_dir: str, before: tuple[FailedTest, ...], now: tuple[FailedTest, ...]) -> tuple[FailedTest, ...]:
    """The tests a revision's round is checked by: ``before``, the pull request's own, while the tree has them, then ``now``.

    A round that also changes other tests, or takes its own change to a test
    back, still runs the tests the pull request had. Only one the round
    renamed or took out is left, and then a test the round wrote or changed
    takes its place: not the test after it, which a deletion marks as changed
    too, nor its file run whole, neither of which showed the failure. None
    is left when there is no such test.
    """
    kept = tuple(test for test in before if _in_tree(repo_dir, test))
    if any(not test.whole_file for test in before if test not in kept):
        now = tuple(test for test in now if test in kept or test.whole_file or _changed_since_head(repo_dir, test))
        if all(test.whole_file for test in (*kept, *now)):
            return ()
    return tuple(dict.fromkeys((*kept, *now)))[:MAX_TESTS]


def _changed_since_head(repo_dir: str, test: FailedTest) -> bool:
    """Whether the working tree's own block of ``test`` is not the one the checked-out commit has, if it has one.

    By its code: a test given only a comment, or a blank line, is the test it was.
    """
    def blocks(source: list[str]) -> list[list[str]]:
        return [
            [line.strip() for line in source[start - 1:end] if not _only_a_comment(line, test.file)]
            for start, end in named_blocks(source, test.name)
        ]

    try:
        committed = git_output(repo_dir, "show", f"HEAD:{test.file}")
    except subprocess.CalledProcessError:
        return True
    tree = Path(repo_dir, test.file).read_text(encoding="utf-8", errors="replace")
    return blocks(tree.splitlines()) != blocks(committed.splitlines())


def _in_tree(repo_dir: str, test: FailedTest) -> bool:
    """Whether the working tree still has ``test``: its file, and a test of that exact name in it."""
    path = Path(repo_dir, test.file)
    if not _inside_checkout(repo_dir, path) or not path.is_file():
        return False
    if not test.name:
        return True
    text = path.read_text(encoding="utf-8", errors="replace")
    if test.is_unit_test and "." in test.name:
        suite, _, case = test.name.partition(".")
        return re.search(rf"\bTEST(?:_F)?\(\s*{re.escape(suite)}\s*,\s*{re.escape(case)}\s*\)", text) is not None
    name = re.escape(test.name)
    return re.search(rf'\btest\s+(?:"{name}"|\{{{name}\}})', text) is not None


# For a revision whose patch leaves its pull request no test that can be run.
NO_TEST_LEFT = (
    "With your patch the pull request has no test that code can run, so it could not be checked. A revision keeps "
    "a test of what the pull request fixes. The one exception is a pull request that changes product source, when "
    "a thread on each test file you change asks for its tests to go: then mark that thread addressed, change "
    "nothing but those files, and leave each in place. When a committer's answer leaves no fix to make, choose "
    "`withdraw`."
)
_TESTS_TAKEN_OUT = (
    "The patch takes the pull request's tests out and changes nothing else: its product change is the code those "
    "tests passed with. Check that the thread the author marked as addressed asks for them to go."
)


def _without_its_tests(
    task: FixTask, candidate: FixCandidate, repo_dir: str, run_test: TestFunc | None, deadline: float, checks: list[str],
) -> str:
    """For a revision whose patch leaves its pull request no test to run: "" when a reviewer may have asked for that.

    A reviewer may find the tests unwanted, and the fix is then the product
    change alone. Code cannot read a comment, so it holds the patch to what
    it can see, and the review to the rest. The pull request changes product
    source, or its tests are its fix. The patch changes test files only, so
    nothing the tests passed with has changed. Each is a file with a thread
    that holds a comment the bot takes requests from, and that the author
    says the patch addresses. And each still runs, whole.
    """
    paths = candidate.changed_paths
    addressed = {reply.node_id for reply in candidate.replies if reply.addressed}
    asked = {
        thread.path for thread in (task.revision.threads if task.revision else ())
        if thread.node_id in addressed and any(comment.authorized for comment in thread.comments)
    }
    product = any(
        not is_test_path(path)
        for path in git_paths(repo_dir, "diff", "--no-renames", "--name-only", "-z", branch_point(repo_dir), "HEAD")
    )
    if not (product and paths and all(is_test_path(path) for path in paths) and asked.issuperset(paths)):
        return NO_TEST_LEFT
    files = tuple(FailedTest("", path) for path in paths if Path(repo_dir, path).is_file())
    plan = plan_for(repo_dir, files, scheduled=False, job=_REVISION_JOB) if len(files) == len(paths) else None
    if plan is None or run_test is None:
        return NO_TEST_LEFT
    ran = _run(run_test, repo_dir, plan.command(1), deadline)
    if not ran.passed:
        return f"With your patch, `{plan.quoted(1)}` does not pass.\n\n{ran.output}"
    checks.extend((f"With the patch, `{plan.quoted(1)}` passed.", _TESTS_TAKEN_OUT))
    return ""


def _no_change(candidate: FixCandidate, *_: object) -> str:
    """A patch to a pull request nothing here can check goes back to the agent."""
    return _UNCHECKED_REVISION if candidate.action is CandidateAction.PATCH else ""


# The most of the pull request's own diff the agent is given, as every other field has its cap.
_REVISION_DIFF_CHARS = 120_000


def _capped_diff(diff: str) -> str:
    """``diff`` cut to ``_REVISION_DIFF_CHARS``, saying so and where the whole is: the checkout has it."""
    if len(diff) <= _REVISION_DIFF_CHARS:
        return diff
    return (
        diff[:_REVISION_DIFF_CHARS].rsplit("\n", 1)[0]
        + f"\n\n[cut here: {len(diff) - _REVISION_DIFF_CHARS:,} more characters; the files in the checkout hold the "
        "whole change]\n"
    )


def changed_tests(repo_dir: str, patch: str, *, limit: int | None = MAX_TESTS) -> tuple[FailedTest, ...]:
    """The Tcl tests under ``tests/`` whose own blocks ``patch`` changes, as the checkout names them.

    A change none of a file's named tests holds, in a test whose name is built
    at run time or in the file's own setup, is run with the whole file.
    """
    changed = changed_lines(patch)
    tests: list[FailedTest] = []
    for path in changed:
        if not (path.startswith("tests/") and path.endswith(".tcl")):
            continue
        try:
            source = Path(repo_dir, path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        named = [test for test in _literal_tests(source, path) if _changes_test(repo_dir, changed, test)]
        tests += named or [FailedTest("", path)]
    return tuple(dict.fromkeys(tests))[:limit]


def _literal_tests(source: Iterable[str], file: str) -> Iterator[FailedTest]:
    """Each test that ``source``, the lines of the Tcl file ``file``, gives a literal name."""
    for line in source:
        match = _ADDED_TEST_RE.match(f"+{line}")
        if match:
            yield FailedTest(match.group(1) or match.group(2), file)


def checkout_tests(repo_dir: str) -> Iterator[FailedTest]:
    """Every test the checkout names: each Tcl test file under ``tests/``, whole and by each test in it with a
    literal name, and each C unit test under ``src/unit/``, by its file's path and by its base name as a log has it."""
    for path in sorted(Path(repo_dir, "tests").rglob("*.tcl")):
        file = path.relative_to(repo_dir).as_posix()
        yield FailedTest("", file)
        yield from _literal_tests(path.read_text(encoding="utf-8", errors="replace").splitlines(), file)
    for path in sorted(Path(repo_dir, "src", "unit").rglob("*.cpp")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _ADDED_UNIT_TEST_RE.match(f"+{line}")
            if match:
                name = f"{match.group(1)}.{match.group(2)}"
                yield FailedTest(name, path.relative_to(repo_dir).as_posix())
                yield FailedTest(name, path.name)


def _unverifiable_refusal(context: FixContext, plan: VerifyPlan | None) -> FixCandidate | None:
    """Refuse when no command can run the failing test, where a fix may not be published on review alone."""
    if plan is not None:
        return None
    return _refusal(
        "No command here can run the failing check, so a fix could not be checked. "
        "No change was made.",
        verification="\n".join(_established_checks(context)),
    )


def _log_failed_output(output: str) -> None:
    # The only record of why a command failed, once the run is over.
    with log_group("Failed test command output"):
        logger.info("%s", output)


_T = TypeVar("_T")


def _retried(
    session: Callable[[str, int], _T], repo_dir: str, feedback: str, timeout: Callable[[], int], label: str,
    afresh: Callable[[], None] | None = None,
) -> _T:
    """Run ``session`` with ``feedback``; when it ends on a model API error, once more.

    The session judged nothing, and may have died mid-edit: the second one
    runs on the tree the first was given, which ``feedback`` tells it of,
    ``afresh`` when a conversation was being kept for it.
    """
    given = tree_patch(repo_dir)
    try:
        return session(feedback, timeout())
    except ModelUnavailable as exc:
        logger.warning("%s: %s; running the session once more", label, exc)
        _hold(repo_dir, given)
        if afresh is not None:
            afresh()
        time.sleep(API_ERROR_PAUSE_S)
        return session(feedback, timeout())


_COMMITTED = "The agent created a commit. Fix agents may edit files but may not commit or push."


def _hunk_lines(patch: str) -> Iterator[tuple[str, str]]:
    """Each line of ``patch``'s hunks, the ``@@`` lines too, with its file.

    A file is named by its header alone, the lines before its first hunk: a
    line of content can start with ``++ b/`` and read as ``+++ b/`` in the
    patch, and what follows it is still that file's.
    """
    path, in_hunk = "", False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            path, in_hunk = "", False
        elif not in_hunk and line.startswith(("+++ b/", "--- a/")):
            path = line[6:]
        elif path:
            in_hunk = in_hunk or line.startswith("@@")
            if in_hunk or not line.startswith(("+++ ", "--- ")):
                yield path, line


@contextmanager
def checkout(task: FixTask, repo_dir: str = "") -> Iterator[tuple[str, str]]:
    """The checkout at the commit the candidate is prepared on: (path, HEAD).

    ``repo_dir`` is an existing one (the failed CI job's); otherwise a
    disposable clone is made. For a pull request that conflicts, the commit
    is its base branch's tip and the working tree holds its change merged in.
    """
    failure = task.failure
    checkout_sha = task.target.expected_sha or failure.head_sha
    if repo_dir:
        head = git_output(repo_dir, "rev-parse", "HEAD").strip()
        if head.lower() != checkout_sha.lower():
            raise RuntimeError(f"the job checked out {head[:12]} instead of {checkout_sha[:12]}")
        _keep_existing(repo_dir)
        yield repo_dir, head
        return
    with tempfile.TemporaryDirectory(prefix="agent-fix-") as workdir:
        # Traversable but not listable, so the isolated account can reach the
        # checkout inside it (see scripts/common/isolation.py).
        os.chmod(workdir, 0o711)
        clone = Path(workdir) / "repo"
        if not shallow_clone_at_sha(failure.repo_full_name, clone, checkout_sha, pull_number=failure.pr_number):
            raise RuntimeError(f"could not clone {failure.repo_full_name} at {checkout_sha[:12]}")
        original_head = git_output(str(clone), "rev-parse", "HEAD").strip()
        if original_head.lower() != checkout_sha.lower():
            raise RuntimeError(f"clone resolved {original_head[:12]} instead of {checkout_sha[:12]}")
        if task.target.conflicting_head:
            _merge_in(str(clone), task.target.conflicting_head)
        yield str(clone), original_head


def _merged(repo_dir: str, head: str) -> tuple[str, tuple[str, ...]]:
    """The tree of ``head`` merged into the working commit, its conflicts marked in the files, and those files."""
    args = ("merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", "HEAD", head)
    try:
        listed = git_output(repo_dir, *args)
    except subprocess.CalledProcessError as exc:
        # 1 says there are conflicts; anything else, that there is no merge.
        if exc.returncode != 1:
            raise
        listed = str(exc.stdout)
    tree, *paths = (part for part in listed.split("\0") if part)
    return tree, tuple(paths)


def _merge_in(repo_dir: str, head: str) -> None:
    """Put the change of ``head`` into the working tree. The working commit and the index stay as they are."""
    tree, _conflicts = _merged(repo_dir, head)
    run_git(repo_dir, "restore", f"--source={tree}", "--worktree", "--", ".")
    merged = git_paths(repo_dir, "diff", "--no-renames", "--name-only", "-z", "HEAD", tree)
    ignored = sorted(set(merged) - set(worktree_changed_paths(repo_dir, strict=True)))
    if ignored:
        # The patch is read from the tree without what the repository ignores: pushed, it would delete them.
        raise RuntimeError(f"the pull request adds files that the repository ignores: {', '.join(ignored)}")


# What a job's checkout held before the agent started: its ignored files
# (build output, generated test certificates) by content hash. Kept in .git,
# which the agent's account never owns.
_KEPT_FILES = "agent-fix-kept.json"


def _keep_existing(repo_dir: str) -> None:
    """Treat what the job's setup left in ``repo_dir`` as the job's, not the fix's.

    Untracked files (a dependency checked out into the tree) are ignored from
    now on, so they are not part of the patch; the ignored files are recorded,
    so verification removes only what changed after the job's setup.
    """
    untracked = git_paths(repo_dir, "ls-files", "--others", "--exclude-standard", "--directory", "-z")
    if untracked:
        exclude = Path(repo_dir, ".git", "info", "exclude")
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a", encoding="utf-8", errors="surrogateescape") as out:
            out.write("".join("/" + _glob_escaped(path) + "\n" for path in untracked))
    kept = {path: _digest(Path(repo_dir, path)) for path in _ignored_files(repo_dir)}
    Path(repo_dir, ".git", _KEPT_FILES).write_text(json.dumps(kept), encoding="utf-8", errors="surrogateescape")


def _glob_escaped(path: str) -> str:
    return "".join("\\" + char if char in "*?[\\!#" else char for char in path)


def _ignored_files(repo_dir: str) -> tuple[str, ...]:
    """The ignored files in ``repo_dir``, never a directory.

    A job's setup may leave a whole directory the fix then ignores (a
    dependency checked out into the tree, as daily.yml's libbacktrace is);
    git names the directory itself, which has no content to hash or remove.
    """
    return tuple(
        path for path in git_paths(repo_dir, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
        if not path.endswith("/") and not Path(repo_dir, path).is_dir()
    )


def _digest(path: Path) -> str:
    """The content of ``path`` as a hash; "" for one that cannot be read as a file."""
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if path.is_dir():
        return ""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    except PermissionError:
        return ""
    return digest.hexdigest()


def failed_tests(task: FixTask, job_log: str) -> tuple[FailedTest, ...]:
    """The tests to search fixes for and verify: the front door's, then the log's.

    A detector issue is about its own test; other tests the same job failed
    have issues of their own, and a fix for this one must not wait on them.
    """
    tests = list(task.failure.failed_tests)
    if not (tests and task.failure.issue_number):
        tests += [
            test for test in (FailedTest.from_report(name, file) for name, file in failed_tests_in_log(job_log))
            if test not in tests
        ]
    if not tests:
        # A sentinel or legacy-cluster test names no file and no command here
        # runs it, but its name still finds the upstream change that fixes it.
        tests = [FailedTest(name, "") for name in failed_instance_tests_in_log(job_log)]
    # A log or issue names the file; one named with ".." would leave the checkout.
    return tuple(test for test in tests if ".." not in Path(test.file).parts)[:MAX_TESTS]


def locate_unit_tests(repo_dir: str, tests: tuple[FailedTest, ...]) -> tuple[FailedTest, ...]:
    """``tests`` with each C unit test's file as its path in the checkout.

    A log or issue names the file by base name alone (``test_crc64.cpp``);
    the search for an existing fix and the agent need ``src/unit/test_crc64.cpp``.
    """
    src = Path(repo_dir, "src")
    located = []
    for test in tests:
        if test.is_unit_test and "/" not in test.file and src.is_dir():
            found = sorted(path for path in src.rglob(test.file) if path.is_file())
            if found:
                test = FailedTest(test.name, found[0].relative_to(repo_dir).as_posix())
        located.append(test)
    return tuple(located)


def _establish(
    task: FixTask,
    repo_dir: str,
    tests: tuple[FailedTest, ...],
    paths: tuple[str, ...],
    *,
    runs_tests: bool,
    job: JobCommands | None = None,
    job_log: str = "",
) -> tuple[FixContext, VerifyPlan | None]:
    """What the agent is told before it starts, and how code will check its patch.

    The CI job's log shows the failure; the plan is the command that
    verifies a candidate. What the history search found, and the
    repository's test guide, go to the agent too.
    """
    plan = None
    upstream_first = only_built = False
    described = ""
    if runs_tests:
        plan = plan_for(repo_dir, tests, scheduled=task.failure.scheduled, job=job)
        if plan is None and not tests and job is not None and job.failed_step:
            # The job failed in its setup (its build, a check after it): that step is the failure.
            plan = build_plan(job)
            # A backport that broke its own build is repaired by hand, beside it, and reviewed with it. The
            # branch's scheduled run is of what is merged: there the branch takes its product changes from
            # upstream, as for any other failure of it.
            upstream_first = task.policy is FixPolicy.BACKPORT and task.failure.scheduled
        elif plan is None and _can_port(task, repo_dir):
            # A sanitizer or valgrind report, a sentinel or legacy-cluster
            # test, a lint: nothing here runs it, but the default branch may
            # already hold its fix, which the pull request's own CI checks.
            plan = upstream_plan(job)
            upstream_first = only_built = True
        elif plan is not None and task.policy is FixPolicy.BACKPORT:
            # A release branch takes the upstream change where there is one.
            upstream_first = True
    # A job that failed outside any test the bot can run (a validator, an
    # exception between tests), with nothing upstream to port: the fixes
    # people write for these are small and read from the log, so one is
    # proposed, reviewed, and published as not run. Not on a backport
    # branch: its unrunnable failures take the plan above, which builds.
    reviewed_only = runs_tests and plan is None and task.policy is FixPolicy.GENERAL
    if reviewed_only:
        described = _NOT_RUN
    if plan is not None:
        _ignore_generated_copies(repo_dir)
        loops = plan.loops
        logger.info("Verification plan: %s", plan.command(loops))
        described = " ".join([
            f"Code checks your change with `{plan.command(loops)}`: it must pass." if plan.build_only else
            f"Code checks your change with `{plan.command(loops)}`: the build must pass and the failing test "
            f"must run and pass, once and then looped (up to {loops} loop(s), fewer when one loop is slow).",
            *plan.notes,
            *([_PRODUCT_NEEDS_TEST] if task.policy is FixPolicy.GENERAL and not plan.build_only else []),
        ])
    history = failing_test_history(repo_dir, tests)
    fixes = find_prior_fixes(
        repo_dir, tests, tested_sha=task.failure.head_sha, issue_number=task.failure.issue_number,
        paths=paths,
    )
    if fixes:
        logger.info(
            "Merged changes listed for the agent: %d, %d of them for what their message names",
            len(fixes), sum(fix.named or fix.started for fix in fixes),
        )
    guide = full_guide(task, repo_dir, failed_job=True)
    named_paths = tuple(dict.fromkeys([*(test.file for test in tests if test.file), *paths]))
    context = FixContext(
        # The branch the fix is for: a release branch's failure is also fixed on the default branch.
        failed_job=f"`{task.failure.job_name}`. The fix is for `{task.failure.base_branch or 'an unknown branch'}`.",
        prior_fixes_detail=render_prior_fixes(repo_dir, fixes),
        test_history=history,
        ci_history=render_ci_history(repo_dir, task.ci_history),
        unported_changes=unported_changes(repo_dir, named_paths) if upstream_first else "",
        unported_index=unported_index(repo_dir) if upstream_first else "",
        sibling_changes=(
            # The other release branches' sweeps, and the CI-sweep PRs that
            # collect their fixes until those are merged, each against its sweep.
            "".join(
                sibling_branch_changes(
                    repo_dir, named_paths,
                    own_branch=branch, base_branch=task.failure.base_branch, compared_with=compared_with,
                    skip=task.target.closed_fix_branches,
                )
                for branch, compared_with in (
                    (task.target.branch, ""),
                    (task.target.fix_branch, task.target.branch.removesuffix(f"/{task.failure.base_branch}")),
                )
                if branch
            )
            if upstream_first and task.policy is FixPolicy.BACKPORT else ""
        ),
        pending_fixes=(
            # A CI-sweep branch whose pull request was closed holds fixes that were turned down.
            pending_fixes(repo_dir, task.target.fix_branch)
            if task.target.fix_branch and task.target.fix_branch not in task.target.closed_fix_branches else ""
        ),
        open_fixes="".join(
            f"## #{fix.number}: {fix.title}\n\n```diff\n{fix.diff}\n```\n\n" for fix in task.open_fixes
        ),
        verification=described,
        verified_by_code=plan is not None,
        upstream_first=upstream_first,
        reviewed_only=reviewed_only,
        only_built=only_built,
        guide=guide,
    )
    return context, plan


def branch_point(repo_dir: str) -> str:
    """The commit of the default branch that the checked-out pull request's change starts from."""
    default_ref = default_branch_ref(repo_dir)
    if not default_ref:
        raise RuntimeError("the checkout has no default branch to take the pull request's change from")
    return git_output(repo_dir, "merge-base", default_ref, "HEAD").strip()


def _can_port(task: FixTask, repo_dir: str) -> bool:
    """Whether a port could fix ``task``: its target takes one, and the default branch has commits this checkout lacks."""
    if not target_capabilities(task.target.kind).allows(CandidateAction.PORT):
        return False
    default_ref = default_branch_ref(repo_dir)
    return bool(default_ref) and is_ancestor(repo_dir, default_ref, "HEAD") is False


def _ignore_generated_copies(repo_dir: str) -> None:
    """Keep a fallback's copy of a test file out of every patch, even a killed run's.

    The run removes its copy when it ends; one killed by its timeout cannot,
    and an untracked file would be part of the tree the patch is built from.
    Ignored, it is not, and is removed before each verification instead.
    """
    exclude = Path(repo_dir) / ".git" / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ISOLATED_COPY_PATTERN not in existing.splitlines():
            exclude.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n")
                               + ISOLATED_COPY_PATTERN + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not ignore generated test copies in %s: %s", repo_dir, exc)


def repository_guidelines(repo_dir: str) -> str:
    """The repository's own guidelines as its default branch has them, to end the bot's guide with.

    Naming their paths was not enough: of 93 fix sessions, 95% read the
    guide they were handed and 2% opened ``tests/README.md``. And they are
    taken from the default branch, not the checkout: a release branch cut
    before a guideline was written does not have it (Valkey's 9.0 and older
    have neither ``AGENTS.md`` nor ``DEVELOPMENT_GUIDE.md``), and a pull
    request cannot rewrite what its own fix is judged by, nor add to it. The
    checkout's copy stands in only where the checkout has no default branch
    to read.
    """
    default_ref = default_branch_ref(repo_dir)
    sections: list[str] = []
    for path in _REPO_DOCS:
        try:
            text = (
                git_output(repo_dir, "show", f"{default_ref}:{path}") if default_ref else
                (Path(repo_dir) / path).read_text(encoding="utf-8", errors="replace")
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            continue
        if text.strip():
            sections.append(f"## The repository's `{path}`\n\n{text.strip()}\n")
    if not sections:
        return ""
    return (
        "\n\n---\n\n# The repository's own guidelines\n\n"
        "As the default branch has them. They are the authority on style and conventions. What the "
        "policy above lets you change still decides what you may change, and a release branch may "
        "lack a helper or an option they mention: use only what this branch has. You cannot "
        "push, which they ask of a contributor: code publishes. What "
        "`.github/instructions/` asks of the code holds here too; what it tells the repository's automated "
        "review to do on a pull request is not for you.\n\n"
        + "\n".join(sections)
    )


def full_guide(task: FixTask, repo_dir: str, *, failed_job: bool = False) -> str:
    """The bot's guide for ``task``'s repository (:func:`guide_for`), ending with the repository's own guidelines."""
    guide = guide_for(task.failure.repo_full_name, failed_job=failed_job)
    return guide + repository_guidelines(repo_dir) if guide else ""


def guide_for(repo_full_name: str, *, failed_job: bool = False) -> str:
    """The bot's guide for making a change to ``repo_full_name``, or "" when it has none.

    With ``failed_job``, it starts with how to tell what a failed CI job
    is (a test bug, a harness bug, a product bug) before choosing where to
    fix it. That is for a job that failed, not for a change made
    from a test written for it, which is right by construction.
    """
    name = repo_full_name.replace("/", "__")
    try:
        guide = (_GUIDES_DIR / f"{name}.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    if not failed_job:
        return guide
    try:
        return (_GUIDES_DIR / f"{name}.failed-job.md").read_text(encoding="utf-8") + "\n" + guide
    except OSError:
        return guide


def _fix_loop(
    task: FixTask,
    repo_dir: str,
    original_head: str,
    job_log: str,
    context: FixContext,
    plan: VerifyPlan | None,
    *,
    agent_func: AgentFunc,
    review: ReviewFunc,
    run_test: TestFunc | None,
    deadline: float,
    job: JobCommands | None = None,
    min_loops: int = 1,
    reject: RejectFunc | None = None,
    also: Callable[[FixCandidate, list[str]], str] | None = None,
    replan: Callable[[], VerifyPlan | None] | None = None,
    logged_tests: tuple[FailedTest, ...] = (),
) -> FixCandidate:
    """The rounds of one fix: the agent, then the checks and the review, until a candidate passes them all.

    The session that writes a fix can be taken up again: it may have its
    change run as it goes, and an answer that is sent back goes on in its
    conversation. A fix to a failed CI job is neither a revision nor a
    labelled issue's work: its review only reads, so the tests are run once
    before the review and looped after it, unless it turned the candidate
    down: most candidates that do not get through are turned down by the
    review, whatever their loops showed, and a reviewer judges by the log
    and the code. A draft of one it turned down carries its one run.

    A caller with rules of its own for the candidate passes them in:
    ``reject`` for what it may not be, before anything runs, and ``also``
    for what it has to pass besides its test. Each returns feedback for the
    agent, or "". ``replan``, for a revision, is the plan for the tree with
    the round's patch on, or None when it leaves no test to run.

    A candidate that fails goes back to the agent with its edits still in the
    tree, to be revised. One whose diagnosis the review rejects does not: no
    revision of it is the fix, so the tree is reset and the next round reads
    the log again. That round may find that no fix is needed, or that the
    cause is not established: either is a result, reported as the agent's.
    """
    established = _established_checks(context)
    # A logged test can have another name on this branch. Determine which ones exist before the author edits them.
    logged = _logged_here(repo_dir, logged_tests)
    feedback = ""
    last = "no attempt was made"
    # Whether the round before ended on the review rejecting its diagnosis, not its patch.
    undiagnosed = False
    # What the review said when it last rejected a diagnosis, in any round: a
    # refusal after that found no cause that held up, whatever came between.
    rejected = ""
    # The cause the last patch that code checked was written for: what rounds that end with no fix still
    # found, unless a review rejected a diagnosis on the way.
    found = ""
    # A fix to a failed CI job: not a revision, whose patch is a change to the
    # fix and not the fix, nor a labelled issue's work, whose test was seen to
    # fail before its change was made.
    ci_fix = task.revision is None and task.request is None
    if task.request is None and run_test is not None:
        # The repository's CI checks the format of a change to the server, whoever wrote it. A labelled
        # issue's change is formatted by its own author (``change._tidied``).
        agent_func = _formatted(agent_func, run_test)
    # What the failing test's loops do without the fix, run once for every round.
    unfixed: dict[str, TestRun] | None = {} if ci_fix else None
    attempt = reworded = 0
    # Whether a round of this run answered with a patch: a refusal after one keeps the pull request's text.
    patched = False
    # The last candidate that passed its own tests in a round that then failed (``FixCandidate.draft_why``).
    best: FixCandidate | None = None
    best_tree = ""

    def draft_of_a_round() -> FixCandidate:
        """``best``, with the tree as it was for it, and not as a later round left it.

        A labelled issue's change is read from the tree (:mod:`scripts.agent_fix.change`).
        """
        assert best is not None
        _put_back(repo_dir, best_tree)
        return best

    # The session that writes the fix may have its change run as it goes, where code has a command for that.
    check: CheckFunc | None = None
    if run_test is not None and plan is not None:
        def shown(until: float) -> str:
            # By the plan its round is checked by: a revision's, the tests the pull request has with the patch on.
            now = replan() if replan is not None else plan
            return NO_TEST_LEFT if now is None else _shown(task, now, repo_dir, run_test, until, job=job)

        check = shown
    with ExitStack() as kept:
        # One conversation for the rounds of the fix, where its writer can be taken up again: a session
        # sent back for a comment's length read the log, the guide and the code again from the start.
        session = kept.enter_context(writing_session(repo_dir)) if check is not None else None
        # Whether that conversation was asked about the copies its patch leaves (``_left_standing``).
        asked = False

        def afresh() -> None:
            """The next session starts a conversation of its own: the tree no longer holds what this one wrote."""
            nonlocal asked
            asked = False
            if session is not None:
                session.id = ""

        while attempt - reworded < MAX_ROUNDS:
            attempt += 1
            remaining = int(deadline - time.monotonic())
            # Running out of time, or an agent crash, says nothing about the
            # failure: it is a failed attempt, which may be retried, not a refusal.
            if attempt > 1 and remaining < _MIN_ROUND_S:
                if best is not None:
                    return draft_of_a_round()
                raise RuntimeError(f"Ran out of time after {attempt - 1} round(s). Last: {last}")
            # What comes after the agent: verification and review, or review
            # alone. In a short budget, at most half of what is left.
            reserve = min(_VERIFY_RESERVE_S if run_test is not None else _REVIEW_RESERVE_S, remaining // 2)
            try:
                outcome = _retried(
                    lambda feedback, timeout: agent_round(
                        task, repo_dir, original_head, job_log, context, feedback,
                        attempt=attempt, timeout=timeout, agent_func=agent_func, reject=reject, check=check,
                        # Nor asked where the question would cost a round: the review then judges what is left.
                        session=session, asked=asked or reworded >= MAX_REWORDINGS,
                    ),
                    repo_dir, feedback,
                    lambda: max(_LEAST_S, min(int(deadline - time.monotonic()) - reserve, _MAX_AGENT_ROUND_S)),
                    f"Agent-fix round {attempt}", afresh,
                )
            except AgentTimeout:
                # A session that used its whole budget investigating found no
                # evidence-backed fix; a fresh one repeats the same reading.
                # Report that as a refusal, which ends this occurrence.
                logger.info("Agent-fix round %d: the agent found no fix within its session", attempt)
                if best is not None:
                    return draft_of_a_round()
                return _refusal(
                    "The fix agent investigated for its whole session without finding an "
                    "evidence-backed fix. No change was made.",
                    verification="\n".join([*established, *([f"An earlier attempt: {last}"] if attempt > 1 else [])]),
                )
            except _OutOfTime:
                # The session was still at its change when the runs it asked for had used the time.
                if best is not None:
                    return draft_of_a_round()
                raise
            except Exception as exc:
                if attempt == 1:
                    raise
                raise RuntimeError(f"The agent failed in round {attempt}: {exc}. Last: {last}") from exc
            candidate = outcome.candidate
            patched = patched or candidate.action is not CandidateAction.REFUSE
            if outcome.feedback:
                feedback = outcome.feedback
                asked = asked or _LEAVES_COPIES in feedback
                # Without the line on what the tree holds, which is for the next session alone.
                last = feedback.partition("\n\n")[0]
                undiagnosed = False
                if outcome.reworded and reworded < MAX_REWORDINGS:
                    reworded += 1
                logger.info("Agent-fix round %d: %s", attempt, last)
                continue
            if candidate.action is CandidateAction.REFUSE:
                if patched and task.revision is not None and candidate.agent_refused and not candidate.withdrawn:
                    candidate = _keep_pr_text(task, candidate)
                # What the review found is why the agent looked again, and part of what it then concluded.
                return replace(candidate, undiagnosed=bool(rejected), verification="\n".join(
                    [*established, *([f"An earlier attempt: {rejected}"] if rejected else [])],
                ))

            checks = list(established)
            round_plan = plan
            if replan is not None:
                round_plan = replan()
                if round_plan is not None and round_plan is not plan:
                    # Not the plan code made before the agent ran: the patch renamed, replaced or took out a test.
                    checks = [check for check in checks if check != context.verification]
                    checks.append(
                        f"The patch changes the pull request's tests, so code ran the ones it has now: {_listed(round_plan.tests)}."
                    )
            named = _named_plan(task, repo_dir, candidate, context, job) if run_test is not None else None
            if named is not None and logged:
                if round_plan is not None and set(logged) == set(round_plan.tests):
                    if set(named[1]) - set(logged):
                        checks.append(
                            f"The author named {_listed(named[1])} as the failing test. Code ran the one the log shows "
                            f"failing, {_listed(logged)}."
                        )
                    named = None
                else:
                    both = tuple(dict.fromkeys((*logged, *named[1])))
                    merged = plan_for(repo_dir, both, scheduled=task.failure.scheduled, job=job)
                    named = (merged, merged.tests) if merged is not None and set(logged) <= set(merged.tests) else None
            if named is not None:
                round_plan, named_tests = named
                # Not the plan code made before the agent ran, which ran nothing.
                checks = [check for check in checks if check != context.verification]
                checks.append(
                    ("On this branch the failing test may have another name, so code ran the ones the author named: "
                     if context.release_fix else
                     "Code could not tell from the log which test failed, so it ran the one the author named: ")
                    + f"{_listed(named_tests)}. Check against the log that it is the test that failed."
                )
            if context.upstream_first and candidate.action is CandidateAction.PATCH and not candidate.adapts:
                checks.append(_OWN_FIX)
            if outcome.undeclared:
                checks.append(
                    "The patch also changes " + ", ".join(f"`{path}`" for path in outcome.undeclared)
                    + ", which its author did not list: check that it belongs to the fix."
                )
            if candidate.verification:
                # What code found in the patch before it ran anything: the places it leaves as they were.
                checks.append(candidate.verification)
            reviewed = replace(candidate, patch=outcome.applied)
            # What the tree holds now is what the candidate is: the build and the
            # test commands run as the account that owns the tree, and could
            # rewrite the tracked files they run on. Only this exact change is
            # accepted; a changed tree is a changed candidate, and goes back
            # without what was written to it.
            checked_tree = tree_patch(repo_dir)
            touches: tuple[int, ...] = ()
            restart = False
            # The round's review running out of time, on a patch that had passed its tests.
            unread: AgentTimeout | None = None
            # Why this round's candidate, which passed its own tests, is worth a draft though the round failed.
            draft = ""
            try:
                failed = ""
                # The proof a product change lacks on the last round, which has no next one to bring the test in.
                lacking: _NoProof | None = None
                last_round = attempt - reworded >= MAX_ROUNDS and task.revision is None
                # Whether the tests are looped after the review and not before it. A build has no loops.
                loops_follow = ci_fix and round_plan is not None and not round_plan.build_only
                # Where the lines of the tests' runs begin and end: looped, they are written again.
                ran = held = len(checks)
                # What the build and one run of the tests take.
                took = 0.0
                if replan is not None and round_plan is None:
                    failed = _without_its_tests(task, reviewed, repo_dir, run_test, deadline, checks)
                elif run_test is not None and round_plan is not None:
                    started = time.monotonic()
                    # The plans that passed before the review.
                    passed: list[VerifyPlan] = []
                    failed = _passes(
                        task, reviewed, repo_dir, round_plan, run_test, deadline, checks,
                        job=job, min_loops=min_loops, unfixed=unfixed, once=loops_follow, passed=passed,
                    )
                    took = time.monotonic() - started
                    held = len(checks)
                    if not failed:
                        failed, lacking = _holds(
                            task, reviewed, repo_dir, round_plan, run_test, deadline, checks,
                            job=job, also=also, last_round=last_round,
                        )
                # Before the review, which reads the tree and may leave a test of its own in it.
                written = _put_back(repo_dir, checked_tree)
                failed = failed or written
                if not failed:
                    # A patch written here that its own tests were run on: not one only built or only read, which
                    # is posted when it is approved and is nothing when it is not; nor a merged commit adapted.
                    tested = (
                        run_test is not None and round_plan is not None and not round_plan.build_only
                        and candidate.action is CandidateAction.PATCH and not candidate.adapts
                        and not ((context.reviewed_only or context.only_built) and named is None)
                    )
                    try:
                        # The reviewer sees what the checks showed, not only the plan.
                        approved, reasoning, *grounds = review(
                            replace(reviewed, verification="\n".join(checks)), repo_dir, job_log,
                            context=context, timeout=_review_time(deadline, loops_follow and run_test is not None),
                        )
                    except AgentTimeout as ran_out:
                        if not tested or lacking or rejected or task.revision is not None:
                            # No draft is kept of it: nothing was run on it, nothing shows its change to the
                            # server is the fix, a diagnosis was turned down, or its threads would count as
                            # answered. The attempt failed.
                            raise
                        # Its tests passed, and its review used all the time that was left. As a failed attempt,
                        # the patch went with it, and the next attempt made the same one from the start. What a
                        # reviewer that was cut off had written to the tree is nobody's.
                        _put_back(repo_dir, checked_tree)
                        unread, approved, reasoning, grounds = ran_out, False, _UNREAD, []
                    if loops_follow and run_test is not None and round_plan is not None and (approved or unread):
                        # Nothing has turned the candidate down, so it is looped: what its loops show takes the
                        # place of the one run, before what the other checks found.
                        once, after = checks[ran:held], checks[held:]
                        loops_needed = min_loops if approved and not lacking else 1
                        del checks[ran:]
                        try:
                            failed = _passes(
                                task, reviewed, repo_dir, round_plan, run_test, deadline, checks,
                                # A draft is held to no number of loops: one the review turned down has none.
                                job=job, min_loops=loops_needed, unfixed=unfixed, reviewed=True, took=took, passed=passed,
                            )
                        except _OutOfTime as stopped:
                            if loops_needed > 1:
                                # A draft that a review turned down is no answer in place of a fix that one approved.
                                best = None
                            if isinstance(stopped, _Hung):
                                failed = f"With your change, {stopped}"
                            elif loops_needed > 1:
                                raise
                            # Its review left no time to build it and loop its test: it stands on the run it has.
                            checks[ran:] = [*once, *([] if failed else [_NOT_LOOPED])]
                            _put_back(repo_dir, checked_tree)
                        checks.extend(after)
                        written = _put_back(repo_dir, checked_tree)
                        failed = failed or written
                        if failed:
                            # Whatever was said of it, or not read of it, its loops do not pass: it goes back on those.
                            unread = None
                    restart = not approved and grounds == [WRONG_DIAGNOSIS]
                    if failed:
                        logger.info("Agent-fix round %d: the candidate did not pass its loops after its review", attempt)
                    elif not approved:
                        what = "diagnosis" if restart else _noun(candidate)
                        failed = _REVIEW_RAN_OUT if unread else f"A reviewer rejected the {what}: {reasoning}"
                        logger.info("Agent-fix round %d: %s", attempt, "its review ran out" if unread else f"review rejected the {what}")
                        if tested and not restart:
                            draft = f"{NOT_APPROVED}: {reasoning or 'it gave no reason.'}"
                    else:
                        checks.append(f"Review: {reasoning}" if reasoning else f"Review approved the {_noun(candidate)}.")
                        if lacking:
                            failed = lacking
                            draft = f"{NOT_PROVEN}: {_not_shown(reviewed)}" if tested else ""
                if not failed:
                    # While the change is still in the tree: a port's cherry-pick
                    # is undone below, and its patch is the one it applied.
                    touches = other_issues_touched(task, reviewed, repo_dir)
                if not failed:
                    failed = _put_back(repo_dir, checked_tree)
                if restart:
                    # A diagnosis the review turned down leaves no earlier patch standing either.
                    best = None
                elif draft and not rejected and task.revision is None and tree_patch(repo_dir) == checked_tree:
                    # The latest one: each round was told what the one before it did not get past. None after a
                    # diagnosis was turned down: a later round may only have written the same one again.
                    best = replace(
                        candidate, verification="\n".join(checks), draft_why=draft,
                        also_touches=other_issues_touched(task, reviewed, repo_dir),
                    )
                    best_tree = checked_tree
            except (AgentTimeout, _OutOfTime) as ran_out:
                # Nothing is known of this round's candidate: an earlier round's draft stands, as it does when a
                # session runs out of time.
                if best is None:
                    raise
                logger.info("Agent-fix round %d: %s", attempt, ran_out)
                return draft_of_a_round()
            finally:
                # A patch that rests on a wrong diagnosis is not one to revise: the next round starts without it.
                if candidate.action is CandidateAction.PORT or restart:
                    restore(repo_dir)
            if unread:
                # The review had all the time there was, so no round can follow: the rounds end here.
                break
            if failed:
                last, undiagnosed = failed, restart
                found = candidate.root_cause or found
                if restart:
                    rejected = failed
                    told, tree = _rejected_diagnosis(candidate), _RESET_TREE
                    afresh()
                else:
                    told = _earlier_diagnosis(candidate)
                    tree = _RESET_TREE if candidate.action is CandidateAction.PORT else _KEPT_TREE
                feedback = "\n\n".join(part for part in (failed, told, tree) if part)
                logger.info("Agent-fix round %d: %s", attempt, failed.splitlines()[0])
                continue
            # For the run's log: which round it was says nothing to whoever reads the pull request.
            logger.info("Agent-fix round %d: accepted, as round %d of %d", attempt, attempt - reworded, MAX_ROUNDS)
            return replace(
                candidate, verification="\n".join(checks), also_touches=touches,
                not_run=(context.reviewed_only or context.only_built) and named is None,
            )
    if best is not None:
        # Its tests passed, and what stopped it is said first where it is opened: a round that got
        # that far was thrown away with the rounds that did not.
        logger.info("Agent-fix: no round was accepted; the last one that passed its tests is a draft (%s)", best.draft_why)
        return draft_of_a_round()
    return _refusal(
        (_UNDIAGNOSED if undiagnosed else f"None of {MAX_ROUNDS} attempts passed its test and review.")
        # Without what was for the agent alone.
        + f" Last: {last.removesuffix(_ANSWER_EACH)}",
        verification="\n".join(established), root_cause="" if rejected else found,
    )


def _passes(
    task: FixTask,
    candidate: FixCandidate,
    repo_dir: str,
    plan: VerifyPlan,
    run_test: TestFunc,
    deadline: float,
    checks: list[str],
    *,
    job: JobCommands | None,
    min_loops: int,
    unfixed: dict[str, TestRun] | None,
    once: bool = False,
    reviewed: bool = False,
    took: float = 0.0,
    passed: list[VerifyPlan] | None = None,
) -> str:
    """The failing test and each test the candidate adds passing with it; feedback for the agent when not.

    Looped, and the failing test's loops then run without the candidate. With
    ``once``, each is run once and no more: what a reviewer that only reads
    is shown, before the loops that follow it.

    With ``reviewed``, the review is over and this is all that follows it,
    each part on time that no later one needs. The build again and the
    failing test's first run take what they take, up to several times the
    ``took`` seconds they needed before it. Its loops are the ones
    that fit before the time kept for the tests the candidate adds, or the
    ``min_loops`` the fix requires where those need more. The loops without
    the candidate, which are evidence and send nothing back, have what the
    loops with it leave before that time. The added tests come last, each
    built, run once and looped: they passed once before the review, so
    running out of time for them costs the candidate nothing.
    """
    kept = 0.0
    if reviewed and set(added_tests(candidate.patch, limit=None)) - set(plan.tests):
        # The share of their loops and as much again, which those end before the deadline
        # (``_verify_added_tests``). In a short budget, at most half of what is left.
        kept = min(2 * _ADDED_LOOPS_S, max(0.0, deadline - time.monotonic()) / 2)
    failed = _verify(
        candidate, repo_dir, plan, run_test, deadline, checks, min_loops=min_loops, unfixed=unfixed, once=once,
        kept=kept, took=took, passed=passed,
    )
    return failed or _verify_added_tests(
        task, candidate, repo_dir, run_test, deadline, checks, job, plan.tests, once=once, reviewed=reviewed, took=took,
        passed=passed,
    )


def _holds(
    task: FixTask,
    candidate: FixCandidate,
    repo_dir: str,
    plan: VerifyPlan,
    run_test: TestFunc,
    deadline: float,
    checks: list[str],
    *,
    job: JobCommands | None,
    also: Callable[[FixCandidate, list[str]], str] | None,
    last_round: bool,
) -> tuple[str, "_NoProof | None"]:
    """What else a candidate whose tests pass has to get past: feedback for the agent, and the proof it lacks.

    The files of the tests it changes, run whole, unless the caller has
    checks of its own (``also``) and runs them itself; and that its change to
    the product is what a test needs. On the last round a product change
    that nothing shows to be the fix is not sent back, since no round follows
    to bring the test in: that is the second answer. The reviewer still
    reads the change, told what is missing, so that what is opened as not
    proven is not also unreviewed. Tests that do not pass with the patch are
    no such case.
    """
    failed = "" if also is not None else _verify_changed_tests(task, candidate, repo_dir, plan, run_test, deadline, checks, job)
    lacking: _NoProof | None = None
    if not failed:
        proof = _verify_product_change(task, candidate, repo_dir, plan, run_test, deadline, checks, job)
        if isinstance(proof, _NoProof) and last_round:
            lacking = proof
            checks.append(f"Not shown: {_not_shown(candidate)}")
        else:
            failed = proof
    if not failed and also is not None:
        failed = also(candidate, checks)
    return failed, lacking


def _not_shown(candidate: FixCandidate) -> str:
    return _NO_PROOF.format(paths=", ".join(f"`{path}`" for path in candidate.changed_paths if not is_test_path(path)))


def _review_time(deadline: float, loops_follow: bool) -> int:
    """What a review may use: the rest of the deadline, less what the runs that follow its approval keep.

    They keep the loops' budget while that leaves the review its own, and
    share it between them (:func:`_passes`). A review is never cut short for
    them: an approved candidate with fewer loops is worth more than a looped
    one nobody read.
    """
    left = deadline - time.monotonic()
    kept = min(_LOOP_BUDGET_S, max(0.0, left - _REVIEW_RESERVE_S)) if loops_follow else 0.0
    return _timeout(deadline - kept)


def _written_with_checks(
    session_run: Callable[..., FixCandidate], session: WritingSession, timeout: int, check: CheckFunc,
) -> FixCandidate:
    """The session's answer, with each run it asked for on the way made for it.

    A session's own shell has no build the way the job makes it, so a patch
    that does not build there, or whose test still fails, was found only after
    the session had ended, and cost a round. It asks, and is taken up again
    with the run's output in the
    same conversation, as often as it likes inside ``timeout``, which is for
    the session and its runs together. A run gets half of what is left: one
    that hangs then leaves the session the time to answer with what it has.
    Where it leaves none, the attempt failed: a session that waits to see
    its change run is not one that found nothing to change.
    """
    until = time.monotonic() + timeout
    kept = session.id
    try:
        candidate = session_run(timeout=timeout, session=session)
    except (AgentTimeout, ModelUnavailable):
        raise
    except RuntimeError as exc:
        if not kept:
            raise
        # The conversation could not be taken up again. The tree is as it left it, and what it was to be told
        # holds for a session that starts: as every round's did before the rounds shared one.
        logger.warning("Agent-fix: the session could not be taken up again (%s); starting a new one", exc)
        session.id = ""
        candidate = session_run(timeout=max(_LEAST_S, int(until - time.monotonic())), session=session)
    while candidate.action is CandidateAction.CHECK:
        shown = check(time.monotonic() + (until - time.monotonic()) / 2)
        left = int(until - time.monotonic())
        if left < _LEAST_S:
            raise _OutOfTime("The runs the fix agent's session asked for left it no time to answer")
        logger.info("Agent-fix: the session asked for a run of its change; %d minutes are left to it", left // 60)
        candidate = session_run(timeout=left, session=session, checked=shown)
    return candidate


_NOT_CHECKABLE = (
    "Code cannot run this change before your answer: the patch code keeps of it does not come off the tree again, "
    "as when a line it changes ends in a carriage return. Give your final answer, and code verifies it then."
)


def _shown(
    task: FixTask, plan: VerifyPlan, repo_dir: str, run_test: TestFunc, until: float, *, job: JobCommands | None,
) -> str:
    """What one run of ``plan`` shows of the tree as it is: what a round's feedback would have said of it.

    The build, then the test once, by the plans and their fallbacks that the
    final verification uses, from source as it does, and none of its loops.
    Then each test the change adds, once, as that verification finds and
    runs them: a session that wrote a test with its fix saw it run only
    after it had answered. A run that passed is shown with the end of what
    it printed, as one that failed is: told only that its test passed, a
    session wrote what it wanted to see into the test, had it checked, and
    took it out again.
    What the run wrote to the tree is not the session's change, which the
    session has no tool to take out again: the tree is put back as it was.
    A change that a patch does not carry whole (such as a carriage return in
    a line it changes) could not be put back, so it is not run before the
    answer.
    """
    before = tree_patch(repo_dir)
    if before:
        try:
            run_git(repo_dir, "apply", "-R", "--check", "--whitespace=nowarn", "-", input=before)
        except subprocess.CalledProcessError:
            return _NOT_CHECKABLE
    _from_source(repo_dir, before)
    notes: list[str] = []
    # What each run that passed and gave a test's result printed: not a build's.
    printed: list[str] = []

    def run(repo_dir: str, command: str, timeout: int) -> TestRun:
        result = run_test(repo_dir, command, timeout)
        if result.passed and result.report and result.output.strip():
            printed.append(result.output)
        return result

    try:
        failed = _verify_with_plan(plan, repo_dir, run, until, notes, once=True) or _verify_added_tests(
            task, FixCandidate(CandidateAction.PATCH, patch=before), repo_dir, run, until, notes, job, plan.tests,
            once=True,
        )
    except RuntimeError as exc:
        failed = f"The run did not finish: {exc}"
    _put_back(repo_dir, before)
    if failed:
        return failed
    # After what code says, as a failing run's is: the output is the checkout's, and could be written to read
    # as more of it.
    return "\n\n".join(["\n".join(notes) or "It passed.", *(f"Its output:\n{output}" for output in printed)])


def _hold(repo_dir: str, patch: str) -> None:
    """Make ``patch`` all that the working tree holds besides the working commit."""
    restore(repo_dir)
    if patch:
        run_git(repo_dir, "apply", "--whitespace=nowarn", "-", input=patch)


def _put_back(repo_dir: str, patch: str) -> str:
    """What was written to the working tree since it held ``patch``, as feedback for the patch's author; "" for nothing.

    The tree then holds ``patch`` alone again. A build may write a file of
    the repository's from the ones a fix changes, as Valkey's makefile does
    the list of its C unit tests: it belongs to the fix then, whose author has
    to be told which file it is and what was written to it.
    """
    now = tree_patch(repo_dir)
    if now == patch:
        return ""
    held, holds = (dict(_FILE_RE.findall(text)) for text in (patch, now))
    written = [path for path in {**held, **holds} if held.get(path) != holds.get(path)]
    logger.info("Agent-fix: the tree changed since the patch was read, and is put back: %s", ", ".join(written))
    _hold(repo_dir, patch)
    diff = "".join(f"diff --git {path}{holds[path]}" for path in written if path in holds)
    # Both halves of a file's header name it, in quotes where its name has a character git escapes.
    names = [path[: len(path) // 2].strip('"').removeprefix("a/") for path in written]
    return (
        f"{_TREE_CHANGED}" + ", ".join(f"`{name}`" for name in names) + ", so the tree no longer held the patch "
        "that was checked. That was taken out again. When such a file is the repository's own and is generated from "
        "what you changed, write the same to it yourself, as part of your change. Otherwise make the change so that "
        f"nothing is written there.\n\nThe tree's diff of it was:\n{diff[:_MAX_WRITTEN_CHARS] or '(none: your edits to it were undone)'}"
    )


@dataclass(frozen=True)
class RoundOutcome:
    """One agent round: the checked candidate, applied in the tree as ``applied``.

    ``feedback`` is set, and nothing is applied, when the candidate was
    rejected or a port did not apply.
    """

    candidate: FixCandidate
    applied: str = ""
    feedback: str = ""
    # Files the patch changes that the agent did not list: published with
    # the rest, and pointed out to the reviewer and in the report.
    undeclared: tuple[str, ...] = ()
    # ``feedback`` is only about how the patch is written (``MAX_REWORDINGS``).
    reworded: bool = False


def agent_round(
    task: FixTask,
    repo_dir: str,
    original_head: str,
    job_log: str,
    context: FixContext,
    feedback: str,
    *,
    attempt: int,
    timeout: int,
    agent_func: AgentFunc = run_fix_agent,
    reject: RejectFunc | None = None,
    check: CheckFunc | None = None,
    session: WritingSession | None = None,
    asked: bool = False,
) -> RoundOutcome:
    """Run the agent once and apply what it chose to the working tree.

    A patch is the agent's own edits; a port is cherry-picked into the tree.
    The caller undoes a port with :func:`restore` once it is done with it.
    With ``check`` and the fix's ``session``, the session is taken up where
    an earlier round left it, and may have its change run as it goes
    (:func:`_written_with_checks`). A conversation is asked once about the
    copies its patch leaves (:func:`_left_standing`): not again when it was
    ``asked`` before this round, or is by ``feedback``.
    """
    if check is None or session is None:
        candidate = agent_func(task, repo_dir, job_log, feedback=feedback, timeout=timeout, context=context)
    else:
        candidate = _written_with_checks(
            lambda **run: agent_func(task, repo_dir, job_log, feedback=feedback, context=context, **run),
            session, timeout, check,
        )
    if attempt > 1 and candidate.action is CandidateAction.PORT:
        # An earlier round's patch is still in the tree; the agent has moved
        # on to porting instead.
        restore(repo_dir)
    try:
        declared = set(candidate.changed_paths)
        candidate = _checked_candidate(
            task, repo_dir, original_head, candidate, upstream_first=context.upstream_first, reject=reject,
            asked=asked or _LEAVES_COPIES in feedback,
        )
    except _Rejected as exc:
        tree = _KEPT_TREE if worktree_changed_paths(repo_dir, strict=True) else _RESET_TREE
        return RoundOutcome(candidate, feedback=f"{exc}\n\n{tree}", reworded=isinstance(exc, _Reworded))
    if candidate.action is CandidateAction.REFUSE:
        return RoundOutcome(candidate)
    if candidate.action is CandidateAction.PORT:
        try:
            return RoundOutcome(candidate, applied=_apply_port(repo_dir, candidate.port_commit))
        except PortNotApplied as exc:
            return RoundOutcome(candidate, feedback=(
                f"{exc} Adapt it as a `patch` if it is the right fix, or choose another action."
                f"{_commit_diff(repo_dir, candidate.port_commit)}\n\n{_RESET_TREE}"
            ))
    return RoundOutcome(
        candidate, applied=candidate.patch, undeclared=tuple(sorted(set(candidate.changed_paths) - declared)),
    )


def _formatted(agent_func: AgentFunc, run_test: TestFunc) -> AgentFunc:
    """``agent_func``, with the C lines its patch changed formatted and its generated files regenerated (:func:`_tidy`)."""

    def author(task: FixTask, repo_dir: str, job_log: str, **options: object) -> FixCandidate:
        candidate = agent_func(task, repo_dir, job_log, **options)
        if candidate.action is CandidateAction.PATCH:
            _tidy(repo_dir, run_test)
        return candidate

    return author


# What formatting a change, or regenerating a file from it, may take.
_TIDY_TIMEOUT_S = 5 * 60

def _tidy(repo_dir: str, run_test: TestFunc) -> None:
    """Format the lines the agent changed in C sources and regenerate the command table, as Valkey's CI checks both.

    Code does it, whether or not the agent has a shell: neither is a
    judgement. Only the changed lines are formatted: the rest of a file
    already passes the repository's check, and another release of the
    formatter would rewrite lines the change has nothing to do with.
    """
    paths = worktree_changed_paths(repo_dir, strict=True)
    sources = [
        path for path in paths
        if path.startswith("src/") and path.endswith((".c", ".h", ".cpp", ".hpp")) and Path(repo_dir, path).is_file()
    ]
    commands = []
    # By its path: switching accounts may replace PATH, and with it the release that was installed.
    formatter = shutil.which("clang-format")
    if sources and formatter:
        changed = changed_lines(tree_patch(repo_dir))
        for path in sources:
            lines = " ".join(f"--lines={first}:{last}" for first, last in _ranges(changed.get(path, set())))
            if lines:
                # Not on a release branch that has no style file: the formatter would give its lines a style of its own.
                commands.append(f"{shlex.quote(formatter)} -i --fallback-style=none {lines} -- {shlex.quote(path)}")
    elif sources:
        logger.warning("clang-format is not installed: the change is not formatted")
    if any(fnmatch.fnmatch(path, "src/commands/*.json") for path in paths):
        commands.append("python3 utils/generate-command-code.py")
    for command in commands:
        if not run_test(repo_dir, command, _TIDY_TIMEOUT_S).passed:
            logger.warning("`%s` failed: the pull request's own CI checks what it would have done", command)


def _ranges(lines: set[int]) -> list[tuple[int, int]]:
    """``lines`` as runs of consecutive line numbers: (first, last) of each."""
    ranges: list[tuple[int, int]] = []
    for line in sorted(line for line in lines if line > 0):
        if ranges and line == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], line)
        else:
            ranges.append((line, line))
    return ranges


def _commit_diff(repo_dir: str, commit: str) -> str:
    """``commit``'s diff, for an agent that has to adapt it; "" when it cannot be read."""
    try:
        diff = git_output(repo_dir, "show", "--no-ext-diff", "--no-textconv", "--format=", commit)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return ""
    if len(diff) > _TEST_OUTPUT_CHARS:
        diff = diff[:_TEST_OUTPUT_CHARS] + "\n[... diff truncated ...]"
    return f"\n\nIts diff:\n```diff\n{diff.rstrip()}\n```" if diff.strip() else ""


_KEPT_TREE = "The working tree still holds your previous edits; revise them."
_RESET_TREE = "The working tree was reset to the working commit; it holds no earlier edits."
# How the feedback of a run that changed the tree begins (:func:`_put_back`).
_TREE_CHANGED = "Building your change or running its tests wrote to "
_MAX_WRITTEN_CHARS = 6000
# Each file of a patch, and what the patch has of it.
_FILE_RE = re.compile(r"^diff --git (.+)((?:\n(?!diff --git ).*)*\n?)", re.MULTILINE)
_NOT_LOOPED = "No time was left after the review to build it again and loop its test."
# Of the hand-written fixes people pushed to backport branches, eleven of
# thirteen were for a flake the release branch already had, in a file the
# backport never touched.
_OWN_FIX = (
    "No change on the default branch was found to fix this failure, so this fix was written "
    "for this branch: the default branch does not have it."
)
_PRODUCT_NEEDS_UPSTREAM = (
    "On a release branch, product source changes only by a commit merged upstream, and the patch "
    "changes {paths} without being one: choose `port`, or set `adapts_commit` to the merged "
    "default-branch commit the patch adapts, which it must mostly be. Without one, fix the test or "
    "the test harness if that is the correct fix; otherwise choose `refuse` and say in "
    "`needs_upstream` what the default branch needs."
)
_SERVER_IS_RIGHT = (
    "Your patch leaves the server's code as it is, which says the server is right, and `server_behaviour` "
    "does not say why. Say there what the server did in the failing run, the file and function under `src/` "
    "where it does that, and why that is what it promises; or what shows that the failure never reaches the "
    "server. "
)
_SERVER_FIX_HERE = "If the log shows the server breaking what a user could see, the fix is in the server."
_SERVER_FIX_UPSTREAM = (
    "If the log shows the server breaking what a user could see, the fix is in the server, which this branch "
    "takes only from a commit merged upstream: choose `refuse` and say in `needs_upstream` what the default "
    "branch needs."
)
_UNANSWERED = "Every review thread needs a reply, and `replies` has none for {threads}."
# For the agent: a reply that relies on a title or description edit, in an answer that gives neither.
_NO_EDIT = (
    "The reply for {threads} sets `depends_on_pr_edit`, and `title` and `opening` give no new title or description. "
    "Give the text in `title` or `opening`, or set `depends_on_pr_edit` to false and do not say that either was "
    "written again."
)
# For the agent, after it: what a reply may be.
_ANSWER_EACH = (
    " Answer each: a question with its answer, and a request with what you changed for it, or that you did not "
    "do it in this revision and why."
)
# What a candidate that passed its own tests did not get past, as its draft says first (``FixCandidate.draft_why``).
NOT_PROVEN = "Not proven"
NOT_APPROVED = "Not approved by the bot's reviewer"
# For a patch whose review ran out of time: why it is not approved, and what the round did not get past.
_UNREAD = "its review did not finish in the time that was left, so nobody has read the change."
_REVIEW_RAN_OUT = "The review of the patch did not finish in the time that was left."
_NO_PROOF = "no test here fails every run without the change to {paths} and passes with it."


class _NoProof(str):
    """What ``_verify_product_change`` answers when the patch passed its tests and nothing shows it is the fix.

    Not its answer when a test fails with the patch, or when the only command
    that fails without the change does not pass with it: those are a patch
    that does not work, which the same words could begin.
    """
# Said before there is a fix, and of a refusal too: "this fix was reviewed" stood under "No fix for the job".
_NOT_RUN = "No command here can run the failing check, so a fix for it is reviewed, not run."
# A flaky test passes most runs with no fix at all, so its loops cannot show
# that a change to the server is the fix; and review was the only other check.
_PRODUCT_NEEDS_TEST = (
    "A patch that changes product source also needs a test that fails without that change: code takes the "
    "product change out and runs the tests the patch adds or changes, and the failing test, and one of them "
    "has to fail every run there."
)
_UNTESTED_PRODUCT_CHANGE = (
    "Your patch changes {paths}, and nothing shows that change is the fix: {seen}. The failing test only meets "
    "the defect by chance. Add a test that reaches it on purpose, by holding still what the failure depends on, "
    "so that it fails every run without your change to the product and passes with it. If what you find "
    "instead is that the server is right and the test is wrong, fix the test and say so in `server_behaviour`."
)
_CRASHED_WITHOUT_PRODUCT_CHANGE = (
    "Your patch changes {paths}. Without that change, `{command}` crashed before any test gave a result, which "
    "says nothing about a test: the tree may simply not start without the change. A test of the fix has to run "
    "there and fail on its own result, every run."
)
_OTHER_COMMAND_WITHOUT_PRODUCT_CHANGE = (
    "Your patch changes {paths}. Without that change, `{first}` gave no result for the tests, so `{command}` ran in "
    "its place, and with the change `{command}` does not pass: no one command fails without the change and passes "
    "with it. A test of the fix has to do both."
)
_NOTHING_INSTEAD = (
    "You chose `withdraw` but `instead` does not say what should happen in this pull request's place. Name it: "
    "the merged change to backport and the branch that needs it, say. If nothing should, choose `refuse`."
)


def _listed(tests: Iterable[FailedTest]) -> str:
    """``tests`` as a check names them: each by its name and file, or by its file when it is the whole of it."""
    return ", ".join(f"`{test.name}` in `{test.file}`" if test.name else f"`{test.file}`" for test in tests)


def _earlier_diagnosis(candidate: FixCandidate) -> str:
    """What the last answer concluded, for the session that is sent back with it or the one that starts after it."""
    found = [
        f"- {label}: {text}" for label, text in (
            ("Root cause", candidate.root_cause), ("Change", candidate.reasoning), ("Notes", candidate.validation),
        ) if text
    ]
    if not found:
        return ""
    return "\n".join(["The answer that was sent back concluded (the result above may show it wrong):", *found])


# What the rounds end on when the last one's diagnosis was rejected: a finding, not a fix that failed.
_UNDIAGNOSED = "No diagnosis of the failure held up in review, so its cause is not established and no fix was made."
_START_AGAIN = (
    "Do not make that patch again in another shape. Start again from the failed job's log, which is still the "
    "evidence, and read it against what the review found. If that shows the real cause, fix it. If an existing "
    "change already fixes the failure, choose the action that names it, or `refuse` and say which change it is "
    "and which branch needs it. If the log and the code establish no cause, `refuse` and say what observation is "
    "missing. Either is a result, not a failure."
)


def _rejected_diagnosis(candidate: FixCandidate) -> str:
    """For the next session, when the review rejected the last one's diagnosis and not its patch: what that was."""
    found = [
        f"- {label}: {text}" for label, text in (("Root cause", candidate.root_cause), ("Change", candidate.reasoning))
        if text
    ]
    return "\n".join(["Your previous session's diagnosis was rejected, and its patch with it:", *found, "", _START_AGAIN])


def tree_patch(repo_dir: str) -> str:
    """The exact patch of every change in ``repo_dir``'s working tree; "" when it is clean."""
    paths = worktree_changed_paths(repo_dir, strict=True)
    if not paths:
        return ""
    try:
        return build_approved_patch(repo_dir, paths, strict=True)
    except EmptyPatch:
        return ""


def _noun(candidate: FixCandidate) -> str:
    return "port" if candidate.action is CandidateAction.PORT else "patch"


def _named_plan(
    task: FixTask, repo_dir: str, candidate: FixCandidate, context: FixContext, job: JobCommands | None,
) -> tuple[VerifyPlan, tuple[FailedTest, ...]] | None:
    """The plan that runs the tests the agent named, when code could name none: (plan, tests), or None.

    A valgrind or sanitizer report, or a test client's exception, names no
    test on its result line; the agent reads the whole log and can. On the
    default branch, the release branch's failing test may have another name
    there (a test split into variants), which its file may build from
    variables. Only a test that is in the checkout is run, and the reviewer is
    told which one it was and asked to check it against the log.
    """
    if not (context.reviewed_only or context.only_built or context.release_fix) or not candidate.failing_tests:
        return None
    named = []
    for test in locate_unit_tests(repo_dir, candidate.failing_tests):
        path = Path(repo_dir, test.file)
        if ".." in Path(test.file).parts or not _inside_checkout(repo_dir, path) or not path.is_file():
            continue
        # A name built from variables is not in the file: one that does not
        # run is caught by the run (VerifyPlan.ran), and the agent is told.
        if test.name and not context.release_fix and test.name not in path.read_text(encoding="utf-8", errors="replace"):
            continue
        named.append(test)
    if not named:
        return None
    plan = plan_for(repo_dir, tuple(named), scheduled=task.failure.scheduled, job=job)
    return (plan, plan.tests or tuple(named)) if plan is not None else None


def _inside_checkout(repo_dir: str, path: Path) -> bool:
    try:
        path.resolve().relative_to(Path(repo_dir).resolve())
    except ValueError:
        return False
    return True


def _established_checks(context: FixContext) -> list[str]:
    checks = []
    if context.evidence_check:
        checks.append(context.evidence_check)
    # A plan is the agent's instructions; what it ran is published instead (``_verify``).
    if context.verification and not context.verified_by_code:
        checks.append(context.verification)
    return checks


def other_issues_touched(task: FixTask, candidate: FixCandidate, repo_dir: str) -> tuple[int, ...]:
    """The other detector issues whose test this patch changes.

    One file often holds several open failures, so a patch for one issue can
    change another's test. The pull request names each as touched. Its test
    was run with the patch before the review (:func:`_verify_changed_tests`),
    and passing there does not show the patch fixes it, so no other issue is
    claimed as fixed (and closed by the pull request).
    """
    changed = changed_lines(candidate.patch)
    return tuple(issue.number for issue in task.other_issues if _changes_test(repo_dir, changed, issue.test))


def _logged_here(repo_dir: str, tests: tuple[FailedTest, ...]) -> tuple[FailedTest, ...]:
    """Logged tests present in this checkout, including Tcl tests with generated names."""
    return tuple(test for test in tests if _in_tree(repo_dir, test) or _built_here(repo_dir, test))


# A Tcl test's title in double quotes, and what Tcl puts a value in the place of: a variable or a command.
_QUOTED_TITLE_RE = re.compile(r'^\s*test\s+"((?:[^"\\]|\\.)*)"')
_SUBSTITUTED_RE = re.compile(r"\$\{\w+\}|\$\w+(?:\([^)]*\))?|\[[^\]]*\]")
# The least of a built title that has to be its own words, for a name to be read as built from it.
_TITLE_WORDS = 8


def _built_here(repo_dir: str, test: FailedTest) -> bool:
    """Whether ``test``'s file has a test that builds its name from a variable or a command, and can build this one.

    ``test "Sync with $compression"`` runs as one test for each value, and
    the log names the one that failed by the value it ran with. That name is
    nowhere in the file, and the test is still in the checkout: read as
    missing, it let a test its author named, which passed, stand in for it.
    """
    path = Path(repo_dir, test.file)
    if not _inside_checkout(repo_dir, path) or not path.is_file():
        return False
    return bool(built_titles(path.read_text(encoding="utf-8", errors="replace").splitlines(), test.name))


def built_titles(source: Iterable[str], name: str) -> list[str]:
    """The titles in ``source``, as its tests write them, that a variable or a command can build ``name`` from."""
    titles = []
    for line in source:
        title = _QUOTED_TITLE_RE.match(line)
        if title is None or not _SUBSTITUTED_RE.search(title.group(1)):
            continue
        words = _SUBSTITUTED_RE.split(title.group(1))
        if sum(map(len, words)) >= _TITLE_WORDS and re.fullmatch(".*".join(map(re.escape, words)), name):
            titles.append(title.group(1))
    return titles


def _shared_test_code(path: str) -> bool:
    """Whether ``path`` is test code that other test files use: what a change to it breaks, no one file shows."""
    return path.startswith(("tests/support/", "tests/helpers/", "tests/assets/")) or (
        path.startswith("tests/") and path.count("/") == 1
    )


def _own_result(plan: VerifyPlan, repo_dir: str, run_test: TestFunc, deadline: float) -> tuple[bool | None, TestRun]:
    """Whether ``plan``'s tests pass, by their own result in a run of it or of a plan it falls back to; and the last run.

    None when no run gave one: a build that breaks, a worker that dies before
    the test, a command that never reaches it. None of those is the test
    failing, and none is the test passing.
    """
    run = _run(run_test, repo_dir, plan.build, deadline)
    if not run.passed:
        return None, run
    failed, current = False, plan
    while True:
        run = _run(run_test, repo_dir, current.command(1), deadline)
        if run.passed and current.ran(run):
            return True, run
        failed = failed or current.failed(run)
        if current.fallback is None:
            return (False if failed else None), run
        current = current.fallback


def _once(plan: VerifyPlan) -> VerifyPlan:
    """``plan`` and each plan it falls back to, run once and not looped."""
    return replace(plan, single_run=True, fallback=_once(plan.fallback) if plan.fallback is not None else None)


def _beside(repo_dir: str, patch: str) -> tuple[tuple[FailedTest, ...], tuple[str, ...]]:
    """The tests ``patch`` changes, and the files it changes whose tests cannot be found by that.

    A named test whose own block the patch changes; and its whole file, when
    the patch also changes lines outside every named test there, a helper
    proc or the file's setup, which any test of the file may run. Shared test
    code and a C unit test file are the second: nothing here says which
    tests a change to them reaches.
    """
    changed = changed_lines(patch)
    tests: list[FailedTest] = []
    unknown: list[str] = []
    for path, lines in changed.items():
        if _shared_test_code(path) or (path.startswith("src/unit/") and path.endswith(".cpp")):
            unknown.append(path)
        if not (path.startswith("tests/") and path.endswith(".tcl")) or _shared_test_code(path):
            continue
        try:
            source = Path(repo_dir, path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        named = [test for test in _literal_tests(source, path) if _changes_test(repo_dir, changed, test)]
        inside = {
            line for test in _literal_tests(source, path) for start, end in named_blocks(source, test.name)
            for line in range(start, end + 1)
        }
        tests += named if lines <= inside else [*named, FailedTest("", path)]
    return tuple(dict.fromkeys(tests)), tuple(unknown)


def _new_file_failure(path: str, first: TestRun, retry: TestRun, baseline: list[TestRun]) -> str:
    """Name a test that failed twice with the patch and only passed when observed without it."""
    for name, file in failed_tests_in_log(first.report):
        test = FailedTest.from_report(name, file)
        if test.whole_file or test.file != path or not _failed_on((test,), retry):
            continue
        if any(shows_failure_of(run.report, (test,), attributed=True) for run in baseline):
            continue
        if any(ran_tests(run.report, (test,)) for run in baseline):
            return name
    return ""


def _verify_changed_tests(
    task: FixTask,
    candidate: FixCandidate,
    repo_dir: str,
    plan: VerifyPlan,
    run_test: TestFunc,
    deadline: float,
    checks: list[str],
    job: JobCommands | None,
) -> str:
    """Run once each test the patch changes besides the ones already run; feedback when it broke one.

    A fix for one test can break the test beside it, or another open issue's
    test in the same file, and a reviewer that is not shown that approves the
    fix. So they run before the review (:func:`_beside`). A test that does
    not pass with the patch is run again, and then twice without the patch:
    one that passes there both times was broken by the patch, which goes back
    to its author with that test's name. Any other result is reported, and is
    not the patch's doing. The runs stop where the review's time begins, and
    the tests left are named as not run: a neighbour is never why an attempt
    fails for want of time.
    """
    changed = changed_lines(candidate.patch)
    issues = {issue.test: issue.number for issue in task.other_issues if _changes_test(repo_dir, changed, issue.test)}
    already = {*plan.tests, *added_tests(candidate.patch, limit=None)}
    beside, unknown = _beside(repo_dir, candidate.patch)
    for path in unknown:
        checks.append(f"The patch changes `{path}`, and the other tests that use it were not run with it.")
    limit = deadline - _REVIEW_RESERVE_S
    left: list[str] = []
    for test in dict.fromkeys((*beside, *issues)):
        if test in already:
            continue
        # In code, so that GitHub does not link the pull request from that issue: it has not shown that it fixes it.
        named = f"`{test.name or test.file}`" + (f", issue `#{issues[test]}`'s test" if test in issues else "")
        found = plan_for(repo_dir, (test,), scheduled=task.failure.scheduled, job=job)
        if found is None or time.monotonic() > limit:
            left.append(named)
            continue
        once = _once(to_the_end(found, repo_dir) if test.whole_file else found)
        try:
            passed, run = _own_result(once, repo_dir, run_test, limit)
            if passed:
                checks.append(f"The patch changes {named}, which passed with it.")
                continue
            passed, retry = _own_result(once, repo_dir, run_test, limit)
            if passed:
                checks.append(f"The patch changes {named}, which did not pass once and passed once with it.")
                continue
            with _taken_out(repo_dir, candidate.patch):
                baseline = [_own_result(once, repo_dir, run_test, limit) for _ in range(2)]
        except RuntimeError:
            left.append(named)
            continue
        if test.whole_file:
            broken = _new_file_failure(test.file, run, retry, [result for _, result in baseline])
            if broken:
                return f"`{broken}` in `{test.file}` failed twice with your patch and passed without it.\n\n{run.output}"
        before = [passed for passed, _ in baseline]
        if False in before:
            checks.append(f"The patch changes {named}, which does not pass with it or without it.")
        elif True in before:
            # It passed in every run without the patch that gave its result. A run that gave none, a worker
            # that died before the test, is no sign that the test failed before the patch.
            return (
                f"Your patch changes {named}, which passes without your patch and does not pass with it."
                + (f"\n\nIts output with your patch:\n{run.output}" if run.output else "")
            )
        else:
            checks.append(
                f"The patch changes {named}, which does not pass with it. Without it no run gave the test's own "
                "result, so the two were not compared: check that the patch does not break it."
            )
    if left:
        checks.append(f"The patch also changes {', '.join(left)}, which could not be run here.")
    return ""


# A Tcl test the patch adds: ``test "name"`` or ``test {name}`` on an added line. A name built
# from variables is not one ``--only`` can find, and is left out.
_ADDED_TEST_RE = re.compile(r'^\+\s*test\s+(?:"([^"$\[]+)"|\{([^}$\[]+)\})')
# A C unit test the patch adds: ``TEST(Suite, Name)`` or ``TEST_F``. A parameterized one runs
# under names its instantiation builds, and is left out.
_ADDED_UNIT_TEST_RE = re.compile(r"^\+\s*TEST(?:_F)?\(\s*(\w+)\s*,\s*(\w+)\s*\)")


def added_tests(patch: str, *, limit: int | None = MAX_TESTS) -> tuple[FailedTest, ...]:
    """The tests ``patch`` adds, by name and file: Tcl tests under ``tests/``, C unit tests under ``src/unit/``."""
    tests: list[FailedTest] = []
    for path, line in _hunk_lines(patch):
        if path.startswith("tests/") and path.endswith(".tcl"):
            match = _ADDED_TEST_RE.match(line)
            if match:
                tests.append(FailedTest(match.group(1) or match.group(2), path))
        elif path.startswith("src/unit/") and path.endswith(".cpp"):
            match = _ADDED_UNIT_TEST_RE.match(line)
            if match:
                tests.append(FailedTest(f"{match.group(1)}.{match.group(2)}", path))
    return tuple(dict.fromkeys(tests))[:limit]


def _verify_added_tests(
    task: FixTask,
    candidate: FixCandidate,
    repo_dir: str,
    run_test: TestFunc,
    deadline: float,
    checks: list[str],
    job: JobCommands | None,
    planned: tuple[FailedTest, ...] = (),
    once: bool = False,
    reviewed: bool = False,
    took: float = 0.0,
    passed: list[VerifyPlan] | None = None,
) -> str:
    """Run each test the patch adds, and loop it in the little time set aside for that; "" when they pass, else
    feedback for the agent. With ``once``, each is run once and not looped.

    The failing test passing does not show that a test the patch brings with
    it does: an upstream test adapted with its fix can need more than this
    branch has. And one pass does not show that a new test holds: a test the
    bot wrote and ran once failed in the pull request's first CI run. The
    loops share ``_ADDED_LOOPS_S`` between all the added tests and never
    reach into the time of a review that follows them (none does with
    ``reviewed``), so that they cannot cost a fix its round: with none of it
    left a test is run once, as before. With ``reviewed``, each has passed
    once before the review, and one there is no time to run again is named in
    the report; one that hangs (``took``, as in :func:`_verify_with_plan`) goes
    back. A test of ``planned``, the round's own plan, was looped with
    it already.
    """
    # A looped run that stalls is cut off one more ``_ADDED_LOOPS_S`` after the loops were to end
    # (``_verify_with_plan``): that too stays out of the review's time, so the loops end that much before it.
    kept = 0 if reviewed else _REVIEW_RESERVE_S
    loop_until = min(time.monotonic() + _ADDED_LOOPS_S, deadline - kept - _ADDED_LOOPS_S)
    for test in added_tests(candidate.patch, limit=None):
        if test in planned:
            continue
        named = f"`{test.name}` in `{test.file}`"
        plan = plan_for(repo_dir, (test,), scheduled=task.failure.scheduled, job=job)
        if plan is None:
            checks.append(f"The patch adds {named}, which no command here can run.")
            continue
        try:
            failed = _verify_with_plan(
                plan, repo_dir, run_test, deadline, checks, loop_until=None if once else loop_until, once=once, took=took,
                passed=passed,
            )
        except _Hung as hung:
            failed = f"With your change, {hung}"
        except _OutOfTime:
            if not reviewed:
                raise
            checks.append(f"The patch adds {named}, which passed once. No time was left to loop it.")
            continue
        if failed:
            return f"Your patch adds {named}, which does not pass. {failed}"
    return ""


def _verify_product_change(
    task: FixTask,
    candidate: FixCandidate,
    repo_dir: str,
    plan: VerifyPlan,
    run_test: TestFunc,
    deadline: float,
    checks: list[str],
    job: JobCommands | None,
) -> str:
    """Whether a patch that changes product source has a test that fails without that change; feedback when not.

    The failing test usually meets a defect in the product by chance and
    passes most runs with no fix, so its loops cannot show that a change to
    the product is the fix. A test that reaches the defect on purpose can.
    The tests the patch adds or changes, and the failing ones of ``plan``,
    are run once with the whole patch, where they have to pass, and then, by
    the command that passed, with its product change taken out, where one of
    them has to fail every run, as a labelled issue's test has to before its change
    (:mod:`scripts.agent_fix.change`), and by its own result: a run that
    crashed before any test gave one shows nothing. A failing test that
    fails every run is that test already, and the report says which it was.
    Not asked of a port or an adaptation, whose commit was reviewed where it
    merged, of a revision, of a labelled issue's change, nor where the check
    is the job's build.
    """
    product = tuple(path for path in candidate.changed_paths if not is_test_path(path))
    if (
        not product or plan.build_only or candidate.action is not CandidateAction.PATCH or candidate.adapts
        or task.revision is not None or task.request is not None
    ):
        return ""
    paths = ", ".join(f"`{path}`" for path in product)
    added = added_tests(candidate.patch)
    # A change outside every named test is no test of the defect.
    brought = (*added, *(test for test in changed_tests(repo_dir, candidate.patch) if test.name))
    tests = locate_unit_tests(repo_dir, tuple(dict.fromkeys((*brought, *plan.tests)))[:MAX_TESTS])
    own = plan_for(repo_dir, tests, scheduled=task.failure.scheduled, job=job) if tests else None
    if own is None:
        return _NoProof(_UNTESTED_PRODUCT_CHANGE.format(paths=paths, seen="no command here can run a test it adds or changes"))
    reached: list[VerifyPlan] = []
    own = to_the_end(replace(own, single_run=True), repo_dir)
    failed = _verify_with_plan(own, repo_dir, run_test, deadline, [], passed=reached)
    if failed:
        return f"The tests your patch adds or changes have to pass with it. {failed}"
    # From the command that passed with the change: one before it (the test alone, where only its
    # whole file passed) can fail without the change for want of what the tests it skips set up.
    start = reached[0]
    own, runs, failing = failing_without(
        repo_dir, build_approved_patch(repo_dir, product, strict=True), start, run_test, deadline,
    )
    command, first = own.quoted(1), runs[0]
    if not failing:
        output = "" if first.passed else f"\n\nIts output:\n{first.output}"
        if first.passed:
            seen = f"without it, `{command}` passes"
        elif any(_failed_on(own.tests, run) for run in runs):
            seen = f"without it, no test failed every one of {EVIDENCE_RUNS} runs of `{command}`"
        elif first.crashed:
            return _NoProof(_CRASHED_WITHOUT_PRODUCT_CHANGE.format(paths=paths, command=command) + output)
        else:
            seen = (
                f"without it, `{command}` fails, but not on a test's own assertion, and a build that breaks or a "
                "server that does not start shows nothing"
            )
        return _NoProof(_UNTESTED_PRODUCT_CHANGE.format(paths=paths, seen=seen) + output)
    if own is not start:
        # Without the change, that command gave no result for the tests, and a later one ran in its
        # place: before that one's failures count, it has to pass with the change too.
        with_change = _run(run_test, repo_dir, own.command(1), deadline)
        if not (with_change.passed and own.ran(with_change)):
            return _OTHER_COMMAND_WITHOUT_PRODUCT_CHANGE.format(
                paths=paths, first=start.quoted(1), command=command,
            ) + f"\n\nIts output with the change:\n{with_change.output}"
    # Which test it was: one the patch brings, before the failing test, which the patch left as it is.
    added_names, brought_names = {test.name for test in added}, {test.name for test in brought}
    test = min(failing, key=lambda test: (test.name not in added_names, test.name not in brought_names))
    kind = (
        "A test the patch adds" if test.name in added_names else
        "A test the patch changes" if test.name in brought_names else "The failing test"
    )
    checks.append(
        f"{kind}, `{test.name or test.file}`, fails without the change to {paths} "
        f"({EVIDENCE_RUNS} of {EVIDENCE_RUNS} runs) and passes with it."
    )
    return ""


def failing_without(
    repo_dir: str, product: str, plan: VerifyPlan, run_test: TestFunc, deadline: float, *, crashes: bool = False,
) -> tuple[VerifyPlan, list[TestRun], list[FailedTest]]:
    """With the product change ``product`` taken out: the command that reached ``plan``'s tests, its runs, and
    the tests that failed every one of them.

    What shows that a change to the product is what a test checks, for a CI
    fix and for a labelled issue's change alike. The runs go to the end, not
    to the first failure: which tests fail every run is what is asked. None
    failed every run unless ``EVIDENCE_RUNS`` were made, which they are only
    when the first shows a failure. The rule that picks the command is the
    one that counts its runs. With ``crashes``, a crash is a failure too, the
    reading of a labelled issue, whose test may be the report of one; for a CI
    fix it is not, since a tree may simply not start without the change.
    """
    def failed(tests: tuple[FailedTest, ...], run: TestRun) -> bool:
        return _failed_on(tests, run) or (crashes and run.crashed)

    with _taken_out(repo_dir, product):
        own, runs = _runs_before(
            plan, repo_dir, run_test, deadline,
            shows=_shows_failure if crashes else lambda plan, run: _failed_on(plan.tests, run),
        )
    every = len(runs) == EVIDENCE_RUNS and (not crashes or all(_shows_failure(own, run) for run in runs))
    return own, runs, [test for test in own.tests if every and all(failed((test,), run) for run in runs)]


# How many runs in a row a test has to fail on code that should fail it, to
# be a test of that code's defect and not of chance.
EVIDENCE_RUNS = 3


def _runs_before(
    plan: VerifyPlan, repo_dir: str, run_test: TestFunc, deadline: float,
    *, shows: Callable[[VerifyPlan, TestRun], bool] | None = None,
) -> tuple[VerifyPlan, list[TestRun]]:
    """Run ``plan``'s tests on code that should fail them: the plan that reached them, and its runs.

    A plan that cannot run a test alone is followed by its fallbacks, as a
    fix's verification is. One run when it does not show the tests failing,
    else ``EVIDENCE_RUNS``. ``shows`` is whether a run shows them failing:
    by default :func:`_shows_failure`, a labelled issue's reading.
    """
    if shows is None:
        shows = _shows_failure
    while True:
        first = _run(run_test, repo_dir, plan.command(1), deadline)
        if shows(plan, first) or (first.passed and plan.ran(first)) or plan.fallback is None:
            break
        plan = plan.fallback
    if not shows(plan, first):
        return plan, [first]
    return plan, [first, *(_run(run_test, repo_dir, plan.command(1), deadline) for _ in range(EVIDENCE_RUNS - 1))]


def _shows_failure(plan: VerifyPlan, run: TestRun) -> bool:
    """Whether ``run`` failed on the planned tests themselves, or by the server crashing.

    A crash is the failure a crash report's test shows. Anywhere else, one
    that may be the unchanged code's has stopped the run before this is asked
    (:func:`scripts.agent_fix.change._runners`), and any other is the change's.
    """
    return not run.passed and (plan.failed(run) or run.crashed)


def _failed_on(tests: tuple[FailedTest, ...], run: TestRun) -> bool:
    """Whether ``run`` failed, and its output puts the failure on one of ``tests``.

    By the test's own result line, or an exception whose stack names it. For
    a run without a fix's product change, where a crash alone is no
    test failing (the tree may simply not start), and a run that passed
    shows none, whatever lines a retry left in its output.
    """
    return not run.passed and shows_failure_of(run.report, tests, attributed=True)


def _passing(plan: VerifyPlan, runs: list[TestRun]) -> list[FailedTest]:
    """The tests of ``plan`` that ``runs``, each of which shows a failure, do not all show failing."""
    return [
        test for test in plan.tests
        if not all(shows_failure_of(run.report, (test,), attributed=True) or run.crashed for run in runs)
    ]


def changed_lines(patch: str) -> dict[str, set[int]]:
    """For each file ``patch`` changes, the lines of the patched file it changes.

    An added line is its own line; a removed one counts as the line now in
    its place, so a deletion still marks where it was.
    """
    changed: dict[str, set[int]] = {}
    line = 0
    for path, text in _hunk_lines(patch):
        lines = changed.setdefault(path, set())
        if text.startswith("@@"):
            match = _HUNK_RE.match(text)
            line = int(match.group(1)) if match else 0
        elif text.startswith("+"):
            lines.add(line)
            line += 1
        elif text.startswith("-"):
            lines.add(line)
        elif text.startswith(" "):
            line += 1
    return changed


_HUNK_RE = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
# A test's start: Tcl's ``test {name} {`` or ``test "name" {``, and a C unit test's ``TEST_F(Suite, Name)``.
_TEST_START_RE = re.compile(r"^\s*(?:test\s+[{\"]|TEST(?:_[FP])?\s*\()")


def _starts_test(text: str, name: str) -> bool:
    """Whether the source line ``text`` is where the test ``name`` starts."""
    if f"{{{name}}}" in text or f'"{name}"' in text:
        return True
    suite, _, case = name.partition(".")
    return bool(case) and re.search(rf"\(\s*{re.escape(suite)}\s*,\s*{re.escape(case)}\s*\)", text) is not None


def _changes_test(repo_dir: str, changed: dict[str, set[int]], test: FailedTest) -> bool:
    """Whether the ``changed`` lines fall inside ``test``'s own block.

    The block runs from the line that names the test to the line its braces
    close on: what follows it, a blank line or a new test, is not the test's.
    A test whose name is built at run time (``"$cmd operation ..."``) cannot
    be found by its name; a change to its file is then taken to touch it.
    """
    lines = changed.get(test.file)
    if not lines:
        return False
    if not test.name:
        return True  # the whole file is what failed
    try:
        source = Path(repo_dir, test.file).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return True
    blocks = named_blocks(source, test.name)
    if not blocks:
        return True
    return any(start <= line <= end for start, end in blocks for line in lines)


def named_blocks(source: list[str], name: str) -> list[tuple[int, int]]:
    """The first and last lines, counted from 1, of each block in ``source`` of the test ``name``."""
    starts = [number for number, text in enumerate(source, 1) if _TEST_START_RE.match(text)]
    return [
        (start, _block_end(source, start, next((later for later in starts if later > start), len(source) + 1)))
        for start in starts if _starts_test(source[start - 1], name)
    ]


_BRACE_RE = re.compile(r"\\.|[{}]")


def _block_end(source: list[str], start: int, limit: int) -> int:
    """The line the braces opened on line ``start`` close on, counted as Tcl counts them; before ``limit``."""
    depth, opened = 0, False
    for number in range(start, limit):
        for brace in _BRACE_RE.findall(source[number - 1]):
            depth += {"{": 1, "}": -1}.get(brace, 0)
            opened = opened or brace == "{"
        if opened and depth <= 0:
            return number
    return limit - 1


def _verify(
    candidate: FixCandidate,
    repo_dir: str,
    plan: VerifyPlan,
    run_test: TestFunc,
    deadline: float,
    checks: list[str],
    *,
    min_loops: int = 1,
    unfixed: dict[str, TestRun] | None = None,
    once: bool = False,
    kept: float = 0.0,
    took: float = 0.0,
    passed: list[VerifyPlan] | None = None,
) -> str:
    """Run the candidate's tests; "" when they hold, else feedback for the agent.

    The build or an earlier run could leave ignored files the patch does not
    show (a prebuilt server binary that keeps ``make`` from rebuilding), so
    those go first: the build and tests run from source. The plan's notes
    (a stand-in for the job, a run_solo file) go with what ran. With
    ``unfixed``, the loops the candidate passed are also run without it
    (:func:`_without_fix`). With ``once``, the test is run once and no more.
    ``kept`` is the time of what follows the loops, and ``took`` what the
    build and one run took before (:func:`_verify_with_plan`).
    """
    checks.extend(plan.notes)
    _from_source(repo_dir, candidate.patch)
    return _verify_with_plan(
        plan, repo_dir, run_test, deadline, checks, min_loops=min(min_loops, plan.loops),
        patch=candidate.patch, unfixed=None if once else unfixed, once=once, kept=kept, took=took, passed=passed,
    )


def _from_source(repo_dir: str, patch: str) -> None:
    """Make the next build one from source, of ``deps/`` too when ``patch`` changes them."""
    _remove_ignored(repo_dir)
    if any(path.startswith("deps/") for path in changed_lines(patch)):
        _rebuild_dependencies(repo_dir)


def _rebuild_dependencies(repo_dir: str) -> None:
    """Make the next build rebuild ``deps/``.

    Valkey's src/Makefile builds its dependencies only when its saved build
    settings change, and a job's own build output is kept, so a fix under
    ``deps/`` would be verified against the library built without it.
    Without the saved settings, make cleans and rebuilds everything.
    """
    Path(repo_dir, "src", ".make-settings").unlink(missing_ok=True)


def _verify_with_plan(
    plan: VerifyPlan,
    repo_dir: str,
    run_test: TestFunc,
    deadline: float,
    checks: list[str],
    *,
    min_loops: int = 1,
    patch: str = "",
    unfixed: dict[str, TestRun] | None = None,
    passed: list[VerifyPlan] | None = None,
    loop_until: float | None = None,
    once: bool = False,
    kept: float = 0.0,
    took: float = 0.0,
) -> str:
    """The patched code building and its test passing, the way the CI job runs it; feedback when not.

    The build runs first, alone, so a build break is reported as one and the
    test's time is its own. Then the test runs once: with ``--only`` it may
    not run at all, or fail for want of what a skipped test set up
    (integration/replication.tcl, cluster/slave-selection.tcl), so a plan
    whose first run does not pass is followed by its fallbacks, the test's own
    block and then its whole file. The plan that passed once is then looped,
    as many times as fit, and has to pass every loop. With ``unfixed``, those
    loops are then run without ``patch``, the change in the tree. With
    ``passed``, the plan that passed is added to it. With ``loop_until``, for
    a test the patch adds, the loops are those that fit before it, and only
    the test's own failure in them, or a crash of the server, sends the patch
    back: a run of them that the harness or the clock ended says nothing of
    the test. With ``once``, that first run is all: for the session still
    writing the change, and for a reviewer that reads a candidate before it
    is looped. The loops, with ``patch`` and without it, end ``kept`` seconds
    before ``deadline``, for what follows them, unless the fix requires more
    loops than fit before that. A looped run that is stopped by then has
    passed the loops it finished, unless the server crashed in it, or it had
    several times what those and one more take: one hangs then, and the patch
    goes back. Where its output counts none, the first run is the one it
    passed. Only a fix that requires more loops than those is out of time.

    A test that fails by a plan already in ``passed`` gets no fallback: it
    can run that way, since it did before the review.

    A run that hangs is stopped where it has shown it, when that is before
    ``deadline``, so that the author may have a round left to answer it:
    loops after several times what they should take, and with ``took``, what
    the build and one run took before, each of those two (:class:`_Hung`).
    """
    built = _run(run_test, repo_dir, plan.build, deadline, took=took)
    if not built.passed:
        return f"With your change, `{plan.build}` does not pass.\n\nIts output:\n{built.output}"
    if plan.build_only:
        checks.append(f"With the fix, `{plan.build}` passes.")
        return ""
    # ``passed`` holds plans as they were before ``to_the_end``.
    current, planned = to_the_end(plan, repo_dir) if unfixed is not None else plan, plan
    # The first plan whose run showed the test itself failing, with that run.
    own: tuple[VerifyPlan, TestRun] | None = None
    while True:
        first = _run(run_test, repo_dir, current.command(1), deadline, current, took)
        if first.passed and current.ran(first):
            break
        if own is None and current.failed(first):
            own = (current, first)
        passed_before = planned in (passed or ())
        if current.fallback is None or first.timed_out or (passed_before and _shows_failure(current, first)):
            return _not_passing(current, current.quoted(1), 1, first)
        current, planned = current.fallback, planned.fallback or planned
    if once:
        if own is not None and own[0] is not current:
            checks.append(
                f"Run without the rest of its file, the test failed with the fix: `{own[0].quoted(1)}`. "
                "Check that it cannot run without the rest."
            )
        checks.append(f"With the fix, `{current.quoted(1)}` passed 1 loop(s).")
        if passed is not None:
            passed.append(current)
        return ""
    if own is not None and current.single_run:
        # A test that needs what the tests before it set up fails alone and passes in its file, and so does a
        # flaky one whose fix does not hold: one pass does not tell them apart, so the file is run again.
        for _ in range(EVIDENCE_RUNS - 1):
            again = _run(run_test, repo_dir, current.command(1), deadline, took=took)
            # By the test's own result: another test of the file failing is not this one failing.
            if current.failed(again) or not current.ran(again):
                return _not_passing(current, current.quoted(1), 1, again)
        checks.append(
            f"Run without the rest of its file, the test failed with the fix, so the whole file was run "
            f"{EVIDENCE_RUNS} times, and the test passed each. Check that it cannot run without the rest."
        )
    ends = deadline - kept if loop_until is None else min(deadline, loop_until)
    # What follows keeps its time from the loops a fix may have, not from the ones it requires.
    loops = max(
        _loops_that_fit(current, first.seconds, ends), min(min_loops, _loops_that_fit(current, first.seconds, deadline)),
    )
    if loops < min_loops:
        # Nothing is known about the change: the attempt failed, and is retried.
        raise _OutOfTime(f"Only {loops} loop(s) of `{current.quoted(1)}` can be checked. This fix requires {min_loops}.")
    seen: int | None = 1
    stopped = False
    unfinished = f"`{current.quoted(loops)}` passed once, and its loops did not finish: they show nothing of it."
    if loops > 1:
        # Loops slower than the first run are cut off where the time of what follows begins, not left to run to
        # the round's own deadline, unless the fix requires them.
        until = ends if min_loops == 1 else deadline
        if loop_until is not None:
            until = min(deadline, loop_until + _ADDED_LOOPS_S)
        given = min(_timeout(until), _shows_a_hang(loops * first.seconds))
        looped = run_test(repo_dir, current.command(loops), given)
        if loop_until is not None and not looped.passed and not _shows_failure(current, looped):
            checks.append(unfinished)
            return ""
        stopped = looped.timed_out and not _shows_failure(current, looped)
        if not stopped and not (looped.passed and current.ran(looped)):
            return _not_passing(current, current.quoted(loops), loops, looped)
        seen = _loops_seen(current, looped, loops)
        # The loops it finished and one more, or all of them where its output counts none.
        if stopped and given > _TIMES_TOO_LONG * (loops if seen is None else seen + 1) * first.seconds:
            return (
                f"With your change, `{current.quoted(loops)}` passed once in {first.seconds:.0f}s, and then finished "
                f"{'not all' if seen is None else seen} of its {loops} loop(s) in {given // 60} minutes. A loop that waits for ever, or many times "
                f"longer than the first, is the test failing.\n\nIts output:\n{looped.report or looped.output}"
            )
        # The first run is one passed loop, where the output of the stopped one counts none.
        if stopped and (seen or 1) < min_loops:
            raise _OutOfTime(
                f"`{current.quoted(loops)}` did not finish in the time left: it passed {seen or 1} of its {loops} loop(s), "
                f"and this fix requires {min_loops}."
            )
    if stopped and not seen:
        checks.append(unfinished)
    elif seen is None:
        if min_loops > 1:
            raise RuntimeError(f"`{current.quoted(loops)}` cannot confirm {min_loops} loops from its output.")
        checks.append(f"With the fix, `{current.quoted(loops)}` passed, but its output does not count completed loops.")
    else:
        if seen < min_loops:
            raise RuntimeError(f"`{current.quoted(loops)}` shows {seen} of its {loops} loop(s), not {min_loops}.")
        checks.append(
            f"With the fix, `{current.quoted(loops)}` passed {seen} loop(s)"
            + ("." if seen == loops else
               f" of the {loops} asked for before its time was up." if stopped else
               f": its output shows {seen} of the {loops} asked for.")
        )
    if loops < current.loops:
        checks.append(f"One loop takes {first.seconds:.0f}s, so the command requested {loops} of {current.loops} loop(s).")
    if unfixed is not None:
        # The initial one-loop invocation passed even if the later batch reported no count.
        checks.append(_without_fix(patch, repo_dir, current, seen or 1, first.seconds, run_test, ends, unfixed))
    if passed is not None:
        passed.append(current)
    return ""


def _loops_seen(plan: VerifyPlan, result: TestRun, loops: int) -> int | None:
    """Completed loops for the least-repeated test. Whole files have no per-loop result line."""
    if not plan.tests or any(test.whole_file for test in plan.tests):
        return None
    return min(loops, *(loop_counts(result.report, test, loops)[1] for test in plan.tests))


def _without_fix(
    patch: str,
    repo_dir: str,
    plan: VerifyPlan,
    passed: int,
    seconds: float,
    run_test: TestFunc,
    deadline: float,
    unfixed: dict[str, TestRun],
) -> str:
    """What the ``passed`` loops of ``plan`` do with ``patch`` taken out of the tree, as a line of the report.

    A test that fails once in hundreds of runs passes its loops without any
    fix, so passing them does not show that the fix is why. The same command
    runs once more without the patch, to the end of its loops and not to the
    first that fails, so that each failing loop is counted. As many loops as
    the fix passed, when one took ``seconds``, or as many as fit in the time
    a looped run may take before ``deadline``, where the time of what follows
    begins (:func:`_passes`). No result sends the fix back, since a flaky
    test rarely fails on demand: the line says what was seen. ``unfixed``
    keeps each run for the later rounds, where the code without the fix is
    the same.
    """
    available = min(_LOOP_BUDGET_S, deadline - time.monotonic())
    if available < max(seconds, _LEAST_S):
        return "No time was left to run the same loops without the fix."
    loops = min(passed, _loops_that_fit(plan, seconds, deadline))
    command = plan.command(loops)
    if command not in unfixed:
        try:
            run_git(repo_dir, "apply", "-R", "--check", "--whitespace=nowarn", "-", input=patch)
        except subprocess.CalledProcessError:
            # The build or the tests changed the files the fix is in, which the caller sends back.
            return "The tree no longer holds the fix as it was made, so the loops were not run without it."
        with _taken_out(repo_dir, patch):
            unfixed[command] = run_test(repo_dir, command, int(available))
    result = unfixed[command]
    if result.timed_out:
        return f"Without the fix, the same {loops} loop(s) did not finish in the time for them, so nothing was compared."
    # A run that passed failed no loop, whatever lines a retry left in its output.
    counts = [] if result.passed else [
        (test, *loop_counts(result.report, test, loops)) for test in plan.tests if not test.whole_file
    ]
    if any(failed for _test, failed, _ran in counts):
        return "Without the fix, " + " and ".join(
            f"{f'`{test.name}`' if len(counts) > 1 else 'the test'} failed {failed} of {ran} loop(s)"
            for test, failed, ran in counts if ran
        ) + f"; with it, 0 of {passed}."
    if result.passed and plan.ran(result):
        seen = _loops_seen(plan, result, loops)
        if seen is None:
            return "Without the fix, the command passed once too, so this run does not show that the fix works."
        return (
            (f"Without the fix, the same {loops} loop(s) did not fail either"
             if seen == loops else
             f"Without the fix, the same command shows {seen} of its {loops} loop(s), and none of them failed")
            + ", so passing them does not show that the fix works."
        )
    if plan.failed(result):
        # A valgrind or sanitizer report, or an exception that ended the run, is no one loop's.
        return f"Without the fix, the same {loops} loop(s) did not pass; with it, they did."
    return "Without the fix, the same command could not run the failing test, so nothing was compared."


def _run(
    run_test: TestFunc, repo_dir: str, command: str, deadline: float, plan: VerifyPlan | None = None, took: float = 0.0,
) -> TestRun:
    """One run of ``command``, which has to end in time, unless ``plan``'s test failed before it was stopped.

    With ``took``, the seconds it needed before, it hangs when it is stopped
    after several times those (:class:`_Hung`), by ``deadline`` or before.
    """
    given = _timeout(deadline)
    if took:
        given = min(given, _shows_a_hang(took))
    result = run_test(repo_dir, command, given)
    if result.timed_out and not (plan is not None and plan.failed(result)):
        if took and given > _TIMES_TOO_LONG * took:
            raise _Hung(
                f"`{command}` had not ended after {given // 60} minutes. Before the review, the build and one run of the "
                f"tests took {took:.0f}s together: it waits for something that does not come."
            )
        # Nothing is known about the change, and nothing the agent can do
        # about it: the attempt failed, and is retried.
        raise _OutOfTime(f"`{command}` did not finish in the time left ({result.output}).")
    return result


# How much slower a run may be than the one it is measured by, on a busier machine say, before it hangs.
_TIMES_TOO_LONG = 3


def _shows_a_hang(expected: float) -> int:
    """The seconds after which a run that was ``expected`` to take so many hangs.

    Not before runtest's own watchdog has had its time: it says which test
    hangs, where a run stopped from outside says nothing.
    """
    return int(_TIMES_TOO_LONG * expected) + MAX_RUNTEST_TIMEOUT_S + 5 * 60


def _loops_that_fit(plan: VerifyPlan, seconds: float, deadline: float) -> int:
    """The plan's loops, or as many as fit in the time for them when one loop took ``seconds``."""
    available = min(_LOOP_BUDGET_S, deadline - time.monotonic())
    return max(1, min(plan.loops, int(available // max(seconds, 1.0))))


def _not_passing(plan: VerifyPlan, command: str, loops: int, result: TestRun) -> str:
    """The agent's feedback for a run that did not pass the failing test."""
    if result.passed:
        return (
            f"With your change, `{command}` passed without running the failing test. "
            "Do not rename, skip, or tag out the test: fix why it fails. When the test cannot apply where it "
            "failed, refuse, and say which tag it needs and why.\n\n"
            f"Its output:\n{result.output}"
        )
    if plan.failed(result):
        return (
            f"With your change, the failing test still fails within {loops} loop(s): `{command}`.\n\n"
            f"Its output:\n{result.report if result.timed_out else result.output}"
        )
    if result.timed_out:
        return (
            f"With your change, the server crashed within {loops} loop(s) of `{command}`, which was then stopped.\n\n"
            f"Its output:\n{result.report}"
        )
    return (
        f"With your change, `{command}` could not run the tests (a server or test client "
        "failing outside the test).\n\n"
        f"Its output:\n{result.output}"
    )


def _apply_port(repo_dir: str, commit: str) -> str:
    """Cherry-pick ``commit`` into the working tree and return its patch.

    The publisher's own checks (merged on the default branch, not already
    here, not a merge) run first. Raises ``PortNotApplied`` with the reason,
    after restoring the tree.
    """
    try:
        check_port(Path(repo_dir), commit, "HEAD")
    except (PushRefused, PushFailed) as exc:
        raise PortNotApplied(str(exc)) from exc
    try:
        run_git(repo_dir, "cherry-pick", "--no-commit", commit)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        reason = cherry_pick_refusal(Path(repo_dir), commit) if isinstance(exc, subprocess.CalledProcessError) else ""
        restore(repo_dir)
        detail = " ".join(str(getattr(exc, "stderr", "") or exc).split())[:500]
        raise PortNotApplied(reason or f"Refusing to port {commit[:12]}: {detail}") from exc
    patch = git_output(repo_dir, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD")
    if not patch.strip():
        restore(repo_dir)
        raise PortNotApplied(f"Refusing to port {commit[:12]}: it changes nothing on the working commit.")
    return patch


class PortNotApplied(Exception):
    """A port that cannot be cherry-picked onto the working commit."""


def restore(repo_dir: str) -> None:
    """Reset the working tree to the working commit, keeping ignored build output."""
    for args in (("cherry-pick", "--quit"), ("reset", "--hard", "--quiet", "HEAD"), ("clean", "-fdq")):
        try:
            run_git(repo_dir, *args)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            logger.warning("Could not run git %s to reset the tree", " ".join(args))


@contextmanager
def _taken_out(repo_dir: str, patch: str) -> Iterator[None]:
    """The working tree without ``patch``, and as it was before on the way out.

    Not by ``patch`` alone: a build without it may write the files it is in.

    A patch under ``deps/`` makes the next build on either side rebuild them:
    the run without it must not link the library built with it, nor a later
    run the one built without.
    """
    in_deps = any(path.startswith("deps/") for path in changed_lines(patch))
    before = tree_patch(repo_dir)
    run_git(repo_dir, "apply", "-R", "--whitespace=nowarn", "-", input=patch)
    try:
        if in_deps:
            _rebuild_dependencies(repo_dir)
        yield
    finally:
        _hold(repo_dir, before)
        if in_deps:
            _rebuild_dependencies(repo_dir)


def _remove_ignored(repo_dir: str) -> None:
    """Remove every ignored file, except a job's own that are still as its setup left them."""
    try:
        kept = json.loads(Path(repo_dir, ".git", _KEPT_FILES).read_text(encoding="utf-8", errors="surrogateescape"))
    except FileNotFoundError:
        run_git(repo_dir, "clean", "-fdXq")
        return
    for path in _ignored_files(repo_dir):
        target = Path(repo_dir, path)
        if kept.get(path) != _digest(target):
            target.unlink(missing_ok=True)


def _timeout(deadline: float) -> int:
    """What a verification or review may use: the rest of the deadline.

    A looped verification (40 loops of a flaky test, or valgrind) can need
    more than one test command's default; the deadline already bounds it.
    """
    return max(_LEAST_S, int(deadline - time.monotonic()))


def _checked_candidate(
    task: FixTask, repo_dir: str, original_head: str, candidate: FixCandidate, *,
    upstream_first: bool = False, reject: RejectFunc | None = None, asked: bool = False,
) -> FixCandidate:
    """``candidate`` with its patch built from the checkout, or a refusal.

    A commit is a refusal: the agent broke the one rule its checkout depends
    on. Anything else wrong with what it handed back raises
    :class:`_Rejected`, which goes back to it like a failing test. With
    ``upstream_first``, a patch's claim to adapt a merged upstream commit is
    kept only when code finds it does; otherwise the patch is the bot's own,
    which on a backport branch may change tests and the harness only.
    ``reject`` is the caller's own rule for what the candidate may not be.
    A fix written here for the default branch also goes back, once, with the
    places that still hold what it replaces (:func:`_left_standing`): with
    ``asked``, its author has been asked about them, and what the patch
    leaves is said in its ``verification``, for the reviewer.

    The patch is what the working tree holds, not what the agent listed: a
    file it changed and did not list is published with the rest and pointed
    out to the reviewer, rather than costing a round.
    """
    current_head = git_output(repo_dir, "rev-parse", "HEAD").strip()
    if current_head != original_head:
        return _refusal(_COMMITTED)

    changed_paths = worktree_changed_paths(repo_dir, strict=True)
    linked = ""
    if candidate.withdrawn and not candidate.instead:
        raise _Rejected(_NOTHING_INSTEAD)
    if task.revision is not None:
        # Whatever the answer is, a patch or none: a thread with no reply was posted "does not say how
        # it answers this comment", after the push. Nothing is pushed past a thread that has none: a
        # reply may say that the request is not done here, and why, but it has to be there.
        answered = {reply.node_id for reply in candidate.replies}
        unanswered = [thread.node_id for thread in task.revision.threads if thread.node_id not in answered]
        if unanswered:
            raise _Reworded(_UNANSWERED.format(threads=", ".join(f"`{thread}`" for thread in unanswered)) + _ANSWER_EACH)
        linked = _linked(candidate, "opening")
        if linked and candidate.action is CandidateAction.REFUSE:
            # A patch's is sent back with what else is wrong with the patch, below.
            raise _Reworded(linked)
        edits = bool(candidate.opening) or bool(candidate.title and candidate.title != task.revision.title)
        claimed = [reply.node_id for reply in candidate.replies if reply.depends_on_pr_edit]
        if claimed and not edits and not candidate.withdrawn:
            # Posted as it is, the reply would say the title or the description was written again, with no edit made.
            raise _Reworded(_NO_EDIT.format(threads=", ".join(f"`{thread}`" for thread in claimed)))
    if candidate.action is CandidateAction.REFUSE:
        # Only a pull request the agent was shown can be the one that fixes it.
        shown = {fix.number for fix in task.open_fixes}
        # With a conflict, also where the author cleaned the tree first: the report has to say that it is still there.
        edited = bool(changed_paths or task.target.conflicting_head)
        if edited and task.revision is not None and not candidate.withdrawn:
            candidate = _keep_pr_text(task, candidate)
        return replace(
            candidate, patch="", changed_paths=(), port_commit="", adapts="", validation="",
            open_fix=candidate.open_fix if candidate.open_fix in shown else 0, agent_refused=True,
            # Only where the author was asked for it: a release branch, which takes no product change of its own.
            needs_upstream=candidate.needs_upstream if upstream_first and task.policy is FixPolicy.BACKPORT else "",
        )
    if not candidate.failing_check:
        # The job is what failed, whatever else the agent left out.
        candidate = replace(candidate, failing_check=task.failure.job_name)

    capabilities = target_capabilities(task.target.kind)
    if not capabilities.allows(candidate.action):
        raise _Rejected(
            f"The {candidate.action.value} action is not supported for "
            f"a {task.target.kind.value} target."
        )
    patch = ""
    if candidate.action is CandidateAction.PATCH:
        if not changed_paths:
            raise _Rejected("You chose `patch` but changed no files.")
        try:
            patch = build_approved_patch(repo_dir, changed_paths, strict=True)
        except EmptyPatch:
            raise _Rejected("You chose `patch` but your changes make an empty patch.")
    out_of_scope = reject(candidate, repo_dir, changed_paths, patch) if reject is not None else ""
    if out_of_scope:
        raise _Rejected(out_of_scope)
    if candidate.action is CandidateAction.PORT:
        if changed_paths:
            raise _Rejected("You mixed an upstream port with working-tree edits: choose one.")
        if not is_full_sha(candidate.port_commit):
            raise _Rejected("The proposed upstream port is not a full commit SHA.")
        return replace(candidate, patch="", changed_paths=(), adapts="", validation="")

    adapts = ""
    if upstream_first and _adapts(repo_dir, candidate.adapts, changed_paths, patch):
        adapts = candidate.adapts
    product = tuple(path for path in changed_paths if not is_test_path(path))
    if upstream_first and task.policy is FixPolicy.BACKPORT and product and not adapts:
        raise _Rejected(_PRODUCT_NEEDS_UPSTREAM.format(paths=", ".join(f"`{path}`" for path in product)))
    # A reviewer's own words decide a revision, and a merged commit is not written here. A fixed sleep
    # is the one thing a revision is held to as well: asked for a wait in place of a sleep, another
    # sleep in its place is the same sleep. Not a sleep the base branch's test
    # had: a reviewer who asks for a test to go back to what it was gets it. The summary opens the
    # description of a pull request the fix opens (``agent._OPENING``), whoever wrote its change. Sent
    # back together, so that one answer can put all of it right.
    opens = task.target.kind is TargetKind.DRAFT_PR
    if task.revision is not None:
        left_marked = sorted({path for path, line in _hunk_lines(patch) if _MARKER_RE.match(line)})
        if task.target.conflicting_head and left_marked:
            raise _Rejected(_STILL_MARKED.format(paths=", ".join(f"`{path}`" for path in left_marked)))
        sleep = _fixed_sleep(patch) and _fixed_sleep(patch, _held_before(task, repo_dir))
        found: tuple[str, ...] = (sleep, linked)
    elif adapts:
        found = (_linked(candidate, "summary", opens),)
    else:
        found = (_test_lint(patch), _linked(candidate, "summary", opens))
    sent_back = "\n\n".join(filter(None, (*found, _names_a_field(candidate))))
    # A fix for the default branch is to reach every test that has the fault, where a release branch takes as
    # little as the failure allows. Its author is asked once about the copies it leaves, with whatever else is
    # sent back; what it leaves after that, the review judges with the author's notes.
    left = (
        _left_standing(repo_dir, patch)
        if not adapts and task.revision is None and task.request is None and task.policy is FixPolicy.GENERAL else []
    )
    if left and not asked:
        sent_back = "\n\n".join(filter(None, (sent_back, _STILL_STANDS.format(places="\n".join(
            f"- `{file}` line {number}{f', in `{test}`' if test else ''}: `{text}`" for file, number, test, text in left
        )))))
    # A change that leaves the server's code alone says the server is right: its author says why, for the
    # reviewer. Asked of the sessions whose prompt has the field, and not of a commit merged upstream.
    owes_account = not adapts and task.revision is None and task.request is None and not _server_source(product)
    if owes_account and not candidate.server_behaviour:
        # With whatever else is sent back, so that one answer can put both right.
        release = upstream_first and task.policy is FixPolicy.BACKPORT
        sent_back = "\n\n".join(filter(None, (
            sent_back, _SERVER_IS_RIGHT + (_SERVER_FIX_UPSTREAM if release else _SERVER_FIX_HERE),
        )))
    if sent_back:
        # A sleep is what the fix does, and costs its round. How a comment or the cause is written does not,
        # nor does what the patch leaves as it was: nothing has been run on it.
        raise (_Rejected if sent_back.startswith(_ADDS_SLEEP) else _Reworded)(sent_back)
    patch_limit = capabilities.patch_limit
    if len(patch) > patch_limit:
        raise _Rejected(
            f"The generated patch is too large to publish safely "
            f"({len(patch)} > {patch_limit} characters)."
        )
    return replace(
        candidate,
        patch=patch,
        changed_paths=changed_paths,
        port_commit="",
        # Only a checked claim is kept, and reported.
        adapts=adapts,
        # The reviewer reads it for a patch that owes it, and for no other.
        server_behaviour=candidate.server_behaviour if owes_account else "",
        # What the patch leaves as it was: code's own finding, which the reviewer reads beside what the
        # author says of it.
        verification=_LEFT_STANDING.format(
            places=", ".join(f"`{file}:{number}`" for file, number, *_ in left),
        ) if left else candidate.verification,
    )


def _server_source(product: tuple[str, ...]) -> tuple[str, ...]:
    """The paths of ``product`` that are the server's code: not documentation, which no test runs."""
    return tuple(path for path in product if not path.lower().endswith((".md", ".rst")))


# What reviewers sent back most often, checked here and not left to the agent's
# instructions: of the bot's 25 open pull requests, 14 added a comment longer
# than this to a Tcl test, and 2 a fixed sleep. A helper's comment was among
# them, so the files under ``tests/`` that hold helpers are held to it too.
_MAX_COMMENT_LINES = 3
_LONG_COMMENT = (
    "Your patch adds a comment of {lines} lines to `{path}`. Say why in at most three lines, or leave it "
    "out: the diagnosis and the reasoning go in your answer, not in the code."
)
# ``after 100`` or ``after $delay`` on its own: with a script after it, it is a timer.
_SLEEP_RE = re.compile(r"(?:^|[;{\[]\s*)after\s+(?:\d+|\$\{?\w+\}?)\s*(?:$|[;}\]])")
_ADDS_SLEEP = "Your patch adds a fixed sleep to"
# What a fixed sleep is sent back with: the repository's own ways to do without one.
_WAIT_ON_STATE = (
    "A number of milliseconds passes differently on every machine: wait for what the server or a client reports "
    "once the operation is done (a reply, an `INFO` field, a log line), or hold the moving part still "
    "(`pause_process`, a `DEBUG` pause). When nothing reports it, add no wait on time: a test the base branch "
    "has keeps the timing it has there, and your answer says which state is missing."
)
_FIXED_SLEEP = _ADDS_SLEEP + " `{path}` (`{line}`). " + _WAIT_ON_STATE


# What the author quotes, from a log or the code, is not the author's own voice.
_QUOTED_RE = re.compile(r"`[^`]*`|\"[^\"]*\"|(?<![A-Za-z])'[^']*'(?![A-Za-z])")


# What a patch's author writes is published under the patch, for people who never saw the answer it was a field of.
_FIELD_NAME_RE = re.compile(rf"\b(?:{'|'.join(sorted(ANSWER_FIELDS))})\b")
_NAMES_A_FIELD = (
    "Your {field} names `{name}`, a field of this answer. It is published for maintainers, who have no such "
    "field: say what it holds, or leave it out."
)


def _names_a_field(candidate: FixCandidate) -> str:
    """Where a text of ``candidate`` that is published names a field of its answer, for its author; "" when none does."""
    for field in ("summary", "root_cause", "reasoning", "validation"):
        name = _FIELD_NAME_RE.search(getattr(candidate, field))
        if name:
            return _NAMES_A_FIELD.format(field=f"`{field}`", name=name.group(0))
    return ""


def _test_lint(patch: str) -> str:
    """What ``patch`` adds to the Tcl tests that is sent back to its author, all of it together; "" when nothing.

    A fixed sleep first: it is what the fix does, and a comment is how it is written.
    """
    return "\n\n".join(filter(None, (_fixed_sleep(patch), _long_comment(patch))))


def _tcl_lines(patch: str) -> list[tuple[str, str, bool]]:
    """Each hunk line of ``patch`` with its file, and whether it is new to a Tcl file under ``tests/``.

    New is added and not only moved. A line the patch also takes out of the
    same file is the one it took out, re-indented under a loop or further
    down the test say, once for each time it takes it out. A comment may
    move anywhere in its file. A sleep may not move into another test: that
    test waits on time where it did not. The test is the one whose first
    line the patch last shows above the line, in whichever hunk: between two
    places in one test there is no other. After a hunk that adds, takes out
    or renames a test, the next is in one that the patch does not name. A
    lone brace or a blank line says nothing, and is new.
    """
    keyed: list[tuple[str, str, tuple[str, str, str]]] = []
    file, before, after = "", "", ""
    for path, line in _hunk_lines(patch):
        text = line[1:].strip()
        if path != file:
            file, before, after = path, "", ""
        if line.startswith("@@") and before != after:
            # Each hunk's own: not the test that a line above it was in.
            before = after = line
        if _TEST_START_RE.match(line[1:]):
            before = before if line.startswith("+") else text
            after = after if line.startswith("-") else text
        test = "" if text.startswith("#") else before if line.startswith("-") else after
        keyed.append((path, line, (path, test, text)))
    moved = Counter(key for _path, line, key in keyed if line.startswith("-") and len(key[2]) > 3)
    lines = []
    for path, line, key in keyed:
        new = line.startswith("+") and path.startswith("tests/") and path.endswith(".tcl")
        if new and moved[key]:
            moved[key] -= 1
            new = False
        lines.append((path, line, new))
    return lines


def _long_comment(patch: str) -> str:
    """Where ``patch`` adds a comment longer than ``_MAX_COMMENT_LINES`` to a Tcl file under ``tests/``, for its author.

    A test's or a helper's, the one that documents a ``proc`` too. A comment
    the patch only moves is not new (:func:`_tcl_lines`). The comment that a
    file the patch adds opens with says what the file covers, and is as long
    as that takes: every other comment of the file is held to the length.
    """
    comment, opening = 0, False
    for path, line, new in (*_tcl_lines(patch), ("", "", False)):
        if line.startswith("@@"):
            opening = line.startswith("@@ -0,0 ")
        elif new and line[1:].strip().startswith("#"):
            if not opening:
                comment, commented = comment + 1, path
            continue
        else:
            opening = False
        if comment > _MAX_COMMENT_LINES:
            return _LONG_COMMENT.format(lines=comment, path=commented)
        comment = 0
    return ""


_MARKER_RE = re.compile(r"\+(?:<{7}|>{7}) ")
_STILL_MARKED = "Your patch leaves conflict markers in {paths}. Resolve each of those places."


def _fixed_sleep(patch: str, restored: Iterable[tuple[str, str]] = ()) -> str:
    """Where ``patch`` adds a fixed sleep to a Tcl test, for its author; "" when it adds none.

    A sleep the patch only moves is not new (:func:`_tcl_lines`). Nor is one
    of ``restored``, each a file and its line, which a revision puts back as
    the base branch has it.
    """
    back = set(restored)
    for path, line, new in _tcl_lines(patch):
        added = line[1:].strip()
        if new and (path, added) not in back and not added.startswith("#") and _SLEEP_RE.search(added):
            return _FIXED_SLEEP.format(path=path, line=added)
    return ""


def _held_before(task: FixTask, repo_dir: str) -> set[tuple[str, str]]:
    """The lines a revision's patch may add without their being new, each with its file.

    They are the ones the pull request took out of its base branch, and, where
    the patch is its whole change (``FixTarget.conflicting_head``), the ones it added.
    """
    signs = ("-", "+") if task.target.conflicting_head else ("-",)
    return {(path, line[1:].strip()) for path, line in _hunk_lines(own_change(task, repo_dir)) if line.startswith(signs)}


# What reviewers asked of the bot's fixes more often than anything else: the same fix in the tests beside the
# one that failed, which were copied from it or it from them. The guide, the prompt and the reviewer's
# instructions all ask for it, and a fix still left them in two replays of three. A line shorter than
# ``_SAYS_ENOUGH`` (``} else {``, ``r flushall``) stands next to anything, and two lines that stand together
# in more than ``_MAX_COPIES`` places are how the suite writes a thing, not one test copied. Of 83 patches
# the bot pushed, 8 leave such a place: in 3 a maintainer asked for it on the pull request, in 4 the place
# holds the same lines for the same purpose and nobody asked, and 1 is another wait altogether. Shorter
# lines add 4 patches, each for a line beside ``} else {`` (a ``fail`` under another wait, a helper's own
# body), and no limit on the places adds one for the two ``set`` lines that open a hundred tests.
_SAYS_ENOUGH = 12
_MAX_COPIES = 10
_LEAVES_COPIES = (
    "Your patch replaces lines that still stand, next to the same line as where you replaced them, in other places:"
)
_STILL_STANDS = _LEAVES_COPIES + (
    "\n{places}\nA test copied from the one that failed makes the same assumption. Make the same fix "
    "in each of these that has the fault, in this patch, and say in `validation` why each one you leave is "
    "different."
)
_LEFT_STANDING = (
    "The patch replaces lines that still stand, next to the same line, at {places}: check whether each has "
    "the fault the patch fixes, and what the author's notes say of it."
)


def _left_standing(repo_dir: str, patch: str) -> list[tuple[str, int, str, str]]:
    """Where test code still holds a line that ``patch`` replaces: its file, line number, test and text.

    What to look for comes from the patch and from nothing else: a line of
    code it takes out of a test file and does not put back, together with
    the line that stood next to it, above or below. Alone, a line is in the
    tests many times over; where the two still stand together, one test was
    copied from the other, and the fault with it. The tests are read under
    the patched files' own top directory, since a reviewer has named such a
    place in another directory. A place inside a test the patch changes is
    not one: its author has just rewritten that test. Nothing is found for a
    patch that only adds lines: what it adds them next to is any code at all.
    """
    added = changed_text(patch, "+")
    # Two lines that stood together before the patch: which of them, the first or the second, it replaces.
    pairs: dict[tuple[str, str], int] = {}
    trees: set[tuple[str, str]] = set()
    base: list[tuple[str, bool]] = []
    for path, line in (*_hunk_lines(patch), ("", "@@")):
        if line.startswith("@@"):
            for (above, replaced), (below, also) in zip(base, base[1:]):
                if (replaced or also) and min(len(above), len(below)) >= _SAYS_ENOUGH:
                    pairs.setdefault((above, below), 0 if replaced else 1)
            base.clear()
        elif line[:1] in (" ", "-") and line[1:].strip() and is_test_path(path):
            text = line[1:].strip()
            base.append((text, line[0] == "-" and text not in added and not _only_a_comment(text, path)))
            if Path(path).suffix:
                # The files of its kind, by their extension: with none, every file under the tests would be read.
                trees.add((Path(path).parts[0], Path(path).suffix))
    changed = changed_lines(patch)
    # Each place the two stand together: None for one inside a test the patch changes.
    found: dict[tuple[str, str], list[tuple[str, int, str, str] | None]] = {}
    for top, suffix in sorted(trees):
        for tested in sorted(Path(repo_dir, top).rglob(f"*{suffix}")):
            file = tested.relative_to(repo_dir).as_posix()
            if not is_test_path(file) or not _inside_checkout(repo_dir, tested) or not tested.is_file():
                continue
            source = tested.read_text(encoding="utf-8", errors="replace").splitlines()
            starts = [number for number, text in enumerate(source, 1) if _TEST_START_RE.match(text)]
            code = [(number, text.strip()) for number, text in enumerate(source, 1) if text.strip()]
            for upper, lower in zip(code, code[1:]):
                which = pairs.get((upper[1], lower[1]))
                if which is None:
                    continue
                number, text = (upper, lower)[which]
                # The test whose block holds the line, when one does.
                begin = max((start for start in starts if start <= number), default=0)
                until = min((start for start in starts if start > number), default=len(source) + 1)
                end = _block_end(source, begin, until) if begin else 0
                own = number <= end and any(begin <= at <= end for at in changed.get(file, ()))
                test = source[begin - 1].strip().rstrip("{").strip() if number <= end else ""
                found.setdefault((upper[1], lower[1]), []).append(None if own else (file, number, test, text))
    left = sorted({place for places in found.values() if len(places) <= _MAX_COPIES for place in places if place})
    # In all, too: a patch that takes a test or a file out whole leaves each of its lines standing in every copy.
    return left if len(left) <= _MAX_COPIES else []


# A link in the paragraphs that open a description. They are the squash commit's message, where a link is
# written out as its address: "(run (https://...))" in the middle of a sentence.
_LINK_RE = re.compile(r"https?://[^\s)\]>]+")
_LINKED = (
    "Your {field} holds a link (`{link}`). It opens the pull request's description and becomes the commit "
    "message: say it in words and leave the link out."
)


def _linked(candidate: FixCandidate, field: str, opens: bool = True) -> str:
    """Where ``candidate``'s ``field``, the opening of a description, holds a link, for its author; "" when not.

    An address the text quotes, in backticks or quotation marks, is what a
    log or a command said and not a link: it is published as it is.
    """
    link = _LINK_RE.search(_QUOTED_RE.sub("", getattr(candidate, field))) if opens else None
    return _LINKED.format(field=field, link=link.group(0).rstrip(".,;:")) if link else ""


# How much of an adapting patch must be its upstream commit's change: of the
# lines it adds, or of the lines it removes. Of the fixes pushed to backport
# branches, the one real port shared all of its added lines with an upstream
# commit and no hand-written one more than a sixth, though each changed a
# file that 3 to 175 unported upstream commits change. An adaptation may
# share few added lines (another encoding to assert, a wider tolerance, its
# own comment: 12% in one that a reviewer accepted) but it replaces the lines
# its commit replaces.
_MIN_ADAPTED_SHARE = 0.5


def _adapts(repo_dir: str, commit: str, changed_paths: tuple[str, ...], patch: str) -> bool:
    """Whether ``patch`` adapts ``commit``, a merged upstream change.

    The commit has to pass what a port must (merged on the default branch,
    not on this one), and the patch has to be mostly that commit's change to
    the same files: naming a commit that only touches the file adapts nothing.
    """
    if not is_full_sha(commit):
        return False
    try:
        check_port(Path(repo_dir), commit, "HEAD")
        upstream = git_output(
            repo_dir, "show", "--no-ext-diff", "--no-textconv", "--format=", commit, "--", *changed_paths,
        )
    except (PushRefused, PushFailed, subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        logger.info("The patch does not adapt %s: %s", commit[:12], exc)
        return False

    def shared(sign: str) -> float:
        ours = changed_text(patch, sign)
        return len(ours & changed_text(upstream, sign)) / len(ours) if ours else 0.0

    return max(shared("+"), shared("-")) >= _MIN_ADAPTED_SHARE


def is_test_path(path: str) -> bool:
    """Whether ``path`` is test code or the test harness, not product source (Valkey: ``tests/``, ``src/unit/``)."""
    return any(part in ("tests", "test", "unit") for part in Path(path).parts[:-1])


def changed_text(diff: str, sign: str) -> set[str]:
    """The lines a diff adds (``+``) or removes (``-``), without their indentation; a lone brace or blank says nothing."""
    return {
        text for text in (line[1:].strip() for line in diff.splitlines()
                          if line.startswith(sign) and not line.startswith(sign * 3))
        if len(text) > 3
    }


def run_test_command(
    repo_dir: str, command: str, timeout: int, *, offline: bool = False, quiet: bool = False,
) -> TestRun:
    """Run ``command`` in ``repo_dir`` as the isolated account.

    ``offline`` keeps it off the network, and ``quiet`` keeps a failing
    command's output out of the log: the caller decides whether it may be shown.
    """
    env = filter_env(PROCESS_BASICS)
    argv = ["bash", "-c", command]
    user = isolated_user()
    if offline and not user:
        raise RuntimeError("a command is kept off the network as the isolated account, which is not set up")
    started = time.monotonic()
    try:
        if user:
            with handed_to(user, Path(repo_dir)) as home:
                invocation = as_user(user, env, argv, home=home, cwd=repo_dir, network=not offline)
                result = _run_in_own_group(
                    list(invocation.argv),
                    None,
                    invocation.env,
                    timeout,
                    user=user,
                )
        else:
            result = _run_in_own_group(argv, repo_dir, env, timeout)
    except subprocess.TimeoutExpired as stopped:
        logger.info("Test command timed out after %ds%s", timeout, "" if quiet else f": {command}")
        # What it had printed by then: a looped run shows the loops it finished.
        printed = strip_ansi(((stopped.output or b"") + (stopped.stderr or b"")).decode("utf-8", errors="replace"))
        return TestRun(
            passed=False, output=f"timed out after {timeout}s", report=failure_report(printed), timed_out=True,
            crashed=shows_crash(printed),
        )
    seconds = time.monotonic() - started
    output = strip_ansi((result.stdout + result.stderr).decode("utf-8", errors="replace"))
    logger.info("Test command exited %d after %.0fs%s", result.returncode, seconds, "" if quiet else f": {command}")
    excerpt = _excerpt(output)
    if result.returncode != 0 and not quiet:
        _log_failed_output(excerpt)
    return TestRun(
        passed=result.returncode == 0,
        output=excerpt,
        report=failure_report(output),
        seconds=seconds,
        crashed=result.returncode != 0 and shows_crash(output),
    )


def _run_in_own_group(
    argv: list[str], repo_dir: str | None, env: dict[str, str] | None, timeout: int, *, user: str = "",
) -> subprocess.CompletedProcess[bytes]:
    """Run ``argv``; on timeout kill its whole process group, not just the shell.

    A command run as ``user`` sits under root's sudo or runuser, which this
    process may not signal: everything that account runs is killed instead.
    """
    process = subprocess.Popen(
        argv, cwd=repo_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if user:
            kill_all(user)
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            # A process that left the group may still hold the pipes.
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _excerpt(output: str) -> str:
    """The first failure report and the end of ``output``, within the size limit.

    ``--dump-logs`` prints every server's log after a failure, so the tail
    alone would hide the ``[err]`` line that says what failed.
    """
    if len(output) <= _TEST_OUTPUT_CHARS:
        return output
    tail = output[-_TEST_OUTPUT_CHARS // 2:]
    # A build break has no test report: its first compiler error says what broke.
    found = [at for at in (output.find(marker) for marker in (*FAILURE_MARKERS, ": error: ")) if at >= 0]
    if not found:
        return output[-_TEST_OUTPUT_CHARS:]
    at = min(found)
    start = max(0, output.rfind("\n", 0, max(0, at - 500)) + 1)
    head = output[start:start + _TEST_OUTPUT_CHARS // 2]
    return f"{head}\n[... output trimmed ...]\n{tail}"


def _keep_pr_text(task: FixTask, candidate: FixCandidate) -> FixCandidate:
    """A refusal after unpublished edits can only describe the existing pull request.

    With a conflict the author's summary stays: it says why the conflict does, which no thread's reply does.
    """
    assert task.revision is not None
    message = "The pull request's title and description were kept because no patch was published."
    return replace(
        candidate.with_pr_edit_result(message), title=task.revision.title, opening="",
        summary=candidate.summary if task.target.conflicting_head and candidate.summary else message,
    )


def _refusal(summary: str, verification: str = "", root_cause: str = "") -> FixCandidate:
    return FixCandidate(action=CandidateAction.REFUSE, summary=summary, verification=verification, root_cause=root_cause)


class _Rejected(Exception):
    """What the agent handed back cannot be used as it is; it may revise it."""


class _Reworded(_Rejected):
    """How the patch or its account is written goes back, or what it leaves: what it changes was not looked at yet."""


class _OutOfTime(RuntimeError):
    """The time left could not hold the runs a candidate needs: nothing is known of it, and the attempt failed."""


class _Hung(_OutOfTime):
    """A run was stopped long after it should have ended: it is the fix failing, and not a want of time."""
