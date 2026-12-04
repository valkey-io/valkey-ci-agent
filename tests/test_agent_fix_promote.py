"""Tests for publishing the private repository's bug-class reports (scripts/agent_fix/promote.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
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


def _comment(body, login=_BOT, at=None):
    comment = SimpleNamespace(user=SimpleNamespace(login=login), body=body, created_at=at or _ago(days=20))
    comment.edit = lambda text: setattr(comment, "body", text)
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
    return report


def _repos(*reports):
    asked = {}

    def get_issues(**kwargs):
        asked.update(kwargs)
        return list(reports)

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
            comment for report in reports for comment in report.comments if comment.created_at >= since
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


def _run(source, client, *, max_per_day=5, dry_run=False):
    return promote.promote(
        source, client, labelled="valkey-io/valkey", bot_login=_BOT, max_per_day=max_per_day, dry_run=dry_run,
        now=_NOW,
    )


def _promote(*reports, max_per_day=5, dry_run=False):
    source, client, created, asked = _repos(*reports)
    return _run(source, client, max_per_day=max_per_day, dry_run=dry_run), created, asked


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


def test_a_report_is_published_in_the_repository_of_the_organisation_its_label_names():
    reports = (_report(1, repo="valkey-json"), _report(2, repo="other"), _report(3, repo="private-reports"), _report(4))

    decisions, created, _asked = _promote(*reports, max_per_day=2)

    # A label that names no repository of the organisation, or the private one, takes no place under the cap.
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


def test_a_repository_the_bot_may_not_open_issues_in_is_left_without_a_claim():
    report = _report(1, repo="valkey-json")
    source, client, created, _asked = _repos(report, _report(2))

    def refused(**_kwargs):
        raise GithubException(403, {"message": "Resource not accessible by integration"}, None)

    client.repos["valkey-io/valkey-json"].create_issue = refused

    # Nothing was created, so the report is free to be published once the bot is let in.
    assert _run(source, client, max_per_day=1) == [
        promote.Decision(1, "skipped", "the bot cannot open issues in valkey-io/valkey-json"),
        promote.Decision(2, "published", "valkey-io/valkey#5001"),
    ]
    assert report.comments == [] and len(created) == 1


def test_only_the_projects_own_organisation_is_read_and_published_to(monkeypatch, capsys):
    monkeypatch.setenv("PROMOTE_TOKEN", "x")

    with pytest.raises(SystemExit):
        promote.main(["--source", "someone/reports", "--labelled", "valkey-io/valkey", "--max-per-day", "5"])

    assert "only valkey-io's repositories are read and published to, not someone/reports" in capsys.readouterr().err


# --- what is never published -----------------------------------------------------------


def test_a_report_labelled_a_vulnerability_is_passed_over_without_a_word():
    """Whatever else it is labelled. A run's log is public: which reports are vulnerabilities is not said there."""
    report = _report(1, labels=("impact:security",))

    decisions, created, _asked = _promote(report, _report(2), max_per_day=1)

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
def test_a_report_that_is_not_for_publishing_stays_private_and_takes_no_place_under_the_cap(report, why):
    decisions, created, _asked = _promote(report, _report(2), max_per_day=1)

    assert decisions == [promote.Decision(1, "skipped", why), promote.Decision(2, "published", "valkey-io/valkey#5001")]
    assert len(created) == 1 and len(report.comments) <= 1


def test_a_link_to_another_private_report_does_not_make_a_report_public_already():
    report = _report(1, body=f"Same as https://github.com/{_PRIVATE}/issues/603.")

    assert _promote(report)[0][0].action == "published"


# --- once, and no more than a day's worth ----------------------------------------------


def test_a_report_is_never_published_twice():
    published = _report(1, comments=[_comment("Published.\n<!-- valkey-ci-agent:promoted issue=4000 -->")])
    unfinished = _report(2, comments=[_comment("Publishing.\n<!-- valkey-ci-agent:promoted issue= -->")])
    # Somebody else writing the marker claims nothing.
    quoted = _report(3, comments=[_comment("<!-- valkey-ci-agent:promoted issue=1 -->", "madolson")])

    decisions, created, _asked = _promote(published, unfinished, quoted)

    assert decisions == [
        promote.Decision(2, "skipped", "an earlier run started publishing it and did not finish"),
        promote.Decision(3, "published", "valkey-io/valkey#5001"),
    ]
    assert len(created) == 1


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


def test_no_more_are_published_in_a_run_than_are_left_of_the_day_oldest_first():
    decisions, created, _asked = _promote(*(_report(number) for number in (1, 2, 3)), max_per_day=2)

    assert [(decision.report, decision.action) for decision in decisions] == [(1, "published"), (2, "published")]
    assert len(created) == 2


def test_the_cap_is_on_the_last_day_whoever_started_the_runs():
    def claimed(number, hours):
        return _report(number, comments=[
            _comment(f"Published.\n<!-- valkey-ci-agent:promoted issue={number} -->", at=_ago(hours=hours)),
        ])

    # Yesterday's run, 22 hours ago, does not count: the daily run starts late by a different amount each day.
    earlier = [claimed(1, 22), claimed(2, 19), claimed(3, 1)]

    decisions, created, _asked = _promote(*earlier, _report(4), _report(5), max_per_day=3)

    # Two went out in the last 20 hours, so one is left of three.
    assert decisions == [promote.Decision(4, "published", "valkey-io/valkey#5001")] and len(created) == 1
    # With the day used up, no report is even listed.
    source, client, created, asked = _repos(*earlier, _report(4))
    assert _run(source, client, max_per_day=2) == [] and created == [] and asked == {}


def test_a_dry_run_says_what_it_would_publish_and_writes_nothing():
    report = _report(1)

    decisions, created, _asked = _promote(report, dry_run=True)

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
    # A private report's number would link an unrelated public issue.
    assert "sub-issue of private report 541" in text and "Fixes private report 12" in text
    assert "details>" not in text and "<summary>" not in text
    # Nothing GitHub acts on: no mention, no link.
    assert "@madolson" not in text and "https://example.com" not in text
    assert text.endswith(PROMOTED_MARKER)


@pytest.mark.parametrize(("title", "public"), [
    ("ANT-2026-X [low]:  RESET leaves\nSCRIPT DEBUG on", "[BUG] ANT-2026-X [low]: RESET leaves SCRIPT DEBUG on"),
    ("[CRASH] assert in replication", "[CRASH] assert in replication"),
    ("Same as #541, from sam@example.com", "[BUG] Same as private report 541, from (address removed)"),
])
def test_the_title_is_written_as_a_bugs_and_cleaned_as_the_text_is(title, public):
    assert undefused(promote.public_title(title)) == public


def test_the_issue_is_created_with_one_request_whatever_github_answers(monkeypatch):
    """PyGithub's default retry repeats a POST on a 5xx: the bot's client must not, or one report opens two issues."""
    from urllib3.util.retry import Retry

    built = {}
    monkeypatch.setattr(promote, "Github", lambda **kwargs: built.update(kwargs) or SimpleNamespace(get_repo=lambda _name: None))
    monkeypatch.setattr(promote, "promote", lambda *_args, **_kwargs: [])
    monkeypatch.setenv("PROMOTE_TOKEN", "x")

    promote.main(["--source", _PRIVATE, "--labelled", "valkey-io/valkey", "--max-per-day", "5"])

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


def test_a_title_mentions_nobody():
    assert "@madolson" not in promote.public_title("Ask @madolson about RESET")
