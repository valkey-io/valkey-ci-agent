"""The PR command front door: its plan and its report on the pull request."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.agent_fix import main as main_mod
from scripts.agent_fix.gate import GateError, GateRejection
from scripts.agent_fix.models import (
    Failure,
    FixPlan,
    FixPolicy,
    FixResult,
    FixTarget,
    FixTask,
    FrontDoor,
    ResultKind,
    Revision,
    TargetKind,
    ThreadComment,
)

_SHA = "a" * 40
_BOT = "valkeyrie-ops[bot]"
_REQUEST = {"repo": "valkey-io/valkey", "pr": 42, "commenter": "alice", "comment_id": "7"}


def _task() -> FixTask:
    return FixTask(
        failure=Failure("valkey-io/valkey", 9, _SHA, 10, "build", base_branch="unstable", pr_number=42),
        target=FixTarget(
            kind=TargetKind.UPDATE_PR,
            repo_full_name="valkey-io/valkey",
            base_repo_full_name="valkey-io/valkey",
            branch="agent/fix/x",
            expected_sha=_SHA,
        ),
        policy=FixPolicy.GENERAL,
    )


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTOR", _BOT)
    posted: list[tuple[str, int, str]] = []
    reacted: list[tuple[int, ResultKind]] = []
    monkeypatch.setattr(main_mod, "_post_comment", lambda _gh, repo, pr, body: posted.append((repo, pr, body)))
    monkeypatch.setattr(
        main_mod, "_react_outcome", lambda _gh, _repo, comment_id, kind: reacted.append((comment_id, kind)),
    )

    def gate(result):
        build = MagicMock(return_value=result)
        monkeypatch.setattr(main_mod, "build_fix_task", build)
        return build

    return SimpleNamespace(posted=posted, reacted=reacted, gate=gate)


def test_an_authorized_command_is_planned_against_its_exact_job(wired) -> None:
    build = wired.gate(_task())

    plan = main_mod.plan_request(MagicMock(), None, _REQUEST, bot_login=_BOT)

    assert plan == FixPlan(front_door=FrontDoor.PR, task=_task(), comment_id=7)
    assert build.call_args.kwargs["commenter"] == "alice"
    assert wired.posted == [] and wired.reacted == []


def test_a_gate_refusal_is_posted_and_reacted_to(wired) -> None:
    wired.gate(GateRejection("not authorized"))

    result = main_mod.plan_request(MagicMock(), None, _REQUEST, bot_login=_BOT)

    assert result["action"] == ResultKind.REFUSED.value
    assert "No fix prepared: not authorized" in wired.posted[0][2]
    assert wired.reacted == [(7, ResultKind.REFUSED)]


def test_a_gate_error_stays_in_the_workflow(wired) -> None:
    wired.gate(GateError("temporary GitHub failure"))

    result = main_mod.plan_request(MagicMock(), None, _REQUEST, bot_login=_BOT)

    assert result["action"] == ResultKind.FAILED.value
    assert wired.posted == []
    assert wired.reacted == [(7, ResultKind.FAILED)]  # -1, no comment


def test_the_commenter_is_trusted_only_from_the_poller(wired, monkeypatch) -> None:
    build = wired.gate(_task())
    monkeypatch.setenv("GITHUB_ACTOR", "mallory")

    main_mod.plan_request(MagicMock(), None, _REQUEST, bot_login=_BOT)

    assert build.call_args.kwargs["commenter"] == "mallory"


@pytest.mark.parametrize("request_", [
    {**_REQUEST, "pr": 0},
    {**_REQUEST, "repo": "someone/valkey"},
    {**_REQUEST, "run_url": "https://example.com/no"},
])
def test_a_malformed_request_is_an_error(wired, request_) -> None:
    wired.gate(AssertionError("the gate is not reached"))

    with pytest.raises(ValueError):
        main_mod.plan_request(MagicMock(), None, request_, bot_login=_BOT)


def test_the_result_is_commented_and_reacted_to(wired) -> None:
    plan = FixPlan(front_door=FrontDoor.PR, task=_task(), comment_id=7)
    result = FixResult(kind=ResultKind.PUSHED, summary="pushed", task=_task(), commit_sha="b" * 40)

    report = main_mod.report_result(MagicMock(), plan, result)

    assert report["action"] == "pushed"
    assert f"Pushed {'b' * 40} to this branch" in wired.posted[0][2]
    assert wired.reacted == [(7, ResultKind.PUSHED)]


def test_a_failed_result_is_only_a_reaction(wired) -> None:
    plan = FixPlan(front_door=FrontDoor.PR, task=_task(), comment_id=7)
    result = FixResult(kind=ResultKind.FAILED, summary="not published", task=_task())

    report = main_mod.report_result(MagicMock(), plan, result)

    assert report["action"] == ResultKind.FAILED.value
    assert wired.posted == []
    assert wired.reacted == [(7, ResultKind.FAILED)]


def test_a_refusal_is_commented_and_reacted_to(wired) -> None:
    plan = FixPlan(front_door=FrontDoor.PR, task=_task(), comment_id=7)
    result = FixResult(kind=ResultKind.REFUSED, summary="not a code defect", task=_task())

    report = main_mod.report_result(MagicMock(), plan, result)

    assert report["action"] == ResultKind.REFUSED.value
    assert "No fix for `build`" in wired.posted[0][2]
    assert "Not a code defect." in wired.posted[0][2]
    assert wired.reacted == [(7, ResultKind.REFUSED)]


def test_a_comment_that_cannot_be_posted_fails_the_run_but_still_reacts(wired, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "_post_comment", MagicMock(side_effect=RuntimeError("403")))
    plan = FixPlan(front_door=FrontDoor.PR, task=_task(), comment_id=7)
    result = FixResult(kind=ResultKind.PUSHED, summary="pushed", task=_task(), commit_sha="b" * 40)

    with pytest.raises(RuntimeError):
        main_mod.report_result(MagicMock(), plan, result)
    assert wired.reacted == [(7, ResultKind.PUSHED)]


def test_reaction_uses_plus_one_for_published_result() -> None:
    requester = MagicMock()
    gh = MagicMock()
    gh.get_repo.return_value = SimpleNamespace(_requester=requester)

    main_mod._react_outcome(gh, "o/r", 7, ResultKind.SUGGESTED)

    requester.requestJsonAndCheck.assert_called_once_with(
        "POST",
        "/repos/o/r/issues/comments/7/reactions",
        input={"content": "+1"},
    )


def test_reaction_uses_minus_one_for_refusal() -> None:
    requester = MagicMock()
    gh = MagicMock()
    gh.get_repo.return_value = SimpleNamespace(_requester=requester)

    main_mod._react_outcome(gh, "o/r", 7, ResultKind.REFUSED)

    requester.requestJsonAndCheck.assert_called_once_with(
        "POST",
        "/repos/o/r/issues/comments/7/reactions",
        input={"content": "-1"},
    )


# --- `address`: the bot's own pull request revised for its review threads, when asked ------------

_ADDRESS = {**_REQUEST, "command": "address", "hint": "keep it small"}


@pytest.fixture
def review(wired, monkeypatch):
    """The `address` plan with the shared review planner (scripts/agent_fix/review.py) faked."""
    seen: dict = {}

    def revision_task(_gh, _repo, _pull, *, authorize, asked):
        seen.update(authorize=authorize, asked=asked)
        return wired.task, wired.reason

    monkeypatch.setattr(main_mod.review, "not_revisable", lambda _pull, _repo: wired.not_revisable)
    monkeypatch.setattr(main_mod.review, "authorizer", lambda _gh, _repo, _pull: lambda login: login == "alice")
    monkeypatch.setattr(main_mod.review, "revision_task", revision_task)
    wired.task, wired.reason, wired.not_revisable, wired.seen = _task(), "", "", seen
    wired.plan = lambda request=_ADDRESS: main_mod.plan_request(MagicMock(), None, request, bot_login=_BOT)
    return wired


def test_an_address_command_is_planned_as_a_revision_with_what_was_added_to_it(review) -> None:
    plan = review.plan()

    assert plan == FixPlan(front_door=FrontDoor.PR, task=_task(), comment_id=7)
    # What the maintainer added is one more request to answer (the gate passed its author), and whose word counts
    # is decided once.
    assert review.seen["asked"] == ThreadComment("alice", "keep it small", authorized=True)
    assert review.seen["authorize"]("alice") and not review.seen["authorize"]("mallory")
    assert review.posted == [] and review.reacted == []


def test_only_someone_whose_review_the_bot_acts_on_may_ask(review) -> None:
    result = review.plan({**_ADDRESS, "commenter": "mallory"})

    assert result["action"] == ResultKind.REFUSED.value and review.seen == {}
    assert review.posted[0][2] == "No change was pushed: mallory is not someone whose review the bot acts on here."
    assert review.reacted == [(7, ResultKind.REFUSED)]


def test_only_a_fix_the_bot_opened_is_revised_on_command(review) -> None:
    review.not_revisable = "the pull request is not a fix the bot opened"

    result = review.plan()

    assert result["action"] == ResultKind.REFUSED.value and review.seen == {}
    assert review.posted[0][2] == "No change was pushed: the pull request is not a fix the bot opened."


def test_there_has_to_be_something_to_address(review) -> None:
    review.task, review.reason = None, "no review thread waits for an answer"

    result = review.plan({**_ADDRESS, "hint": ""})

    assert result["action"] == ResultKind.REFUSED.value
    assert review.posted[0][2] == "No change was pushed: no review thread waits for an answer."


def test_a_review_that_cannot_be_read_stays_in_the_workflow(review, monkeypatch) -> None:
    def unreadable(*_args):
        raise RuntimeError("GitHub is down")

    monkeypatch.setattr(main_mod.review, "authorizer", unreadable)

    result = review.plan()

    assert result["action"] == ResultKind.FAILED.value
    assert review.posted == [] and review.reacted == [(7, ResultKind.FAILED)]


def test_a_revisions_result_is_answered_in_its_threads_and_on_the_pull_request(wired, monkeypatch) -> None:
    task = replace(_task(), revision=Revision(title="t", body="", base_sha="b" * 40, threads=()))
    result = FixResult(kind=ResultKind.PUSHED, summary="pushed", task=task, commit_sha="c" * 40)
    order = []
    # The threads asked in again while it ran are read once, for the report and for the answers.
    monkeypatch.setattr(main_mod.review, "asked_again", lambda _task, _result: frozenset({"T2"}))
    monkeypatch.setattr(main_mod.review, "report_body", lambda answered, _result, again: f"report {answered is task}")
    monkeypatch.setattr(
        main_mod.review, "answer_threads",
        lambda _gh, answered, _result, again: order.append(f"answered {answered is task} but {sorted(again)}"),
    )
    wired.posted.clear()

    report = main_mod.report_result(MagicMock(), FixPlan(front_door=FrontDoor.PR, task=task, comment_id=7), result)

    assert report["action"] == "pushed"
    # The report is up before the threads are answered, as on the review front door.
    assert wired.posted == [("valkey-io/valkey", 42, "report True")] and wired.reacted == [(7, ResultKind.PUSHED)]
    assert order == ["answered True but ['T2']"]


def test_an_answer_to_a_command_ends_with_its_marker() -> None:
    issue = MagicMock()
    client = MagicMock()
    client.get_repo.return_value.get_issue.return_value = issue

    main_mod._post_comment(client, "valkey-io/valkey", 5437, "Pushed a fix.")

    issue.create_comment.assert_called_once_with("Pushed a fix.\n\n<!-- valkey-ci-agent:ci-fix-command -->")
