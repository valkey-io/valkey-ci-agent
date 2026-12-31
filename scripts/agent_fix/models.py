"""Small domain model shared by every agent-fix front door."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Optional

from scripts.common.valkey_ci import FILE_TIMEOUT_TEST_NAME, Source, is_unit_test_file


class FixPolicy(str, Enum):
    """What kind of change the agent may make."""

    BACKPORT = "backport"
    GENERAL = "general"


class TargetKind(str, Enum):
    """Where a prepared candidate should be published."""

    UPDATE_PR = "update-pr"
    SUGGEST = "suggest"
    DRAFT_PR = "draft-pr"


class CandidateAction(str, Enum):
    """The concrete action proposed by the fix agent."""

    PATCH = "patch"
    PORT = "port"
    REFUSE = "refuse"
    # Not an answer yet: the session asks for its change to be built and its test run, and goes on from
    # what that shows.
    CHECK = "check"


class ResultKind(str, Enum):
    """The externally visible result of one fix attempt."""

    PUSHED = "pushed"
    SUGGESTED = "suggested"
    OPENED = "opened"
    REFUSED = "refused"
    FAILED = "failed"
    # The engine ended the attempt (``change.UnexpectedCrash``). Unlike
    # FAILED, it answers the request: it is not tried again.
    ENDED = "ended"

    @property
    def successful(self) -> bool:
        """Whether the attempt published a fix worth reporting to the target."""
        return self in (
            type(self).PUSHED,
            type(self).SUGGESTED,
            type(self).OPENED,
        )


# A failed attempt (an agent crash, the time running out) says nothing about
# the failure. A detector issue and a bot-owned PR's follow-up try it again,
# and give up after this many failed attempts.
MAX_FAILED_ATTEMPTS = 2


class FailureType(str, Enum):
    """How the agent classified the observed failure."""

    DETERMINISTIC = "deterministic"
    FLAKY = "flaky"
    INFRASTRUCTURE = "infrastructure"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class FailedTest:
    """One failing test: its name and file.

    A Tcl test's ``tests/...tcl`` file, or a C unit test's (``Suite.Test`` in
    ``src/unit/test_x.cpp``; by base name alone until the checkout locates
    it). ``name`` is "" when a test client timed out outside any test: then
    only the file is known, and the whole file is what failed.
    """

    name: str
    file: str

    @classmethod
    def from_report(cls, name: str, file: str) -> "FailedTest":
        """The test a runtest report or detector issue names."""
        return cls("" if name == FILE_TIMEOUT_TEST_NAME else name, file)

    @property
    def whole_file(self) -> bool:
        return not self.name

    @property
    def is_unit_test(self) -> bool:
        """A C unit test (Google Test), run by name, not through runtest."""
        return is_unit_test_file(self.file)

    @property
    def unit(self) -> str:
        """``unit/type/incr`` for ``tests/unit/type/incr.tcl``."""
        return self.file.removeprefix("tests/").removesuffix(".tcl")


@dataclass(frozen=True)
class Failure:
    """One exact failed job on one tested commit."""

    repo_full_name: str
    run_id: int
    head_sha: str
    job_id: int
    job_name: str
    run_attempt: int = 1
    base_branch: str = ""
    description: str = ""
    hint: str = ""
    pr_number: int = 0
    issue_number: int = 0
    other_failed_jobs: tuple[str, ...] = ()
    # Tests the front door already knows failed (a detector issue records
    # one). The engine adds the ones the job log shows.
    failed_tests: tuple[FailedTest, ...] = ()
    # The scheduled workflow that failed, or None for a PR's run. Scheduled
    # runs pass ``--accurate`` to the tests.
    source: Optional[Source] = None
    # The failed run's workflow file, without ``.yml`` (``ci``, ``daily``).
    workflow: str = ""
    # The commit whose workflow file defined the failed job, when it is not
    # the commit the fix is prepared on: a run of every release branch runs
    # the default branch's jobs on each of them.
    workflow_sha: str = ""
    # The job's first failed step, as GitHub names it, or "" when the front
    # door does not know it: the step whose failure the fix is for.
    failed_step: str = ""

    @property
    def scheduled(self) -> bool:
        return self.source is not None

    @property
    def run_url(self) -> str:
        url = f"https://github.com/{self.repo_full_name}/actions/runs/{self.run_id}"
        if self.run_attempt > 1:
            return f"{url}/attempts/{self.run_attempt}"
        return url


@dataclass(frozen=True)
class FixTarget:
    """A bot branch, contributor PR, or new PR destination."""

    kind: TargetKind
    repo_full_name: str
    base_repo_full_name: str = ""
    branch: str = ""
    expected_sha: str = ""
    # Set for a backport sweep PR: its fix is prepared and run on ``branch``
    # at ``expected_sha``, but pushed to this branch, whose pull request into
    # ``branch`` collects the sweep's CI fixes for review apart from its
    # backports.
    fix_branch: str = ""
    # With ``fix_branch``: the CI-sweep branches that had no open pull
    # request when the fix was planned (:func:`ci_sweep.closed_branches`).
    closed_fix_branches: tuple[str, ...] = ()
    # With ``fix_branch``: the default branch. A fix of the bot's own is run
    # there too, and when it applies there it is a pull request into it, not
    # a CI-sweep fix (:mod:`scripts.agent_fix.upstream`).
    upstream_branch: str = ""
    # Set when the pull request conflicts with its base branch: the head of
    # ``branch``. Its change is then merged into ``expected_sha``, the base
    # branch's tip, and pushed as a commit with both as parents.
    conflicting_head: str = ""


@dataclass(frozen=True)
class OtherIssue:
    """Another open detector issue whose test a patch here might also fix."""

    number: int
    test: FailedTest


@dataclass(frozen=True)
class OpenFix:
    """An open pull request into the default branch that may fix the failure, as the agent is shown it."""

    number: int
    title: str
    # Its diff to the files the failure names, or its whole diff, shortened; of one found by what it
    # changes, its hunks that change the failing test.
    diff: str = ""
    # For a labelled issue's change: the functions it changes that the issue names, or that the change is in too.
    # There ``title`` and ``diff`` are a committer's or the bot's own, and "" for anyone else's pull request.
    where: str = ""


@dataclass(frozen=True)
class CiRun:
    """One run of the failed job's workflow, as a :class:`CiHistory` lists it."""

    run_id: int
    # When it was created (UTC, to the minute).
    created: str
    # Its commit, a pull request's head where one started the run; "" where the job did not test that commit: a
    # job of a workflow the run calls may be given another branch to check out, as a run of every release
    # branch gives each of its jobs.
    sha: str
    # How the failed job, by name, ended in it, as GitHub says (``success``, ``failure``, ``skipped``); "" when
    # it has no result there: the run had no such job, or the job had not ended.
    job: str
    # For each of ``CiHistory.tests``, in their order: the jobs whose log shows it failing.
    failed_in: tuple[tuple[str, ...], ...] = ()
    # Of ``CiHistory.tests``, the ones the failed job's log shows passing, where the job failed in this run too: one
    # that failed before it ran a test says nothing about the test.
    passed: tuple[FailedTest, ...] = ()
    # The failed jobs whose log was not read: it has expired or could not be had, or the lookup had read as
    # many as it reads.
    unread: tuple[str, ...] = ()
    # Which of the run's attempts this is. Of a run that was run again, only the last is read.
    attempt: int = 1


@dataclass(frozen=True)
class CiHistory:
    """The failed job's record, and its failing tests', in the runs of its workflow up to the failed one
    (:mod:`scripts.agent_fix.ci_history`). Facts, as the agent is shown them: nothing in it says why a test fails."""

    # The workflow, without ``.yml``, the event that started the runs and the branch they were started on.
    workflow: str
    event: str
    branch: str
    # The failed job by its own name. When the run calls the workflow it is in, the job that calls it
    # (``run-daily-for-release-branches (8.0)``): only that caller's jobs are then listed.
    job: str
    caller: str
    # The tests the failed job's log shows failing, or the one its detector issue records.
    tests: tuple[FailedTest, ...]
    # Newest first: the failed run, then the ones created before it.
    runs: tuple[CiRun, ...]


@dataclass(frozen=True)
class IssueRequest:
    """An issue a committer labelled for a change (:mod:`scripts.agent_fix.labelled`).

    No CI job failed: the evidence is a test the agent writes first, which
    code sees fail on the unchanged code.
    """

    number: int
    # The issue as it was when it was labelled. Anyone can write an issue:
    # the agent reads this as data.
    title: str
    body: str
    # The labelling this run answers: its event on the issue.
    label_event: int = 0
    # What committers said on the issue, ``login: text``, oldest first.
    comments: tuple[str, ...] = ()
    # A crash report, by its title: the server crashing is the failure its
    # test shows. Anywhere else a crash stops the run, and nothing is
    # published about it, unless the issue's text says the server crashes.
    crash_report: bool = False
    # The issue's text says the server crashes (``labelled.reports_crash``):
    # the reporter disclosed it, so a test that crashes the unchanged code
    # shows what they reported, and the run goes on as a crash report's from
    # there (``change.prepare_change``).
    reports_crash: bool = False
    # A replay of a closed issue on the commit before its fix: nothing is published.
    replay: bool = False
    # The bot published the issue from a report made in private
    # (``scripts.agent_fix.promote``), by the marker in its text. Its ``#12``
    # is another private report: what the agent writes about the issue is
    # kept from linking an issue of that number (``labelled.unlinked_candidate``).
    promoted: bool = False
    # The bot's last answer on the issue was that an open pull request rewrites the lines its change rewrites,
    # and how a committer asks for the change all the same (``publish.ASK_AGAIN``). The label came off with that
    # answer, so this labelling is a committer's asking: the change is opened beside that pull request.
    asked_beside_open: bool = False
    # A committer put ``major-decision-approved`` on the issue: the project
    # decided to do what it asks for, so a new command it asks for may be added.
    decision_approved: bool = False


@dataclass(frozen=True)
class UpstreamRun:
    """The fix made for the default branch too, for a pull request into it."""

    # The default branch commit it was made on and run on.
    sha: str
    # The failing tests it ran there: one pull request a test.
    tests: tuple[FailedTest, ...]
    # What code established there, for the pull request.
    verification: str
    # The change on the default branch, and what the agent wrote of it there:
    # its commit subject, the pull request's opening, its diagnosis and notes.
    patch: str = ""
    changed_paths: tuple[str, ...] = ()
    title: str = ""
    summary: str = ""
    root_cause: str = ""
    reasoning: str = ""
    # ``FixCandidate.draft_why`` of the fix made there.
    draft_why: str = ""
    validation: str = ""


# One revision answers at most this many review threads; the rest wait for the next.
MAX_REVIEW_THREADS = 20
# At most this many of a job's failing tests are read from an answer, searched for and verified.
MAX_TESTS = 3


@dataclass(frozen=True)
class ThreadComment:
    """One comment of a review thread."""

    author: str
    body: str
    # Whether its author is someone whose word the bot takes on this pull
    # request (:func:`scripts.agent_fix.review.authorizer`): only such a
    # comment is a request; any other is context, and asks for nothing.
    authorized: bool = False


@dataclass(frozen=True)
class ReviewThread:
    """A review request or an inline conversation included with a review summary."""

    node_id: str
    # The thread's first comment, which a reply answers; 0 for a request
    # with no place in the diff, which the pull request's own comment
    # answers: a review's summary, or what a maintainer added to the command
    # that asked for the revision.
    comment_id: int
    path: str
    # 0 when the line it was left on has since changed.
    line: int
    diff_hunk: str
    # Oldest first. In a thread awaiting a reply, the last comment is the request.
    comments: tuple[ThreadComment, ...]
    # When that comment was made (ISO 8601): attempts are counted from it.
    asked_at: str = ""
    # For a request left on a commit that is no longer the pull request's
    # head: the commits pushed since, oldest first, each as its short SHA and
    # subject. The head may already do what it asks.
    pushed_since: tuple[str, ...] = ()
    # A summary includes the conversations its review participated in.
    inline: tuple["ReviewThread", ...] = ()
    resolved: bool = False


@dataclass(frozen=True)
class Revision:
    """The review comments to address on one of the bot's own pull requests (:mod:`scripts.agent_fix.review`)."""

    title: str
    body: str
    # The base branch's tip as GitHub reports it. The pull request's change is
    # taken from its branch point (:func:`scripts.agent_fix.engine.revise`).
    base_sha: str
    threads: tuple[ReviewThread, ...]


# Before a reply that took a title or description edit for made, when it was not, or not all of it.
WRITTEN_BEFORE = "Written before the edit was tried:"


@dataclass(frozen=True)
class ThreadReply:
    """The agent's answer to one review thread."""

    node_id: str
    # The patch makes the change the thread asks for.
    addressed: bool
    reply: str
    # Whether the reply relies on a title or description edit succeeding. None
    # when its author did not say: read as relying on one where an edit was
    # not made, and as claiming none where no edit was supplied.
    depends_on_pr_edit: Optional[bool] = None


@dataclass(frozen=True)
class FixTask:
    """A validated failure paired with its publication destination."""

    failure: Failure
    target: FixTarget
    policy: FixPolicy
    # Other open detector issues whose test this patch may also fix. Each is
    # verified on its own before the PR claims to fix it.
    other_issues: tuple[OtherIssue, ...] = ()
    # Open pull requests into ``target.upstream_branch`` that name the failing
    # test, close its detector issue or change it: one may already fix the
    # failure. For a labelled issue, the ones into its branch that change the
    # code the issue names and, once its change is made, the ones that change
    # the same code.
    open_fixes: tuple[OpenFix, ...] = ()
    # Open pull requests that rewrite the same lines for something else.
    beside: tuple[int, ...] = ()
    # For a failed job: its record in CI up to the failed run, when it could be looked up.
    ci_history: Optional[CiHistory] = None
    # Set for a labelled issue, which has no failed job: ``failure`` then
    # names the commit the change is made on and the CI job that hosts it.
    request: Optional[IssueRequest] = None
    # Set when the task is not a failed job but the review of the bot's own
    # pull request: the fix is already on the working commit, and is revised.
    revision: Optional[Revision] = None


@dataclass(frozen=True)
class FixCandidate:
    """A model-proposed patch, upstream port, or reason not to act."""

    action: CandidateAction
    summary: str = ""
    failing_check: str = ""
    root_cause: str = ""
    reasoning: str = ""
    failure_type: FailureType = FailureType.UNKNOWN
    patch: str = ""
    changed_paths: tuple[str, ...] = ()
    port_commit: str = ""
    validation: str = ""
    # The agent's commit subject for a patch: what the change does.
    title: str = ""
    # For a revision's patch: the paragraphs that open the pull request's
    # description, written again for the change as the patch leaves it; ""
    # while the ones it has still hold. ``title`` is then what the whole
    # pull request does, and its title too.
    opening: str = ""
    # The merged upstream commit a patch adapts to this branch, checked by
    # code; set only where an upstream change comes first (FixContext.upstream_first).
    adapts: str = ""
    # The tests the agent read in the log as the ones that failed. Code runs
    # them when it could name none itself: a valgrind or sanitizer report,
    # or a test client's exception, names no test on its result line.
    failing_tests: tuple[FailedTest, ...] = ()
    # What code established about the candidate (local test runs and the
    # review), for the maintainer report. Assembled by code, which quotes
    # in it what the reviewer session wrote for the pull request's readers.
    verification: str = ""
    # Other detector issues whose test the patch changed, without showing
    # that it fixes them. Never written by the agent.
    also_touches: tuple[int, ...] = ()
    # Never run: nothing the bot has can run the failing check, so the change
    # was reviewed, and at most built (FixContext.reviewed_only, only_built).
    # A patch like that is posted for a person to apply, never pushed. Never
    # written by the agent.
    not_run: bool = False
    # Why a patch that passed its own tests is opened as a draft and not for
    # review: what its last round did not get past, a label and then the
    # reason (``engine.NOT_PROVEN``, ``engine.NOT_APPROVED``). Where no pull
    # request of its own can be opened, it is posted and not pushed. Never
    # written by the agent.
    draft_why: str = ""
    # An open pull request into the default branch (one of
    # ``FixTask.open_fixes``) that the agent says fixes the failure, on a
    # refusal; checked by code.
    open_fix: int = 0
    # A refusal the agent made, not code (for a check, review or session
    # that failed). Never written by the agent.
    agent_refused: bool = False
    # The fix made for the default branch too, and passed there. Never
    # written by the agent.
    upstream: Optional[UpstreamRun] = None
    # Why no fix for the default branch, whose failing test it shares, could
    # be made. Never written by the agent.
    upstream_refusal: str = ""
    # The default branch's commit the release branch needs in place of its
    # own fix, the pull request of which is to be backported. Never written
    # by the agent.
    backport_commit: str = ""
    # For a revision: the agent's answer to each review thread it was shown.
    replies: tuple[ThreadReply, ...] = ()
    # For a revision the agent gave up (its ``withdraw``): the review showed
    # that the pull request is not needed, or that its approach is wrong. A
    # refusal, with what should happen in the pull request's place, which its
    # report names. The bot closes nothing: a maintainer decides.
    withdrawn: bool = False
    instead: str = ""
    # On the default branch, for a release branch's failure: what in this
    # branch's code shows it does not have the fault. Only this sends the
    # release branch's fix alone (``engine.prepare_upstream``).
    unaffected: str = ""
    # With it: the hash of the commit, of those code found changing the
    # functions the release branch's diagnosis names, that is why
    # (``FixContext.function_changes``).
    unaffected_since: str = ""
    # For a refusal on a release branch: the product source change the fix
    # needs, which that branch takes only from a commit merged upstream. The
    # fix is then tried on the default branch (``run.plan_upstream``).
    needs_upstream: str = ""
    # From a release branch's session: the C functions the failing behaviour
    # goes through, whatever its fix changes. A fix in a test names none in
    # its diagnosis, and the default branch's fix is often a change to one
    # (``engine.prepare_upstream``).
    server_functions: str = ""
    # For a patch that leaves product source alone: what the server did in the
    # failing run, where, and why that is correct. Such a patch says the
    # server is right, and the reviewer checks that it says why.
    server_behaviour: str = ""
    # A refusal that follows a review rejecting the diagnosis: the agent
    # looked again and made no fix. That is not a finding that the branch
    # needs none.
    undiagnosed: bool = False
    # For a labelled issue. Whether it asks for new behaviour, not a bug fix,
    # and the acceptance criteria the agent read from it; on a refusal, the
    # questions it could not answer without guessing.
    feature: bool = False
    criteria: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()
    # The test that code saw fail before any change, as a patch: on a
    # refusal, what the next person starts from. Never written by the agent.
    test_patch: str = ""
    # For a labelled issue's change its session gave up for its test (its
    # ``retest``): the test code saw fail does not show what the issue
    # reports. A refusal, whose summary says what is wrong with the test: it
    # goes back to the session that wrote it (``change.prepare_change``).
    retest: bool = False

    def with_pr_edit_result(self, message: str, *, complete: bool = False) -> FixCandidate:
        """Say in each reply that relies on a title or description edit what became of it, beside the reply's own
        answer: one reply may answer a question and ask for the edit, and replaced whole it lost the answer.

        Code says it, and not the reply's author, which writes before any
        edit is made. With ``complete`` every edit asked for was made: what
        was changed follows the reply that says it relies on one. Otherwise
        the outcome comes first and the reply is given as written before
        it, in one that does not say what it relies on too, and none counts
        as addressed. However the reply words what it took to be done, the
        reader is told first what was.
        """
        def told(reply: ThreadReply) -> ThreadReply:
            said = reply.reply.rstrip()
            if said.startswith(f"{message} {WRITTEN_BEFORE}"):
                return reply
            if complete:
                return replace(reply, reply=f"{said}{'' if said.endswith(('.', '!', '?')) else '.'} {message}")
            return replace(reply, addressed=False, reply=f"{message} {WRITTEN_BEFORE} {said}")

        relies = (True,) if complete else (True, None)
        return replace(self, replies=tuple(
            told(reply) if reply.depends_on_pr_edit in relies else reply for reply in self.replies
        ))


@dataclass(frozen=True)
class FixContext:
    """What code established before the agent starts, for it and the reviewer."""

    # The merged changes that name the failing test, its files or its issue
    # (``prior_fixes``), as a list for the agent: nothing ranks them.
    prior_fixes_detail: str = ""
    # The failing test file's recent commits, with the diff of the one that
    # added the test (a session with no shell has no git).
    test_history: str = ""
    # The failed job's record in CI, and its failing tests' (``FixTask.ci_history``), with the commits between
    # the last run in which the failure did not show and the first in which it did.
    ci_history: str = ""
    # The default branch's commits to the failure's files that the checkout
    # lacks, when one of those may fix it (``upstream_first``).
    unported_changes: str = ""
    # Every commit the default branch has and the working commit lacks, with
    # the files it changes: the fix may be in a file the failure does not name.
    unported_index: str = ""
    # What the bot's pull requests into the other release branches changed in
    # the failure's files: one failure is fixed the same way on every branch.
    sibling_changes: str = ""
    # The fixes already made for this sweep PR, waiting in its CI-sweep PR and
    # not on the working commit: a failure is not fixed twice.
    pending_fixes: str = ""
    # Open pull requests into the default branch that may fix the failure
    # (``FixTask.open_fixes``), with their diffs.
    open_fixes: str = ""
    # For a labelled issue: the open pull requests, anyone's, that change the
    # code the issue names (``FixTask.open_fixes``), with their diffs.
    open_changes: str = ""
    # On the default branch: the fix made for the release branch that
    # failed, as evidence for the fix here (``engine.prepare_upstream``).
    release_fix: str = ""
    # With it: the commits here that the release branch lacks and that change a
    # function its diagnosis names, or one that function calls, each with its
    # change to the function (``prior_fixes.function_changes``).
    function_changes: str = ""
    # For a revision: the pull request's whole change, which the working
    # commit already holds, and the review threads to address, as JSON
    # (``engine.prepare_revision``).
    revision_diff: str = ""
    revision_threads: str = ""
    # Set when that change is merged into the base branch's tip, which is then the working commit
    # (``FixTarget.conflicting_head``): the files in which the two conflict.
    conflicts: Optional[tuple[str, ...]] = None
    # And what the base branch did to those files since the pull request branched off: its commits, with their diffs.
    base_changes: str = ""
    # How code verifies a candidate, and whether it does.
    verification: str = ""
    verified_by_code: bool = False
    # The job that failed and the branch it ran on, for the reviewer.
    failed_job: str = ""
    # A change already merged upstream comes first: a port, or a patch that
    # adapts one; a fix of the branch's own only where none fixes the failure.
    # Set on a backport branch, and for a failure no command here can run.
    upstream_first: bool = False
    # Nothing here can run the failing check and no upstream change can be
    # ported, so a fix is reviewed and published as not run.
    reviewed_only: bool = False
    # Nothing here can run the failing check, but an upstream change may fix
    # it: a candidate is built and reviewed, not run.
    only_built: bool = False
    # The bot's guide for the repository, ending with the repository's own
    # guidelines as its default branch has them.
    guide: str = ""
    # For a labelled issue: what code saw its test do before any change, for
    # the report; and that test's patch and output, for the agent.
    evidence_check: str = ""
    evidence_detail: str = ""
    # The last commits to the files a change touches, for its reviewer.
    past_changes: str = ""
    # The earlier rounds' review verdicts, for the next round's reviewer: the author followed them.
    past_reviews: str = ""


@dataclass(frozen=True)
class FixResult:
    """The final published or reported outcome."""

    kind: ResultKind
    summary: str
    task: FixTask
    candidate: Optional[FixCandidate] = None
    commit_sha: str = ""
    pr_number: int = 0
    pr_url: str = ""
    # ``pr_number`` is an open pull request into the default branch that
    # fixes the failure, one this attempt opened or one already open: the
    # sweep backports it once it merges.
    open_upstream: bool = False
    # The file whose lines ``pr_number``, an open pull request, already
    # rewrites and this fix rewrites too: no second one was opened.
    same_lines: str = ""
    # Publisher's report on changes to the pull request title and description.
    described: str = ""


@dataclass(frozen=True)
class IssueFailure:
    """The failure occurrence recorded in a detector issue body."""

    number: int
    run_id: int
    test_name: str = ""
    test_file: str = ""
    job_name: str = ""
    fingerprint: str = ""

    @property
    def failed_tests(self) -> tuple[FailedTest, ...]:
        if not (self.test_name and self.test_file):
            return ()
        return (FailedTest.from_report(self.test_name, self.test_file),)

    def describe(self, job: str, source: Source) -> str:
        if self.job_name and self.test_name:
            return f"C unit test `{self.test_name}` (`{self.test_file}`) failed in {source.label} job `{job}`."
        if self.job_name:
            return f"The {source.label} job `{job}` failed without a recorded test failure."
        if self.test_name == FILE_TIMEOUT_TEST_NAME:
            return (
                f"A test client running `{self.test_file}` timed out without "
                f"reporting a test name in {source.label} job `{job}`."
            )
        return (
            f"`{self.test_name}` in `{self.test_file}` failed in {source.label} job "
            f"`{job}`."
        )


class FrontDoor(str, Enum):
    """Where a fix request came from: it decides how the result is published and reported."""

    ISSUE = "issue"  # a Test Failure Detector issue (scripts/agent_fix/issues.py)
    PR = "pr"  # a maintainer's command on a PR (scripts/agent_fix/main.py)
    FOLLOW_UP = "follow-up"  # a bot-owned PR's red head (scripts/backport/ci_followup.py)
    LABEL = "label"  # an issue a committer labelled for a change (scripts/agent_fix/labelled.py)
    UPKEEP = "upkeep"  # the bot's own PR for a labelled issue (scripts/agent_fix/upkeep.py)
    REVIEW = "review"  # maintainers' review comments on the bot's own PR (scripts/agent_fix/review.py)


@dataclass(frozen=True)
class FixPlan:
    """One bound fix request, handed from the plan job to the fix and publish jobs."""

    front_door: FrontDoor
    task: FixTask
    job_log: str = ""
    # ISSUE: the occurrence the issue records; publication rechecks it.
    issue: Optional[IssueFailure] = None
    # PR: the command comment, which gets a success reaction after publication.
    # REVIEW: the bot's own progress comment, which becomes the result.
    comment_id: int = 0
    # FOLLOW-UP: successful-result markers and identities for silent attempts.
    markers: tuple[str, ...] = ()
    # Set by the publish job when the fix job failed before the engine started
    # (a runner that could not install or build): such an attempt says nothing
    # about the failure. The front doors that read their earlier plans count
    # it apart, to a bound of its own (``ci_followup.MAX_UNSTARTED_PER_HEAD``).
    # An issue's dispatcher and the review poller read no plan, and count
    # its failed run like any other (``issue_dispatch.failed_attempts``,
    # ``review_poll.why_not_started``).
    never_started: bool = False
    # LABEL: which attempt at the labelling this is. Only the last one's failure is reported.
    attempt: int = 0


@dataclass(frozen=True)
class FixOutcome:
    """What the fix job hands the publish job: a candidate, or why there is none."""

    candidate: Optional[FixCandidate] = None
    error: str = ""
    # The engine ran. An outcome written for it by the job's own steps, or
    # none at all, is a job that failed before it could.
    started: bool = False
    # The engine ended the attempt (``ResultKind.ENDED``). Never set by the
    # job's own steps: a job that was stopped or timed out is a failure.
    ended: bool = False
    # What the fix job's agent sessions cost, in dollars, as the CLI reported it (``runtime.spent_usd``).
    cost_usd: float = 0.0
