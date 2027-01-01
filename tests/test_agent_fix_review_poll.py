"""Tests for the review poller.

Like the comment poller it is a trigger, so the tests pin down when it starts
a revision and when it does not: a pull request that is not the bot's fix, no
unanswered thread, a revision already queued or running, and a request whose
attempts are used up all start nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import yaml

from scripts.agent_fix import review_poll
from scripts.agent_fix.github_runs import timestamp
from scripts.agent_fix.models import MAX_FAILED_ATTEMPTS, ReviewThread, ThreadComment

_REPO = "valkey-io/valkey"
_ASKED = "2026-11-18T05:35:52Z"


def _thread(asked_at: str = _ASKED) -> ReviewThread:
    return ReviewThread(
        node_id="T1", comment_id=1, path="tests/unit/a.tcl", line=3, diff_hunk="",
        comments=(ThreadComment("alice", "Say why."),), asked_at=asked_at,
    )


def _run(number: int, *, status: str = "completed", created: str = "2026-11-18T06:00:00+00:00", conclusion="failure"):
    return SimpleNamespace(
        display_title=review_poll.run_title(_REPO, number), status=status, conclusion=conclusion if status == "completed" else None,
        created_at=datetime.fromisoformat(created),
    )


def _pulls(*numbers, head="agent/fix/upstream/8cc858e40f9bce3d"):
    """The bot's open pull requests as its search lists them (``upstream.bot_pulls``)."""
    return lambda _repo, _bot, _branch, enough: [{"number": number, "headRefName": head} for number in numbers]


def _poll(
    monkeypatch, *, numbers=(5440,), threads=(_thread(),), not_revisable="", runs=(), pulls=None, listed=None,
    conflicts=(),
):
    """One pass over the bot's pull requests ``numbers``; the pull requests a revision was started for.

    ``threads`` wait on each of them, or on each by its number. ``runs`` are the runs read in the pass;
    ``listed``, when given, is what the workflow lists instead, newest first, for the poller to read itself, or
    a callable taking ``get_runs``'s keywords that lists them. ``conflicts`` are the pull requests whose conflict
    waits (``review.conflict_waits``).
    """
    monkeypatch.setattr(review_poll.upstream, "bot_pulls", pulls or _pulls(*numbers))
    monkeypatch.setattr(review_poll.review, "team_member", lambda _gh: lambda _login: True)
    monkeypatch.setattr(review_poll.review, "not_revisable", lambda _pr, _repo: not_revisable)
    # Asked with the pull request, whose reviews' summaries wait like its threads (``review.unanswered_summaries``).
    monkeypatch.setattr(
        review_poll.review, "unanswered_threads",
        lambda _gql, _repo, pr, _authorized: threads[pr.number] if isinstance(threads, dict) else threads,
    )
    monkeypatch.setattr(review_poll.review, "conflict_waits", lambda _repo, pr: pr.number in conflicts)
    agent = MagicMock()
    if listed is None:
        monkeypatch.setattr(review_poll, "_recent_runs", lambda _gh, _repo, since: (list(runs), 0.0))
    else:
        agent.get_repo.return_value.get_workflow.return_value.get_runs.side_effect = (
            listed if callable(listed) else lambda **_kwargs: iter(listed)
        )
    started: list[tuple[str, int]] = []
    target = MagicMock()
    target.get_repo.return_value = SimpleNamespace(
        default_branch="unstable", get_pull=lambda number: SimpleNamespace(number=number),
    )
    count = review_poll.poll_once(
        target, MagicMock(), agent, target_repo=_REPO, agent_repo="valkey-io/valkey-ci-agent",
        dispatch=lambda repo, number: started.append((repo, number)),
    )
    assert count == len(started)
    return started


def test_an_unanswered_thread_starts_a_revision_for_each_pull_request(monkeypatch) -> None:
    assert _poll(monkeypatch, numbers=(5437, 5440)) == [(_REPO, 5437), (_REPO, 5440)]


def test_nothing_starts_without_an_unanswered_thread_on_a_fix_of_the_bots(monkeypatch) -> None:
    assert _poll(monkeypatch, threads=()) == []
    assert _poll(monkeypatch, not_revisable="the pull request is not a fix the bot opened") == []
    assert _poll(monkeypatch, numbers=()) == []
    # Its pull request for a labelled issue is revised when a committer asks, not from here.
    assert _poll(monkeypatch, pulls=_pulls(5440, head="agent/fix/issue-7-500")) == []


def test_a_revision_already_queued_or_running_is_not_started_twice(monkeypatch) -> None:
    assert _poll(monkeypatch, runs=(_run(5440, status="queued"),)) == []
    assert _poll(monkeypatch, runs=(_run(5440, status="in_progress"),)) == []
    # Another pull request's run does not hold this one back.
    assert _poll(monkeypatch, runs=(_run(5437, status="in_progress"),)) == [(_REPO, 5440)]


def test_a_request_is_tried_a_bounded_number_of_times(monkeypatch) -> None:
    """A run that ended and left the thread unanswered failed it: the next pass tries once more, then stops."""
    failed = _run(5440)

    assert _poll(monkeypatch, runs=(failed,) * (MAX_FAILED_ATTEMPTS - 1)) == [(_REPO, 5440)]
    assert _poll(monkeypatch, runs=(failed,) * MAX_FAILED_ATTEMPTS) == []
    # Attempts are counted from the newest comment: a maintainer who replies again is heard again.
    later = _thread("2026-11-19T00:00:00Z")
    assert _poll(monkeypatch, threads=(_thread(), later), runs=(failed,) * MAX_FAILED_ATTEMPTS) == [(_REPO, 5440)]
    # A run that ended well answered what it took up: the threads it left, past the cap, are not parked by it.
    answered, cancelled = _run(5440, conclusion="success"), _run(5440, conclusion="cancelled")
    assert _poll(monkeypatch, runs=(answered,) * (MAX_FAILED_ATTEMPTS + 1)) == [(_REPO, 5440)]
    assert _poll(monkeypatch, runs=(answered, cancelled, failed)) == []


def test_the_runs_are_read_from_before_a_revision_still_running_could_have_started() -> None:
    """Read as the newest 100 of the workflow, a busy pull request's attempts fall out and its cap resets. The window
    is a full timestamp: a date would start it at midnight, and a newer comment on the same day would not move it."""
    workflow = MagicMock()
    workflow.get_runs.return_value = iter([_run(5440)])
    agent = MagicMock()
    agent.get_repo.return_value.get_workflow.return_value = workflow

    runs, _read_after = review_poll._recent_runs(agent, "valkey-io/valkey-ci-agent", since=_ASKED)

    assert len(runs) == 1
    # A fix job may run 350 minutes, and an hour is for the jobs around it and the queue.
    workflow.get_runs.assert_called_once_with(created=">=2026-11-17T22:45:52Z")
    # An unreadable time reads every run, as the count does.
    review_poll._recent_runs(agent, "valkey-io/valkey-ci-agent", since="not a time")
    assert workflow.get_runs.call_args_list[-1].kwargs == {}


def test_a_pull_requests_attempts_are_counted_however_many_other_runs_came_after(monkeypatch, caplog) -> None:
    """Its failed attempts are found behind a hundred newer runs of other pull requests, and when GitHub lists as
    many runs as it ever does, the poller waits rather than count short and try again, and says so as a warning:
    nothing answers the comment until a newer one."""
    others = [_run(5437, conclusion="success")] * 101

    assert _poll(monkeypatch, listed=others + [_run(5440)] * MAX_FAILED_ATTEMPTS) == []
    one_left = others + [_run(5440)] * (MAX_FAILED_ATTEMPTS - 1)
    assert _poll(monkeypatch, listed=one_left) == [(_REPO, 5440)]
    with caplog.at_level("WARNING", logger="scripts.agent_fix.review_poll"):
        assert _poll(monkeypatch, listed=[_run(5437, conclusion="success")] * 1000) == []
    assert f"Not starting a revision of {_REPO}#5440: the review workflow has more than 999 runs" in caplog.text
    assert f"its newest comment ({_ASKED})" in caplog.text


def test_a_revision_that_started_hours_before_the_comment_and_still_runs_is_not_started_twice(monkeypatch) -> None:
    """A review run may last longer than an hour: one from five hours before the comment is still the pull request's."""
    running = _run(5440, status="in_progress", created="2026-11-18T00:30:00+00:00")

    def listed_since(created: str = ">=0001-01-01"):
        return iter([run for run in (running,) if timestamp(run.created_at) >= timestamp(created[2:])])

    assert _poll(monkeypatch, listed=listed_since) == []


def test_the_runs_are_read_once_a_pass_for_every_pull_request(monkeypatch) -> None:
    reads: list[dict] = []

    def listed(**kwargs):
        reads.append(kwargs)
        return iter([_run(5437, status="queued")])

    older = {5437: (_thread(),), 5440: (_thread("2026-11-18T09:00:00Z"),), 5443: (_thread(),)}
    assert _poll(monkeypatch, numbers=(5437, 5440, 5443), threads=older, listed=listed) == [(_REPO, 5440), (_REPO, 5443)]
    # Once, from before the oldest of the comments that wait.
    assert reads == [{"created": ">=2026-11-17T22:45:52Z"}]
    # Not at all when no comment waits.
    assert _poll(monkeypatch, threads=(), listed=listed) == [] and len(reads) == 1


def test_a_pull_request_too_far_back_to_read_does_not_hold_back_the_others(monkeypatch) -> None:
    """With more runs than GitHub lists, the newest are read: a pull request whose window they cover is not kept waiting
    by one whose comment is a week old."""
    many = [_run(5443, conclusion="success", created="2026-11-17T12:00:00+00:00")] * 1000
    waiting = {5437: (_thread("2026-11-10T00:00:00Z"),), 5440: (_thread(),)}

    assert _poll(monkeypatch, numbers=(5437, 5440), threads=waiting, listed=many) == [(_REPO, 5440)]


def test_a_newer_comment_on_the_same_day_moves_the_window_past_the_runs_that_stalled_it(monkeypatch) -> None:
    """The warning says the pull request waits for a newer comment: one later the same day is enough, once the runs
    are older than a revision could still be running."""
    before = [_run(5437, conclusion="success", created="2026-11-18T06:00:00+00:00")] * 1000

    def listed_since(created: str = ">=0001-01-01"):
        return iter([run for run in before if timestamp(run.created_at) >= timestamp(created[2:])])

    assert _poll(monkeypatch, listed=listed_since) == []
    later = _thread("2026-11-18T13:47:33Z")
    assert _poll(monkeypatch, threads=(_thread(), later), listed=listed_since) == [(_REPO, 5440)]


def test_one_pull_request_that_cannot_be_read_does_not_stop_the_others(monkeypatch) -> None:
    def unanswered(_gql, _repo, pr, _authorized):
        if pr.number == 5437:
            raise RuntimeError("GitHub is unavailable")
        return (_thread(),)

    monkeypatch.setattr(review_poll.upstream, "bot_pulls", _pulls(5437, 5440))
    monkeypatch.setattr(review_poll.review, "team_member", lambda _gh: lambda _login: True)
    monkeypatch.setattr(review_poll.review, "not_revisable", lambda _pr, _repo: "")
    monkeypatch.setattr(review_poll.review, "unanswered_threads", unanswered)
    monkeypatch.setattr(review_poll.review, "conflict_waits", lambda _repo, _pr: False)
    monkeypatch.setattr(review_poll, "_recent_runs", lambda _gh, _repo, since: ([], 0.0))
    started: list[int] = []
    target = MagicMock()
    target.get_repo.return_value = SimpleNamespace(
        default_branch="unstable", get_pull=lambda number: SimpleNamespace(number=number),
    )

    review_poll.poll_once(
        target, MagicMock(), MagicMock(), target_repo=_REPO, agent_repo="valkey-io/valkey-ci-agent",
        dispatch=lambda _repo, number: started.append(number),
    )

    assert started == [5440]


def test_the_dispatch_names_only_the_pull_request() -> None:
    agent = MagicMock()
    workflow = agent.get_repo.return_value.get_workflow.return_value

    review_poll.dispatch_review(agent, agent_repo="valkey-io/valkey-ci-agent", ref="main")(_REPO, 5440)

    agent.get_repo.return_value.get_workflow.assert_called_once_with("agent-fix-review.yml")
    workflow.create_dispatch.assert_called_once_with("main", {"repo": _REPO, "pr": "5440"})


def test_a_timestamp_that_cannot_be_read_counts_every_run() -> None:
    naive = SimpleNamespace(display_title="", status="completed", conclusion="failure", created_at=datetime(2026, 11, 18, 6))

    assert review_poll.why_not_started("not a time", [naive] * MAX_FAILED_ATTEMPTS)


def test_the_review_workflow_is_found_by_its_run_name_and_runs_the_review_front_door() -> None:
    workflow = yaml.load(Path(".github/workflows/agent-fix-review.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["review"]

    # review_poll.run_title() finds a pull request's runs by this exact title.
    assert workflow["run-name"] == "Address review comments on ${{ inputs.repo }}#${{ inputs.pr }}"
    assert review_poll.run_title(_REPO, 5440) == "Address review comments on valkey-io/valkey#5440"
    assert job["uses"] == "./.github/workflows/agent-fix-run.yml"
    assert job["with"]["front_door"] == "review"
    # A revision and a requested fix both push to the pull request's head: one at a time.
    requested = yaml.load(Path(".github/workflows/agent-fix.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert job["concurrency"] == requested["jobs"]["agent-fix"]["concurrency"]
    assert workflow["permissions"] == {}


def test_a_conflict_starts_a_revision_on_every_kind_of_the_bots_pull_requests(monkeypatch) -> None:
    assert _poll(monkeypatch, threads=(), conflicts=(5440,)) == [(_REPO, 5440)]
    labelled = _pulls(5440, head="agent/fix/issue-7-500")
    assert _poll(monkeypatch, pulls=labelled, conflicts=(5440,)) == [(_REPO, 5440)]
    assert _poll(monkeypatch, threads=(), conflicts=(5440,), runs=(_run(5440, status="queued"),)) == []


def test_runs_that_keep_failing_start_no_more_than_a_bounded_number_a_day(monkeypatch) -> None:
    """One that ends before it can say anything on the pull request is counted nowhere else."""
    def failed(hours):
        return (_run(5440, created=(datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()),) * MAX_FAILED_ATTEMPTS

    assert _poll(monkeypatch, threads=(), conflicts=(5440,), runs=failed(2)) == []
    assert _poll(monkeypatch, threads=(), conflicts=(5440,), runs=failed(30)) == [(_REPO, 5440)]


def test_every_page_of_the_bots_pull_requests_is_read(monkeypatch) -> None:
    """A conflict does not update its pull request, which may be far down the search."""
    asked = []

    def listed(_repo, _bot, _branch, enough):
        asked.append(enough([]))
        return []

    assert _poll(monkeypatch, pulls=listed) == [] and asked == [False]


def test_a_conflict_is_tried_though_the_threads_beside_it_have_had_their_attempts(monkeypatch) -> None:
    """Their failures were before there was a conflict, and would have kept it waiting for a comment."""
    failed = (_run(5440),) * MAX_FAILED_ATTEMPTS

    assert _poll(monkeypatch, runs=failed) == []
    assert _poll(monkeypatch, runs=failed, conflicts=(5440,)) == [(_REPO, 5440)]
    assert _poll(monkeypatch, runs=(*failed, _run(5440, status="queued")), conflicts=(5440,)) == []
