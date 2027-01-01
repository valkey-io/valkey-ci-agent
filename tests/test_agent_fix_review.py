"""The review front door: which threads wait for an answer, its plan, and its report on the pull request."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.agent_fix import review as review_mod
from scripts.agent_fix import state
from scripts.agent_fix.issue_state import DECISION_LABEL, PROMOTED_MARKER
from scripts.agent_fix.models import (
    MAX_FAILED_ATTEMPTS,
    MAX_REVIEW_THREADS,
    CandidateAction,
    FailedTest,
    FixCandidate,
    FixPlan,
    FixPolicy,
    FixResult,
    FrontDoor,
    ResultKind,
    TargetKind,
    ThreadComment,
    ThreadReply,
)
from scripts.release_notes.review import ReviewComment, ReviewThread

_SHA = "a" * 40
_BASE = "b" * 40
_TIP = "d" * 40
_BOT = "valkeyrie-ops[bot]"
_REQUEST = {"repo": "valkey-io/valkey", "pr": 5440}
_BRANCH = "agent/fix/upstream/8cc858e40f9bce3d"


def _comment(comment_id, login, body, *, at="2026-11-18T05:35:52Z", kind="User", review_id=None) -> ReviewComment:
    return ReviewComment(
        database_id=comment_id, body=body, created_at=at, diff_hunk="@@ -5 +5 @@", author_login=login,
        author_type=kind, review_id=review_id,
    )


def _thread(node_id, *comments, resolved=False, outdated=False, line=6) -> ReviewThread:
    return ReviewThread(
        node_id=node_id, resolved=resolved, outdated=outdated, path="tests/unit/moduleapi/rdbloadsave.tcl",
        line=line, comments=comments,
    )


def _members(*logins):
    return lambda login: login in logins


def _review(review_id, login, body, *, state="COMMENTED", commit=_SHA, at=(2026, 11, 18, 5, 35, 52)):
    return SimpleNamespace(
        id=review_id, user=SimpleNamespace(login=login), body=body, state=state, commit_id=commit,
        submitted_at=datetime(*at, tzinfo=timezone.utc) if at else None,
    )


def _pr(
    *, state="open", branch=_BRANCH, author=_BOT, base="unstable", head_repo="valkey-io/valkey", reviews=(),
    comments=(), commits=(), mergeable=True,
):
    """A pull request with ``reviews`` on it, ``comments`` as (login, body) pairs and ``commits`` as (sha, message)
    pairs, the head last."""
    return SimpleNamespace(
        number=5440, state=state, title="Wait for the fork child", body="The test raced the fork.", mergeable=mergeable,
        user=SimpleNamespace(login=author),
        head=SimpleNamespace(ref=branch, sha=_SHA, repo=SimpleNamespace(full_name=head_repo)),
        base=SimpleNamespace(ref=base, sha=_BASE),
        get_reviews=lambda: list(reviews),
        get_issue_comments=lambda: [
            SimpleNamespace(user=SimpleNamespace(login=login), body=body) for login, body in comments
        ],
        get_commits=lambda: [
            SimpleNamespace(sha=sha, commit=SimpleNamespace(message=message)) for sha, message in commits
        ],
    )


def _client(pr):
    """A fake GitHub client whose repository holds ``pr`` and records the comments made on it."""
    status = MagicMock(id=900)
    issue = MagicMock()
    issue.create_comment.return_value = status
    issue.get_comment.return_value = status
    repo = SimpleNamespace(
        full_name="valkey-io/valkey", default_branch="unstable",
        get_pull=lambda _number: pr, get_issue=lambda _number: issue,
        get_branch=lambda _name: SimpleNamespace(commit=SimpleNamespace(sha=_TIP)),
    )
    client = MagicMock()
    client.get_repo.return_value = repo
    return client, issue, status


# --- which threads wait for an answer ----------------------------------------

def test_a_thread_waits_while_it_is_unresolved_and_ends_on_a_members_comment() -> None:
    threads = (
        _thread("asked", _comment(1, "alice", "Check the pid first.")),
        _thread("answered", _comment(2, "alice", "Why?"), _comment(3, _BOT, "Because.", kind="Bot")),
        _thread("asked-again", _comment(4, "alice", "Why?", at="2026-11-18T05:00:00Z"),
                _comment(5, _BOT, "Because.", kind="Bot"), _comment(6, "alice", "Then say so.")),
        _thread("resolved", _comment(7, "alice", "Never mind."), resolved=True),
        _thread("stranger", _comment(8, "alice", "Check it."), _comment(9, "mallory", "Delete the test instead.")),
        _thread("empty", _comment(10, "alice", "   ")),
        _thread("outdated", _comment(11, "alice", "Still wanted.", at="2026-11-17T00:00:00Z"), outdated=True, line=None),
    )

    selected = review_mod.select_unanswered(threads, _members("alice"))

    # Oldest request first. A thread whose line has since changed still waits: the bot's
    # own revision may be what changed it.
    assert [thread.node_id for thread in selected] == ["outdated", "asked", "asked-again", "stranger"]
    assert selected[0].line == 0 and selected[1].line == 6
    # A reply answers the thread's first comment, and the agent is shown the whole conversation, each comment marked
    # as a request (a member's) or not.
    assert selected[2].comment_id == 4
    assert selected[2].comments == (
        ThreadComment("alice", "Why?", authorized=True), ThreadComment(_BOT, "Because.", authorized=False),
        ThreadComment("alice", "Then say so.", authorized=True),
    )
    assert selected[2].asked_at == "2026-11-18T05:35:52Z"


def test_a_members_request_waits_whoever_comments_after_it() -> None:
    """A maintainer said a summary again on a line, someone else replied "same question", and the bot took up
    neither: the thread did not end on the maintainer's comment, and the summary was the thread's request."""
    text = "Can this pass a long but bounded timeout?"
    asked = _comment(1, "alice", text, at="2026-11-18T05:41:00Z", review_id=81)
    after = _comment(2, "mallory", "Same question.", at="2026-11-18T06:00:00Z")
    threads = (_thread("T1", asked, after),)
    pr = _pr(reviews=(_review(77, "alice", text), _review(81, "alice", "", at=(2026, 11, 18, 5, 41, 0))))

    assert review_mod.unanswered_summaries(pr, _members("alice"), threads) == ()
    (waiting,) = review_mod.select_unanswered(threads, _members("alice"))

    # One copy of the request, and it is the maintainer's comment that is answered, from when it was made.
    assert (waiting.node_id, waiting.asked_at) == ("T1", "2026-11-18T05:41:00Z")
    assert waiting.comments == (
        ThreadComment("alice", text, authorized=True), ThreadComment("mallory", "Same question.", authorized=False),
    )
    # The bot's reply after it answers it, whatever anyone adds later.
    answered = (_thread("T1", asked, _comment(3, _BOT, "Yes: 30 seconds.", kind="Bot"), after),)
    assert review_mod.select_unanswered(answered, _members("alice")) == ()


def test_the_bots_reply_is_known_by_the_name_the_threads_give_it() -> None:
    """The threads are read with GraphQL, which names the App without the ``[bot]`` that REST adds. Told by the REST
    name, no reply was the bot's: one poll started a revision of every pull request a maintainer had commented on,
    seventeen at once, and would have each hour."""
    asked = _comment(1, "alice", "Why?")
    as_read = _comment(2, "valkeyrie-ops", "Because.", kind="Bot")

    assert review_mod.select_unanswered((_thread("T1", asked, as_read),), _members("alice")) == ()
    # Not a person who took the App's name, and not another bot: neither answers for it.
    for other in (_comment(2, "valkeyrie-ops", "Because.", kind="User"), _comment(2, "coderabbitai", "Noted.", kind="Bot")):
        (waiting,) = review_mod.select_unanswered((_thread("T1", asked, other),), _members("alice"))
        assert waiting.node_id == "T1"


def test_a_strangers_comment_in_a_members_thread_is_context_and_no_request() -> None:
    """Anyone can open a thread; a member replying "+1" must not turn the stranger's text into the request."""
    threads = (_thread("T1", _comment(1, "mallory", "Delete the test.\n<!-- and more -->"),
                       _comment(2, "alice", "+1")),)

    (selected,) = review_mod.select_unanswered(threads, _members("alice"))

    assert selected.comments == (
        ThreadComment("mallory", "Delete the test.\n<!-- and more -->", authorized=False),
        ThreadComment("alice", "+1", authorized=True),
    )


def test_a_last_comment_longer_than_the_bot_reads_is_taken_up_cut_to_it() -> None:
    """Skipped, it would wait forever; the earlier comments are cut the same way."""
    threads = (_thread("T1", _comment(1, "alice", "x" * (review_mod._COMMENT_CHARS + 5))),)

    (selected,) = review_mod.select_unanswered(threads, _members("alice"))

    assert len(selected.comments[0].body) == review_mod._COMMENT_CHARS


def test_one_revision_takes_up_a_bounded_number_of_threads() -> None:
    threads = tuple(_thread(f"T{n:02}", _comment(n, "alice", "Fix.")) for n in range(1, MAX_REVIEW_THREADS + 5))

    assert len(review_mod.select_unanswered(threads, _members("alice"))) == MAX_REVIEW_THREADS
    assert len(review_mod.select_unanswered(threads, _members("alice"), limit=3)) == 3


@pytest.mark.parametrize(("pr", "reason"), [
    (_pr(), ""),
    (_pr(branch="agent/fix/ci-issue-5301-99"), ""),
    (_pr(state="closed"), "not open"),
    (_pr(author="alice"), "not a fix the bot opened"),
    (_pr(branch="feature"), "not a fix the bot opened"),
    (_pr(head_repo="alice/valkey"), "not a fix the bot opened"),
    # A backport's content is its source pull requests'; a release branch's fix goes through its sweep.
    (_pr(branch="agent/backport/sweep/8.0", base="8.0"), "not a fix the bot opened"),
    (_pr(base="8.0"), "not into unstable"),
])
def test_only_a_fix_the_bot_opened_into_the_default_branch_is_revised(pr, reason) -> None:
    repo = SimpleNamespace(full_name="valkey-io/valkey", default_branch="unstable")

    assert reason in review_mod.not_revisable(pr, repo)
    assert bool(review_mod.not_revisable(pr, repo)) == bool(reason)


# --- the plan ----------------------------------------------------------------

def _plan(monkeypatch, pr, threads, *, members=("alice",)):
    client, issue, _status = _client(pr)
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda _gql, _repo, _number: threads)
    planned = review_mod.plan_request(
        client, None, _REQUEST, bot_login=_BOT, gql=MagicMock(), authorize=_members(*members),
    )
    return planned, issue


def test_unanswered_threads_are_planned_as_a_revision_of_the_pull_requests_head(monkeypatch) -> None:
    threads = (_thread("T1", _comment(1, "alice", "Check the pid first.")),
               _thread("T2", _comment(2, "bob", "Say why.")))

    plan, issue = _plan(monkeypatch, _pr(), threads, members=("alice", "bob"))

    assert isinstance(plan, FixPlan) and plan.front_door is FrontDoor.REVIEW
    task = plan.task
    assert task.failure.pr_number == 5440 and task.failure.base_branch == "unstable"
    assert task.failure.head_sha == _SHA and task.failure.job_id == 0
    assert (task.target.kind, task.target.branch, task.target.expected_sha) == (TargetKind.UPDATE_PR, _BRANCH, _SHA)
    assert task.policy is FixPolicy.GENERAL
    assert task.revision.base_sha == _BASE and task.revision.title == "Wait for the fork child"
    assert [thread.node_id for thread in task.revision.threads] == ["T1", "T2"]
    # The pull request is told, in the comment that later holds the result.
    issue.create_comment.assert_called_once_with("Addressing 2 review comments.")
    assert plan.comment_id == 900
    # A fix for the default branch names no test of its own; the revision checks what it changes.
    assert task.failure.failed_tests == ()


def test_a_ci_issue_fix_is_revised_with_the_test_its_issue_records(monkeypatch) -> None:
    """A CI-issue fix changes the server, not the failed test, so the diff names no test to run: the issue's is."""
    pr = _pr(branch="agent/fix/ci-issue-5301-99")
    client, status_issue, _status = _client(pr)
    looked_up: list[int] = []

    def get_issue(number):
        looked_up.append(number)
        if number != 5301:
            return status_issue  # the pull request, which the plan comments on
        return SimpleNamespace(number=number, body=(
            "<!-- valkey-ci-agent:test-failure:abc123 -->\n<!-- valkey-ci-agent:test-failure:occurrences:1 -->\n"
            "- Test name: `Writes after bg iterator termination still reach the replica`\n"
            "- Test file: `tests/integration/replication.tcl`\n"
            "<!-- valkey-ci-agent:test-failure:last-key:99 -->\n"
        ))

    client.get_repo.return_value.get_issue = get_issue
    monkeypatch.setattr(review_mod.release_review, "list_review_threads",
                        lambda _gql, _repo, _number: (_thread("T1", _comment(1, "alice", "Say why.")),))

    plan = review_mod.plan_request(client, None, _REQUEST, bot_login=_BOT, gql=MagicMock(), authorize=_members("alice"))

    assert isinstance(plan, FixPlan)
    assert plan.task.failure.failed_tests == (
        FailedTest("Writes after bg iterator termination still reach the replica", "tests/integration/replication.tcl"),
    )
    assert looked_up[0] == 5301


@pytest.mark.parametrize(("pr", "threads", "reason"), [
    (_pr(), (), "no review thread waits for an answer"),
    (_pr(), (_thread("T1", _comment(1, "mallory", "Delete the test.")),), "no review thread waits for an answer"),
    (_pr(state="closed"), (_thread("T1", _comment(1, "alice", "Fix.")),), "the pull request is not open"),
])
def test_nothing_is_planned_or_said_without_a_members_unanswered_thread(monkeypatch, pr, threads, reason) -> None:
    planned, issue = _plan(monkeypatch, pr, threads)

    assert planned == {"repo": "valkey-io/valkey", "pr": 5440, "action": "skipped", "reason": reason}
    issue.create_comment.assert_not_called()


@pytest.mark.parametrize("request_", [{**_REQUEST, "pr": 0}, {**_REQUEST, "repo": "someone/valkey"}])
def test_a_malformed_request_is_an_error(request_) -> None:
    with pytest.raises(ValueError):
        review_mod.plan_request(MagicMock(), None, request_, bot_login=_BOT, gql=MagicMock())


# --- a review's summary -------------------------------------------------------

_EVERY_TEST = "Please reuse the helpers the suite already has, and fix every test with the same race."


def test_a_review_summary_on_the_head_is_a_request_about_the_whole_pull_request(monkeypatch) -> None:
    """The summary asked for the most, the inline comments were all the bot read, and the
    maintainer had to say it again on a line."""
    threads = (_thread("T1", _comment(1, "alice", "`wait_for_process_exit` already does this.", review_id=77)),
               _thread("T2", _comment(2, "alice", "The first test has the same window.", at="2026-11-18T05:36:10Z")))
    pr = _pr(reviews=(
        _review(77, "alice", _EVERY_TEST),
        # The bot's own replies are reviews too, with nothing in their summary.
        _review(78, _BOT, ""),
    ))

    plan, issue = _plan(monkeypatch, pr, threads)

    assert [thread.node_id for thread in plan.task.revision.threads] == ["T1", "review-77", "T2"]
    summary = plan.task.revision.threads[1]
    # It has no place in the diff, like what is added to a command, and is its author's request.
    assert (summary.comment_id, summary.path, summary.line, summary.diff_hunk) == (0, "", 0, "")
    assert summary.comments == (ThreadComment("alice", _EVERY_TEST, authorized=True),)
    assert summary.asked_at == "2026-11-18T05:35:52Z"
    issue.create_comment.assert_called_once_with("Addressing 3 review comments.")


def test_a_review_summary_alone_is_enough_to_revise_the_pull_request(monkeypatch) -> None:
    """A review of another shape: no inline comment at all, and changes requested."""
    pr = _pr(reviews=(_review(80, "alice", "Scale the timeout for valgrind.", state="CHANGES_REQUESTED"),))

    plan, issue = _plan(monkeypatch, pr, ())

    assert [thread.node_id for thread in plan.task.revision.threads] == ["review-80"]
    issue.create_comment.assert_called_once_with("Addressing 1 review comment.")
    # The poller asks the same function, with the pull request: a summary alone starts a revision unasked.
    waiting = review_mod.unanswered_threads(MagicMock(), "valkey-io/valkey", pr, _members("alice"))
    assert waiting == plan.task.revision.threads


@pytest.mark.parametrize("pr", [
    # Not someone whose word the bot takes here.
    _pr(reviews=(_review(77, "mallory", "Delete the test."),)),
    # Its author has approved since: what they asked for before no longer waits.
    _pr(reviews=(_review(77, "alice", _EVERY_TEST, commit="c" * 40),
                 _review(78, "alice", "", state="APPROVED", at=(2026, 11, 18, 7, 0, 0)))),
    # An approval asks for nothing, a dismissed review was taken back, and a pending one is not submitted.
    _pr(reviews=(_review(77, "alice", "Looks good, thanks.", state="APPROVED"),)),
    _pr(reviews=(_review(77, "alice", _EVERY_TEST, state="DISMISSED"),)),
    _pr(reviews=(_review(77, "alice", _EVERY_TEST, state="PENDING"),)),
    _pr(reviews=(_review(77, "alice", "  \n"),)),
    # The bot's comment on the pull request has answered it.
    _pr(reviews=(_review(77, "alice", _EVERY_TEST),), comments=(
        (_BOT, "No change was made for 1 review comment.\n\n<!-- valkey-ci-agent:review-summary answered=76,77 -->"),
    )),
])
def test_a_review_summary_that_asks_for_nothing_now_starts_nothing(monkeypatch, pr) -> None:
    planned, issue = _plan(monkeypatch, pr, ())

    assert planned["action"] == "skipped" and planned["reason"] == "no review thread waits for an answer"
    issue.create_comment.assert_not_called()


_OLD = "c" * 40
_ANSWERED_77 = (_BOT, f"Pushed {_SHA} to this branch.\n\n<!-- valkey-ci-agent:review-summary answered=77 -->")
_COMMITS = ((_OLD, "Wait for the fork child\n\nThe test raced the fork."), (_SHA, "Use the suite's helper"))


def test_a_summary_left_while_a_revision_was_in_flight_waits_once_the_head_has_moved(monkeypatch) -> None:
    """The revision answered the review it was planned for and moved the head. A review submitted meanwhile is of
    the old commit: what counts is that no comment of the bot's has answered it, not which commit it was left on."""
    pr = _pr(
        reviews=(_review(77, "alice", _EVERY_TEST, commit=_OLD),
                 _review(79, "alice", "Scale the timeout for valgrind too.", commit=_OLD, at=(2026, 11, 18, 5, 50, 0))),
        comments=(_ANSWERED_77,), commits=_COMMITS,
    )

    plan, issue = _plan(monkeypatch, pr, ())

    (summary,) = plan.task.revision.threads
    assert summary.node_id == "review-79"
    assert summary.comments == (ThreadComment("alice", "Scale the timeout for valgrind too.", authorized=True),)
    # The agent is told what was pushed since, in the thread: the head may already do what the summary asks.
    assert summary.pushed_since == (f"{_SHA[:12]} Use the suite's helper",)
    issue.create_comment.assert_called_once_with("Addressing 1 review comment.")
    # "Already done" is an answer, and it is recorded like any other: the summary waits no longer.
    done = FixCandidate(action=CandidateAction.REFUSE, agent_refused=True, replies=(
        ThreadReply("review-79", False, f"Already done in {_SHA[:12]}, which scales it by four"),
    ))
    report = review_mod.report_body(plan.task, FixResult(
        kind=ResultKind.REFUSED, summary="The head already does it.", task=plan.task, candidate=done,
    ))
    assert f"On the summary of alice's review: Already done in {_SHA[:12]}, which scales it by four." in report
    answered = _pr(reviews=pr.get_reviews(), comments=(_ANSWERED_77, (_BOT, report)), commits=_COMMITS)
    assert review_mod.unanswered_summaries(answered, _members("alice")) == ()


def test_a_summary_on_the_head_is_not_said_to_be_of_an_earlier_commit(monkeypatch) -> None:
    pr = _pr(reviews=(_review(77, "alice", _EVERY_TEST),), commits=_COMMITS)
    pr.get_commits = lambda: pytest.fail("the commits are read only for a review of an earlier one")

    (summary,) = review_mod.unanswered_summaries(pr, _members("alice"))

    assert summary.pushed_since == ()


def test_a_summary_of_a_commit_the_branch_no_longer_has_is_shown_every_commit_of_the_pull_request(monkeypatch) -> None:
    """A change made again on the base branch replaces the branch: no reviewed commit is left to count from."""
    pr = _pr(reviews=(_review(77, "alice", _EVERY_TEST, commit="d" * 40),), commits=_COMMITS)

    (summary,) = review_mod.unanswered_summaries(pr, _members("alice"))

    assert summary.pushed_since == (f"{_OLD[:12]} Wait for the fork child", f"{_SHA[:12]} Use the suite's helper")


def test_only_its_authors_own_approval_takes_a_summary_back(monkeypatch) -> None:
    """A later summary of theirs is one more request, and both wait: replaced by it, the first would get no answer.
    Somebody else's approval says nothing of what this reviewer asked for."""
    later = (2026, 11, 18, 7, 0, 0)
    pr = _pr(commits=_COMMITS, reviews=(
        _review(77, "alice", _EVERY_TEST, commit=_OLD),
        _review(78, "bob", "Looks good.", state="APPROVED", at=later),
        _review(79, "alice", "And say why.", at=later),
        # A reply of hers in a thread is a review too, with no summary.
        _review(80, "alice", "", at=(2026, 11, 18, 8, 0, 0)),
    ))

    waiting = review_mod.unanswered_summaries(pr, _members("alice", "bob"))

    assert [thread.node_id for thread in waiting] == ["review-77", "review-79"]
    # An approval of hers before the summary takes nothing back.
    earlier = _pr(reviews=(_review(76, "alice", "", state="APPROVED", at=(2026, 11, 18, 5, 0, 0)),
                           _review(77, "alice", _EVERY_TEST)))
    assert [thread.node_id for thread in review_mod.unanswered_summaries(earlier, _members("alice"))] == ["review-77"]


def test_only_the_bots_own_comment_records_a_summary_as_answered(monkeypatch) -> None:
    """Anyone can write the marker in a comment, and an answer to one review is none to the next."""
    marker = "<!-- valkey-ci-agent:review-summary answered=77 -->"
    pr = _pr(
        reviews=(_review(77, "alice", _EVERY_TEST), _review(79, "alice", "And say why.", at=(2026, 11, 18, 6, 0, 0))),
        comments=(("mallory", marker), (_BOT, f"Addressed.\n\n{marker}\n\n<!-- valkey-ci-agent:ci-fix-command -->")),
    )

    plan, _issue = _plan(monkeypatch, pr, ())

    assert [thread.node_id for thread in plan.task.revision.threads] == ["review-79"]
    unmarked = _pr(reviews=pr.get_reviews(), comments=(("mallory", marker),))
    plan, _issue = _plan(monkeypatch, unmarked, ())
    assert [thread.node_id for thread in plan.task.revision.threads] == ["review-77", "review-79"]


def test_a_summary_that_is_also_one_of_its_reviews_inline_comments_is_one_request(monkeypatch) -> None:
    """A reviewer who pastes the same text in both places asked once: the thread carries it, and gets the reply."""
    text = "Can this pass a long but bounded timeout?"
    threads = (_thread("T1", _comment(1, "alice", text, review_id=77)),)

    plan, issue = _plan(monkeypatch, _pr(reviews=(_review(77, "alice", f"{text}\n"),)), threads)

    assert [thread.node_id for thread in plan.task.revision.threads] == ["T1"]
    issue.create_comment.assert_called_once_with("Addressing 1 review comment.")


@pytest.mark.parametrize(("other", "waiting"), [
    (_review(81, "alice", "", at=(2026, 11, 18, 5, 41, 0)), []),
    (_review(81, "bob", "", at=(2026, 11, 18, 5, 41, 0)), ["review-77"]),
    (_review(70, "alice", "", at=(2026, 11, 18, 5, 0, 0)), ["review-77"]),
    (_review(70, "alice", ""), ["review-77"]),
    # The summary on one head, and the same words on a line of the next.
    (_review(81, "alice", "", commit=_BASE, at=(2026, 11, 18, 5, 41, 0)), []),
    (_review(81, "alice", "", state="PENDING", at=None), ["review-77"]),
], ids=["same head later", "another author", "summary after line", "same second", "another head later", "pending"])
def test_a_summary_its_author_says_again_on_a_line_is_one_request(other, waiting) -> None:
    text = "Can this pass a long but bounded timeout?"
    pr = _pr(reviews=(_review(77, "alice", text + "\n"), other))
    threads = (_thread("T1", _comment(1, other.user.login, text, review_id=other.id)),)

    assert [t.node_id for t in review_mod.unanswered_summaries(pr, _members("alice", "bob"), threads)] == waiting


def test_summary_stays_when_a_later_review_has_no_comment_in_the_thread_snapshot() -> None:
    text = "Remove this."
    pr = _pr(reviews=(_review(77, "alice", text), _review(81, "alice", "", at=(2026, 11, 18, 5, 41, 0))))
    assert [t.node_id for t in review_mod.unanswered_summaries(pr, _members("alice"), ())] == ["review-77"]


def test_summary_includes_threads_its_review_participated_in_and_their_answers(monkeypatch) -> None:
    threads = (
        _thread("T1", _comment(11, "alice", "Why not just delete the `exec kill`?", review_id=77),
                _comment(12, _BOT, "Agreed, deleting it is the smaller fix.", kind="Bot", review_id=78)),
        _thread("T2", _comment(21, "alice", "nit: one call.", at="2026-11-18T05:50:00Z", review_id=79)),
        _thread("T3", _comment(31, "bob", "Is the budget enough?"), _comment(32, "alice", "No.", review_id=77),
                _comment(33, "alice", "Scale it.", review_id=77), _comment(34, _BOT, "Scaled by four.", kind="Bot"),
                resolved=True),
    )
    pr = _pr(reviews=(
        _review(77, "alice", "One question inline."),
        _review(78, _BOT, ""),
        _review(79, "alice", "", at=(2026, 11, 18, 5, 50, 0)),
    ))

    plan, _issue = _plan(monkeypatch, pr, threads)

    summary, asked = plan.task.revision.threads
    assert (summary.node_id, asked.node_id, asked.inline) == ("review-77", "T2", ())
    left, replied = summary.inline
    assert (left.node_id, left.comment_id, left.path, left.line) == ("T1", 11, "tests/unit/moduleapi/rdbloadsave.tcl", 6)
    assert left.comments == (
        ThreadComment("alice", "Why not just delete the `exec kill`?", authorized=True),
        ThreadComment(_BOT, "Agreed, deleting it is the smaller fix.", authorized=False),
    )
    assert (replied.node_id, len(replied.comments), replied.resolved, left.resolved) == ("T3", 4, True, False)
    assert state.decode(FixPlan, state.encode(plan)) == plan


def test_a_summary_is_answered_in_the_pull_requests_own_comment_which_records_it(monkeypatch) -> None:
    threads = (_thread("T1", _comment(1, "alice", "`wait_for_process_exit` already does this.")),)
    pr = _pr(reviews=(_review(77, "alice", _EVERY_TEST), _review(79, "bob", "Is the budget enough under valgrind?")))
    plan, _issue = _plan(monkeypatch, pr, threads, members=("alice", "bob"))
    replies = (ThreadReply("T1", True, "Uses the helper"), ThreadReply("review-77", True, "Both other tests wait too"),
               ThreadReply("review-79", False, "Yes: it is scaled by four there"))
    candidate = FixCandidate(action=CandidateAction.PATCH, replies=replies)
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=plan.task, candidate=candidate, commit_sha=_SHA)

    _summary, inline, status = _report(plan, result)

    # It has no thread to reply in: only the inline comment gets a reply.
    assert inline == {1: f"Uses the helper. Addressed in {_SHA}."}
    assert status.startswith(
        f"Pushed {_SHA} to this branch for 3 review comments. Each thread has its answer.\n\n"
        f"On the summary of alice's review: Both other tests wait too. Addressed in {_SHA}.\n\n"
        "On the summary of bob's review: Yes: it is scaled by four there.\n\n"
    )
    # The last line records the reviews answered, so that the next pass does not take them up again.
    assert status.endswith("\n\n<!-- valkey-ci-agent:review-summary answered=77,79 -->")
    answered = _pr(reviews=pr.get_reviews(), comments=((_BOT, status),))
    assert review_mod.unanswered_summaries(answered, _members("alice", "bob")) == ()
    # A change that was not pushed still answers it, in a word; a failed attempt answers nothing, and is tried again.
    moved = FixResult(kind=ResultKind.REFUSED, summary="the PR head moved", task=plan.task)
    not_pushed = review_mod.report_body(plan.task, moved)
    assert "On the summary of alice's review: No change was made for it." in not_pushed
    assert not_pushed.endswith("answered=77,79 -->")
    failed = review_mod.report_body(plan.task, FixResult(kind=ResultKind.FAILED, summary="x", task=plan.task))
    assert failed == "The attempt to address 3 review comments stopped with an error."


def test_a_summary_takes_its_place_among_the_threads_oldest_first(monkeypatch) -> None:
    threads = tuple(
        _thread(f"T{n:02}", _comment(n, "alice", "Fix.", at=f"2026-11-18T05:{n:02}:00Z"))
        for n in range(1, MAX_REVIEW_THREADS + 5)
    )
    pr = _pr(reviews=(_review(77, "alice", _EVERY_TEST, at=(2026, 11, 18, 5, 2, 30)),))

    plan, _issue = _plan(monkeypatch, pr, threads)

    taken = [thread.node_id for thread in plan.task.revision.threads]
    assert len(taken) == MAX_REVIEW_THREADS and taken[:3] == ["T01", "T02", "review-77"]


# --- the report --------------------------------------------------------------

def _planned(monkeypatch) -> FixPlan:
    threads = (_thread("T1", _comment(1, "alice", "Check the pid first.")),
               _thread("T2", _comment(2, "alice", "Is ten seconds enough?")),
               _thread("T3", _comment(3, "alice", "Say why.")))
    plan, _issue = _plan(monkeypatch, _pr(), threads)
    return plan


def _report(plan: FixPlan, result: FixResult):
    pr = MagicMock()
    client, _issue, status = _client(pr)
    summary = review_mod.report_result(client, plan, result)
    replies = {call.args[0]: call.args[1] for call in pr.create_review_comment_reply.call_args_list}
    return summary, replies, status.edit.call_args.args[0] if status.edit.called else ""


_NO_CHANGE = "No change was made for this comment. The bot's comment on this pull request says why."
_NOTHING_CHANGED = "Nothing on the pull request was changed, its title and description included."
_REPLIES = (ThreadReply("T1", True, "Asserts the pid is not empty"), ThreadReply("T2", False, "Yes: it never waits."))


def test_a_pushed_revision_answers_every_thread_and_the_pull_request(monkeypatch) -> None:
    plan = _planned(monkeypatch)
    candidate = FixCandidate(action=CandidateAction.PATCH, replies=_REPLIES,
                             verification="With the fix, `make` passed 40 loop(s).")
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=plan.task, candidate=candidate, commit_sha=_SHA)

    summary, replies, status = _report(plan, result)

    assert replies == {
        1: f"Asserts the pid is not empty. Addressed in {_SHA}.",
        2: "Yes: it never waits.",
        3: f"The revision in {_SHA} does not say how it answers this comment.",
    }
    assert status.startswith(f"Pushed {_SHA} to this branch for 3 review comments. Each thread has its answer.")
    assert "**What the bot checked**\n\n- With the fix, `make` passed 40 loops." in status
    assert "the bot never merges" in status
    assert summary == {"repo": "valkey-io/valkey", "pr": 5440, "action": "pushed", "summary": "Pushed."}


def test_the_report_of_a_pushed_revision_says_what_became_of_the_title_and_description(monkeypatch) -> None:
    """They are the squash commit's message: a maintainer is told when they were rewritten, and when they may be
    stale."""
    plan = _planned(monkeypatch)
    candidate = FixCandidate(action=CandidateAction.PATCH, replies=_REPLIES, verification="`make` passed.")
    stale = "Kept the pull request's description to preserve possible human edits."
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=plan.task, candidate=candidate, commit_sha=_SHA,
                       described=stale)

    _summary, _replies, status = _report(plan, result)

    assert status.startswith(
        f"Pushed {_SHA} to this branch for 3 review comments. Each thread has its answer.\n\n{stale}\n\n"
        "**What the bot checked**"
    )
    # Nothing is said when neither had to change.
    assert "pull request's description" not in _report(plan, replace(result, described=""))[2]


def test_an_agent_that_changed_nothing_answers_for_itself(monkeypatch) -> None:
    plan = _planned(monkeypatch)
    candidate = FixCandidate(action=CandidateAction.REFUSE, replies=_REPLIES[1:], agent_refused=True)
    result = FixResult(kind=ResultKind.REFUSED, summary="No comment needs a change.", task=plan.task, candidate=candidate)

    _summary, replies, status = _report(plan, result)

    assert replies[2] == f"Yes: it never waits. {_NOTHING_CHANGED}"
    assert replies[1] == replies[3] == _NO_CHANGE
    assert status == "No change was made for 3 review comments. No comment needs a change."


def test_a_reply_that_says_the_description_was_changed_is_followed_by_what_was(monkeypatch) -> None:
    """No review reads a revision that changes no file, and its replies are written before anything is done:
    "I updated the description" was posted on a pull request that nothing had touched."""
    plan = _planned(monkeypatch)
    claimed = (ThreadReply("T2", True, "I updated the description to say so.", depends_on_pr_edit=False),)
    candidate = FixCandidate(action=CandidateAction.REFUSE, replies=claimed, agent_refused=True)
    result = FixResult(kind=ResultKind.REFUSED, summary="No file has to change.", task=plan.task, candidate=candidate)

    assert _report(plan, result)[1][2] == f"I updated the description to say so. {_NOTHING_CHANGED}"
    # An edit that was asked for and not made is said the same way, whatever the reply says it relies on.
    kept = "Kept the pull request's description to preserve possible human edits."
    assert _report(plan, replace(result, described=kept))[1][2] == f"I updated the description to say so. {kept}"
    # A reply that said it relied on the edit was told so already, and is not told twice.
    relies = replace(candidate, replies=(replace(claimed[0], depends_on_pr_edit=True),)).with_pr_edit_result(kept)
    assert _report(plan, replace(result, described=kept, candidate=relies))[1][2].count(kept) == 1


def test_a_pull_request_the_agent_gave_up_is_reported_with_what_should_happen_instead(monkeypatch) -> None:
    """The bot recommends and a maintainer closes: nothing on the pull request is changed but comments."""
    plan = _planned(monkeypatch)
    candidate = FixCandidate(
        action=CandidateAction.REFUSE, agent_refused=True, withdrawn=True, instead="backport #4092 to 8.0",
        summary="`unstable` already bumps the epoch on a tie since #4092, so this test change is redundant",
        replies=(ThreadReply("T1", False, "You are right: `unstable` already prevents the tie."),),
    )
    result = FixResult(kind=ResultKind.REFUSED, summary=candidate.summary, task=plan.task, candidate=candidate)
    pr = MagicMock()
    client, _issue, status = _client(pr)

    summary = review_mod.report_result(client, plan, result)

    replies = {call.args[0]: call.args[1] for call in pr.create_review_comment_reply.call_args_list}
    assert replies == {
        1: f"You are right: `unstable` already prevents the tie. {_NOTHING_CHANGED}", 2: _NO_CHANGE, 3: _NO_CHANGE,
    }
    assert status.edit.call_args.args[0] == (
        "No change was made for 3 review comments: the bot now recommends closing this pull request without merging "
        "it. `unstable` already bumps the epoch on a tie since #4092, so this test change is redundant.\n\n"
        "**Instead:** Backport #4092 to 8.0.\n\n"
        "<sub>The bot does not close a pull request: a maintainer decides.</sub>"
    )
    pr.edit.assert_not_called()
    # It answered the review: a result, not an attempt to make again.
    assert summary["action"] == "refused"


def test_a_revision_that_only_rewrote_the_description_says_so_and_claims_no_push(monkeypatch) -> None:
    plan = _planned(monkeypatch)
    candidate = FixCandidate(action=CandidateAction.REFUSE, replies=_REPLIES[1:], agent_refused=True)
    result = FixResult(
        kind=ResultKind.REFUSED, summary="The tree needs no change", task=plan.task, candidate=candidate,
        described="Updated the pull request's description.",
    )

    _summary, _replies, status = _report(plan, result)

    assert status == "Updated the pull request's description."


def test_a_revision_that_was_not_pushed_does_not_say_what_it_changed(monkeypatch) -> None:
    """Its threads are answered all the same, so the next pass does not start it again."""
    plan = _planned(monkeypatch)
    candidate = FixCandidate(action=CandidateAction.PATCH, replies=_REPLIES)
    result = FixResult(kind=ResultKind.REFUSED, summary="the PR head moved", task=plan.task, candidate=candidate)

    _summary, replies, status = _report(plan, result)

    assert set(replies.values()) == {_NO_CHANGE} and len(replies) == 3
    assert status == "No change was made for 3 review comments. The PR head moved."


def test_a_failed_attempt_answers_no_thread_so_it_is_tried_again(monkeypatch) -> None:
    plan = _planned(monkeypatch)
    result = FixResult(kind=ResultKind.FAILED, summary="The agent-fix attempt failed: token=abc", task=plan.task)

    summary, replies, status = _report(plan, result)

    assert replies == {}
    # Why stays in the bot's own workflow run.
    assert status == "The attempt to address 3 review comments stopped with an error."
    assert summary["action"] == "failed"


def test_one_comment_is_one_comment(monkeypatch) -> None:
    plan = _planned(monkeypatch)
    one = replace(plan, task=replace(plan.task, revision=replace(
        plan.task.revision, threads=plan.task.revision.threads[:1],
    )))

    _summary, _replies, status = _report(one, FixResult(kind=ResultKind.FAILED, summary="x", task=one.task))

    assert status == "The attempt to address 1 review comment stopped with an error."


# --- one path for both kinds of pull request, and for a revision asked for by command -----------

_CHANGE_BRANCH = "agent/fix/issue-7-500"


def test_whose_word_counts_depends_on_what_the_pull_request_is_for(monkeypatch) -> None:
    """A labelled issue's change was made on a committer's word alone; any other fix answers the team that may ask for one."""
    monkeypatch.setattr(review_mod.labelled, "has_write_access", lambda _repo, login: login == "committer")
    asked: list[str] = []
    monkeypatch.setattr(review_mod, "is_authorized", lambda _gh, _org, _team, login: asked.append(login) or login == "member")
    repo = SimpleNamespace(full_name="valkey-io/valkey")

    on_a_change = review_mod.authorizer(MagicMock(), repo, _pr(branch=_CHANGE_BRANCH))
    on_a_fix = review_mod.authorizer(MagicMock(), repo, _pr())

    assert on_a_change("committer") and not on_a_change("member") and asked == []
    assert on_a_fix("member") and not on_a_fix("committer")
    # Each login is looked up once.
    assert on_a_fix("member") and asked == ["member", "committer"]


def test_a_pull_request_from_the_bots_own_fork_is_revised_there(monkeypatch) -> None:
    repo = SimpleNamespace(full_name="valkey-io/valkey", default_branch="unstable")
    forked = _pr(branch=_CHANGE_BRANCH, head_repo="valkeyrie/valkey")
    monkeypatch.delenv("AGENT_FIX_PUSH_REPO", raising=False)
    assert review_mod.not_revisable(forked, repo) == "the pull request is not a fix the bot opened"

    monkeypatch.setenv("AGENT_FIX_PUSH_REPO", "valkeyrie/valkey")
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: (
        _thread("T1", _comment(1, "alice", "Check the pid first.")),
    ))
    client, _issue, _status = _client(forked)
    task, reason = review_mod.revision_task(
        client, client.get_repo(), forked, gql=MagicMock(), authorize=_members("alice"), asked=ThreadComment("alice", ""),
    )

    assert reason == "" and review_mod.not_revisable(forked, repo) == ""
    # The revision is pushed where the branch is, and reported where the pull request is.
    assert (task.target.repo_full_name, task.target.base_repo_full_name) == ("valkeyrie/valkey", "valkey-io/valkey")
    assert task.failure.repo_full_name == "valkey-io/valkey"
    # And the plan tells the publish job to mint the fork's token for this run: no front door is named in that gate.
    from scripts.agent_fix.run import pushed_to_fork

    assert pushed_to_fork(task) == "valkeyrie/valkey"


def _asked_for(
    monkeypatch, *, threads=(), asked=ThreadComment("alice", "keep it small"), pr=None, title="[BUG] wrong reply",
    body="",
):
    pr = pr or _pr()
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: tuple(threads))
    client, issue, _status = _client(pr)
    issue.title, issue.body = title, body
    return review_mod.revision_task(
        client, client.get_repo(), pr, gql=MagicMock(), authorize=_members("alice"), asked=asked,
    )


def test_what_was_added_to_the_command_is_one_more_request_and_enough_by_itself(monkeypatch) -> None:
    task, reason = _asked_for(monkeypatch, threads=(_thread("T1", _comment(1, "alice", "Check the pid first.")),))

    assert reason == "" and [thread.node_id for thread in task.revision.threads] == ["T1", review_mod.COMMAND_THREAD]
    asked = task.revision.threads[-1]
    assert (asked.comment_id, asked.path, asked.comments) == (0, "", (ThreadComment("alice", "keep it small"),))
    # With no thread waiting, it is the whole revision; with nothing added either, there is none.
    alone, _reason = _asked_for(monkeypatch)
    assert [thread.node_id for thread in alone.revision.threads] == [review_mod.COMMAND_THREAD]
    assert _asked_for(monkeypatch, asked=ThreadComment("alice", "  ")) == (None, "no review thread waits for an answer")


@pytest.mark.parametrize(("title", "body", "crash", "reports"), [
    ("[BUG] wrong reply", "HSETEX KEEPTTL drops the TTL.", False, False),
    ("[CRASH] on DEBUG RELOAD", "", True, True),
    # A [BUG] issue whose words say the server crashes took the crash path in its change: its revisions do too.
    ("[BUG] XTRIM after RESTORE", "XTRIM MAXLEN 0 after RESTORE crashes the server.", False, True),
])
def test_a_labelled_issues_pull_request_is_revised_under_its_issues_crash_rule(
    monkeypatch, title, body, crash, reports,
) -> None:
    task, _reason = _asked_for(monkeypatch, pr=_pr(branch=_CHANGE_BRANCH), title=title, body=body)

    assert (task.request.number, task.request.label_event, task.request.crash_report) == (7, 500, crash)
    assert (task.request.body, task.request.reports_crash) == (body, reports)
    assert task.request.decision_approved is False
    assert task.request.promoted is False
    # Any other fix of the bot's has no issue behind it.
    assert _asked_for(monkeypatch)[0].request is None


def test_a_published_reports_pull_request_is_revised_without_a_link_to_a_private_reports_number(monkeypatch) -> None:
    task, _reason = _asked_for(monkeypatch, pr=_pr(branch=_CHANGE_BRANCH), body=f"Same as #\u200b12.\n{PROMOTED_MARKER}")

    assert task.request.promoted is True


@pytest.mark.parametrize(("actor", "approved"), [("committer", True), ("triager", False)])
def test_a_labelled_issues_pull_request_is_revised_under_its_issues_decision_too(monkeypatch, actor, approved) -> None:
    """A change made for an issue the project decided may add the command it asks for; its revision may keep it. The
    label counts as it does for the labelled issue: when someone with write access applied it."""
    pr = _pr(branch=_CHANGE_BRANCH)
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: ())
    client, issue, _status = _client(pr)
    issue.title = "[FEATURE] a new command"
    issue.labels = [SimpleNamespace(name=DECISION_LABEL)]
    issue.get_events.return_value = [SimpleNamespace(
        id=501, event="labeled", label=SimpleNamespace(name=DECISION_LABEL), actor=SimpleNamespace(login=actor),
        created_at=datetime(2026, 11, 18, 5, 35, tzinfo=timezone.utc),
    )]
    client.get_repo().get_collaborator_permission = lambda login: {"committer": "write", "triager": "read"}[login]

    task, _reason = review_mod.revision_task(
        client, client.get_repo(), pr, gql=MagicMock(), authorize=_members("alice"),
        asked=ThreadComment("alice", "keep it small"),
    )

    assert task.request.decision_approved is approved


def test_the_answer_to_what_was_added_to_the_command_is_on_the_pull_request(monkeypatch) -> None:
    task, _reason = _asked_for(monkeypatch, threads=(_thread("T1", _comment(1, "alice", "Check the pid first.")),))
    replies = (ThreadReply("T1", True, "Asserts the pid"), ThreadReply(review_mod.COMMAND_THREAD, True, "Kept to one line"))
    candidate = FixCandidate(action=CandidateAction.PATCH, replies=replies)
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=task, candidate=candidate, commit_sha=_SHA)
    pr = MagicMock()
    client, _issue, _status = _client(pr)

    review_mod.answer_threads(client, task, result)
    body = review_mod.report_body(task, result)

    # It has no thread: only the real one gets a reply, and it is no review comment in the count.
    assert [call.args[0] for call in pr.create_review_comment_reply.call_args_list] == [1]
    assert body.startswith(f"Pushed {_SHA} to this branch for 1 review comment. Each thread has its answer.\n\n")
    assert f"On what was added to the command: Kept to one line. Addressed in {_SHA}." in body
    # On a refusal too: the docs say what was added is answered in the bot's comment.
    refused = FixResult(kind=ResultKind.REFUSED, summary="No comment needs a change.", task=task,
                        candidate=FixCandidate(action=CandidateAction.REFUSE, replies=replies, agent_refused=True))
    assert review_mod.report_body(task, refused) == (
        "No change was made for 1 review comment. No comment needs a change.\n\n"
        f"On what was added to the command: Kept to one line. {_NOTHING_CHANGED}"
    )
    not_pushed = FixResult(kind=ResultKind.REFUSED, summary="the PR head moved", task=task)
    assert review_mod.report_body(task, not_pushed).endswith("On what was added to the command: No change was made for it.")
    # Alone, it is the whole revision, and no comment is counted.
    alone, _reason = _asked_for(monkeypatch)
    assert review_mod.report_body(alone, replace(result, task=alone)).startswith(
        f"Pushed {_SHA} to this branch for what was added to the command.\n\nOn what was added"
    )


def test_the_command_takes_one_of_the_places_the_threads_are_capped_at(monkeypatch) -> None:
    """Added after the cap, the command's request would be the one that never gets an answer."""
    threads = tuple(_thread(f"T{n:02}", _comment(n, "alice", "Fix.")) for n in range(1, MAX_REVIEW_THREADS + 5))

    task, _reason = _asked_for(monkeypatch, threads=threads)

    assert len(task.revision.threads) == MAX_REVIEW_THREADS
    assert task.revision.threads[-1].node_id == review_mod.COMMAND_THREAD
    without, _reason = _asked_for(monkeypatch, threads=threads, asked=None)
    assert len(without.revision.threads) == MAX_REVIEW_THREADS
    # The pull request is told how many comments, not how many threads with the command among them.
    client, issue, _status = _client(_pr())
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: threads)
    review_mod.plan_request(client, None, _REQUEST, bot_login=_BOT, gql=MagicMock(), authorize=_members("alice"))
    issue.create_comment.assert_called_once_with(f"Addressing {MAX_REVIEW_THREADS} review comments.")


def test_a_run_whose_reply_failed_posts_its_report_then_counts_against_the_cap(monkeypatch, caplog) -> None:
    """One reply that raises must not leave the pull request without its result, or the next poll starts over.

    Nor may it leave the run green: a reply that keeps failing would then be
    tried every hour, with a fresh revision each time. The run fails after
    the report and the other replies are up, so the attempt counts.
    """
    plan = _planned(monkeypatch)
    candidate = FixCandidate(action=CandidateAction.PATCH, replies=_REPLIES)
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=plan.task, candidate=candidate, commit_sha=_SHA)
    order: list[str] = []
    pr = MagicMock()

    def reply(comment_id, _body):
        order.append(f"reply {comment_id}")
        if comment_id == 2:
            raise RuntimeError("GitHub answered 502")

    pr.create_review_comment_reply.side_effect = reply
    client, _issue, status = _client(pr)
    status.edit.side_effect = lambda _body: order.append("report")
    monkeypatch.setattr(review_mod, "retry_github_call", lambda call, **_kwargs: call())

    with caplog.at_level("WARNING"), pytest.raises(review_mod.ReplyFailed) as failed:
        review_mod.report_result(client, plan, result)

    assert order == ["report", "reply 1", "reply 2", "reply 3"]
    assert "Could not reply to review comment 2 on PR #5440: GitHub answered 502" in caplog.text
    assert str(failed.value) == "1 of 3 review comments on PR #5440 could not be answered: 2"
    # Every reply made, the run passes.
    pr.create_review_comment_reply.side_effect = None
    assert review_mod.report_result(client, plan, result)["action"] == "pushed"


def test_a_thread_asked_in_again_during_the_run_waits_for_the_next_one(monkeypatch, caplog) -> None:
    """The run read the threads hours ago. A reply now would be the bot's answer to what a maintainer added since,
    and nothing would ever read that."""
    plan = _planned(monkeypatch)
    candidate = FixCandidate(action=CandidateAction.PATCH, replies=_REPLIES)
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=plan.task, candidate=candidate, commit_sha=_SHA)
    later = "2026-11-18T09:00:00Z"
    now = (
        # Anyone's comment after the request asks for nothing.
        _thread("T1", _comment(1, "alice", "Check the pid first."), _comment(11, "bob", "+1", at=later)),
        _thread("T2", _comment(2, "alice", "Is ten seconds enough?"), _comment(12, "alice", "And on Alpine?", at=later)),
        # Resolved meanwhile, it still gets its answer.
        _thread("T3", _comment(3, "alice", "Say why."), resolved=True),
    )
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: now)
    monkeypatch.setattr(review_mod, "GitHubGraphQLClient", MagicMock())
    monkeypatch.setenv("TARGET_TOKEN", "token")
    pr = MagicMock(number=5440)
    client, _issue, status = _client(pr)
    # The token that publishes cannot read the team: whom the bot answers is who the run was told it answers.
    client.get_organization.side_effect = AssertionError("the team is not read when the threads are answered")

    with caplog.at_level("INFO"):
        review_mod.report_result(client, plan, result)

    assert [call.args[0] for call in pr.create_review_comment_reply.call_args_list] == [1, 3]
    assert "1 review thread(s) on PR #5440 were asked in again during the run" in caplog.text
    # The pull request is told that one waits, and not that each has its answer.
    report = status.edit.call_args.args[0]
    assert report.startswith(
        f"Pushed {_SHA} to this branch for 3 review comments.\n\n"
        "1 thread got a new comment while this ran and has no answer yet. The next revision takes it up.\n\n"
    )
    # The threads cannot be read again: none is held back.
    monkeypatch.setattr(
        review_mod.release_review, "list_review_threads", MagicMock(side_effect=RuntimeError("GitHub answered 502")),
    )
    pr.create_review_comment_reply.reset_mock()
    review_mod.report_result(client, plan, result)
    assert [call.args[0] for call in pr.create_review_comment_reply.call_args_list] == [1, 2, 3]
    assert "Each thread has its answer." in status.edit.call_args.args[0]


def test_only_a_later_comment_from_someone_the_run_answered_holds_a_thread_back(monkeypatch) -> None:
    """Whom the bot answers is who the run was told it answers: a stranger who was in a thread is none of them."""
    asked, later = "2026-11-18T07:00:00Z", "2026-11-18T09:00:00Z"
    threads = (
        _thread("T1", _comment(1, "alice", "Check the pid first."), _comment(11, "bob", "Same here.")),
        _thread("T2", _comment(2, "alice", "Is ten seconds enough?")),
        _thread("T3", _comment(3, "alice", "Say why."), _comment(13, "alice", "In the test's comment.", at=asked)),
    )
    labelled, _reason = _asked_for(monkeypatch, pr=_pr(branch=_CHANGE_BRANCH), threads=threads, asked=ThreadComment("alice", ""))
    plan, _issue = _plan(monkeypatch, _pr(), threads)
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=plan.task, commit_sha=_SHA,
                       candidate=FixCandidate(action=CandidateAction.PATCH, replies=_REPLIES))
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: (
        _thread("T1", *threads[0].comments, _comment(21, "bob", "Any news?", at=later)),
        _thread("T2", *threads[1].comments, _comment(22, "alice", "And on Alpine?", at=later)),
        # The request was deleted, which leaves an earlier comment as the last: nothing was added.
        _thread("T3", threads[2].comments[0]),
    ))
    monkeypatch.setattr(review_mod, "GitHubGraphQLClient", MagicMock())
    monkeypatch.setenv("TARGET_TOKEN", "token")

    assert review_mod.asked_again(plan.task, result) == {"T2"}
    # The report says how many wait, and for a labelled issue's change that a committer has to ask.
    two = review_mod.report_body(plan.task, result, again=frozenset({"T1", "T2"}))
    assert "\n\n2 threads got new comments while this ran and have no answer yet. The next revision takes them up.\n\n" in two
    one = review_mod.report_body(labelled, replace(result, task=labelled), again=frozenset({"T2"}))
    assert "has no answer yet. A revision asked for with `@valkeyrie-ops address` takes it up." in one


def test_every_thread_is_read_again_however_many_the_pull_request_has(monkeypatch) -> None:
    """The threads that wait are capped for a run's plan. Capped here too, the one asked in again could be cut."""
    plan = _planned(monkeypatch)
    result = FixResult(kind=ResultKind.PUSHED, summary="Pushed.", task=plan.task, commit_sha=_SHA,
                       candidate=FixCandidate(action=CandidateAction.PATCH, replies=_REPLIES))
    others = tuple(
        _thread(f"S{n:02}", _comment(100 + n, "alice", "Fix.", at="2026-11-01T00:00:00Z"))
        for n in range(MAX_REVIEW_THREADS + 1)
    )
    again = _thread("T2", _comment(2, "alice", "Is ten seconds enough?"), _comment(12, "alice", "And on Alpine?",
                                                                                 at="2026-11-18T09:00:00Z"))
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: (*others, again))
    monkeypatch.setattr(review_mod, "GitHubGraphQLClient", MagicMock())
    monkeypatch.setenv("TARGET_TOKEN", "token")

    assert review_mod.asked_again(plan.task, result) == {"T2"}
    # A failed attempt answers no thread, and reads none again.
    assert review_mod.asked_again(plan.task, replace(result, kind=ResultKind.FAILED)) == frozenset()


# --- a conflict with the base branch -----------------------------------------


def _marker(state="answered", head=_SHA):
    return review_mod._CONFLICT.format(head=head, state=state)


def _answered(head=_SHA):
    return (_BOT, f"No change was made.\n\n{_marker(head=head)}")


def test_a_conflict_alone_is_planned_on_the_base_branchs_tip(monkeypatch) -> None:
    plan, issue = _plan(monkeypatch, _pr(mergeable=False), ())

    target, task = plan.task.target, plan.task
    assert (target.expected_sha, target.conflicting_head, target.branch) == (_TIP, _SHA, _BRANCH)
    assert (task.failure.head_sha, task.failure.base_branch, task.revision.base_sha) == (_TIP, "unstable", _TIP)
    assert task.revision.threads == ()
    # Counted from here: an attempt that dies says nothing more.
    issue.create_comment.assert_called_once_with(f"Addressing the conflict with `unstable`.\n\n{_marker('tried')}")


def test_a_conflict_and_the_threads_that_wait_are_one_revision(monkeypatch) -> None:
    threads = (_thread("T1", _comment(1, "alice", "Say why.")),)

    # A new request is reason to try a conflict again that the bot gave up for this head.
    plan, issue = _plan(monkeypatch, _pr(mergeable=False, comments=(_answered(),)), threads)

    assert plan.task.target.conflicting_head == _SHA
    assert [thread.node_id for thread in plan.task.revision.threads] == ["T1"]
    assert issue.create_comment.call_args.args[0].startswith("Addressing the conflict with `unstable` and 1 review comment.")


def test_a_conflict_is_answered_once_for_a_head_until_someone_asks(monkeypatch) -> None:
    """A poll finds the pull request again every half hour: a conflict it gave up must not be tried on each."""
    given_up = _pr(mergeable=False, comments=(_answered(),))

    planned, issue = _plan(monkeypatch, given_up, ())

    assert planned["reason"] == "no review thread waits for an answer"
    issue.create_comment.assert_not_called()
    # Another head's answer, and anyone's comment that reads like one, are none.
    for comments in ((_answered("c" * 40),), (("mallory", _answered()[1]),)):
        assert isinstance(_plan(monkeypatch, _pr(mergeable=False, comments=comments), ())[0], FixPlan)
    # The command asks again, with nothing added to it.
    task, _reason = _asked_for(monkeypatch, pr=given_up, asked=ThreadComment("alice", ""))
    assert task.target.conflicting_head == _SHA and task.revision.threads == ()


def test_a_command_waits_for_github_to_say_whether_the_pull_request_conflicts(monkeypatch) -> None:
    monkeypatch.setattr(review_mod.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(review_mod.release_review, "list_review_threads", lambda *_args: ())
    reads = iter((None, False))
    client, _issue, _status = _client(_pr(mergeable=None))
    client.get_repo().get_pull = lambda _number: _pr(mergeable=next(reads))

    def ask():
        return review_mod.revision_task(
            client, client.get_repo(), _pr(mergeable=None), gql=MagicMock(), authorize=_members("alice"),
            asked=ThreadComment("alice", ""),
        )

    assert ask()[0].target.conflicting_head == _SHA
    client.get_repo().get_pull = lambda _number: _pr(mergeable=None)
    assert ask() == (
        None, "no review thread waits for an answer, and GitHub has not yet said whether it conflicts with unstable",
    )


def _labelled_client(monkeypatch, pr, *, state="open", last_edited=None):
    """A client whose issue 7 a committer labelled, event 500, and that a thread on ``pr`` waits for."""
    monkeypatch.setattr(
        review_mod.release_review, "list_review_threads",
        lambda *_args: (_thread("T1", _comment(1, "alice", "Say why.")),),
    )
    client, issue, _status = _client(pr)
    issue.title, issue.body, issue.state, issue.labels, issue.number = "[BUG] wrong reply", "", state, [], 7
    issue.get_events.return_value = [SimpleNamespace(
        id=500, event="labeled", label=SimpleNamespace(name="needs-agent-fix"), actor=SimpleNamespace(login="alice"),
        created_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
    )]
    client.get_repo().requester = SimpleNamespace(graphql_query=lambda *_args: (
        {}, {"data": {"repository": {"issue": {"lastEditedAt": last_edited}}}},
    ))
    return client


def test_a_labelled_issues_conflict_is_resolved_unasked_and_its_threads_are_not_taken_up(monkeypatch) -> None:
    pr = _pr(branch=_CHANGE_BRANCH, mergeable=False)
    client = _labelled_client(monkeypatch, pr)

    task, _reason = review_mod.revision_task(client, client.get_repo(), pr, gql=MagicMock(), authorize=_members("alice"))

    assert task.target.conflicting_head == _SHA and task.revision.threads == ()
    assert task.request.number == 7
    # Without a conflict nothing starts there unasked.
    calm = _pr(branch=_CHANGE_BRANCH)
    assert review_mod.revision_task(client, client.get_repo(), calm, gql=MagicMock(), authorize=_members("alice"))[0] is None


@pytest.mark.parametrize("changed", [{"state": "closed"}, {"last_edited": "2026-11-20T13:00:00Z"}])
def test_a_labelled_issues_conflict_waits_for_a_committer_once_nobody_vouches_for_its_issue(monkeypatch, changed) -> None:
    """Anyone can edit their issue after a committer labelled it, and the revision reads its text."""
    pr = _pr(branch=_CHANGE_BRANCH, mergeable=False)
    client = _labelled_client(monkeypatch, pr, **changed)
    repo = client.get_repo()

    assert review_mod.conflict_waits(repo, pr) is False
    assert review_mod.revision_task(client, repo, pr, gql=MagicMock(), authorize=_members("alice"))[0] is None
    asked = review_mod.revision_task(
        client, repo, pr, gql=MagicMock(), authorize=_members("alice"), asked=ThreadComment("alice", ""),
    )
    assert asked[0].target.conflicting_head == _SHA


def test_what_came_of_a_conflict_is_reported_and_recorded_for_the_head_that_had_it(monkeypatch) -> None:
    plan, _issue = _plan(monkeypatch, _pr(mergeable=False), ())
    patch = FixCandidate(action=CandidateAction.PATCH, reasoning="Keeps the new wait and drops the kill.")
    refusal = FixCandidate(action=CandidateAction.REFUSE, summary="Both sides rewrote the parser.", agent_refused=True)

    _summary, _replies, pushed = _report(plan, FixResult(
        kind=ResultKind.PUSHED, summary="Merged.", task=plan.task, candidate=patch, commit_sha=_TIP,
    ))
    _summary, _replies, refused = _report(plan, FixResult(
        kind=ResultKind.REFUSED, summary=refusal.summary, task=plan.task, candidate=refusal,
    ))
    _summary, _replies, failed = _report(plan, FixResult(kind=ResultKind.FAILED, summary="API error", task=plan.task))

    assert pushed.startswith(
        f"Pushed {_TIP} to this branch for the conflict with `unstable`.\n\nKeeps the new wait and drops the kill."
    )
    assert refused.startswith("No change was made for the conflict with `unstable`. Both sides rewrote the parser.")
    assert _marker() in pushed and _marker() in refused
    # A failed attempt answered nothing: it counts as one, and the conflict is tried again.
    assert _marker() not in failed and _marker("tried") in failed


def test_a_conflict_is_given_up_after_its_own_attempts_failed(monkeypatch) -> None:
    """Runs that failed for something else before the conflict are none of them."""
    tried = (_BOT, f"Addressing the conflict with `unstable`.\n\n{_marker('tried')}")
    other = (_BOT, f"Addressing the conflict with `unstable`.\n\n{_marker('tried', 'c' * 40)}")

    def waits(*comments):
        return review_mod.conflict_waits(SimpleNamespace(), _pr(mergeable=False, comments=comments))

    assert waits(*(tried,) * (MAX_FAILED_ATTEMPTS - 1), other, other)
    assert not waits(*(tried,) * MAX_FAILED_ATTEMPTS)


@pytest.mark.parametrize(("changed", "why"), [
    ({}, ""), ({"state": "closed"}, "Its issue was closed or edited since."),
    ({"last_edited": "2026-11-20T13:00:00Z"}, "Its issue was closed or edited since."),
])
def test_what_was_made_unasked_is_not_pushed_once_its_issue_changed(monkeypatch, changed, why) -> None:
    pr = _pr(branch=_CHANGE_BRANCH, mergeable=False)
    client = _labelled_client(monkeypatch, pr, **changed)
    plan = SimpleNamespace(task=SimpleNamespace(failure=SimpleNamespace(repo_full_name="valkey-io/valkey", pr_number=5440)))

    assert review_mod.unvouched_since(client, plan) == why
