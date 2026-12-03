"""Tests for publishing the private repository's bug-class reports (scripts/agent_fix/promote.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from github.GithubException import GithubException

from scripts.agent_fix import promote
from scripts.agent_fix.issue_state import AGENT_LABEL, PROMOTED_MARKER

_BOT = "valkeyrie-ops[bot]"
_BODY = "EXISTS says 0 on the replica.\n\n**To reproduce**\n\nvalkey-cli -p 7001 EXISTS bk"


def _comment(body, login=_BOT):
    comment = SimpleNamespace(user=SimpleNamespace(login=login), body=body)
    comment.edit = lambda text: setattr(comment, "body", text)
    return comment


def _report(
    number, *, title="RESET leaves SCRIPT DEBUG on", body=_BODY, labels=(), comments=(), pull_request=None,
    repo="valkey",
):
    report = SimpleNamespace(
        number=number, title=title, body=body, pull_request=pull_request, comments=list(comments),
        labels=[SimpleNamespace(name=name) for name in ("impact:bug", f"repo:{repo}", *labels)],
    )
    report.get_comments = lambda: list(report.comments)

    def create_comment(text):
        comment = _comment(text)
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
        full_name="valkey-io/private-reports", get_issues=get_issues,
        get_issue=lambda number: next(report for report in reports if report.number == number),
    )
    # The organisation's repositories, as the bot's token opens them.
    repos = {f"valkey-io/{name}": target(name) for name in ("valkey", "valkey-json")}
    repos["valkey-io/private-reports"] = source

    def get_repo(full_name):
        if full_name not in repos:
            raise GithubException(404, {"message": "Not Found"}, None)
        return repos[full_name]

    return source, SimpleNamespace(get_repo=get_repo, repos=repos), created, asked


def _promote(*reports, max_issues=5, dry_run=False, source=None):
    listed, client, created, asked = _repos(*reports)
    decisions = promote.promote(
        source or listed, client, labelled="valkey-io/valkey", bot_login=_BOT, max_issues=max_issues,
        dry_run=dry_run,
    )
    return decisions, created, asked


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

    decisions, created, _asked = _promote(*reports, max_issues=2)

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

    decisions = promote.promote(source, client, labelled="valkey-io/valkey", bot_login=_BOT, max_issues=1)

    # Nothing was created, so the report is free to be published once the bot is let in.
    assert decisions == [
        promote.Decision(1, "skipped", "the bot cannot open issues in valkey-io/valkey-json"),
        promote.Decision(2, "published", "valkey-io/valkey#5001"),
    ]
    assert report.comments == [] and len(created) == 1


def test_only_the_projects_own_organisation_is_read_and_published_to(monkeypatch, capsys):
    monkeypatch.setenv("PROMOTE_TOKEN", "x")

    with pytest.raises(SystemExit):
        promote.main(["--source", "someone/reports", "--labelled", "valkey-io/valkey", "--max-issues", "5"])

    assert "only valkey-io's repositories are read and published to, not someone/reports" in capsys.readouterr().err


def test_no_more_are_published_in_a_run_than_the_cap_oldest_first():
    decisions, created, _asked = _promote(*(_report(number) for number in (1, 2, 3)), max_issues=2)

    assert [(decision.report, decision.action) for decision in decisions] == [(1, "published"), (2, "published")]
    assert len(created) == 2


@pytest.mark.parametrize(("report", "why"), [
    (_report(1, labels=("impact:security",)), "it is labelled a vulnerability"),
    (_report(1, labels=("duplicate",)), "it is a duplicate"),
    (_report(1, labels=("status:pr-open",)), "a fix is already open"),
    (_report(1, labels=("status:needs-release",)), "a fix is already merged"),
    (_report(1, labels=("email",)), "it came in by mail: its text is a reporter's own letter"),
    (_report(1, body="Fixed by https://github.com/valkey-io/valkey/pull/5611."),
     "it already names a public issue or pull request"),
    (_report(1, comments=[_comment("See https://github.com/valkey-io/valkey-json/issues/12", "madolson")]),
     "a comment already names a public issue or pull request"),
    (_report(1, body="token ghp_" + "a" * 36), "its text holds what looks like a GitHub token"),
])
def test_a_report_that_is_not_for_publishing_stays_private_and_takes_no_place_under_the_cap(report, why):
    decisions, created, _asked = _promote(report, _report(2), max_issues=1)

    assert decisions == [promote.Decision(1, "skipped", why), promote.Decision(2, "published", "valkey-io/valkey#5001")]
    assert len(created) == 1 and len(report.comments) <= 1


@pytest.mark.parametrize(("labels", "why"), [
    (("impact:bug", "impact:security"), "it is labelled a vulnerability"),
    (("impact:security",), "it is no longer labelled a bug"),
])
def test_a_report_labelled_a_vulnerability_after_the_listing_is_never_published(labels, why):
    listed, relabelled = _report(1), _report(1)
    relabelled.labels = [SimpleNamespace(name=name) for name in labels]
    source, _client, _created, _asked = _repos(listed)
    source.get_issue = lambda _number: relabelled

    decisions, created, _asked = _promote(listed, source=source)

    assert decisions == [promote.Decision(1, "skipped", why)]
    assert created == [] and listed.comments == []


def test_a_link_to_another_private_report_does_not_make_a_report_public_already():
    report = _report(1, body="Same as https://github.com/valkey-io/private-reports/issues/603.")

    assert _promote(report)[0][0].action == "published"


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


def test_the_claim_is_on_the_report_before_the_issue_exists():
    report = _report(1)
    source, client, _created, _asked = _repos(report)

    def fails(**_kwargs):
        raise RuntimeError("GitHub is down")

    client.repos["valkey-io/valkey"].create_issue = fails

    with pytest.raises(RuntimeError):
        promote.promote(source, client, labelled="valkey-io/valkey", bot_login=_BOT, max_issues=5)

    # The next run finds the claim and leaves the report to a person: it may or may not be public.
    assert report.comments[0].body.endswith("<!-- valkey-ci-agent:promoted issue= -->")


def test_a_dry_run_says_what_it_would_publish_and_writes_nothing():
    report = _report(1)

    decisions, created, _asked = _promote(report, dry_run=True)

    # By its number alone: the run's log is public, and the report is not yet.
    assert decisions == [promote.Decision(1, "would publish", "valkey-io/valkey")]
    assert created == [] and report.comments == []


def test_a_pull_request_in_the_listing_is_not_a_report():
    decisions, created, _asked = _promote(_report(1, pull_request=object()))

    assert decisions == [] and created == []


def test_what_belongs_to_the_private_repository_is_not_published():
    body = (
        "Filed as a sub-issue of #541. Thanks @madolson, write to sam@example.com.\n"
        "<details>\n<summary>Report details</summary>\n\n"
        "- Reporter: Some Scanner <oss-scanner@example.com> (open source team)\n"
        "- Write-up: `low/X/` in the encrypted archive `findings.tar.gz.gpg` (passphrase in the mail)\n"
        "> In the archive, X/: REPORT.md\n"
        "- Location: src/networking.c:2380\n"
        "</details>\n"
        "Fixes #12 in `array[#3]`, see https://example.com/x and issue&#35;7.\n"
    )

    text = promote.public_text(body)

    assert "Some Scanner" not in text and "sam@" not in text and "write to (address removed)." in text
    assert "archive" not in text and "passphrase" not in text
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
])
def test_the_title_is_written_as_a_bugs(title, public):
    assert promote.public_title(title) == public
