"""Make the change an issue asks for, when a committer labels it.

A committer puts ``needs-agent-fix`` on an issue of the target repository. The
label is the queue: an hourly dispatcher starts one run for each labelled
issue (:mod:`scripts.agent_fix.issue_dispatch`), and this module checks the
request, plans it, and reports the result on the issue. The change is made
like every other fix (:mod:`scripts.agent_fix.run`), from a test written first
(:func:`scripts.agent_fix.change.prepare_change`).

Before anything runs, the labelling itself is checked. Someone with triage
access can apply a label, so the person who applied it must have write
access. An issue that is assigned, or that an open pull request says it
fixes, is somebody's already. And the text has to be the one the committer
labelled: an issue edited since is labelled again. A request that fails one
of these loses its label, with a comment that says why.

The result is one comment on the issue: the pull request that carries
the change (or the change as a patch, when it could not be run here and so is
not pushed), or why there is none, with the questions that are open and the
failing test when there is one. The label then comes off, so applying it
again asks again.
Nothing else is kept: what was asked and what was answered are the label
events and the bot's comments on the issue.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime
from itertools import islice
from typing import Any, Callable, Iterable, Iterator

from github.GithubException import GithubException

from scripts.agent_fix.comment import render_change
from scripts.agent_fix.issue_state import (
    AGENT_LABEL,
    DECISION_LABEL,
    PROMOTED_MARKER,
    Labelling,
    labelling,
    labels_of,
    linked_rejection,
    taken_rejection,
    utc,
)
from scripts.agent_fix.models import (
    MAX_FAILED_ATTEMPTS,
    Failure,
    FixCandidate,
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
from scripts.agent_fix.policy import CHANGE_BRANCH_PREFIX, ORG, push_repo
from scripts.agent_fix.publish import reconcile_draft_pr
from scripts.agent_fix.upstream import find_named_changes
from scripts.agent_fix.verification import shows_crash
from scripts.common.git_clone import is_full_sha
from scripts.common.github_client import retry_github_call
from scripts.common.text_utils import compact_text, unlinked

logger = logging.getLogger(__name__)

# The CI job of the target repository a change is made in: Valkey's pull
# request job that builds with -Werror and runs the main test suite. Its
# setup and build are replayed, so the change is built the way CI builds it.
_HOST_WORKFLOW = "ci"
_HOST_JOB = "test-ubuntu-latest"
# What the collaborator permission API calls write access. It reports the
# maintain role as write, and triage, which can apply labels, as read.
_WRITE_ACCESS = frozenset({"admin", "write"})
_MARKER = "<!-- valkey-ci-agent:agent-fix label={label} outcome={outcome} -->"
_GAVE_UP = "No change was prepared: {attempts} attempts stopped with an error. Applying the label again starts another."
# For an attempt the engine ended (``change.UnexpectedCrash``). These words,
# and no more: not where it stopped, not the test, not the output.
_ENDED = "No change was prepared: the attempt ended without a result. A maintainer should look at this issue."
_MARKER_RE = re.compile(r"<!-- valkey-ci-agent:agent-fix label=(?P<label>\d+) outcome=(?P<outcome>[a-z]+) -->")
# The outcome of an answer that names the open pull request a change was not opened beside (``publish.ASK_AGAIN``).
_BESIDE = "beside"
# The outcome of an answer given before any change was made: the labelling was not taken up.
_NOT_TAKEN_UP = "untaken"
_BRANCH_RE = re.compile(rf"^{re.escape(CHANGE_BRANCH_PREFIX)}(?P<issue>\d+)-(?P<label>\d+)$")
_BUG_TITLE_RE = re.compile(r"^\s*\[(?:BUG|CRASH)\]", re.IGNORECASE)
_CRASH_TITLE_RE = re.compile(r"^\s*\[CRASH\]", re.IGNORECASE)
# The words a reporter says a crash in (``reports_crash``), and not "does not crash", "doesn't crash", "no crash",
# "never crashes", "without crashing" or "no longer crashes"; a pasted crash report line is read by ``shows_crash``.
_CRASH_TEXT_RE = re.compile(
    r"(?<!\bnot )(?<!n't )(?<!\bno )(?<!\bnever )(?<!\bwithout )(?<!\bno longer )"
    r"\b(?:crash(?:es|ed|ing)?|segfaults?|SIGSEGV|SIGABRT|assertion fail(?:s|ed|ure)?|core dumps?)\b",
    re.IGNORECASE,
)
_MAX_BODY_CHARS = 20_000
_MAX_COMMENT_CHARS = 2_000
_MAX_COMMENTS = 10
_SCANNED_COMMENTS = 100

_LAST_EDIT_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { issue(number: $number) { lastEditedAt } }
}
"""


def has_write_access(repo: Any, login: str) -> bool:
    """Whether ``login`` is a committer: someone who can push to ``repo``."""
    if not login:
        return False
    try:
        permission = retry_github_call(
            lambda: repo.get_collaborator_permission(login), description=f"read {login}'s permission",
        )
    except GithubException as exc:
        if exc.status == 404:
            return False
        raise
    return str(permission) in _WRITE_ACCESS


def committer_check(repo: Any) -> Callable[[str], bool]:
    """Whether a login is a person who can push to ``repo``, read from GitHub once per login."""
    known: dict[str, bool] = {}

    def is_committer(login: str) -> bool:
        if login not in known:
            known[login] = bool(login) and not login.endswith("[bot]") and has_write_access(repo, login)
        return known[login]

    return is_committer


def bot_markers(comments: Iterable[Any], bot_login: str, marker: re.Pattern[str]) -> Iterator[re.Match[str]]:
    """The ``marker`` each comment the bot itself wrote ends with: anyone can write one in theirs.

    On the last line alone, where the bot puts it: the comment holds the
    agent's patch, and a line of that could read as a marker.
    """
    for comment in comments:
        if str(getattr(getattr(comment, "user", None), "login", "") or "") != bot_login:
            continue
        match = marker.fullmatch(str(getattr(comment, "body", "") or "").strip().rsplit("\n", 1)[-1])
        if match is not None:
            yield match


def answered(issue: Any, label_event: int, bot_login: str) -> bool:
    """Whether the bot has reported on this labelling of ``issue``: a change, a refusal, or its last failure."""
    comments = retry_github_call(lambda: list(issue.get_comments()), description=f"read issue #{issue.number} comments")
    return any(int(match.group("label")) == label_event for match in bot_markers(comments, bot_login, _MARKER_RE))


def is_crash_report(title: str) -> bool:
    """Whether an issue reports the server crashing: its test may then fail by a crash.

    By its title, as Valkey's crash report template writes it, which the
    committer who labelled the issue saw. Not by its text: a crash log
    pasted into it, or hidden in a comment of it, would turn off the rule
    that stops the run at a crash nobody reported. The text counts only once
    a test has crashed the unchanged code (:func:`reports_crash`).
    """
    return bool(_CRASH_TITLE_RE.match(title))


def unlinked_candidate(candidate: FixCandidate, unlink: Callable[[str], str] = unlinked) -> FixCandidate:
    """``candidate`` with no ``#12`` in what the agent wrote that would link issue 12.

    With another ``unlink``, every text the agent wrote read by that rule
    instead, as for a pointer to Redis's sources
    (:func:`scripts.common.text_utils.without_redis_sources`).

    For an issue the bot published from a private report
    (``IssueRequest.promoted``): the issue's text keeps its references to
    other private reports from linking, and the agent, which read them,
    repeats them in what the bot then writes on the pull request, on the
    issue and in the commit message. ``verification`` too: code assembles
    it, but from the reviewer session's words among the checks. Not the
    patch: a diff links nothing. ``unlink`` is what takes the links out, for
    a caller with its own rule for which numbers link
    (:func:`scripts.common.text_utils.counts_unlinked`); the fix made for the
    default branch is written by the same agent, and is read the same way.
    """
    made = candidate.upstream
    return replace(
        candidate,
        title=unlink(candidate.title), summary=unlink(candidate.summary), opening=unlink(candidate.opening),
        root_cause=unlink(candidate.root_cause), reasoning=unlink(candidate.reasoning),
        validation=unlink(candidate.validation), verification=unlink(candidate.verification),
        criteria=tuple(unlink(item) for item in candidate.criteria),
        questions=tuple(unlink(item) for item in candidate.questions),
        replies=tuple(replace(reply, reply=unlink(reply.reply)) for reply in candidate.replies),
        instead=unlink(candidate.instead), unaffected=unlink(candidate.unaffected),
        failing_check=unlink(candidate.failing_check),
        needs_upstream=unlink(candidate.needs_upstream), upstream_refusal=unlink(candidate.upstream_refusal),
        draft_why=unlink(candidate.draft_why),
        upstream=made and replace(
            made, title=unlink(made.title), summary=unlink(made.summary), root_cause=unlink(made.root_cause),
            reasoning=unlink(made.reasoning), validation=unlink(made.validation), verification=unlink(made.verification),
            draft_why=unlink(made.draft_why),
        ),
    )


def reports_crash(text: str) -> bool:
    """Whether an issue's title or text says the server crashes: in words, or in a crash report line pasted in.

    The reporter then disclosed the crash, and a test that crashes the
    unchanged code shows what they reported: the run goes on as a crash
    report's from there, and posts nothing of the crash report itself
    (:func:`scripts.agent_fix.change.prepare_change`). An issue that says
    nothing of a crash, whose test the bot wrote crashes the server, still
    ends the run with nothing said.
    """
    return shows_crash(text) or bool(_CRASH_TEXT_RE.search(text))


def is_bug(issue: Any) -> bool:
    """Whether ``issue`` reports a bug, which is worked on before a feature request."""
    return "bug" in {label.lower() for label in labels_of(issue)} or bool(_BUG_TITLE_RE.match(str(getattr(issue, "title", "") or "")))


def open_requests(repo: Any, bot_login: str, *, limit: int) -> list[tuple[Any, Labelling]]:
    """The labelled issues that wait for an answer, bugs first, with the labelling each run answers."""
    issues = retry_github_call(
        # islice, not a slice: PyGithub's slice raises IndexError when a page comes back short.
        lambda: list(islice(repo.get_issues(state="open", labels=[AGENT_LABEL]), limit)),
        description="list labelled issues",
    )
    waiting = []
    for issue in issues:
        if getattr(issue, "pull_request", None) is not None:
            continue  # the issues API also returns pull requests
        applied = labelling(issue)
        if applied is not None and not answered(issue, applied.event, bot_login):
            waiting.append((issue, applied))
    return sorted(waiting, key=lambda item: not is_bug(item[0]))


def is_change_branch(branch: str) -> bool:
    """Whether ``branch`` is one a labelled issue's change is pushed to, by its name."""
    return _BRANCH_RE.match(branch) is not None


def issue_of(pull: Any) -> tuple[int, int]:
    """The issue and the labelling the bot's pull request ``pull`` answers, from its branch; (0, 0) for any other."""
    match = _BRANCH_RE.match(str(getattr(getattr(pull, "head", None), "ref", "") or ""))
    return (int(match.group("issue")), int(match.group("label"))) if match else (0, 0)


def plan_request(
    gh: Any,
    _artifact_client: Any,
    request: dict[str, Any],
    *,
    bot_login: str,
) -> FixPlan | dict[str, Any]:
    """The plan for one labelled issue (``{"repo", "issue", "attempt"}``), or the final result.

    A final result is a skip (not labelled now, or already answered), a
    request turned down with a comment, or an earlier attempt's PR
    recovered. With ``replay``, a commit, the issue is planned on that commit
    whatever its state and nothing is ever written: a closed issue replayed
    on the commit before its fix shows what the bot would have done.
    """
    repo_full_name = str(request.get("repo") or "")
    number = int(request.get("issue") or 0)
    replay = str(request.get("replay") or "")
    if not repo_full_name.startswith(f"{ORG}/"):
        raise ValueError(f"only {ORG}'s issues are answered, not {repo_full_name!r}")
    if number <= 0:
        raise ValueError("an explicit positive issue number is required")
    if replay and not is_full_sha(replay):
        raise ValueError(f"a replay names the full commit to make the change on, not {replay!r}")
    repo = retry_github_call(lambda: gh.get_repo(repo_full_name), description=f"get {repo_full_name}")
    issue = retry_github_call(lambda: repo.get_issue(number), description=f"get issue #{number}")
    skipped = {"repo": repo_full_name, "issue": number, "action": "skipped"}
    if getattr(issue, "pull_request", None) is not None:
        return {**skipped, "reason": f"#{number} is a pull request"}
    if replay:
        # The job's setup and build replay with the runner's privileges: only a commit the project merged.
        merged = retry_github_call(
            lambda: repo.compare(replay, repo.default_branch), description=f"compare {replay[:12]}",
        )
        if str(getattr(merged, "status", "") or "") not in ("ahead", "identical"):
            raise ValueError(f"a replay is made on a commit of {repo.default_branch}, which {replay[:12]} is not")
        return FixPlan(front_door=FrontDoor.LABEL, task=_task(repo, issue, Labelling(0, "", utc(issue.created_at)), replay))
    # A plan job that dies here, on its last attempt too, posts nothing: the publish job does not run without
    # a plan, and GitHub may be what it died on. The dispatcher answers the issue instead, on its next tick,
    # once it counts this many failed attempts (``give_up``).
    attempt = int(request.get("attempt") or 0)
    applied = labelling(issue)
    if applied is None or str(getattr(issue, "state", "") or "") != "open":
        return {**skipped, "reason": f"issue #{number} is not open with the `{AGENT_LABEL}` label"}
    if answered(issue, applied.event, bot_login):
        return {**skipped, "reason": "the bot already answered this labelling"}
    plan = FixPlan(front_door=FrontDoor.LABEL, task=_task(repo, issue, applied, bot_login=bot_login), attempt=attempt)
    # What an earlier attempt at this labelling got as far as: its pull request, whose answer on the
    # issue was lost, or its branch, pushed before the pull request could be opened. Before the checks
    # below, which would take the bot's own pull request for somebody else's.
    recovered = reconcile_draft_pr(gh, plan.task)
    if recovered is not None:
        return report_result(gh, plan, recovered)
    rejection = _intake_rejection(repo, issue, applied, bot_login)
    if rejection:
        _answer(issue, applied.event, ResultKind.REFUSED, f"No change was prepared. {rejection}", _NOT_TAKEN_UP)
        return {"repo": repo_full_name, "issue": number, "action": ResultKind.REFUSED.value, "summary": rejection}
    # Somebody's open pull request may change the code the issue is about without saying it fixes the issue.
    # The session is shown those: the job it runs in holds no token to look with. Anyone can open one, so only
    # a committer's or the bot's own is shown with what its author wrote.
    is_committer = committer_check(repo)
    shown = find_named_changes(gh, plan.task, lambda login: login == bot_login or is_committer(login))
    return replace(plan, task=replace(plan.task, open_fixes=shown))


def give_up(issue: Any, applied: Labelling, attempts: int) -> None:
    """Answer ``issue``'s labelling with the attempts at it that failed, and take the label off.

    The dispatcher's, for a labelling it stops dispatching: a run that died
    before it could answer (a connect timeout at its first request, as one
    run's did) would otherwise leave the label on with no answer
    under it. The run's own last attempt reports the same way when it gets
    as far as publishing (:func:`report_result`).
    """
    _answer(issue, applied.event, ResultKind.FAILED, _GAVE_UP.format(attempts=attempts))


def _intake_rejection(repo: Any, issue: Any, applied: Labelling, bot_login: str) -> str:
    """Why this labelling is not acted on, or ""."""
    if not (_published_by_bot(issue, applied, bot_login) or has_write_access(repo, applied.actor)):
        return (
            f"The `{AGENT_LABEL}` label was applied by {applied.actor or 'someone'}, who does not have write "
            "access to this repository. A committer applies it."
        )
    if len(str(getattr(issue, "body", "") or "")) > _MAX_BODY_CHARS:
        return f"The issue is longer than the {_MAX_BODY_CHARS:,} characters the bot reads."
    # Somebody's already (assigned, or an open pull request says it fixes it): checked again before publishing.
    taken = taken_rejection(issue) or linked_rejection(repo, issue, bot_login)
    if taken:
        return taken
    if edited_since(repo, issue, applied.at):
        return (
            "The issue was edited after it was labelled. A committer reads it as it is now and applies the "
            "label again."
        )
    return ""


def asked_beside_open(issue: Any, bot_login: str) -> bool:
    """Whether the bot's last answer to a change on ``issue`` was that it was not opened beside an open pull request.

    Every answer takes the label off, so the label put on after that one is
    a committer's asking for the bot's change all the same (``publish.ASK_AGAIN``).
    It asks for one change: after any other answer to one, the next is held
    to the rule again. Attempts that failed or ended, and a labelling that was
    not taken up, answered none.
    By the marker the bot ends its own answers with, and not by their words,
    which repeat what the issue says.
    """
    comments = retry_github_call(lambda: list(issue.get_comments()), description=f"read issue #{issue.number} comments")
    outcomes = [match.group("outcome") for match in bot_markers(comments, bot_login, _MARKER_RE)]
    no_change = {ResultKind.FAILED.value, ResultKind.ENDED.value, _NOT_TAKEN_UP}
    of_a_change = [outcome for outcome in outcomes if outcome not in no_change]
    return of_a_change[-1:] == [_BESIDE]


def _published_by_bot(issue: Any, applied: Labelling, bot_login: str) -> bool:
    """Whether the bot published ``issue`` from a private report and labelled it itself.

    Such a report was classed a bug where it was made
    (:mod:`scripts.agent_fix.promote`), and that stands in for a committer's
    label. Who wrote an issue and who labelled it are GitHub's word. The
    marker in its text, which anyone can write, is not enough by itself.
    """
    author = str(getattr(getattr(issue, "user", None), "login", "") or "")
    return applied.actor == bot_login == author and PROMOTED_MARKER in str(getattr(issue, "body", "") or "")


def vouched_for(repo: Any, pull: Any) -> bool:
    """Whether the issue the bot's ``pull`` answers is open, and reads as it did when a committer labelled it."""
    number, label_event = issue_of(pull)
    issue = retry_github_call(lambda: repo.get_issue(number), description=f"get issue #{number}")
    if str(getattr(issue, "state", "") or "") != "open":
        return False
    events = retry_github_call(lambda: list(issue.get_events()), description=f"read issue #{number} events")
    applied = next((event for event in events if int(event.id) == label_event), None)
    return applied is not None and not edited_since(repo, issue, applied.created_at)


def edited_since(repo: Any, issue: Any, moment: datetime) -> bool:
    """Whether the issue's title or text changed after ``moment``."""
    events = retry_github_call(lambda: list(issue.get_events()), description=f"read issue #{issue.number} events")
    moment = utc(moment)
    if any(str(getattr(event, "event", "") or "") == "renamed" and utc(event.created_at) > moment for event in events):
        return True
    owner, name = str(repo.full_name).split("/", 1)
    _headers, answer = retry_github_call(
        lambda: repo.requester.graphql_query(
            _LAST_EDIT_QUERY, {"owner": owner, "name": name, "number": int(issue.number)},
        ),
        description=f"read when issue #{issue.number} was last edited",
    )
    # Read as it is: an answer without it must not pass for an issue nobody edited.
    edited = answer["data"]["repository"]["issue"]["lastEditedAt"]
    return bool(edited) and datetime.fromisoformat(str(edited).replace("Z", "+00:00")) > moment


def _task(repo: Any, issue: Any, applied: Labelling, replay: str = "", *, bot_login: str = "") -> FixTask:
    """The change to make for ``issue``, on the default branch's tip or on the commit a replay names."""
    repo_full_name, number = str(repo.full_name), int(issue.number)
    branch = str(repo.default_branch)
    sha = replay or str(retry_github_call(
        lambda: repo.get_branch(branch), description=f"get {repo_full_name}:{branch}",
    ).commit.sha)
    request = replace(
        issue_request(repo, issue, applied.event, bot_login, replay=bool(replay)),
        asked_beside_open=not replay and asked_beside_open(issue, bot_login),
    )
    target = FixTarget(
        kind=TargetKind.DRAFT_PR, repo_full_name=push_repo() or repo_full_name, base_repo_full_name=repo_full_name,
        branch=f"{CHANGE_BRANCH_PREFIX}{number}-{applied.event}", expected_sha=sha,
    )
    return change_task(repo_full_name, branch, sha, request, target)


def issue_request(repo: Any, issue: Any, label_event: int, bot_login: str, *, replay: bool = False) -> IssueRequest:
    """What the agent is given of ``issue``: its text, and what committers said on it.

    Not what they said on a replayed issue: its comments say how it was fixed.
    """
    title = str(getattr(issue, "title", "") or "")
    body = str(getattr(issue, "body", "") or "")[:_MAX_BODY_CHARS]
    return IssueRequest(
        number=int(issue.number), title=title, body=body, label_event=label_event,
        crash_report=is_crash_report(title), reports_crash=reports_crash(f"{title}\n{body}"),
        decision_approved=decision_approved(repo, issue),
        comments=() if replay else committer_comments(repo, issue, bot_login), replay=replay,
        promoted=PROMOTED_MARKER in body,
    )


def decision_approved(repo: Any, issue: Any) -> bool:
    """Whether a committer put ``DECISION_LABEL`` on ``issue``: the project decided to do what it asks for.

    By who applied it, as for the bot's own label: someone with triage
    access can apply a label, and the rule it lifts is the project's.
    """
    applied = labelling(issue, DECISION_LABEL)
    return applied is not None and has_write_access(repo, applied.actor)


def change_task(repo_full_name: str, branch: str, sha: str, request: IssueRequest, target: FixTarget) -> FixTask:
    """The task of making ``request``'s change on ``branch`` at ``sha``, in the CI job that hosts it."""
    return FixTask(
        failure=Failure(
            repo_full_name=repo_full_name, run_id=0, head_sha=sha, job_id=0, job_name=_HOST_JOB, base_branch=branch,
            description=f"Issue #{request.number}: {compact_text(request.title, 300)}",
            issue_number=request.number, workflow=_HOST_WORKFLOW,
        ),
        target=target,
        policy=FixPolicy.GENERAL,
        request=request,
    )


def committer_comments(repo: Any, issue: Any, bot_login: str) -> tuple[str, ...]:
    """What committers said on ``issue``, oldest first: the agent reads nobody else's comments.

    A feature's acceptance criteria may come from them. Anyone else's comment
    is a stranger's text under an issue a committer vouched for. On a long
    issue it is the newest comments that are read: what was settled last.
    """
    comments = retry_github_call(
        lambda: list(islice(issue.get_comments().reversed, _SCANNED_COMMENTS))[::-1],
        description=f"read issue #{issue.number} comments",
    )
    is_committer = committer_check(repo)
    said = []
    for comment in comments:
        login = str(getattr(getattr(comment, "user", None), "login", "") or "")
        if login != bot_login and is_committer(login):
            said.append(f"{login}: {compact_text(str(getattr(comment, 'body', '') or ''), _MAX_COMMENT_CHARS)}")
    return tuple(said[-_MAX_COMMENTS:])


def report_result(gh: Any, plan: FixPlan, result: FixResult) -> dict[str, Any]:
    """Comment the result on the issue and take its label off; return it as a result record.

    A failed attempt (the bot crashed, the time ran out) says nothing about
    the issue. It is left to the dispatcher to try again, and only the last
    one is reported. An attempt the engine ended (``ResultKind.ENDED``) is
    answered at once, in fixed words that say nothing about why: it is not
    tried again. A replay writes nothing.
    """
    task, request = plan.task, plan.task.request
    if request is None:
        raise ValueError("a labelled issue's plan names its issue")
    record = {
        "repo": task.failure.repo_full_name, "issue": request.number, "action": result.kind.value,
        # A feature's results are counted apart from a bug's.
        "feature": bool(result.candidate and result.candidate.feature),
        "summary": result.summary, "branch": task.target.branch, "pr": result.pr_number, "pr_url": result.pr_url,
    }
    if request.replay:
        return record
    if result.kind is ResultKind.FAILED and plan.attempt < MAX_FAILED_ATTEMPTS:
        logger.info("Issue #%s: the attempt failed; nothing is posted: %s", request.number, result.summary)
        return record
    issue = retry_github_call(
        lambda: gh.get_repo(task.failure.repo_full_name).get_issue(request.number),
        description=f"get issue #{request.number}",
    )
    if result.kind is not ResultKind.OPENED and (
        str(getattr(issue, "state", "") or "") != "open" or AGENT_LABEL not in labels_of(issue)
    ):
        # Taking the label off, or closing the issue, calls the request off. Whoever did may have found
        # the issue is not one to discuss in public: nothing the run found is posted.
        logger.info("Issue #%s was closed or lost its label during the run; nothing is posted", request.number)
        return record
    if result.kind is ResultKind.FAILED:
        body = _GAVE_UP.format(attempts=plan.attempt)
    elif result.kind is ResultKind.ENDED:
        body = _ENDED
    else:
        body = render_change(result)
    _answer(issue, request.label_event, result.kind, body, _BESIDE if result.same_lines else "")
    return record


def _answer(issue: Any, label_event: int, kind: ResultKind, body: str, outcome: str = "") -> None:
    """Post the bot's answer to one labelling, and take the label off: the request is done."""
    marker = _MARKER.format(label=label_event, outcome=outcome or kind.value)
    retry_github_call(
        lambda: issue.create_comment(f"{body}\n\n{marker}"),
        description=f"answer the labelling of issue #{issue.number}",
    )
    try:
        retry_github_call(
            lambda: issue.remove_from_labels(AGENT_LABEL), description=f"remove the label from issue #{issue.number}",
        )
    except Exception as exc:  # noqa: BLE001 - the comment's marker already keeps the labelling from another run
        logger.warning("Could not remove `%s` from issue #%s: %s", AGENT_LABEL, issue.number, exc)
