"""Tests for the comment poller orchestration.

The poller is a trigger, so the tests pin down exactly when it dispatches and,
just as importantly, when it does not: a non-command, a bot author, an issue
(not a PR), an unauthorized commenter, an already-claimed comment, and a lost
claim race all skip without dispatching. ``poll_once`` takes injected ``claim``
and ``dispatch``, so the orchestration is exercised without real GitHub calls.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from scripts.agent_fix import comment_poll
from scripts.agent_fix.comment_poll import poll_once

_RUN_URL = "https://github.com/valkey-io/valkey/actions/runs/27559908167"


def _comment(*, body, login="alice", user_type="User", comment_id=1, is_pr=True):
    # A real listed IssueComment exposes url and issue_url but NOT a repository
    # attribute. The repo is supplied to poll_once separately, so the fake must
    # not carry one or it would hide a real bug.
    return SimpleNamespace(
        id=comment_id,
        body=body,
        user=SimpleNamespace(login=login, type=user_type),
        url=f"https://api.github.com/repos/valkey-io/valkey/issues/comments/{comment_id}",
        issue_url="https://api.github.com/repos/valkey-io/valkey/issues/42",
        _is_pr=is_pr,
    )


def _gh(comments):
    """Fake gh whose target repo lists ``comments`` and resolves the parent
    issue to a PR or plain issue based on the comment's ``_is_pr`` flag."""
    listed = list(comments)

    def get_issue(_n):
        is_pr = listed[0]._is_pr if listed else True
        return SimpleNamespace(pull_request={"url": "..."} if is_pr else None)

    repo = SimpleNamespace(
        full_name="valkey-io/valkey",
        get_issues_comments=lambda **kw: listed,
        get_issue=get_issue,
    )
    gh = MagicMock()
    gh.get_repo.return_value = repo
    return gh


def _run(gh, *, claim=lambda c: True, dispatch=None, authorized=True):
    dispatch = dispatch or MagicMock()
    # Patch is_authorized and the already-claimed check at module scope.
    orig_auth = comment_poll.is_authorized
    orig_claimed = comment_poll._already_claimed
    comment_poll.is_authorized = lambda *a, **k: authorized
    comment_poll._already_claimed = lambda c, bot_login: getattr(c, "_claimed", False)
    try:
        n = poll_once(
            gh, target_repo="valkey-io/valkey", org="valkey-io",
            team_slug="contributors", bot_login="valkeyrie-ops[bot]", lookback_minutes=30,
            dispatch=dispatch, claim=claim,
        )
    finally:
        comment_poll.is_authorized = orig_auth
        comment_poll._already_claimed = orig_claimed
    return n, dispatch


def test_dispatches_valid_command():
    gh = _gh([_comment(body=f"@valkeyrie-ops fix {_RUN_URL}")])
    n, dispatch = _run(gh)
    assert n == 1
    dispatch.assert_called_once()
    repo, pr, command, commenter, comment_id = dispatch.call_args.args
    assert repo == "valkey-io/valkey"
    assert pr == 42
    assert command.run_id == 27559908167
    assert commenter == "alice"
    assert comment_id == 1


def test_skips_non_command():
    gh = _gh([_comment(body="just a normal comment")])
    n, dispatch = _run(gh)
    assert n == 0
    dispatch.assert_not_called()


def test_skips_bot_author():
    gh = _gh([_comment(body=f"@valkeyrie-ops fix {_RUN_URL}", user_type="Bot")])
    n, dispatch = _run(gh)
    assert n == 0
    dispatch.assert_not_called()


def test_skips_issue_comment_not_pr():
    gh = _gh([_comment(body=f"@valkeyrie-ops fix {_RUN_URL}", is_pr=False)])
    n, dispatch = _run(gh)
    assert n == 0
    dispatch.assert_not_called()


def test_skips_unauthorized():
    gh = _gh([_comment(body=f"@valkeyrie-ops fix {_RUN_URL}")])
    n, dispatch = _run(gh, authorized=False)
    assert n == 0
    dispatch.assert_not_called()


def test_skips_already_claimed():
    c = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}")
    c._claimed = True
    gh = _gh([c])
    claim = MagicMock()
    n, dispatch = _run(gh, claim=claim)
    assert n == 0
    claim.assert_not_called()
    dispatch.assert_not_called()


def test_lost_claim_race_does_not_dispatch():
    gh = _gh([_comment(body=f"@valkeyrie-ops fix {_RUN_URL}")])
    n, dispatch = _run(gh, claim=lambda c: False)  # another tick won
    assert n == 0
    dispatch.assert_not_called()


def test_claim_precedes_dispatch():
    order = []
    gh = _gh([_comment(body=f"@valkeyrie-ops fix {_RUN_URL}")])
    def claim(c):
        order.append("claim")
        return True
    def dispatch(*a):
        order.append("dispatch")
    _run(gh, claim=claim, dispatch=dispatch)
    assert order == ["claim", "dispatch"]


# --- claim_via_status: the atomic 201-vs-200 win condition ---

def _comment_with_requester(status):
    requester = SimpleNamespace(
        requestJson=lambda method, url, input=None: (status, {}, {}),
    )
    return SimpleNamespace(
        id=7,
        url="https://api.github.com/repos/valkey-io/valkey/issues/comments/7",
        _requester=requester,
    )


def test_claim_wins_on_201():
    assert comment_poll.claim_via_status(_comment_with_requester(201)) is True


def test_claim_loses_on_200():
    assert comment_poll.claim_via_status(_comment_with_requester(200)) is False


def test_claim_failure_is_not_a_win():
    requester = SimpleNamespace(
        requestJson=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    comment = SimpleNamespace(
        id=7,
        url="https://api.github.com/repos/valkey-io/valkey/issues/comments/7",
        _requester=requester,
    )
    with pytest.raises(RuntimeError, match="boom"):
        comment_poll.claim_via_status(comment)
    # Nor is an answer that says neither "created" nor "already there".
    with pytest.raises(RuntimeError, match="GitHub answered 502 to the claim reaction on comment 7"):
        comment_poll.claim_via_status(_comment_with_requester(502))


def test_the_claim_is_one_request_whatever_github_answers(monkeypatch):
    """Sent again after an answer that never arrived, it would get 200 for its own reaction and read it as
    another tick's: the command would then be nobody's."""
    sent = []

    def request(method, url, input=None):
        sent.append(method)
        raise requests.exceptions.ReadTimeout("no answer")

    comment = _comment_with_requester(201)
    comment._requester.requestJson = request
    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)

    with pytest.raises(requests.exceptions.ReadTimeout):
        comment_poll.claim_via_status(comment)
    assert sent == ["POST"]


# --- lookback clamping ---

def test_lookback_default_and_clamp(monkeypatch):
    from scripts.agent_fix.comment_poll import (
        _DEFAULT_LOOKBACK_MINUTES,
        _MAX_LOOKBACK_MINUTES,
        _lookback_minutes,
    )

    monkeypatch.delenv("AGENT_FIX_POLL_LOOKBACK_MINUTES", raising=False)
    assert _lookback_minutes() == _DEFAULT_LOOKBACK_MINUTES

    monkeypatch.setenv("AGENT_FIX_POLL_LOOKBACK_MINUTES", "120")
    assert _lookback_minutes() == 120

    monkeypatch.setenv("AGENT_FIX_POLL_LOOKBACK_MINUTES", "0")
    assert _lookback_minutes() == 1

    monkeypatch.setenv("AGENT_FIX_POLL_LOOKBACK_MINUTES", str(_MAX_LOOKBACK_MINUTES * 10))
    assert _lookback_minutes() == _MAX_LOOKBACK_MINUTES

    monkeypatch.setenv("AGENT_FIX_POLL_LOOKBACK_MINUTES", "garbage")
    assert _lookback_minutes() == _DEFAULT_LOOKBACK_MINUTES


# --- helpers exercised directly (these would catch the PyGithub-shape bugs) ---

def test_pull_request_number_uses_passed_repo_and_confirms_pr():
    """_pull_request_number must not read comment.repository (it does not exist);
    it takes the repo and requires the parent issue to be a PR."""
    comment = _comment(body="x", comment_id=9)  # has issue_url, no repository
    pr_repo = SimpleNamespace(get_issue=lambda n: SimpleNamespace(pull_request={"url": "..."}))
    issue_repo = SimpleNamespace(get_issue=lambda n: SimpleNamespace(pull_request=None))
    assert comment_poll._pull_request_number(pr_repo, comment) == 42
    assert comment_poll._pull_request_number(issue_repo, comment) is None


def test_already_claimed_matches_bot_reaction():
    """_already_claimed compares against the passed bot_login, not a get_user call."""
    eyes_bot = SimpleNamespace(content="eyes", user=SimpleNamespace(login="valkeyrie-ops[bot]"))
    eyes_human = SimpleNamespace(content="eyes", user=SimpleNamespace(login="alice"))
    claimed = SimpleNamespace(id=1, get_reactions=lambda: [eyes_human, eyes_bot])
    unclaimed = SimpleNamespace(id=2, get_reactions=lambda: [eyes_human])
    assert comment_poll._already_claimed(claimed, "valkeyrie-ops[bot]") is True
    assert comment_poll._already_claimed(unclaimed, "valkeyrie-ops[bot]") is False


def test_one_bad_comment_does_not_abort_the_tick():
    """An error processing one comment must not stop the others in the tick."""
    good = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}", comment_id=1)
    later = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}", comment_id=2)
    gh = _gh([good, later])

    # The first comment's claim raises; the second should still dispatch.
    def claim(c):
        if c.id == 1:
            raise RuntimeError("transient API error")
        return True

    n, dispatch = _run(gh, claim=claim)
    assert n == 1
    assert dispatch.call_count == 1
    _repo, pr, _cmd, _commenter, _comment_id = dispatch.call_args.args
    assert pr == 42


def test_a_failed_claim_that_left_its_reaction_fails_the_tick(caplog):
    """Later ticks skip a comment with the bot's reaction on it: with nothing dispatched, the command would be
    lost without a word. A failed claim that left none is retried by the next tick, as before."""
    landed = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}", comment_id=1)
    lost = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}", comment_id=2)
    gh = _gh([landed, lost])

    def claim(c):
        c._claimed = c.id == 1
        raise RuntimeError("no answer from GitHub")

    dispatch = MagicMock()
    with caplog.at_level("WARNING"), pytest.raises(RuntimeError, match="confirmed for comment\\(s\\) 1$"):
        _run(gh, claim=claim, dispatch=dispatch)
    dispatch.assert_not_called()
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("claim of comment 1" in m and "reaction is there" in m and "no answer from GitHub" in m for m in errors)
    # An overlapping tick may have put it there and dispatched: only a person can tell.
    assert any("if no run was started for it, remove the reaction" in m for m in errors)
    assert "Skipping comment 2 after error (not claimed; a later tick retries)" in caplog.text


def test_a_failed_claim_whose_reaction_cannot_be_read_fails_the_tick_too(monkeypatch):
    """Not known to be absent, the reaction may be there: "a later tick retries" would then be untrue."""
    gh = _gh([_comment(body=f"@valkeyrie-ops fix {_RUN_URL}")])
    read = iter([False])

    def reactions(_comment, _bot_login):
        try:
            return next(read)
        except StopIteration:
            raise RuntimeError("GitHub answered 502") from None

    def claim(_comment):
        raise RuntimeError("no answer from GitHub")

    monkeypatch.setattr(comment_poll, "is_authorized", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(comment_poll, "_already_claimed", reactions)
    dispatch = MagicMock()

    with pytest.raises(RuntimeError, match="confirmed for comment\\(s\\) 1$"):
        poll_once(
            gh, target_repo="valkey-io/valkey", org="valkey-io", team_slug="contributors",
            bot_login="valkeyrie-ops[bot]", lookback_minutes=30, dispatch=dispatch, claim=claim,
        )
    dispatch.assert_not_called()


def test_bot_login_override_and_app_slug(monkeypatch):
    """Explicit AGENT_FIX_POLL_BOT_LOGIN wins; otherwise derive <slug>[bot]."""
    from scripts.agent_fix.comment_poll import _bot_login

    monkeypatch.delenv("AGENT_FIX_POLL_BOT_LOGIN", raising=False)
    monkeypatch.setenv("AGENT_FIX_POLL_APP_SLUG", "valkeyrie-ops")
    assert _bot_login() == "valkeyrie-ops[bot]"

    monkeypatch.setenv("AGENT_FIX_POLL_BOT_LOGIN", "sarthakaggarwal97")
    assert _bot_login() == "sarthakaggarwal97"


def test_poll_loop_env_clamped_below_token_ttl(monkeypatch):
    from scripts.agent_fix.comment_poll import (
        MAX_POLL_SECONDS,
        _poll_duration_seconds,
        _poll_interval_seconds,
    )

    monkeypatch.delenv("AGENT_FIX_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("AGENT_FIX_POLL_DURATION_SECONDS", raising=False)
    assert _poll_interval_seconds() == 0
    assert _poll_duration_seconds() == 0

    monkeypatch.setenv("AGENT_FIX_POLL_INTERVAL_SECONDS", "1800")
    monkeypatch.setenv("AGENT_FIX_POLL_DURATION_SECONDS", str(MAX_POLL_SECONDS * 10))
    assert _poll_interval_seconds() == 1800
    assert _poll_duration_seconds() == MAX_POLL_SECONDS


def test_dispatch_failure_after_claim_fails_the_tick_and_keeps_going(caplog):
    """A claimed comment whose dispatch fails would otherwise be skipped by
    every later tick: the tick must say so loudly and fail, after still
    processing the remaining comments."""
    first = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}", comment_id=1)
    second = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}", comment_id=2)
    gh = _gh([first, second])
    calls = []

    def dispatch(repo, pr, cmd, commenter, comment_id):
        calls.append(comment_id)
        if comment_id == 1:
            raise RuntimeError("422 Unprocessable")

    with pytest.raises(RuntimeError, match="confirmed for comment\\(s\\) 1"):
        _run(gh, dispatch=dispatch)
    assert calls == [1, 2]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("comment 1" in m and "remove the 'eyes' reaction" in m and "422" in m
               for m in errors)


def _answering(answer):
    """A client that gives every request the status ``answer``, or raises it when it is an error."""
    client = MagicMock()
    client.requester.requestJson.side_effect = answer if isinstance(answer, Exception) else None
    client.requester.requestJson.return_value = (answer, {}, "")
    return client


def _sent_inputs(client):
    return client.requester.requestJson.call_args.kwargs["input"]["inputs"]


@pytest.mark.parametrize(("answer", "raised"), [
    # A 4xx started nothing. After a 5xx or no answer a run may have started: dispatching again could start a second.
    (403, comment_poll.DispatchRefused), (422, comment_poll.DispatchRefused), (429, comment_poll.DispatchRefused),
    (502, RuntimeError), (requests.exceptions.ReadTimeout("no answer"), requests.exceptions.ReadTimeout),
])
def test_the_dispatch_is_one_request_and_a_failure_says_whether_a_run_may_have_started(monkeypatch, answer, raised):
    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)
    client = _answering(answer)
    dispatch = comment_poll.dispatch_agent_fix(client, agent_repo="o/agent", workflow="agent-fix.yml", ref="main")

    with pytest.raises(raised) as failure:
        dispatch("valkey-io/valkey", 5, comment_poll.parse_command(f"@valkeyrie-ops fix {_RUN_URL}"), "alice", 9)

    assert type(failure.value) is raised
    assert client.requester.requestJson.call_count == 1
    assert client.requester.requestJson.call_args.args == ("POST", "/repos/o/agent/actions/workflows/agent-fix.yml/dispatches")


def _reacted_comment():
    """A fix command with a person's reaction on it, which keeps the reactions it is given as GitHub does."""
    comment = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}")
    comment.reactions = [SimpleNamespace(id=1, content="eyes", user=SimpleNamespace(login="alice"))]

    def react(_method, _url, input=None):
        comment.reactions.append(
            SimpleNamespace(id=2, content=input["content"], user=SimpleNamespace(login="valkeyrie-ops[bot]")),
        )
        return 201, {}, {}

    def delete_reaction(reaction_id):
        comment.reactions = [reaction for reaction in comment.reactions if reaction.id != reaction_id]
        return True

    comment._requester = SimpleNamespace(requestJson=react)
    comment.get_reactions = lambda: list(comment.reactions)
    comment.delete_reaction = delete_reaction
    return comment


def _tick(monkeypatch, comment, client):
    """One pass over ``comment`` with the poller's own claim and dispatch."""
    monkeypatch.setattr(comment_poll, "is_authorized", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("scripts.common.github_client.time.sleep", lambda _seconds: None)
    return poll_once(
        _gh([comment]), target_repo="valkey-io/valkey", org="valkey-io", team_slug="contributors",
        bot_login="valkeyrie-ops[bot]", lookback_minutes=30, claim=comment_poll.claim_via_status,
        dispatch=comment_poll.dispatch_agent_fix(client, agent_repo="o/agent", workflow="agent-fix.yml", ref="main"),
    )


def test_a_dispatch_github_refuses_gives_the_claim_back_and_is_tried_again(monkeypatch, caplog):
    """No run was started: kept, the claim would make every later tick skip a command nobody has taken up. The
    tick fails: a refusal that lasts, as for a token without the permission, ended in green runs and no fix."""
    comment = _reacted_comment()

    with pytest.raises(RuntimeError, match="confirmed for comment\\(s\\) 1$"):
        _tick(monkeypatch, comment, _answering(403))

    assert [reaction.id for reaction in comment.reactions] == [1]
    assert "No run was started for comment 1" in caplog.text and "GitHub answered 403" in caplog.text

    assert _tick(monkeypatch, comment, _answering(204)) == 1
    assert [reaction.id for reaction in comment.reactions] == [1, 2]


def test_a_claim_that_is_gone_is_given_back_whatever_github_answers_to_taking_it_off(monkeypatch, caplog):
    """The request that took it off may lose its answer, and the one sent again finds nothing."""
    comment = _reacted_comment()
    take_off = comment.delete_reaction
    comment.delete_reaction = lambda reaction_id: not take_off(reaction_id)

    with pytest.raises(RuntimeError, match="confirmed for comment\\(s\\) 1$"):
        _tick(monkeypatch, comment, _answering(403))

    assert [reaction.id for reaction in comment.reactions] == [1]
    assert "its claim is released" in caplog.text and "could not be released" not in caplog.text


@pytest.mark.parametrize("answer", [502, requests.exceptions.ReadTimeout("no answer")])
def test_a_dispatch_that_may_have_started_a_run_keeps_the_claim(monkeypatch, answer):
    comment = _reacted_comment()

    with pytest.raises(RuntimeError, match="confirmed for comment\\(s\\) 1$"):
        _tick(monkeypatch, comment, _answering(answer))

    assert [reaction.id for reaction in comment.reactions] == [1, 2]
    later = _answering(204)
    assert _tick(monkeypatch, comment, later) == 0
    later.requester.requestJson.assert_not_called()


@pytest.mark.parametrize("fields", [
    {"delete_reaction": lambda _reaction_id: False},
    {"delete_reaction": MagicMock(side_effect=RuntimeError("GitHub answered 502"))},
    # The claim is not among the reactions GitHub lists, so it is not known to be gone.
    {"get_reactions": lambda: []},
])
def test_a_claim_that_cannot_be_given_back_fails_the_tick(monkeypatch, caplog, fields):
    """Later ticks skip a comment with the reaction on it, though no run was started for it."""
    comment = _reacted_comment()
    vars(comment).update(fields)

    with pytest.raises(RuntimeError, match="confirmed for comment\\(s\\) 1$"):
        _tick(monkeypatch, comment, _answering(403))

    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("could not be released" in m and "remove the 'eyes' reaction" in m and "answered 403" in m for m in errors)


def test_skips_of_fix_commands_are_logged(caplog):
    caplog.set_level("INFO", logger="scripts.agent_fix.comment_poll")
    issue_comment = _comment(body=f"@valkeyrie-ops fix {_RUN_URL}", is_pr=False)
    n, _dispatch = _run(_gh([issue_comment]))
    assert n == 0
    messages = [r.getMessage() for r in caplog.records]
    assert any("not on a pull request" in m for m in messages)
    assert any("Scanned 1 comment(s)" in m and "0 fix(es) dispatched" in m for m in messages)


def test_dispatch_forwards_a_job_link_intact():
    from scripts.agent_fix.comment_poll import dispatch_agent_fix
    from scripts.agent_fix.gate import parse_command

    gh = _answering(204)
    dispatch = dispatch_agent_fix(gh, agent_repo="o/agent", workflow="agent-fix.yml", ref="main")
    command = parse_command(f"@valkeyrie-ops fix {_RUN_URL}/job/77 the tcl one")
    dispatch("valkey-io/valkey", 5, command, "alice", 9)
    inputs = _sent_inputs(gh)
    assert inputs["run_url"] == f"{_RUN_URL}/job/77"
    assert parse_command(f"@valkeyrie-ops fix {inputs['run_url']}").job_id == 77


def test_dispatch_forwards_a_run_attempt_link_intact():
    from scripts.agent_fix.comment_poll import dispatch_agent_fix
    from scripts.agent_fix.gate import parse_command

    gh = _answering(204)
    dispatch = dispatch_agent_fix(
        gh,
        agent_repo="o/agent",
        workflow="agent-fix.yml",
        ref="main",
    )
    command = parse_command(f"@valkeyrie-ops fix {_RUN_URL}/attempts/3")
    dispatch("valkey-io/valkey", 5, command, "alice", 9)
    assert _sent_inputs(gh)["run_url"] == f"{_RUN_URL}/attempts/3"


def test_dispatch_says_which_command_was_given():
    from scripts.agent_fix.comment_poll import dispatch_agent_fix
    from scripts.agent_fix.gate import parse_command

    client = _answering(204)
    dispatch = dispatch_agent_fix(client, agent_repo="o/agent", workflow="agent-fix.yml", ref="main")

    dispatch("valkey-io/valkey", 5, parse_command("@valkeyrie-ops address only the naming"), "alice", 9)
    inputs = _sent_inputs(client)
    assert (inputs["command"], inputs["hint"], inputs["run_url"]) == ("address", "only the naming", "")

    dispatch("valkey-io/valkey", 5, parse_command(f"@valkeyrie-ops fix {_RUN_URL}"), "alice", 9)
    assert _sent_inputs(client)["command"] == "fix"


def test_a_review_pass_that_fails_does_not_fail_the_pass_after_the_commands_were_dispatched(monkeypatch, caplog):
    """In one-shot mode the error would end the run with the commands already dispatched; it is logged instead."""
    monkeypatch.setenv("AGENT_FIX_POLL_TOKEN", "token")
    monkeypatch.setenv("AGENT_FIX_POLL_APP_SLUG", "valkeyrie-ops")
    monkeypatch.delenv("AGENT_FIX_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("AGENT_FIX_POLL_DURATION_SECONDS", raising=False)
    clients: list[dict] = []
    once: list[MagicMock] = []
    passes: dict[str, object] = {}
    monkeypatch.setattr(comment_poll, "Github", lambda **kwargs: clients.append(kwargs) or MagicMock())
    monkeypatch.setattr(comment_poll, "write_once_client", lambda _token: once.append(MagicMock()) or once[-1])
    monkeypatch.setattr(comment_poll, "GitHubGraphQLClient", lambda _token: MagicMock())
    monkeypatch.setattr(comment_poll, "poll_once", lambda gh, **_kwargs: passes.update(commands=gh) or 2)

    def review_pass(gh, *_args, **_kwargs):
        passes["review"] = gh
        raise RuntimeError("GitHub is down")

    monkeypatch.setattr(comment_poll.review_poll, "poll_once", review_pass)

    with caplog.at_level("INFO"):
        assert comment_poll.main() == 0

    assert "The review pass failed: GitHub is down" in caplog.text
    assert "2 fix(es) dispatched across 1 pass(es)" in caplog.text
    # The agent client reads the review workflow's runs 100 a page, so that 1,000 of them end on page 10.
    assert [kwargs.get("per_page") for kwargs in clients] == [None, 100]
    # A fix command's claim and its dispatch go through clients that send no POST again. The review pass reads
    # with PyGithub's own retries, some of its reads being POSTs.
    assert len(once) == 2 and passes["commands"] is once[0] and passes["review"] not in once


def test_a_command_that_cannot_be_dispatched_does_not_keep_the_review_pass_from_running(monkeypatch, caplog):
    """GitHub refuses it again every pass, for as long as the poller looks back: review comments waited for hours."""
    monkeypatch.setenv("AGENT_FIX_POLL_TOKEN", "token")
    monkeypatch.setenv("AGENT_FIX_POLL_APP_SLUG", "valkeyrie-ops")
    monkeypatch.delenv("AGENT_FIX_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("AGENT_FIX_POLL_DURATION_SECONDS", raising=False)
    for name in ("Github", "write_once_client", "GitHubGraphQLClient"):
        monkeypatch.setattr(comment_poll, name, MagicMock())
    refused, reviews = MagicMock(side_effect=RuntimeError("no dispatch is confirmed for comment(s) 1")), MagicMock(return_value=1)
    monkeypatch.setattr(comment_poll, "poll_once", refused)
    monkeypatch.setattr(comment_poll.review_poll, "poll_once", reviews)

    with pytest.raises(RuntimeError, match="no dispatch is confirmed"):
        comment_poll.main()

    reviews.assert_called_once()
    assert "Agent fix comment poll failed: no dispatch is confirmed for comment(s) 1" in caplog.text
