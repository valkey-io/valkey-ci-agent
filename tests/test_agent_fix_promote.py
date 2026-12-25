"""Tests for publishing the private repository's bug-class reports (scripts/agent_fix/promote.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
from github import RateLimitExceededException
from github.GithubException import GithubException

from scripts.agent_fix import promote
from scripts.agent_fix.issue_state import AGENT_LABEL, PROMOTED_MARKER
from scripts.common.text_utils import undefused

_BOT = "valkeyrie-ops[bot]"
_PRIVATE = "valkey-io/private-reports"
_NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
_BODY = "EXISTS says 0 on the replica.\n\n**To reproduce**\n\nvalkey-cli -p 7001 EXISTS bk"


def _ago(**age):
    return _NOW - timedelta(**age)


def _comment(body, login=_BOT, at=None, edited=None):
    at = at or _ago(days=20)
    comment = SimpleNamespace(user=SimpleNamespace(login=login), body=body, created_at=at, updated_at=edited or at)

    def edit(text):
        comment.body, comment.updated_at = text, _NOW

    comment.edit = edit
    return comment


def _labelled(name, at):
    return SimpleNamespace(
        id=1, event="labeled", label=SimpleNamespace(name=name), actor=SimpleNamespace(login="triage"), created_at=at,
    )


def _report(
    number, *, title="RESET leaves SCRIPT DEBUG on", body=_BODY, labels=(), comments=(), pull_request=None,
    repo="valkey", events=None,
):
    report = SimpleNamespace(
        number=number, title=title, body=body, pull_request=pull_request, comments=list(comments),
        labels=[SimpleNamespace(name=name) for name in ("impact:bug", f"repo:{repo}", *labels)],
        events=[_labelled("impact:bug", _ago(days=8))] if events is None else list(events),
    )
    report.get_comments = lambda: list(report.comments)
    report.get_events = lambda: list(report.events)

    def create_comment(text):
        comment = _comment(text, at=_NOW)
        comment.delete = lambda: report.comments.remove(comment)
        report.comments.append(comment)
        return comment

    report.create_comment = create_comment
    report.state, report.state_reason = "open", None

    def edit(**changes):
        report.state, report.state_reason = changes["state"], changes["state_reason"]
        report.events.append(SimpleNamespace(
            id=2, event="closed", label=None, actor=SimpleNamespace(login=_BOT), created_at=_NOW,
        ))

    report.edit = edit
    return report


def _repos(*reports):
    asked = {}

    def get_issues(**kwargs):
        asked.update(kwargs)
        # Only the open ones, which is what the bot asks for and what GitHub then lists.
        return [report for report in reports if report.state == "open"]

    created = []

    def target(name):
        def create_issue(**kwargs):
            created.append({"repo": name, **kwargs})
            return SimpleNamespace(number=5000 + len(created))

        return SimpleNamespace(full_name=f"valkey-io/{name}", create_issue=create_issue)

    source = SimpleNamespace(
        full_name=_PRIVATE, get_issues=get_issues,
        get_issue=lambda number: next(report for report in reports if report.number == number),
        get_issues_comments=lambda since: [
            comment for report in reports for comment in report.comments if comment.updated_at >= since
        ],
    )
    # The organisation's repositories, as the bot's token opens them.
    repos = {f"valkey-io/{name}": target(name) for name in ("valkey", "valkey-json")}
    repos[_PRIVATE] = source

    def get_repo(full_name):
        if full_name not in repos:
            raise GithubException(404, {"message": "Not Found"}, None)
        return repos[full_name]

    return source, SimpleNamespace(get_repo=get_repo, repos=repos), created, asked


def _run(source, client, *, dry_run=False):
    return promote.promote(source, client, labelled="valkey-io/valkey", bot_login=_BOT, dry_run=dry_run, now=_NOW)


def _promote(*reports, dry_run=False):
    source, client, created, asked = _repos(*reports)
    return _run(source, client, dry_run=dry_run), created, asked


# --- where a report goes ---------------------------------------------------------------


def test_a_bug_class_report_is_published_with_the_label_the_bot_answers():
    report = _report(622)

    decisions, created, asked = _promote(report)

    assert decisions == [promote.Decision(622, "published", "valkey-io/valkey#5001")]
    # The oldest open reports the private repository labels a bug.
    assert asked == {"state": "open", "labels": ["impact:bug"], "sort": "created", "direction": "asc"}
    (issue,) = created
    assert issue["repo"] == "valkey" and issue["labels"] == [AGENT_LABEL]
    assert issue["title"] == "[BUG] RESET leaves SCRIPT DEBUG on"
    assert issue["body"].startswith("EXISTS says 0 on the replica.") and issue["body"].endswith(PROMOTED_MARKER)
    assert "classed as a bug and not a vulnerability" in issue["body"]
    # The report says where it went, in the comment that claimed it.
    (comment,) = report.comments
    assert comment.body.startswith("Published as valkey-io/valkey#5001.")
    assert comment.body.endswith("<!-- valkey-ci-agent:promoted issue=5001 -->")
    # The public issue tracks it from then on.
    assert (report.state, report.state_reason) == ("closed", "completed")


def test_a_report_is_published_in_the_repository_of_the_organisation_its_label_names():
    reports = (_report(1, repo="valkey-json"), _report(2, repo="other"), _report(3, repo="private-reports"), _report(4))

    decisions, created, _asked = _promote(*reports)

    # A label that names no repository of the organisation, or the private one, publishes nothing.
    nowhere = "its label names no repository the bot can open"
    assert decisions == [
        promote.Decision(1, "published", "valkey-io/valkey-json#5001"),
        promote.Decision(2, "skipped", nowhere),
        promote.Decision(3, "skipped", nowhere),
        promote.Decision(4, "published", "valkey-io/valkey#5002"),
    ]
    # Only where the bot fixes issues does one carry its label.
    assert [(issue["repo"], issue["labels"]) for issue in created] == [("valkey-json", []), ("valkey", [AGENT_LABEL])]
    assert reports[1].comments == [] and reports[2].comments == []


def test_a_report_whose_labels_name_two_repositories_stays_private():
    """An issue opened in the wrong one cannot be taken back; a person takes one label off."""
    both = _report(1, labels=("repo:valkey-json",))
    # A label that names the private repository, or is not a repository's name, does not make two.
    one = _report(2, labels=("repo:private-reports", "repo:../x"))
    source, client, created, _asked = _repos(both, one, _report(3))
    opened = []
    client.get_repo = lambda full_name: opened.append(full_name) or client.repos[full_name]

    decisions = _run(source, client)

    assert decisions == [
        promote.Decision(1, "skipped", "more than one of its labels names a repository"),
        promote.Decision(2, "published", "valkey-io/valkey#5001"),
        promote.Decision(3, "published", "valkey-io/valkey#5002"),
    ]
    assert both.comments == [] and len(created) == 2
    # Neither of the two is even opened.
    assert opened == ["valkey-io/valkey"]


def test_a_label_that_is_not_a_repositorys_name_names_nothing():
    """``repo:../x`` would be sent as a path, and read a repository elsewhere."""
    source, client, created, _asked = _repos(_report(1, repo="../../repos/someone/valkey"))
    opened = []
    client.get_repo = lambda full_name: opened.append(full_name) or client.repos[full_name]

    assert _run(source, client) == [promote.Decision(1, "skipped", "its label names no repository the bot can open")]
    assert opened == [] and created == []


def test_a_repository_the_bot_may_not_open_issues_in_is_left_with_a_notice_and_no_claim():
    report = _report(1, repo="valkey-json")
    source, client, created, _asked = _repos(report, _report(2))

    def refused(**_kwargs):
        raise GithubException(403, {"message": "Resource not accessible by integration"}, None)

    client.repos["valkey-io/valkey-json"].create_issue = refused

    # Nothing was created, so the report is free to be published once the bot is let in.
    assert _run(source, client) == [
        promote.Decision(1, "skipped", "the bot cannot open issues in valkey-io/valkey-json"),
        promote.Decision(2, "published", "valkey-io/valkey#5001"),
    ]
    assert len(created) == 1
    (notice,) = report.comments
    assert notice.body.startswith(
        "This report was not published as a public issue in `valkey-io/valkey-json`: the bot cannot open issues in "
        "valkey-io/valkey-json."
    )
    assert notice.body.endswith("<!-- valkey-ci-agent:promoted refused -->") and "issue=" not in notice.body


def test_only_the_projects_own_organisation_is_read_and_published_to(monkeypatch, capsys):
    monkeypatch.setenv("PROMOTE_TOKEN", "x")

    with pytest.raises(SystemExit):
        promote.main(["--source", "someone/reports", "--labelled", "valkey-io/valkey"])

    assert "only valkey-io's repositories are read and published to, not someone/reports" in capsys.readouterr().err


# --- what is never published -----------------------------------------------------------


def test_a_report_labelled_a_vulnerability_is_passed_over_without_a_word():
    """Whatever else it is labelled. A run's log is public: which reports are vulnerabilities is not said there."""
    report = _report(1, labels=("impact:security",))

    decisions, created, _asked = _promote(report, _report(2))

    assert decisions == [promote.Decision(2, "published", "valkey-io/valkey#5001")]
    assert len(created) == 1 and report.comments == []


@pytest.mark.parametrize(("labels", "decisions"), [
    (("impact:bug", "impact:security"), []),
    (("impact:security",), []),
    (("repo:valkey",), [promote.Decision(1, "skipped", "it is no longer labelled a bug")]),
])
def test_a_report_relabelled_after_the_listing_is_judged_by_its_labels_now(labels, decisions):
    listed, relabelled = _report(1), _report(1)
    relabelled.labels = [SimpleNamespace(name=name) for name in labels]
    source, client, created, _asked = _repos(listed)
    source.get_issue = lambda _number: relabelled

    assert _run(source, client) == decisions
    assert created == [] and listed.comments == []


@pytest.mark.parametrize(("report", "why"), [
    (_report(1, labels=("duplicate",)), "it is a duplicate"),
    (_report(1, labels=("status:pr-open",)), "a fix is already open"),
    (_report(1, labels=("status:needs-release",)), "a fix is already merged"),
    (_report(1, labels=("email",)), "it came in by mail: its text is a reporter's own letter"),
    (_report(1, body="Fixed by https://github.com/valkey-io/valkey/pull/5611."),
     "it already names a public issue or pull request"),
    (_report(1, comments=[_comment("See https://github.com/valkey-io/valkey-json/issues/12", "madolson")]),
     "a comment already names a public issue or pull request"),
    (_report(1, body="token ghp_" + "a" * 36), "its text holds what looks like a GitHub token"),
    (_report(1, title="leaks ghp_" + "a" * 36), "its text holds what looks like a GitHub token"),
])
def test_a_report_that_is_not_for_publishing_stays_private_and_the_run_goes_on(report, why):
    decisions, created, _asked = _promote(report, _report(2))

    assert decisions == [promote.Decision(1, "skipped", why), promote.Decision(2, "published", "valkey-io/valkey#5001")]
    assert len(created) == 1 and len(report.comments) <= 1


def test_a_link_to_another_private_report_does_not_make_a_report_public_already():
    report = _report(1, body=f"Same as https://github.com/{_PRIVATE}/issues/603.")

    assert _promote(report)[0][0].action == "published"


# --- once ------------------------------------------------------------------------------


def test_a_report_is_never_published_twice():
    published = _report(1, comments=[_comment("Published.\n<!-- valkey-ci-agent:promoted issue=4000 -->")])
    unfinished = _report(2, comments=[_comment("Publishing.\n<!-- valkey-ci-agent:promoted issue= -->")])
    # Somebody else writing the marker claims nothing.
    quoted = _report(3, comments=[_comment("<!-- valkey-ci-agent:promoted issue=1 -->", "madolson")])

    decisions, created, _asked = _promote(published, unfinished, quoted)

    assert decisions == [
        # Published by an earlier run and still open: closed, not published again.
        promote.Decision(1, "closed", "published as issue 4000"),
        promote.Decision(2, "skipped", "an earlier run started publishing it and did not finish"),
        promote.Decision(3, "published", "valkey-io/valkey#5001"),
    ]
    assert len(created) == 1
    assert [report.state for report in (published, unfinished, quoted)] == ["closed", "open", "closed"]


@pytest.mark.parametrize("status", [403, 404, 422, 502])
def test_a_report_github_would_not_close_stays_published_and_open_and_the_run_goes_on(status, caplog):
    first, second = _report(1), _report(2)
    close = first.edit

    def refuse(**_changes):
        raise GithubException(status, {"message": "no"}, None)

    first.edit = refuse
    source, client, created, _asked = _repos(first, second)

    assert _run(source, client) == [
        promote.Decision(1, "published", "valkey-io/valkey#5001"),
        promote.Decision(2, "published", "valkey-io/valkey#5002"),
    ]
    assert len(created) == 2
    assert (first.state, second.state) == ("open", "closed")
    assert "Report #1 was published but not closed" in caplog.text

    # A later run closes it, and publishes nothing again.
    first.edit = close
    assert _run(source, client) == [promote.Decision(1, "closed", "published as issue 5001")]
    assert len(created) == 2
    assert first.state == "closed"


def _published_earlier(number, issue=4000):
    return _report(number, comments=[
        _comment(f"Published as valkey-io/valkey#{issue}.\n<!-- valkey-ci-agent:promoted issue={issue} -->"),
    ])


@pytest.mark.parametrize("fails, error", [
    ("get_events", GithubException(502, {"message": "Bad Gateway"}, None)),
    ("edit", requests.exceptions.ReadTimeout("no answer")),
], ids=["its history is not given", "the close times out"])
def test_a_report_that_could_not_be_closed_does_not_keep_the_next_from_being_published(fails, error, caplog):
    """The run ended on the first report, with the second still waiting."""
    first, second = _published_earlier(1), _report(2)

    def unanswered(**_changes):
        raise error

    setattr(first, fails, unanswered)

    decisions, created, _asked = _promote(first, second)

    assert decisions == [promote.Decision(2, "published", "valkey-io/valkey#5001")]
    assert (first.state, second.state) == ("open", "closed") and len(created) == 1
    assert "Report #1 was published but not closed" in caplog.text


def test_too_many_requests_while_closing_stops_the_run_before_the_next_report():
    """A 429 says nothing of the report: the next one was published into the same limit."""
    first, second = _published_earlier(1), _report(2)

    def limited(**_changes):
        raise GithubException(429, {"message": "Too Many Requests"}, None)

    first.edit = limited

    with pytest.raises(GithubException):
        _promote(first, second)
    # Nothing of the second went out, and the first still says where it was published.
    assert second.comments == [] and second.state == "open"
    assert first.comments[-1].body.endswith("<!-- valkey-ci-agent:promoted issue=4000 -->")


def test_a_report_a_person_opened_again_is_not_closed_a_second_time():
    """Every open report whose comment names its issue was closed, so one opened again was closed on each run."""
    report = _report(1)
    source, client, created, _asked = _repos(report)
    assert _run(source, client) == [promote.Decision(1, "published", "valkey-io/valkey#5001")]
    assert report.state == "closed"

    report.state, report.state_reason = "open", None
    report.events.append(SimpleNamespace(
        id=3, event="reopened", label=None, actor=SimpleNamespace(login="triage"), created_at=_NOW,
    ))

    assert _run(source, client) == [promote.Decision(1, "skipped", "it was opened again after the bot closed it")]
    assert report.state == "open" and len(created) == 1
    # One that somebody else closed and opened again was never closed by the bot, and still is.
    theirs = _published_earlier(2)
    theirs.events.append(SimpleNamespace(
        id=4, event="closed", label=None, actor=SimpleNamespace(login="triage"), created_at=_NOW,
    ))
    decisions, _created, _asked = _promote(theirs)
    assert decisions == [promote.Decision(2, "closed", "published as issue 4000")]


def test_a_rate_limit_while_closing_stops_the_run():
    report = _report(1)

    def limited(**_changes):
        raise RateLimitExceededException(403, {"message": "API rate limit exceeded"}, None)

    report.edit = limited

    with pytest.raises(RateLimitExceededException):
        _promote(report)
    # It was published all the same, and its claim says where.
    assert report.comments[-1].body.endswith("<!-- valkey-ci-agent:promoted issue=5001 -->")


@pytest.mark.parametrize("error", [
    RuntimeError("the connection dropped"),
    GithubException(502, {"message": "Bad Gateway"}, None),
    # A rate limit says nothing about what the bot may do there, and the issue may exist.
    GithubException(403, {"message": "You have exceeded a secondary rate limit."}, None),
    RateLimitExceededException(403, {"message": "API rate limit exceeded"}, None),
])
def test_an_issue_that_may_exist_is_created_once_and_keeps_its_claim(error):
    report = _report(1)
    source, client, _created, _asked = _repos(report)
    attempts = []

    def fails(**_kwargs):
        attempts.append(1)
        raise error

    client.repos["valkey-io/valkey"].create_issue = fails

    with pytest.raises(type(error)):
        _run(source, client)

    # One attempt: a second could open a second issue. The next run finds the claim and leaves it to a person.
    assert len(attempts) == 1
    assert report.comments[0].body.endswith("<!-- valkey-ci-agent:promoted issue= -->")


@pytest.mark.parametrize("status", [422, 400, 409])
def test_an_issue_github_refused_was_not_created_and_the_claim_becomes_the_notice_of_it(status, caplog):
    """A 422 (a text too long, a label the repository has not got) is an answer: nothing was opened."""
    report = _report(1)
    source, client, created, _asked = _repos(report, _report(2))
    attempts = []

    def refused(**_kwargs):
        attempts.append(1)
        raise GithubException(status, {"message": "Validation Failed"}, None)

    client.repos["valkey-io/valkey"].create_issue = refused

    with caplog.at_level("INFO"):
        decisions = _run(source, client)

    # The next run is free to try again, and the run goes on to the next report.
    assert decisions[0] == promote.Decision(1, "skipped", f"GitHub answered {status} to the issue in valkey-io/valkey")
    assert len(attempts) == 2 and created == []
    assert decisions[1].report == 2 and decisions[1].action == "skipped"
    # The reason is on the report, where only its watchers read it.
    (notice,) = report.comments
    assert f"GitHub answered {status} to the issue in valkey-io/valkey." in notice.body
    assert notice.body.endswith("<!-- valkey-ci-agent:promoted refused -->")
    # The run's log is public: the number, and that it was not published.
    said = [record.getMessage() for record in caplog.records if "not published" in record.getMessage()]
    assert said == [f"Report #{number} was not published; the reason is on the report" for number in (1, 2)]


def test_a_report_github_refused_is_tried_again_each_run_and_its_watchers_are_told_once():
    """A comment created tells the report's watchers; the same comment edited does not."""
    report = _report(1)
    source, client, created, _asked = _repos(report)
    target = client.repos["valkey-io/valkey"]
    create_issue, answers = target.create_issue, [422, 422]

    def refused(**kwargs):
        if answers:
            raise GithubException(answers.pop(0), {"message": "Validation Failed"}, None)
        return create_issue(**kwargs)

    target.create_issue = refused
    seen = []

    for _run_number in range(3):
        _run(source, client)
        seen.append(report.comments[0].body.splitlines()[-1])

    # One comment through the two refusals and the publication: it was created once, and edited since.
    assert len(report.comments) == 1 and len(created) == 1
    assert seen == [
        "<!-- valkey-ci-agent:promoted refused -->",
        "<!-- valkey-ci-agent:promoted refused -->",
        "<!-- valkey-ci-agent:promoted issue=5001 -->",
    ]
    assert report.comments[0].body.startswith("Published as valkey-io/valkey#5001.")


def test_no_more_are_published_in_a_run_than_a_days_worth_oldest_first():
    """A backlog goes out over days: each published report becomes a pull request for a maintainer to read."""
    backlog = range(1, promote.MAX_PER_DAY + 3)

    decisions, created, _asked = _promote(*(_report(number) for number in backlog))

    assert [(decision.report, decision.action) for decision in decisions] == [
        (number, "published") for number in backlog[:promote.MAX_PER_DAY]
    ]
    assert len(created) == promote.MAX_PER_DAY
    # A dry run lists the same ones, and no more.
    listed, created, _asked = _promote(*(_report(number) for number in backlog), dry_run=True)
    assert [decision.report for decision in listed] == list(backlog[:promote.MAX_PER_DAY]) and created == []


def test_a_days_worth_is_what_the_repository_variable_says(monkeypatch):
    """One variable sets it, so that changing it takes no commit: unset or empty, it is five."""
    given = []
    monkeypatch.setattr(promote, "Github", lambda **_kwargs: SimpleNamespace(get_repo=lambda _name: None))
    monkeypatch.setattr(promote, "promote", lambda *_args, **kwargs: given.append(kwargs["max_per_day"]) or [])
    monkeypatch.setenv("PROMOTE_TOKEN", "x")
    arguments = ["--source", _PRIVATE, "--labelled", "valkey-io/valkey"]

    monkeypatch.delenv("AGENT_FIX_MAX_PER_DAY", raising=False)
    promote.main(arguments)
    for value in ("", "2"):
        monkeypatch.setenv("AGENT_FIX_MAX_PER_DAY", value)
        promote.main(arguments)
    assert given == [5, 5, 2]
    monkeypatch.setenv("AGENT_FIX_MAX_PER_DAY", "many")
    with pytest.raises(ValueError, match="AGENT_FIX_MAX_PER_DAY must be a number"):
        promote.main(arguments)


def test_no_more_are_published_a_day_than_the_run_was_given():
    source, client, created, _asked = _repos(*(_report(number) for number in range(1, 5)))

    decisions = promote.promote(source, client, labelled="valkey-io/valkey", bot_login=_BOT, max_per_day=2, now=_NOW)

    assert [decision.report for decision in decisions] == [1, 2] and len(created) == 2


def test_the_days_worth_is_counted_over_the_last_day_whoever_started_the_runs():
    def published(number, hours, written=None):
        return _report(number, comments=[_comment(
            f"Published.\n<!-- valkey-ci-agent:promoted issue={number} -->", at=_ago(hours=hours),
            edited=_ago(hours=written or hours),
        )])

    # Yesterday's run, 22 hours ago, does not count: the daily run starts late by a different amount each day.
    # One refused last week and published an hour ago does: its comment is as old as the refusal.
    earlier = [published(1, 22), published(2, 19), published(3, 7 * 24, written=1)]
    waiting = [_report(number) for number in range(4, 4 + promote.MAX_PER_DAY)]

    decisions, created, _asked = _promote(*earlier, *waiting)

    # Two went out in the last 20 hours, so two fewer than a day's worth are left.
    published_now = [decision.report for decision in decisions if decision.action == "published"]
    assert published_now == [report.number for report in waiting[:-2]]
    assert len(created) == promote.MAX_PER_DAY - 2
    # With the day used up, no report is even listed.
    today = [published(number, 1) for number in range(1, 1 + promote.MAX_PER_DAY)]
    source, client, created, asked = _repos(*today, _report(99))
    assert _run(source, client) == [] and created == [] and asked == {}


def test_a_dry_run_says_what_it_would_publish_and_writes_nothing():
    report = _report(1)

    decisions, created, _asked = _promote(report, dry_run=True)
    assert report.state == "open"
    # Nor closes one an earlier run published, which it lists.
    earlier = _published_earlier(2)
    listed, _created, _asked = _promote(earlier, dry_run=True)
    assert listed == [promote.Decision(2, "would close", "published as issue 4000")] and earlier.state == "open"

    # By its number alone: the run's log is public, and the report is not yet.
    assert decisions == [promote.Decision(1, "would publish", "valkey-io/valkey")]
    assert created == [] and report.comments == []


def test_a_pull_request_in_the_listing_is_not_a_report():
    decisions, created, _asked = _promote(_report(1, pull_request=object()))

    assert decisions == [] and created == []


# --- what is published -----------------------------------------------------------------


def test_what_belongs_to_the_private_repository_is_not_published():
    body = (
        "Filed as a sub-issue of #541. Thanks @madolson, write to sam@example.com.\n"
        "<details>\n<summary>Report details</summary>\n\n"
        "- Reporter: Some Scanner <oss-scanner@example.com> (open source team)\n"
        "Reported by Jane Roe of Example Corp\n"
        "> Credit: J. Roe\n"
        "From: Jane Roe\n"
        "**Reporter**: Roe\n"
        "| Reporter | Roe |\n"
        "Co-authored-by: Roe <roe@example.com>\n"
        "Thanks, Roe\n"
        "- Write-up: `low/X/` in the encrypted archive `findings.tar.gz.gpg` (passphrase in the mail)\n"
        "> In the archive, X/: REPORT.md\n"
        f"See https://github.com/{_PRIVATE}/issues/541#issuecomment-1 for the thread.\n"
        "Reproducer: https://github.com/user-attachments/files/123/repro.tcl\n"
        "- Location: src/networking.c:2380\n"
        "</details>\n"
        "Fixes #12 in `array[#3]`, see https://example.com/x and issue&#35;7.\n"
    )

    text = promote.public_text(body, _PRIVATE)

    assert "Scanner" not in text and "Roe" not in text and "sam@" not in text
    assert "write to (address removed)." in text
    assert "archive" not in text and "passphrase" not in text
    assert "private-reports" not in text and "user-attachments" not in text
    assert "- Location: src/networking.c:2380" in text
    # A private report's number would link an unrelated public issue: it reads the same and links nothing.
    assert "sub-issue of #\u200b541" in text and "Fixes #\u200b12" in text and "#541" not in text
    assert "details>" not in text and "<summary>" not in text
    # Nothing GitHub acts on: no mention, no link.
    assert "@madolson" not in text and "https://example.com" not in text
    assert text.endswith(PROMOTED_MARKER)
    # Each line taken out leaves its mark, and only its own: the blank lines around it stay.
    assert text.count("(line removed)") == 12
    assert "\n" + "(line removed)\n" * 12 + "- Location" in text


def test_a_reference_to_a_private_report_reads_as_one_and_links_nothing():
    text = undefused(promote.public_text(
        f"Same root cause as {_PRIVATE}#541 and GH-12, see gh-7.\n"
        "Step #1: run `CONFIG SET maxmemory 100mb`; crash at frame #3 in array[#3]; color #ff0000.\n",
        _PRIVATE,
    ))

    # ``owner/private#N`` and ``GH-N`` can only be references: they are named for what they are.
    assert "Same root cause as private report 541 and private report 12, see private report 7." in text
    # ``#N`` may be a report or the first step: it reads as it did, and does not link.
    assert "Step #1: run `CONFIG SET maxmemory 100mb`; crash at frame #3 in array[#3]; color #ff0000." in text
    assert f"{_PRIVATE}#541" not in promote.public_text(f"{_PRIVATE}#541", _PRIVATE)
    assert "#\u200b1" in promote.public_text("Step #1", _PRIVATE)


@pytest.mark.parametrize("line", [
    f"Filed first in https://github.com/{_PRIVATE}",
    f"Clone https://github.com/{_PRIVATE}.git and run it",
    f"Repro at https://raw.githubusercontent.com/{_PRIVATE}/main/x.tcl",
    f"Also https://api.github.com/repos/{_PRIVATE}/issues/5",
    f"Mirror: https://gitlab.example.com/{_PRIVATE}/-/issues/5",
    f"See {_PRIVATE} for the thread",
])
def test_a_line_that_names_the_private_repository_on_any_host_is_taken_out(line):
    text = promote.public_text(f"Before.\n{line}\nAfter.\n", _PRIVATE)

    assert text.startswith("Before.\n(line removed)\nAfter.\n")
    assert "private-reports" not in text


@pytest.mark.parametrize("line", [
    "attachment: crash.tar.gz",
    "Attached: crash.tar.gz",
    "**Attachments**: crash.tar.gz, core.1234",
    "I attached the core dump as crash.tar.gz.",
])
def test_a_line_about_a_file_the_report_came_with_is_taken_out(line):
    """The file's name stays private, and "crash.tar.gz" does not make the issue read as a crash report."""
    text = promote.public_text(f"Before.\n{line}\nAfter.\n", _PRIVATE)

    assert text.startswith("Before.\n(line removed)\nAfter.\n")
    assert "crash" not in text and "core" not in text


@pytest.mark.parametrize(("body", "public"), [
    # The heading and every line under it, to the next heading.
    ("Intro.\n### Reporter\nJane Roe of Example Corp\n\n### Steps\n1. run\n", "Intro.\n(section removed)\n### Steps\n1. run"),
    ("## Credits\n- Jane Roe\n- Sam Roe\n## Steps\n1. run\n", "(section removed)\n## Steps\n1. run"),
    ("Intro.\n#### Reported by\nJane Roe", "Intro.\n(section removed)"),
    # A bold line standing as a heading, ended by the next one.
    ("**Reporter**\nJane Roe\n**Steps**\nrun it\n", "(section removed)\n**Steps**\nrun it"),
    # A heading that is not about who reported it keeps its section; the reporter line in it goes as before.
    ("### Steps\nReporter: Jane Roe\nrun it\n", "### Steps\n(line removed)\nrun it"),
])
def test_a_section_that_says_who_reported_it_is_taken_out_whole(body, public):
    text = promote.public_text(body, _PRIVATE)

    assert text.split("\n\n---\n\n")[0] == public
    assert "Roe" not in text


def test_a_repository_whose_name_starts_with_the_private_ones_is_not_the_private_one():
    text = promote.public_text(f"See https://github.com/{_PRIVATE}-public/issues/5\n", _PRIVATE)

    assert "private-reports-public" in undefused(text)


@pytest.mark.parametrize("body", [
    "Para one.\n\n\nReporter: x\nPara two.\n",
    "Para one.\n\n\n**Reporter**: x\nPara two.\n",
    "Para one.\n\n\n- Reported-by: x\nPara two.\n",
    "Para one.\n\n\n> Credit: x\nPara two.\n",
])
def test_only_the_line_itself_is_taken_out_not_the_blank_lines_above_it(body):
    assert promote.public_text(body, _PRIVATE).startswith("Para one.\n\n\n(line removed)\nPara two.")


@pytest.mark.parametrize(("title", "public"), [
    ("ANT-2026-X [low]:  RESET leaves\nSCRIPT DEBUG on", "[BUG] ANT-2026-X [low]: RESET leaves SCRIPT DEBUG on"),
    ("[CRASH] assert in replication", "[CRASH] assert in replication"),
    ("Same as #541, from sam@example.com", "[BUG] Same as #541, from (address removed)"),
    (f"Same as {_PRIVATE}#541 and GH-12", "[BUG] Same as private report 541 and private report 12"),
])
def test_the_title_is_written_as_a_bugs_and_cleaned_as_the_text_is(title, public):
    assert undefused(promote.public_title(title, _PRIVATE)) == public


def test_a_bare_report_number_in_the_title_links_nothing():
    assert "#\u200b541" in promote.public_title("Same as #541", _PRIVATE)


@pytest.mark.parametrize("title", [
    f"Crash, see https://github.com/{_PRIVATE}/issues/5",
    "Reporter: Jane Roe, crash in RESET",
    "Credit to Jane Roe: RESET leaves SCRIPT DEBUG on",
])
def test_a_report_whose_title_is_a_line_the_text_would_lose_stays_private(title):
    decisions, created, _asked = _promote(_report(1, title=title), _report(2))

    assert decisions == [
        promote.Decision(1, "skipped", "its title holds what belongs to the private repository"),
        promote.Decision(2, "published", "valkey-io/valkey#5001"),
    ]
    assert len(created) == 1


def test_the_issue_is_created_with_one_request_whatever_github_answers(monkeypatch):
    """PyGithub's default retry repeats a POST on a 5xx: the bot's client must not, or one report opens two issues."""
    from urllib3.util.retry import Retry

    built = {}
    monkeypatch.setattr(promote, "Github", lambda **kwargs: built.update(kwargs) or SimpleNamespace(get_repo=lambda _name: None))
    monkeypatch.setattr(promote, "promote", lambda *_args, **_kwargs: [])
    monkeypatch.setenv("PROMOTE_TOKEN", "x")

    promote.main(["--source", _PRIVATE, "--labelled", "valkey-io/valkey"])

    retry = built["retry"]
    assert not retry.is_retry("POST", 502) and retry.is_retry("GET", 502)
    assert retry.allowed_methods == Retry.DEFAULT_ALLOWED_METHODS


def test_a_report_waits_seven_days_after_it_was_last_judged_a_bug():
    """A label put on by mistake can be taken off before the report is public."""
    unlabelled = _labelled("impact:security", _ago(hours=1))
    unlabelled.event = "unlabeled"
    reports = (
        _report(1, events=[_labelled("impact:bug", _ago(days=6, hours=23))]),
        # Taken off and put on again: the wait starts again.
        _report(2, events=[_labelled("impact:bug", _ago(days=30)), _labelled("impact:bug", _ago(days=1))]),
        _report(3, events=[_labelled("repo:valkey", _ago(days=30))]),
        # A bug for a month, but a vulnerability until an hour ago: it waits as a new bug does.
        _report(4, events=[_labelled("impact:bug", _ago(days=30)), unlabelled]),
        _report(5, events=[_labelled("impact:bug", _ago(days=7))]),
    )

    decisions, created, _asked = _promote(*reports)

    assert decisions == [
        promote.Decision(1, "skipped", "it was judged a bug less than 7 days ago"),
        promote.Decision(2, "skipped", "it was judged a bug less than 7 days ago"),
        promote.Decision(3, "skipped", "there is no record of when it was labelled a bug"),
        promote.Decision(4, "skipped", "it was judged a bug less than 7 days ago"),
        promote.Decision(5, "published", "valkey-io/valkey#5001"),
    ]
    assert len(created) == 1
    assert not any(report.comments for report in reports[:4])


def test_the_public_log_gives_a_skipped_report_by_its_number_alone():
    """Why a report stays private says something about it, and the run's log is public."""
    assert promote.public_decision(promote.Decision(3, "skipped", "it came in by mail")) == {
        "report": 3, "action": "skipped",
    }
    assert promote.public_decision(promote.Decision(4, "published", "valkey-io/valkey#5001")) == {
        "report": 4, "action": "published", "detail": "valkey-io/valkey#5001",
    }


def test_only_a_line_of_thanks_to_someone_is_taken_out():
    text = promote.public_text(
        "Thanks for the quick triage, the repro is below.\nThanks to Jane Roe for the find.\nThanks, Roe\n", _PRIVATE,
    )

    assert "Thanks for the quick triage, the repro is below." in text and "Roe" not in text


@pytest.mark.parametrize("body, public", [
    # The name under the sign-off goes with it, and each line leaves its mark.
    ("Repro below.\nThanks,\nJane\nSteps: run it.\n", "Repro below.\n(line removed)\n(line removed)\nSteps: run it."),
    ("Repro below.\n\nThanks,\n  Jane-Roe", "Repro below.\n\n(line removed)\n(line removed)"),
    # A sentence under it is the report's own: it stays.
    ("Thanks,\nRun it twice.\n", "(line removed)\nRun it twice."),
    ("Thanks,\nIt crashes.\n", "(line removed)\nIt crashes."),
    # A name of two words, and where they work under it.
    ("Crash.\n\nThanks,\nJane Roe\nAcme Security Lab\n", "Crash.\n\n(line removed)\n(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe\n\nSteps\n", "(line removed)\n(line removed)\n\nSteps"),
    ("Thanks,\nJane Roe\nSenior Engineer, Acme Inc.\n", "(line removed)\n(line removed)\n(line removed)"),
    ("Thanks,\nJosé Álvarez\nIBM Research\n", "(line removed)\n(line removed)\n(line removed)"),
    # A name with its address or where they work after it, and an address on a line of its own.
    ("Thanks,\nJane Roe <jane@acme.example>\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe (Acme Security)\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe - Acme Security\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe | Acme Security\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe (she/her)\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe / Acme Security\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe @ Acme Security\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe [Acme Security]\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe : Acme Security\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe · Acme Security\n", "(line removed)\n(line removed)"),
    # A name of two words with anything after a mark.
    ("Thanks,\nJane Roe - she/her\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe, security researcher at Acme\n", "(line removed)\n(line removed)"),
    ("Thanks,\n**J. Roe** | she/her\n", "(line removed)\n(line removed)"),
    # A name that is all there is in its brackets, and a handle.
    ("Thanks,\n(Jane Roe)\n", "(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe\n@jane_roe42\n", "(line removed)\n(line removed)\n(line removed)"),
    ("Thanks,\nJane Roe\njane@acme.example\nAcme Security\n", "(line removed)\n(line removed)\n(line removed)\n(line removed)"),
    # A command under it is the report's own, and so is one under the name.
    ("Thanks,\nmake test\nDEBUG RELOAD\n", "(line removed)\nmake test\nDEBUG RELOAD"),
    ("Thanks,\nJane Roe\nDEBUG RELOAD\n", "(line removed)\n(line removed)\nDEBUG RELOAD"),
    ("Thanks,\nmake -j test\n", "(line removed)\nmake -j test"),
    ("Thanks,\nRun (it) twice - then wait.\n", "(line removed)\nRun (it) twice - then wait."),
    ("Thanks,\n(gdb) bt\n", "(line removed)\n(gdb) bt"),
    ("Thanks,\nSET Foo \"bar\"\n", "(line removed)\nSET Foo \"bar\""),
    ("Thanks,\nRun it, then wait.\n", "(line removed)\nRun it, then wait."),
    ("Thanks,\n./runtest --single unit/foo\n", "(line removed)\n./runtest --single unit/foo"),
    ("Thanks,\n...\n", "(line removed)\n..."),
])
def test_the_name_under_a_sign_off_is_taken_out_with_it(body, public):
    assert undefused(promote.public_text(body, _PRIVATE)).startswith(public + "\n\n---")


@pytest.mark.parametrize("line", [
    "Found by Jane Roe.",
    "Reported by: @janeroe",
    "Discovered-by **Jane Roe** of Example Corp",
    "credited by J. Roe",
    # In the middle of a sentence, and a name written small.
    "The bug was reported by Jane Roe last week.",
    "The bug was reported by jane roe last week.",
    "It was found by Ming Roe.",
    # A capital after "by" is a name's, even when the word is an article's.
    "Found by A. Jane Roe of Acme Security.",
    "Found by Our customer Jane Roe at Acme.",
    "Reported by Ci Roe.",
])
def test_a_line_that_credits_someone_by_name_or_handle_is_taken_out(line):
    text = promote.public_text(f"Before.\n{line}\nAfter.\n", _PRIVATE)

    assert text.startswith("Before.\n(line removed)\nAfter.\n") and "Roe" not in text


@pytest.mark.parametrize("line", [
    "Found by the nightly fuzzer on two hosts.",
    "Reported by a customer running 8.1.",
    "Found by running the test 100 times.",
    "The overflow was reported by AddressSanitizer in lpInsert.",
    "The leak is reported by valgrind on every run.",
    "Found by ASAN and by CI on the replica.",
    "It can be found by grepping for the flag.",
])
def test_a_line_that_says_how_it_was_found_is_not_a_credit(line):
    assert f"Before.\n{line}\nAfter." in undefused(promote.public_text(f"Before.\n{line}\nAfter.\n", _PRIVATE))


@pytest.mark.parametrize("code", [
    "```c\ncb[i](x);\nint a[3](void);\n```",
    "Calling `handlers[type](c->argv[1])` crashes.",
    "    table[i](ptr/2);",
])
def test_code_reads_as_the_report_wrote_it(code):
    """``cb[i](x)`` is a call and not a link: the bot fixes the bug from this reproducer."""
    text = promote.public_text(f"Repro:\n\n{code}\n", _PRIVATE)

    assert undefused(text).startswith(f"Repro:\n\n{code}\n\n---")


def test_a_link_keeps_its_text_and_links_nothing():
    text = promote.public_text("See [the spec](https://example.com/x).\n", _PRIVATE)

    assert undefused(text).startswith("See [the spec](https://example.com/x).")
    assert "](" not in text and "https://" not in text


def test_a_title_mentions_nobody():
    assert "@madolson" not in promote.public_title("Ask @madolson about RESET", _PRIVATE)
