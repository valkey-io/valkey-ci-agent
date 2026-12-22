from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from github.PaginatedList import PaginatedList

from scripts.agent_fix import issue_dispatch, issues, labelled
from scripts.agent_fix.issue_state import AGENT_LABEL
from scripts.agent_fix.models import MAX_FAILED_ATTEMPTS
from tests.test_agent_fix_issues import (
    _BOT,
    _issue,
    _job_issue_body,
    _linked_pr_event,
    _test_issue_body,
)


def _detector_issue(number, **kwargs):
    issue = _issue(number=number, **kwargs)
    issue.get_comments = lambda: list(issue.comments)
    return issue


def _reported(issue, run_id, action="refused"):
    failure = issues.parse_issue(issue)
    issues._terminal_comment(  # the comment the issue fix posts on finishing
        issue, replace(failure, run_id=run_id),
        repo_full_name="o/r", action=action, summary="no safe fix",
    )
    issue.comments[-1].user = SimpleNamespace(login=_BOT)


def _workflow(*runs, failed=()):
    """``runs`` as (status, title); ``failed`` the titles of failed completed runs."""
    def get_runs(status=None):
        if status == "failure":
            return [SimpleNamespace(status="completed", conclusion="failure", display_title=title)
                    for title in failed]
        return [SimpleNamespace(status=s, display_title=title) for s, title in runs]
    return SimpleNamespace(get_runs=get_runs)


def _dispatch(listed, workflow, *, max_runs=3, other=None):
    dispatched = []
    decisions = issue_dispatch.dispatch_issues(
        SimpleNamespace(get_issues=lambda **_kwargs: listed), workflow, other=other or _workflow(),
        repo_full_name="o/r", bot_login=_BOT, max_runs=max_runs,
        dispatch=lambda issue, run_id: dispatched.append(issue),
    )
    return dispatched, {d.issue: d.reason for d in decisions if d.action == "skipped"}


def test_empty_lazy_run_collection_does_not_crash():
    class EmptyRequester:
        per_page = 30

        def requestJsonAndCheck(self, *_args, **_kwargs):
            return {}, []

    runs = PaginatedList(SimpleNamespace, EmptyRequester(), firstUrl="/actions/workflows/1/runs")
    workflow = SimpleNamespace(get_runs=lambda: runs)

    assert issue_dispatch.active_runs(workflow) == []


def test_eligible_issues_are_dispatched_newest_first_until_the_cap_counts_running_ones():
    workflow = _workflow(
        ("in_progress", "Agent fix CI issue #9"), ("completed", "Agent fix CI issue #8"), ("queued", "Agent fix CI issue #1"),
    )

    dispatched, skipped = _dispatch([_detector_issue(n) for n in (9, 8, 7, 6)], workflow, max_runs=4)

    assert dispatched == [8, 7]  # two of four already active
    assert "in progress" in skipped[9]


def test_nothing_is_listed_when_the_cap_is_already_reached():
    def unlisted(**_kwargs):
        raise AssertionError("listed issues with no free run")

    decisions = issue_dispatch.dispatch_issues(
        SimpleNamespace(get_issues=unlisted), _workflow(("in_progress", "Agent fix CI issue #9")), other=_workflow(),
        repo_full_name="o/r", bot_login=_BOT, max_runs=1, dispatch=lambda _n, _r: None,
    )

    assert decisions == []


def test_the_two_queues_share_the_bound_on_runs_at_once():
    """Both queues' runs hold runners from the one pool: the other queue's live runs count, its finished ones not."""
    labelled_runs = _workflow(("in_progress", "Agent fix issue #20 (label 500)"), ("queued", "Agent fix issue #21 (label 501)"),
                              ("completed", "Agent fix issue #22 (label 502)"))
    detector_runs = _workflow(("queued", "Agent fix CI issue #9"), ("completed", "Agent fix CI issue #8"))

    dispatched, _skipped = _dispatch([_detector_issue(n) for n in (8, 7, 6)], detector_runs, max_runs=4, other=labelled_runs)
    assert dispatched == [8]  # one detector run and two labelled runs are active: one of four is free

    def unlisted(**_kwargs):
        raise AssertionError("listed issues with no free run")

    assert issue_dispatch.dispatch_labelled(
        SimpleNamespace(get_issues=unlisted), labelled_runs, other=detector_runs, bot_login=_BOT, max_runs=3,
        dispatch=lambda *_args: None,
    ) == []


def test_issues_that_need_no_run_are_skipped_with_their_reason():
    linked = _detector_issue(5)
    linked.timeline.append(_linked_pr_event(5))
    tried = _detector_issue(4)
    _reported(tried, run_id=100)
    listed = [
        _detector_issue(6, assignees=("someone",)),
        linked,
        tried,
        _detector_issue(3, author="someone"),
    ]

    dispatched, skipped = _dispatch(listed, _workflow())

    assert dispatched == []
    assert skipped == {
        6: "issue #6 is assigned",
        5: "issue #5 already has an open linked pull request",
        4: "the bot is done with run 100",
    }  # #3 is not a detector issue at all


def test_a_newer_occurrence_than_the_one_reported_gets_another_run():
    issue = _detector_issue(7, body=_test_issue_body(run_id=200))
    _reported(issue, run_id=100)

    dispatched, _skipped = _dispatch([issue], _workflow())

    assert dispatched == [7]


def test_a_test_that_keeps_failing_is_answered_twice_until_a_person_says_something():
    """Each new occurrence made the issue eligible again, and the bot refused, or opened a pull request, each time."""
    from scripts.agent_fix.models import CandidateAction, FixCandidate

    issue = _detector_issue(7, body=_test_issue_body(run_id=400))

    def answered(run_id, action, newer_run=0):
        issues._terminal_comment(
            issue, replace(issues.parse_issue(issue), run_id=run_id), repo_full_name="o/r", action=action,
            summary="s", pr_number=9, candidate=FixCandidate(action=CandidateAction.REFUSE), newer_run=newer_run,
        )
        issue.comments[-1].user = SimpleNamespace(login=_BOT)

    # A fix for a test that failed again while it was made records both runs, and is one answer. A refusal
    # code gave before any session ran, for a run whose logs have expired say, is no attempt at all.
    answered(100, "opened", newer_run=150)
    _reported(issue, run_id=200)
    assert _dispatch([issue], _workflow())[0] == [7]

    answered(300, "refused")
    dispatched, skipped = _dispatch([issue], _workflow())
    assert dispatched == []
    assert skipped[7] == "the bot answered this issue 2 times since a person last commented on it"

    # Another bot's comment is no new evidence. A person's is what the next attempt can use.
    issue.comments.append(SimpleNamespace(user=SimpleNamespace(login="github-actions[bot]"), body="Failed again."))
    assert _dispatch([issue], _workflow())[0] == []
    issue.comments.append(SimpleNamespace(user=SimpleNamespace(login="a-maintainer"), body="It is the port, not the wait."))
    assert _dispatch([issue], _workflow())[0] == [7]


def _done(issue):
    return issues.fix_reported(issue, issues.parse_issue(issue), repo_full_name="o/r", bot_login=_BOT)


def test_a_failed_attempt_posts_nothing_and_its_failed_run_counts_instead():
    """While the bot is unstable, a failed attempt is not commented on the issue."""
    issue = _detector_issue(4, body=_test_issue_body(run_id=100))
    issues._terminal_comment(
        issue, issues.parse_issue(issue), repo_full_name="o/r", action="failed", summary="agent crashed",
    )
    assert issue.comments == [] and not _done(issue)

    seen = []
    issue_dispatch.dispatch_issues(
        SimpleNamespace(get_issues=lambda **_kwargs: [issue]), _workflow(), other=_workflow(),
        repo_full_name="o/r", bot_login=_BOT, max_runs=3,
        dispatch=lambda number, run_id: seen.append((number, run_id)),
    )
    assert seen == [(4, 100)]  # the run's name carries the occurrence

    once = _workflow(failed=["Agent fix CI issue #4 (run 100)", "Agent fix CI issue #4 (run 99)", "Agent fix CI issue #4"])
    assert _dispatch([issue], once)[0] == [4]
    twice = _workflow(failed=["Agent fix CI issue #4 (run 100)"] * 2)
    dispatched, skipped = _dispatch([issue], twice)
    assert dispatched == [] and skipped[4] == "2 attempts at run 100 failed"


def test_a_result_ends_the_occurrence():
    opened = _detector_issue(5, body=_test_issue_body(run_id=100))
    _reported(opened, 100, action="opened")
    assert _done(opened)


def test_another_occurrences_result_does_not_count_for_this_one():
    issue = _detector_issue(4, body=_test_issue_body(run_id=200))
    _reported(issue, 100, action="opened")  # an earlier occurrence's draft

    assert not _done(issue)


def test_a_result_recorded_before_the_marker_still_counts():
    issue = _detector_issue(4, body=_test_issue_body(run_id=100))
    issue.comments.append(SimpleNamespace(
        user=SimpleNamespace(login=_BOT),
        body="**Automatic CI fix \u2014 failed.** The automatic fix attempt failed: boom\n\n"
             "Source: [run 100](https://github.com/o/r/actions/runs/100).",
    ))

    assert _done(issue)


# --- the other queue: issues a committer labelled --------------------------------------


def _labelled_issue(number, *, title="[BUG] wrong reply", event=500):
    applied = SimpleNamespace(
        id=event, event="labeled", label=SimpleNamespace(name=AGENT_LABEL), actor=SimpleNamespace(login="committer"),
        created_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
    )
    issue = SimpleNamespace(
        number=number, title=title, pull_request=None, labels=[SimpleNamespace(name=AGENT_LABEL)],
        get_events=lambda: [applied], get_comments=lambda: [], comments=[], removed=[],
    )
    issue.create_comment = issue.comments.append
    issue.remove_from_labels = issue.removed.append
    return issue


def _dispatch_labelled(listed, workflow, monkeypatch, *, max_runs=3, dry_run=False):
    dispatched = []
    decisions = issue_dispatch.dispatch_labelled(
        SimpleNamespace(get_issues=lambda **_kwargs: listed), workflow, other=_workflow(), bot_login=_BOT,
        max_runs=max_runs,
        dispatch=lambda issue, label, attempt: dispatched.append((issue, label, attempt)), dry_run=dry_run,
    )
    return dispatched, {d.issue: d.reason for d in decisions if d.action != "dispatched"}


def test_labelled_issues_are_dispatched_bugs_first_until_the_cap_counts_running_ones(monkeypatch):
    workflow = _workflow(("in_progress", "Agent fix issue #9 (label 500)"), ("completed", "Agent fix issue #7 (label 500)"))
    listed = [_labelled_issue(9), _labelled_issue(8, title="[NEW] an option"), _labelled_issue(7), _labelled_issue(6)]

    dispatched, skipped = _dispatch_labelled(listed, workflow, monkeypatch)

    # One of three runs is active; the feature request waits for the bugs.
    assert dispatched == [(7, 500, 1), (6, 500, 1)]
    assert skipped == {9: "an agent-fix-labelled.yml run for it is in progress"}


def test_no_labelled_issue_is_listed_when_the_cap_is_already_reached(monkeypatch):
    def unlisted(**_kwargs):
        raise AssertionError("listed issues with no free run")

    workflow = _workflow(("queued", "Agent fix issue #9 (label 500)"))
    decisions = issue_dispatch.dispatch_labelled(
        SimpleNamespace(get_issues=unlisted), workflow, other=_workflow(), bot_login=_BOT, max_runs=1,
        dispatch=lambda *_args: None,
    )

    assert decisions == []


def test_a_labelling_is_given_up_after_its_attempts_failed_and_the_issue_is_told(monkeypatch):
    """The issue still waits (it is listed), so its last run died without answering it: as a run that cannot reach
    GitHub does. The dispatcher runs with GitHub reachable, and answers for it."""
    failed = ["Agent fix issue #7 (label 500)"] * MAX_FAILED_ATTEMPTS + [
        "Agent fix issue #6 (label 500)", "Agent fix issue #5 (label 499)", "Agent fix issue #5",
    ]
    listed = [_labelled_issue(7), _labelled_issue(6), _labelled_issue(5)]

    dispatched, skipped = _dispatch_labelled(listed, _workflow(failed=failed), monkeypatch)

    # The next attempt's number goes with it: the last one reports its failure on the issue when it gets that far.
    # A failed run for an earlier labelling of the issue, or a manual one, does not count.
    assert dispatched == [(6, 500, 2), (5, 500, 1)]
    assert skipped == {7: f"{MAX_FAILED_ATTEMPTS} attempts at this labelling failed; the issue is told"}
    given_up, *others = listed
    assert len(given_up.comments) == 1 and given_up.removed == [AGENT_LABEL]
    assert f"No change was prepared: {MAX_FAILED_ATTEMPTS} attempts stopped with an error." in given_up.comments[0]
    assert given_up.comments[0].endswith(labelled._MARKER.format(label=500, outcome="failed"))
    assert all(issue.comments == [] and issue.removed == [] for issue in others)


def test_a_dry_run_tells_no_issue_its_attempts_are_used_up(monkeypatch):
    failed = ["Agent fix issue #7 (label 500)"] * MAX_FAILED_ATTEMPTS
    issue = _labelled_issue(7)

    _dispatched, skipped = _dispatch_labelled([issue], _workflow(failed=failed), monkeypatch, dry_run=True)

    assert skipped == {7: f"{MAX_FAILED_ATTEMPTS} attempts at this labelling failed; the issue would be told"}
    assert issue.comments == [] and issue.removed == []


def test_the_dispatcher_starts_the_labelled_workflow_with_inputs_it_declares(monkeypatch):
    started = []
    workflow = SimpleNamespace(create_dispatch=lambda ref, inputs: started.append((ref, inputs)) or True)
    workflows = {issue_dispatch.LABELLED_WORKFLOW: workflow, issue_dispatch.WORKFLOW: _workflow()}
    agent_repo = SimpleNamespace(get_workflow=workflows.__getitem__)
    repos = {"valkey-io/valkey": SimpleNamespace(), "valkey-io/valkey-ci-agent": agent_repo}
    monkeypatch.setattr(issue_dispatch, "Github", lambda **_kwargs: SimpleNamespace(get_repo=repos.__getitem__))
    monkeypatch.setattr(
        issue_dispatch, "dispatch_labelled", lambda _repo, _workflow, *, dispatch, **_kwargs: dispatch(7, 500, 2) or [],
    )
    for name, value in (("TARGET_TOKEN", "t"), ("GITHUB_TOKEN", "g"), ("GITHUB_REPOSITORY", "valkey-io/valkey-ci-agent"),
                        ("GITHUB_REF_NAME", "main")):
        monkeypatch.setenv(name, value)

    issue_dispatch.main(["--repo", "valkey-io/valkey", "--queue", "labelled", "--max-runs", "2"])

    # It says it started the run: the run does not count the cap the dispatcher kept to again.
    assert started == [("main", {"issue": "7", "label_event": "500", "attempt": "2", "dispatched": "true"})]
    declared = yaml.safe_load(
        Path(".github/workflows", issue_dispatch.LABELLED_WORKFLOW).read_text(encoding="utf-8"),
    )[True]["workflow_dispatch"]["inputs"]
    assert set(started[0][1]) <= set(declared)


@pytest.mark.parametrize(("label_event", "replay", "label"), [
    (500, "", "500"), (500, "c" * 40, "500"), (0, "", None), (0, "c" * 40, None),
])
def test_the_dispatcher_reads_the_labelled_workflows_run_name(label_event, replay, label):
    workflow = yaml.safe_load(Path(".github/workflows", issue_dispatch.LABELLED_WORKFLOW).read_text(encoding="utf-8"))
    template = workflow["run-name"]
    assert template == (
        "Agent fix issue #${{ inputs.issue }}"
        "${{ inputs.label_event && format(' (label {0})', inputs.label_event) || '' }}"
        "${{ inputs.replay && ' (replay)' || '' }}"
    )
    # The name as GitHub renders that template.
    name = re.sub(r"\$\{\{.*?\}\}", "{}", template).format(
        7, f" (label {label_event})" if label_event else "", " (replay)" if replay else "",
    )

    match = issue_dispatch.LABELLED_RUN_NAME.match(name)

    assert match is not None and (match.group("issue"), match.group("run")) == ("7", label)
    assert issue_dispatch.RUN_NAME.match(name) is None


def _labelled_runs(*runs):
    """``runs`` as (id, status, issue)."""
    return SimpleNamespace(get_runs=lambda **_kwargs: [
        SimpleNamespace(id=run_id, status=status, display_title=f"Agent fix issue #{issue}")
        for run_id, status, issue in runs
    ])


def test_a_run_started_by_hand_waits_while_as_many_started_before_it_are_active():
    workflow = _labelled_runs(
        (10, "in_progress", 1), (11, "queued", 2), (12, "completed", 3), (20, "in_progress", 4), (30, "queued", 5),
    )

    none = SimpleNamespace(get_runs=lambda **_kwargs: [])

    # Of the runs started at once, the first ones go on: those after this one do not count, nor finished ones.
    assert issue_dispatch.deferral(workflow, none, max_runs=2, run_id=20) == (
        "2 fix runs started before this one are active (the most is 2)"
    )
    assert issue_dispatch.deferral(workflow, none, max_runs=3, run_id=20) == ""
    assert issue_dispatch.deferral(workflow, none, max_runs=2, run_id=11) == ""
    # A detector run started before it holds a runner from the same pool.
    detector = SimpleNamespace(get_runs=lambda **_kwargs: [
        SimpleNamespace(id=15, status="in_progress", display_title="Agent fix CI issue #9"),
    ])
    assert issue_dispatch.deferral(workflow, detector, max_runs=3, run_id=20) == (
        "3 fix runs started before this one are active (the most is 3)"
    )
    assert issue_dispatch.deferral(workflow, detector, max_runs=2, run_id=11) == ""


def _main_env(monkeypatch, passes, dispatcher_runs=()):
    """``main`` for the labelled queue, with ``dispatch_labelled`` answering one of ``passes`` each time it is read.

    Returns the inputs the dispatcher's own workflow was started with.
    """
    queued = []
    dispatcher = SimpleNamespace(
        get_runs=lambda: list(dispatcher_runs),
        create_dispatch=lambda ref, inputs: queued.append((ref, inputs)) or True,
    )
    workflows = {issue_dispatch.DISPATCH_WORKFLOW: dispatcher, issue_dispatch.LABELLED_WORKFLOW: None,
                 issue_dispatch.WORKFLOW: None}
    repos = {
        "valkey-io/valkey": SimpleNamespace(),
        "valkey-io/valkey-ci-agent": SimpleNamespace(get_workflow=workflows.__getitem__),
    }
    monkeypatch.setattr(issue_dispatch, "Github", lambda **_kwargs: SimpleNamespace(get_repo=repos.__getitem__))
    answers = iter(passes)
    monkeypatch.setattr(issue_dispatch, "dispatch_labelled", lambda *_args, **_kwargs: next(answers))
    for name, value in (("TARGET_TOKEN", "t"), ("GITHUB_TOKEN", "g"), ("GITHUB_REPOSITORY", "valkey-io/valkey-ci-agent"),
                        ("GITHUB_REF_NAME", "main")):
        monkeypatch.setenv(name, value)
    return queued


def test_a_scheduled_run_reads_the_labelled_issues_again_every_interval(monkeypatch, capsys):
    queued = _main_env(monkeypatch, [
        [issue_dispatch.Decision(7, "dispatched"), issue_dispatch.Decision(6, "gave up", "the issue is told"),
         issue_dispatch.Decision(8, "skipped", "a run is active")],
        [issue_dispatch.Decision(8, "dispatched"), issue_dispatch.Decision(9, "skipped", "a run is active")],
    ])
    asked = {}

    def twice(poll_once, *, interval_seconds, duration_seconds, **_kwargs):
        asked.update(interval=interval_seconds, duration=duration_seconds)
        return [poll_once(), poll_once()]

    monkeypatch.setattr(issue_dispatch, "run_poll_loop", twice)
    monkeypatch.setenv(issue_dispatch.POLL_INTERVAL_ENV, "300")
    monkeypatch.setenv(issue_dispatch.POLL_DURATION_ENV, "99999")

    issue_dispatch.main(["--repo", "valkey-io/valkey", "--queue", "labelled", "--max-runs", "2"])

    # The duration is kept under the hour the App's token lasts.
    assert asked == {"interval": 300, "duration": 55 * 60}
    # It queued its next run as it started: that one takes over when this ends, whenever the schedule next fires.
    assert queued == [("main", {"sustained": "true", "dry_run": "false"})]
    # What every pass did, which is what it wrote, and what the last one left waiting.
    assert [(d["issue"], d["action"]) for d in json.loads(capsys.readouterr().out)] == [
        (7, "dispatched"), (6, "gave up"), (8, "dispatched"), (9, "skipped"),
    ]


def test_a_run_started_by_hand_reads_the_labelled_issues_once(monkeypatch, capsys):
    queued = _main_env(monkeypatch, [[issue_dispatch.Decision(7, "dispatched")]])
    monkeypatch.delenv(issue_dispatch.POLL_INTERVAL_ENV, raising=False)
    monkeypatch.delenv(issue_dispatch.POLL_DURATION_ENV, raising=False)

    issue_dispatch.main(["--repo", "valkey-io/valkey", "--queue", "labelled", "--max-runs", "2"])

    assert [d["issue"] for d in json.loads(capsys.readouterr().out)] == [7]
    # It reads once and ends: nothing follows it.
    assert queued == []


def test_a_run_not_told_a_bound_keeps_to_the_constant(monkeypatch, capsys):
    """The scheduled dispatchers pass ``--max-runs`` only when the ``max_runs`` input is set: without it, ``MAX_RUNS``."""
    _main_env(monkeypatch, [[]])
    monkeypatch.delenv(issue_dispatch.POLL_INTERVAL_ENV, raising=False)
    monkeypatch.delenv(issue_dispatch.POLL_DURATION_ENV, raising=False)
    asked = {}
    monkeypatch.setattr(issue_dispatch, "dispatch_labelled", lambda *_args, **kwargs: asked.update(kwargs) or [])

    issue_dispatch.main(["--repo", "valkey-io/valkey", "--queue", "labelled"])

    assert asked["max_runs"] == issue_dispatch.MAX_RUNS == 10
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize(("runs", "queues"), [
    # Only this run, and older ones that finished.
    ([SimpleNamespace(id=2, status="in_progress"), SimpleNamespace(id=1, status="completed")], True),
    # The next one already waits, queued by the schedule or by an earlier run.
    ([SimpleNamespace(id=3, status="pending"), SimpleNamespace(id=2, status="in_progress")], False),
])
def test_a_run_queues_the_next_unless_one_already_waits(runs, queues):
    queued = []
    dispatcher = SimpleNamespace(
        get_runs=lambda: runs, create_dispatch=lambda ref, inputs: queued.append((ref, inputs)) or True,
    )

    assert issue_dispatch.queue_next(dispatcher, "main") is queues
    assert bool(queued) is queues


def test_a_next_run_that_cannot_be_queued_is_an_error():
    dispatcher = SimpleNamespace(get_runs=lambda: [], create_dispatch=lambda _ref, _inputs: False)

    with pytest.raises(RuntimeError, match="rejected the dispatch of its next run"):
        issue_dispatch.queue_next(dispatcher, "main")


def test_only_the_projects_own_issues_are_dispatched_for(monkeypatch, capsys):
    monkeypatch.setattr(issue_dispatch, "Github", lambda **_kwargs: pytest.fail("no repository is read"))

    with pytest.raises(SystemExit):
        issue_dispatch.main(["--repo", "someone/valkey", "--queue", "labelled", "--max-runs", "2"])

    assert "only valkey-io's issues are fixed, not someone/valkey's" in capsys.readouterr().err
