"""Plan a revision of the bot's own pull request for its review comments, and report it.

A maintainer reviews a pull request the bot opened into the default branch
the way they review any other: with inline comments, and a summary for what
is about no one line. The comment poller
(:mod:`scripts.agent_fix.review_poll`) dispatches ``agent-fix-review.yml`` for a
pull request with unanswered threads, and the revision runs like every other
fix (:mod:`scripts.agent_fix.run`): it is made on the pull request's head, has to
pass the tests the pull request changes and a separate review, and is pushed
as a new commit.

A thread is unanswered while it is unresolved and its last comment is from
someone whose word the bot takes on that pull request (:func:`authorizer`).
The bot answers every thread it takes up, in the thread, so its own reply is
what marks one as answered, and a maintainer who replies again asks again:
one who does so while the revision runs is left unanswered by it. A
failed attempt answers nothing, and is tried again. The bot resolves no
thread: the reviewer decides whether the answer settles it.

A conflict with the base branch is one more thing to answer, on every pull
request the bot opened, and by itself when nobody comments
(:func:`conflict_waits`). The revision is then made on the base branch's tip
with the pull request's change merged in, and pushed as a merge of the two:
what was pushed and reviewed before stays in the branch.

A review's summary has no thread. The bot answers it in its own comment on
the pull request, which records the review it answered, and until then it
waits, whatever commit it was left on (:func:`unanswered_summaries`).

The bot's pull request for a labelled issue is revised the same way, with
one difference in when: once a committer has reviewed it the bot acts there
only when asked, so its threads are taken up on ``@valkeyrie-ops address``
(:mod:`scripts.agent_fix.main`) and not from the poller.

The dispatch carries only the pull request: the threads and their authors
are read and authorized again here, so nothing a dispatcher passes is trusted.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Callable, Iterable

from scripts.agent_fix import issues, labelled
from scripts.agent_fix.comment import addressed, render_revision, sentence
from scripts.agent_fix.gate import is_authorized
from scripts.agent_fix.issue_state import PROMOTED_MARKER, utc
from scripts.agent_fix.models import (
    MAX_FAILED_ATTEMPTS,
    MAX_REVIEW_THREADS,
    Failure,
    FixPlan,
    FixPolicy,
    FixResult,
    FixTarget,
    FixTask,
    FrontDoor,
    IssueRequest,
    ResultKind,
    ReviewThread,
    Revision,
    TargetKind,
    ThreadComment,
)
from scripts.agent_fix.policy import (
    AUTH_TEAM,
    ORG,
    SCOPE,
    can_update_branch,
    is_backport_branch,
    is_bot_author,
    is_own_repo,
)
from scripts.backport.sweep_graphql import GitHubGraphQLClient
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN
from scripts.common.logging_utils import log_outcome
from scripts.release_notes import review as release_review

logger = logging.getLogger(__name__)


# The comment to address is shown whole, up to this; a longer one is taken up cut to it.
_COMMENT_CHARS = 12_000
# What the agent is shown of the earlier comments, the hunk and the description.
_CONTEXT_CHARS = 8_000
_DIFF_CHARS = 6_000
_BODY_CHARS = 20_000
# The thread that stands for what a maintainer added to ``@valkeyrie-ops address``: it has no place in the diff.
COMMAND_THREAD = "command"
# The thread that stands for a review's summary, which has none either: this, then the review's number.
SUMMARY_THREAD = "review-"
# The reviews whose summary is a request: an approval asks for nothing, and a dismissed review was taken back.
_ASKING = frozenset({"COMMENTED", "CHANGES_REQUESTED"})
# Ends the bot's comment that answered reviews' summaries, with their numbers: they wait no longer.
_ANSWERED = "<!-- valkey-ci-agent:review-summary answered={reviews} -->"
_ANSWERED_RE = re.compile(r"<!-- valkey-ci-agent:review-summary answered=(?P<reviews>\d+(?:,\d+)*) -->")
# In the bot's comment on an attempt at a conflict, with the head that has it and what became of it: ``tried`` from
# the start, ``answered`` once there is a result.
_CONFLICT = "<!-- valkey-ci-agent:conflict head={head} {state} -->"
# How long GitHub is given to say whether a pull request conflicts, which it works out when it is asked.
_MERGEABLE_READS = 5
_MERGEABLE_PAUSE_S = 3
# What the agent is shown of the commits pushed since a review: the newest of them, and this much of a subject.
_MAX_PUSHED = 20
_SUBJECT_CHARS = 100


def not_revisable(pr: Any, repo: Any) -> str:
    """Why ``pr`` is not one whose review comments the bot addresses; "" when it is.

    It is an open pull request the bot opened into the default branch from a
    fix branch of the same repository, or of its own fork of it: a fix it
    made, on a branch it may push to. A backport's content is its source pull requests', and a
    release's notes have a flow of their own (``scripts/release_notes``).
    """
    if str(getattr(pr, "state", "") or "") != "open":
        return "the pull request is not open"
    head = getattr(pr, "head", None)
    branch = str(getattr(head, "ref", "") or "")
    bot_owned = can_update_branch(
        same_repo=is_own_repo(str(getattr(getattr(head, "repo", None), "full_name", "") or ""), repo.full_name),
        branch=branch,
        author=str(getattr(getattr(pr, "user", None), "login", "") or ""),
    )
    if not bot_owned or is_backport_branch(branch):
        return "the pull request is not a fix the bot opened"
    if str(getattr(getattr(pr, "base", None), "ref", "") or "") != repo.default_branch:
        return f"the pull request is not into {repo.default_branch}"
    return ""


def authorizer(gh: Any, repo: Any, pr: Any) -> Callable[[str], bool]:
    """Whose comments on ``pr`` the bot answers.

    On its pull request for a labelled issue, a committer's: that change was
    made from an issue anyone can write, on a committer's word alone
    (:mod:`scripts.agent_fix.labelled`). On its other fixes, an active member
    of the team that may ask for a fix.
    """
    return labelled.committer_check(repo) if labelled.issue_of(pr)[0] else team_member(gh)


def team_member(gh: Any) -> Callable[[str], bool]:
    """Whether a login is an active member of the team that may ask for a fix, each looked up once."""
    known: dict[str, bool] = {}

    def member(login: str) -> bool:
        if login not in known:
            known[login] = is_authorized(gh, ORG, AUTH_TEAM, login)
        return known[login]

    return member


def unanswered_threads(
    gql: GitHubGraphQLClient, repo_full_name: str, pr: Any, authorized: Callable[[str], bool],
    *, limit: int = MAX_REVIEW_THREADS,
) -> tuple[ReviewThread, ...]:
    """What waits for the bot's answer on ``pr``, oldest first, at most ``limit``: its review threads, and its
    reviews' summaries."""
    listed = release_review.list_review_threads(gql, repo_full_name, int(pr.number))
    threads = select_unanswered(listed, authorized, limit=limit)
    summaries = unanswered_summaries(pr, authorized, listed)
    return tuple(sorted((*threads, *summaries), key=lambda thread: (thread.asked_at, thread.node_id))[:limit])


def unanswered_summaries(
    pr: Any, authorized: Callable[[str], bool], threads: Iterable[release_review.ReviewThread] = (),
) -> tuple[ReviewThread, ...]:
    """Return unanswered review summaries with their inline conversations and subsequent commits.

    A summary survives a push until the bot records its answer or the reviewer approves.
    If the reviewer repeated it inline, the reply belongs in that thread.
    """
    head = str(pr.head.sha)
    reviews = retry_github_call(lambda: list(pr.get_reviews()), description=f"list PR #{pr.number} reviews")
    approved: dict[str, datetime] = {}
    for review in reviews:
        if str(getattr(review, "state", "") or "") == "APPROVED":
            login, at = _login(review), utc(review.submitted_at)
            approved[login] = max(approved.get(login, at), at)
    asking = [
        review for review in reviews
        if str(getattr(review, "state", "") or "") in _ASKING
        and str(getattr(review, "body", "") or "").strip()
        and not (_login(review) in approved and approved[_login(review)] > utc(review.submitted_at))
        and authorized(_login(review))
    ]
    if not asking:
        return ()
    comments = retry_github_call(lambda: list(pr.get_issue_comments()), description=f"read PR #{pr.number} comments")
    answered = {
        int(number)
        for comment in comments if is_bot_author(_login(comment))
        for match in _ANSWERED_RE.finditer(str(getattr(comment, "body", "") or ""))
        for number in match.group("reviews").split(",")
    }
    asking = [review for review in asking if int(review.id) not in answered]
    if not asking:
        return ()
    inline: dict[int, list[tuple[release_review.ReviewThread, release_review.ReviewComment]]] = {}
    for thread in threads:
        for comment in thread.comments:
            if comment.review_id is not None:
                inline.setdefault(comment.review_id, []).append((thread, comment))
    summaries: list[ReviewThread] = []
    commits: list[Any] | None = None
    for review in asking:
        body = str(review.body).strip()
        if _said_inline(review, body, reviews, inline):
            continue
        reviewed = str(getattr(review, "commit_id", "") or "")
        if reviewed != head and commits is None:
            commits = retry_github_call(lambda: list(pr.get_commits()), description=f"list PR #{pr.number} commits")
        related = {thread.node_id: thread for thread, _ in inline.get(review.id, ())}
        summaries.append(ReviewThread(
            node_id=f"{SUMMARY_THREAD}{int(review.id)}", comment_id=0, path="", line=0, diff_hunk="",
            comments=(ThreadComment(_login(review), body[:_COMMENT_CHARS], authorized=True),),
            asked_at=utc(review.submitted_at).strftime("%Y-%m-%dT%H:%M:%SZ"),
            pushed_since=_pushed_since(commits, reviewed) if commits is not None and reviewed != head else (),
            inline=tuple(_review_thread(thread, authorized) for thread in list(related.values())[:MAX_REVIEW_THREADS]),
        ))
    return tuple(summaries)


def conflict_waits(repo: Any, pr: Any) -> bool:
    """Whether ``pr`` conflicts with its base branch, and nothing has come of it yet.

    One the bot could not resolve is answered once for a head: a person
    settles it, or asks again. So is one whose attempts failed,
    ``MAX_FAILED_ATTEMPTS`` of them. A labelled issue's change is not taken
    up unasked once its issue is closed or was edited since a committer
    labelled it.
    """
    if pr.mergeable is not False:
        return False
    comments = retry_github_call(lambda: list(pr.get_issue_comments()), description=f"read PR #{pr.number} comments")
    said = [str(comment.body or "") for comment in comments if is_bot_author(_login(comment))]
    tried, answered = (_CONFLICT.format(head=str(pr.head.sha), state=state) for state in ("tried", "answered"))
    if any(answered in body for body in said) or sum(tried in body for body in said) >= MAX_FAILED_ATTEMPTS:
        return False
    return not labelled.issue_of(pr)[0] or labelled.vouched_for(repo, pr)


def unvouched_since(gh: Any, plan: FixPlan) -> str:
    """Why what the bot made unasked for a labelled issue's pull request is not pushed now, or "".

    The run took a while, and read the issue's text.
    """
    failure = plan.task.failure
    repo = retry_github_call(lambda: gh.get_repo(failure.repo_full_name), description="get the repository")
    pull = retry_github_call(lambda: repo.get_pull(failure.pr_number), description=f"get #{failure.pr_number}")
    return "" if labelled.vouched_for(repo, pull) else "Its issue was closed or edited since."


def _with_mergeable(repo: Any, pr: Any) -> Any:
    """``pr`` as GitHub has it once it has said whether it conflicts, or as it is when that takes too long."""
    for _read in range(_MERGEABLE_READS):
        if pr.mergeable is not None:
            break
        time.sleep(_MERGEABLE_PAUSE_S)
        number = int(pr.number)
        pr = retry_github_call(lambda: repo.get_pull(number), description=f"get PR #{number}")
    return pr


def _said_inline(
    review: Any, body: str, reviews: list[Any],
    inline: dict[int, list[tuple[release_review.ReviewThread, release_review.ReviewComment]]],
) -> bool:
    """Whether the reviewer repeated this unanswered summary inline in this or a later review."""
    author, at = _login(review), utc(review.submitted_at)
    for other in reviews:
        if other.id != review.id and not (
            _login(other) == author and other.submitted_at is not None and utc(other.submitted_at) > at
        ):
            continue
        if any(comment.author_login == author and comment.body.strip() == body for _, comment in inline.get(other.id, [])):
            return True
    return False


def _review_thread(
    thread: release_review.ReviewThread, authorized: Callable[[str], bool],
    request: release_review.ReviewComment | None = None,
) -> ReviewThread:
    """Include the diff hunk and the longer comment allowance only for a request being answered."""
    return ReviewThread(
        node_id=thread.node_id, comment_id=thread.root_comment_id, path=thread.path, line=thread.line or 0,
        diff_hunk=request.diff_hunk[:_DIFF_CHARS] if request else "", resolved=thread.resolved,
        asked_at=request.created_at if request else "",
        comments=tuple(
            ThreadComment(
                comment.author_login, comment.body[:_COMMENT_CHARS if comment is request else _CONTEXT_CHARS],
                authorized=comment.is_human and authorized(comment.author_login),
            )
            for comment in thread.comments
        ),
    )


def _login(written: Any) -> str:
    """Who wrote a review or a comment."""
    return str(getattr(getattr(written, "user", None), "login", "") or "")


def _pushed_since(commits: list[Any], reviewed: str) -> tuple[str, ...]:
    """The pull request's ``commits`` after the one a review was of, oldest first, each as its short SHA and subject.

    All of them when the branch no longer has that commit, as after a
    rebase. At most the newest ``_MAX_PUSHED``.
    """
    shas = [str(commit.sha) for commit in commits]
    later = commits[shas.index(reviewed) + 1:] if reviewed in shas else commits
    pushed = []
    for commit in later[-_MAX_PUSHED:]:
        subject = str(commit.commit.message or "").split("\n", 1)[0][:_SUBJECT_CHARS]
        pushed.append(f"{str(commit.sha)[:12]} {subject}")
    return tuple(pushed)


def select_unanswered(
    threads: Iterable[release_review.ReviewThread], authorized: Callable[[str], bool], *, limit: int = MAX_REVIEW_THREADS,
) -> tuple[ReviewThread, ...]:
    """``threads`` that are unresolved and hold an authorized person's comment the bot has not replied after, oldest
    request first, at most ``limit``.

    Every comment of a thread goes to the agent, and anyone can open a
    thread or reply in one: each is marked as a request, an authorized
    person's, or as context that asks for nothing. The request is the last
    authorized comment, whoever commented after it: taken from the thread's
    last comment alone, anyone's reply after a maintainer's hid what the
    maintainer asked.
    """
    selected: list[ReviewThread] = []
    for thread in threads:
        asked = [
            at for at, comment in enumerate(thread.comments)
            if comment.is_human and comment.body.strip() and authorized(comment.author_login)
        ]
        if thread.resolved or not asked or any(_is_the_bots(comment) for comment in thread.comments[asked[-1]:]):
            continue
        selected.append(_review_thread(thread, authorized, request=thread.comments[asked[-1]]))
    selected.sort(key=lambda thread: (thread.asked_at, thread.node_id))
    return tuple(selected[:limit])


def _is_the_bots(comment: release_review.ReviewComment) -> bool:
    """Whether a review thread's ``comment`` is the bot's own reply.

    The threads are read with GraphQL, which names the App ``valkeyrie-ops``
    and types it a Bot; REST names it ``valkeyrie-ops[bot]``. Told by the
    REST name alone, no reply was ever the bot's: every thread a maintainer
    had commented in waited again, on every pull request, each hour. The
    type keeps a person who took the App's name from answering for it.
    """
    return comment.author_type == "Bot" and comment.author_login.removesuffix("[bot]") == APP_LOGIN


def revision_task(
    gh: Any,
    repo: Any,
    pr: Any,
    *,
    gql: GitHubGraphQLClient | None = None,
    authorize: Callable[[str], bool] | None = None,
    asked: ThreadComment | None = None,
) -> tuple[FixTask | None, str]:
    """The task of revising ``pr`` for its unanswered threads and its conflict, or why there is none.

    ``asked`` is what a maintainer added to the command that asked for the
    revision: one more request to answer, and enough to start one by itself.
    With nothing added, the command still asks for a conflict to be resolved
    that the bot gave up before. Without a command (``asked`` is None), a
    labelled issue's pull request is revised for a conflict alone.
    """
    reason = not_revisable(pr, repo)
    if reason:
        return None, reason
    commanded = asked is not None
    conflict_alone = not commanded and bool(labelled.issue_of(pr)[0])
    if asked is not None and not asked.body.strip():
        asked = None
    # The command's request takes one of the places, or with the cap's worth of threads waiting it is the one
    # request that is never answered.
    threads = () if conflict_alone else unanswered_threads(
        gql or GitHubGraphQLClient(os.environ["TARGET_TOKEN"]), str(repo.full_name), pr,
        authorize or authorizer(gh, repo, pr), limit=MAX_REVIEW_THREADS - 1 if asked is not None else MAX_REVIEW_THREADS,
    )
    if asked is not None:
        threads += (ReviewThread(node_id=COMMAND_THREAD, comment_id=0, path="", line=0, diff_hunk="", comments=(asked,)),)
    pr = _with_mergeable(repo, pr)
    head_sha, base = str(pr.head.sha), str(pr.base.ref)
    # Something new to answer is reason enough to try a conflict again.
    conflicts = pr.mergeable is False and (commanded or bool(threads) or conflict_waits(repo, pr))
    if not threads and not conflicts:
        return None, "no review thread waits for an answer" + (
            f", and GitHub has not yet said whether it conflicts with {base}" if pr.mergeable is None else ""
        )
    tip = head_sha
    if conflicts:
        tip = str(retry_github_call(lambda: repo.get_branch(base), description=f"get {base}").commit.sha)
    return FixTask(
        failure=Failure(
            repo_full_name=str(repo.full_name), run_id=0, head_sha=tip, job_id=0, job_name="",
            base_branch=base, pr_number=int(pr.number),
            # A CI-issue fix changes no test: the revision runs the test it was made for.
            failed_tests=issues.fixed_tests(repo, str(pr.head.ref)),
        ),
        target=FixTarget(
            kind=TargetKind.UPDATE_PR, repo_full_name=str(pr.head.repo.full_name),
            base_repo_full_name=str(repo.full_name), branch=str(pr.head.ref), expected_sha=tip,
            conflicting_head=head_sha if conflicts else "",
        ),
        policy=FixPolicy.GENERAL,
        request=_issue_request(repo, pr),
        revision=Revision(
            title=str(pr.title or ""), body=str(pr.body or "")[:_BODY_CHARS],
            base_sha=tip if conflicts else str(pr.base.sha), threads=threads,
        ),
    ), ""


def _issue_request(repo: Any, pr: Any) -> IssueRequest | None:
    """The labelled issue ``pr`` is for, as far as a revision needs it: its text, whether it reports a crash, by its
    title or its words, and whether the project decided it (a new command it asks for stays allowed)."""
    number, label_event = labelled.issue_of(pr)
    if not number:
        return None
    issue = retry_github_call(lambda: repo.get_issue(number), description=f"get issue #{number}")
    title = str(getattr(issue, "title", "") or "")
    body = str(getattr(issue, "body", "") or "")[:_BODY_CHARS]
    return IssueRequest(
        number=number, title=title, body=body, label_event=label_event, crash_report=labelled.is_crash_report(title),
        reports_crash=labelled.reports_crash(f"{title}\n{body}"), decision_approved=labelled.decision_approved(repo, issue),
        promoted=PROMOTED_MARKER in body,
    )


def plan_request(
    gh: Any,
    _artifact_client: Any,
    request: dict[str, Any],
    *,
    bot_login: str,
    gql: GitHubGraphQLClient | None = None,
    authorize: Callable[[str], bool] | None = None,
) -> FixPlan | dict[str, Any]:
    """The plan to revise ``request``'s pull request (``{"repo", "pr"}``), or why there is none.

    A planned revision is announced on the pull request, in the comment that
    later holds its result. Raises ``ValueError`` for a malformed request.
    """
    repo_full_name = str(request.get("repo") or "")
    pr_number = int(request.get("pr") or 0)
    if repo_full_name != SCOPE:
        raise ValueError(f"agent-fix-review.yml is scoped to {SCOPE} (got {repo_full_name!r})")
    if pr_number <= 0:
        raise ValueError("a review request needs a positive PR number")
    repo = retry_github_call(lambda: gh.get_repo(repo_full_name), description=f"get {repo_full_name}")
    pr = retry_github_call(lambda: repo.get_pull(pr_number), description=f"get PR #{pr_number}")
    task, reason = revision_task(gh, repo, pr, gql=gql, authorize=authorize)
    if task is None or task.revision is None:
        return {"repo": repo_full_name, "pr": pr_number, "action": "skipped", "reason": reason}
    started = f"Addressing {addressed(task, comment_count(task.revision.threads))}."
    if task.target.conflicting_head:
        # Counted from here: an attempt that dies says nothing more.
        started = f"{started}\n\n{_CONFLICT.format(head=task.target.conflicting_head, state='tried')}"
    status = retry_github_call(
        lambda: repo.get_issue(pr_number).create_comment(started), description=f"comment on PR #{pr_number}",
    )
    return FixPlan(front_door=FrontDoor.REVIEW, task=task, comment_id=int(status.id))


def answer_threads(gh: Any, task: FixTask, result: FixResult, *, again: frozenset[str] = frozenset()) -> None:
    """Answer each thread ``task`` took up, after the pull request's own report of the attempt is posted.

    A failed attempt answers no thread, so they still wait and it is tried
    again; anything else answers every one of them but those asked in
    ``again`` during the run (:func:`asked_again`), which wait for the next
    revision. A reply that cannot be made is logged and the others are still
    made; then the run fails (:class:`ReplyFailed`), so that the thread left
    unanswered counts as a failed attempt (``review_poll.why_not_started``)
    and is not started again every hour. The report stands either way: it
    was posted first.
    """
    failure, revision = task.failure, task.revision
    if revision is None:
        raise ValueError("only a revision is reported to its review threads")
    if result.kind is ResultKind.FAILED:
        return
    # A request with no place in the diff is answered in the pull request's own comment (``report_body``).
    threads = [thread for thread in revision.threads if thread.comment_id and thread.node_id not in again]
    pr = retry_github_call(
        lambda: gh.get_repo(failure.repo_full_name).get_pull(failure.pr_number),
        description=f"get PR #{failure.pr_number}",
    )
    unanswered: list[int] = []
    for thread in threads:
        try:
            retry_github_call(
                lambda: pr.create_review_comment_reply(thread.comment_id, thread_reply(thread, result)),
                description=f"reply to review comment {thread.comment_id}",
            )
        except Exception as exc:  # noqa: BLE001 - the other threads are still answered
            logger.warning("Could not reply to review comment %s on PR #%s: %s", thread.comment_id, failure.pr_number, exc)
            unanswered.append(thread.comment_id)
    if unanswered:
        raise ReplyFailed(
            f"{len(unanswered)} of {len(threads)} review comments on PR "
            f"#{failure.pr_number} could not be answered: {', '.join(str(number) for number in unanswered)}"
        )


def asked_again(task: FixTask, result: FixResult) -> frozenset[str]:
    """Which threads ``task`` took up were written in again since by someone the bot answers, by node id.

    The run took hours, and what was added then is a request it never saw:
    a reply now would be the bot's answer after it
    (:func:`select_unanswered`), and nothing would read it. Such a thread
    gets no reply, and the report says that it waits. A thread resolved
    meanwhile is not one of these, and still gets its answer.

    Whom the bot answers is taken from the comments the run was given: the
    token that publishes cannot read the team's members. A follow-up from
    someone who had written in none of the threads is so not seen. When the
    threads cannot be read again, none is held back; a failed attempt
    answers none anyway.
    """
    failure, revision = task.failure, task.revision
    if revision is None:
        raise ValueError("only a revision is reported to its review threads")
    threads = [thread for thread in revision.threads if thread.comment_id]
    if not threads or result.kind is ResultKind.FAILED:
        return frozenset()
    answered = {comment.author for thread in revision.threads for comment in thread.comments if comment.authorized}
    try:
        listed = tuple(release_review.list_review_threads(
            GitHubGraphQLClient(os.environ["TARGET_TOKEN"]), failure.repo_full_name, failure.pr_number,
        ))
        waiting = select_unanswered(listed, answered.__contains__, limit=len(listed))
    except Exception as exc:  # noqa: BLE001 - the answers are still made
        logger.warning(
            "Could not read PR #%s's review threads again before answering them: %s", failure.pr_number, exc,
        )
        return frozenset()
    asked = {thread.node_id: thread.asked_at for thread in waiting}
    # Later than the request the run took up: one deleted since leaves an earlier comment as the last.
    again = frozenset(thread.node_id for thread in threads if asked.get(thread.node_id, "") > thread.asked_at)
    if again:
        logger.info("%d review thread(s) on PR #%s were asked in again during the run", len(again), failure.pr_number)
    return again


class ReplyFailed(RuntimeError):
    """A reply the bot could not make, after the report was posted: the run fails, and the attempt counts."""


def report_body(task: FixTask, result: FixResult, *, again: frozenset[str] = frozenset()) -> str:
    """The pull request's own report of the attempt, with the answers to the requests that have no thread in it:
    a review's summary, and what was added to the command. It says how many threads were asked in ``again``
    during the run and got no answer (:func:`asked_again`)."""
    revision = task.revision
    if revision is None:
        raise ValueError("only a revision is reported to its review threads")
    body = render_revision(result, comment_count(revision.threads), waiting=len(again))
    if again:
        # The bot's own fix is revised again by the next pass; a labelled issue's change only when a committer asks.
        nxt = "The next revision" if task.request is None else "A revision asked for with `@valkeyrie-ops address`"
        body = _after_lead(body, (
            f"1 thread got a new comment while this ran and has no answer yet. {nxt} takes it up."
            if len(again) == 1 else
            f"{len(again)} threads got new comments while this ran and have no answer yet. {nxt} takes them up."
        ))
    failed = result.kind is ResultKind.FAILED
    if task.target.conflicting_head:
        state = "tried" if failed else "answered"
        body = f"{body}\n\n{_CONFLICT.format(head=task.target.conflicting_head, state=state)}"
    if failed:
        return body
    asked = [thread for thread in revision.threads if not thread.comment_id]
    if not asked:
        return body
    # They have no thread to be answered in: they are answered here, on any result.
    answer = "\n\n".join(f"On {_named(thread)}: {thread_reply(thread, result)}" for thread in asked)
    body = _after_lead(body, answer)
    reviews = [thread.node_id.removeprefix(SUMMARY_THREAD) for thread in asked if thread.node_id != COMMAND_THREAD]
    return f"{body}\n\n{_ANSWERED.format(reviews=','.join(reviews))}" if reviews else body


def _after_lead(body: str, text: str) -> str:
    """``body`` with ``text`` as its second paragraph."""
    return body.replace("\n\n", f"\n\n{text}\n\n", 1) if "\n\n" in body else f"{body}\n\n{text}"


def _named(thread: ReviewThread) -> str:
    """What a request with no place in the diff is called in the answer to it."""
    if thread.node_id == COMMAND_THREAD:
        return "what was added to the command"
    return f"the summary of {thread.comments[-1].author}'s review"


def comment_count(threads: tuple[ReviewThread, ...]) -> int:
    """How many review comments ``threads`` hold: what was added to the command is no comment."""
    return sum(1 for thread in threads if thread.node_id != COMMAND_THREAD)


def report_result(gh: Any, plan: FixPlan, result: FixResult) -> dict[str, Any]:
    """Turn the progress comment into the result, then answer each thread.

    The report first: a reply that fails must not leave the pull request
    without its result, which is what the next poll reads. It then fails
    the run (``answer_threads``), so the attempt counts.
    """
    failure = plan.task.failure
    again = asked_again(plan.task, result)
    body = report_body(plan.task, result, again=again)
    issue = gh.get_repo(failure.repo_full_name).get_issue(failure.pr_number)
    retry_github_call(
        lambda: issue.get_comment(plan.comment_id).edit(body) if plan.comment_id else issue.create_comment(body),
        description=f"report on PR #{failure.pr_number}",
    )
    answer_threads(gh, plan.task, result, again=again)
    if result.kind is ResultKind.FAILED:
        level = logging.ERROR
    elif result.kind.successful:
        level = logging.INFO
    else:
        level = logging.WARNING
    log_outcome(
        logger, level, "Review of %s#%s %s: %s",
        failure.repo_full_name, failure.pr_number, result.kind.value, " ".join(result.summary.split()),
    )
    return {
        "repo": failure.repo_full_name, "pr": failure.pr_number, "action": result.kind.value,
        "summary": result.summary,
    }


# What follows each reply of a revision that pushed nothing and edited nothing. No review reads a revision
# that changes no file, and a reply is written before anything is done: one said that the description had
# been updated, on a pull request that nothing touched.
_NOTHING_CHANGED = "Nothing on the pull request was changed, its title and description included."


def thread_reply(thread: ReviewThread, result: FixResult) -> str:
    """The bot's answer in ``thread``: the agent's own, when what it says happened did.

    With what code did after it: the commit a pushed revision addresses the
    thread in, and for a revision that pushed nothing, what became of the
    pull request's title and description, or that nothing was changed.
    """
    candidate = result.candidate
    reply = next((reply for reply in candidate.replies if reply.node_id == thread.node_id), None) if candidate else None
    if result.kind is ResultKind.PUSHED:
        if reply is None:
            return f"The revision in {result.commit_sha} does not say how it answers this comment."
        answer = sentence(reply.reply)
        return f"{answer} Addressed in {result.commit_sha}." if reply.addressed else answer
    # Nothing was pushed: only an agent that chose to change nothing speaks for the result.
    if reply is not None and candidate is not None and candidate.agent_refused:
        answer, done = sentence(reply.reply), result.described or _NOTHING_CHANGED
        # A reply that relies on the title or the description was told what became of them already.
        return answer if done in answer else f"{answer} {done}"
    if not thread.comment_id:
        # Answered in the pull request's own comment, which says why right above.
        return "No change was made for it."
    # Why is said once, in the pull request's own comment (``comment.render_revision``).
    return "No change was made for this comment. The bot's comment on this pull request says why."
