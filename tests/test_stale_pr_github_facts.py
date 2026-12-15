"""Tests for reading a stale PR's facts from GitHub's JSON."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from scripts.stale_pr.github_facts import (
    COMMENT_MARKER,
    build_facts,
    fetch_facts,
    linked_issue_numbers,
)

REPO = "valkey-io/valkey"


def _user(login: str, kind: str = "User") -> dict:
    return {"login": login, "type": kind}


def _pr(body: str = "Fixes #10", **extra) -> dict:
    return {
        "number": 42, "html_url": "https://github.com/valkey-io/valkey/pull/42", "title": "Add SCRIPT STATS",
        "body": body, "user": _user("contributor"), "draft": False, "labels": [{"name": "major-decision-pending"}],
        "created_at": "2024-01-01T00:00:00Z", "base": {"ref": "unstable"}, "head": {"sha": "a" * 40}, **extra,
    }


def _commented(day: str, login: str, body: str = "hi", association: str = "NONE", kind: str = "User") -> dict:
    return {
        "event": "commented", "user": _user(login, kind), "created_at": f"{day}T00:00:00Z",
        "body": body, "author_association": association, "html_url": f"https://github.com/c/{login}/{day}",
    }


def _reviewed(day: str, login: str, state: str, association: str = "MEMBER") -> dict:
    return {
        "event": "reviewed", "user": _user(login), "submitted_at": f"{day}T00:00:00Z", "state": state,
        "body": "", "author_association": association, "html_url": f"https://github.com/r/{login}/{day}",
    }


def _xref(number: int, *, pr: bool, state: str, merged: bool = False, repo: str = REPO) -> dict:
    issue = {"number": number, "title": f"#{number}", "state": state,
             "repository_url": f"https://api.github.com/repos/{repo}"}
    if pr:
        issue["pull_request"] = {"merged_at": "2025-01-01T00:00:00Z" if merged else None}
    return {"event": "cross-referenced", "source": {"type": "issue", "issue": issue}}


TIMELINE = [
    {"event": "committed", "committer": {"date": "2024-01-02T00:00:00Z"}, "parents": [{"sha": "b" * 40}]},
    _commented("2024-02-01", "maintainer", "Why not FUNCTION STATS?", "MEMBER"),
    _reviewed("2024-02-02", "maintainer", "changes_requested"),
    _commented("2024-03-01", "contributor", "Because EVAL", "CONTRIBUTOR"),
    _commented("2024-04-01", "codecov[bot]", "coverage", kind="Bot"),
    _commented("2024-05-01", "passer-by", "+1"),
    _xref(4356, pr=True, state="closed", merged=True),
    _xref(77, pr=False, state="open"),
]


def test_activity_uses_associations_for_maintainers() -> None:
    facts = build_facts(_pr(), TIMELINE, repo=REPO)
    assert facts.maintainers == ("maintainer",)
    assert facts.activity.last_maintainer_at == datetime(2024, 2, 2, tzinfo=timezone.utc)
    assert facts.activity.last_author_at == datetime(2024, 3, 1, tzinfo=timezone.utc)
    assert facts.activity.last_code_at == datetime(2024, 1, 2, tzinfo=timezone.utc)


def test_basic_fields_and_people_comments_only() -> None:
    facts = build_facts(_pr(), TIMELINE, repo=REPO)
    assert (facts.number, facts.author, facts.base_ref, facts.head_sha) == (42, "contributor", "unstable", "a" * 40)
    assert facts.labels == ("major-decision-pending",)
    assert [c.author for c in facts.comments] == ["maintainer", "maintainer", "contributor", "passer-by"]
    assert facts.comments[1].review_state == "CHANGES_REQUESTED"


def test_changes_requested_cleared_by_later_approval() -> None:
    assert build_facts(_pr(), TIMELINE, repo=REPO).changes_requested_by == ("maintainer",)
    approved = [*TIMELINE, _reviewed("2024-06-01", "maintainer", "approved")]
    assert build_facts(_pr(), approved, repo=REPO).changes_requested_by == ()


def test_cross_references() -> None:
    refs = {r.number: r for r in build_facts(_pr(), TIMELINE, repo=REPO).cross_references}
    assert refs[4356].is_pr and refs[4356].merged
    assert not refs[77].is_pr


def test_cross_references_from_other_repositories_are_left_out() -> None:
    timeline = [*TIMELINE, _xref(673, pr=True, state="open", repo="valkey-io/valkey-io.github.io")]
    assert 673 not in {r.number for r in build_facts(_pr(), timeline, repo=REPO).cross_references}
    issue_timelines = {10: [_xref(99, pr=True, state="open", repo="valkey-io/valkey-io.github.io")]}
    issues = {10: {"number": 10, "title": "Need stats", "state": "open"}}
    [issue] = build_facts(_pr(), TIMELINE, repo=REPO, issues=issues, issue_timelines=issue_timelines).linked_issues
    assert issue.other_open_prs == ()


def test_linked_issue_with_other_open_prs() -> None:
    issues = {10: {"number": 10, "title": "Need stats", "state": "open"}}
    issue_timelines = {10: [_xref(42, pr=True, state="open"), _xref(99, pr=True, state="open"),
                            _xref(98, pr=True, state="closed")]}
    [issue] = build_facts(_pr(), TIMELINE, repo=REPO, issues=issues, issue_timelines=issue_timelines).linked_issues
    assert (issue.number, issue.state, issue.other_open_prs) == (10, "open", (99,))


def test_linked_pull_request_is_not_an_issue() -> None:
    issues = {10: {"number": 10, "title": "x", "state": "open", "pull_request": {}}}
    assert build_facts(_pr(), TIMELINE, repo=REPO, issues=issues).linked_issues == ()


def test_review_thread_replies_are_read_separately() -> None:
    review_comments = [
        {"id": 1, "user": _user("maintainer"), "created_at": "2024-08-01T00:00:00Z", "author_association": "MEMBER",
         "body": "nit", "html_url": "https://github.com/r/1"},
        {"id": 2, "user": _user("contributor"), "created_at": "2024-09-01T00:00:00Z",
         "author_association": "CONTRIBUTOR", "body": "fixed", "html_url": "https://github.com/r/2"},
    ]
    facts = build_facts(_pr(), TIMELINE, repo=REPO, review_comments=review_comments)
    assert facts.activity.last_author_at == datetime(2024, 9, 1, tzinfo=timezone.utc)
    assert facts.activity.last_maintainer_at == datetime(2024, 8, 1, tzinfo=timezone.utc)
    assert [c.url for c in facts.comments if c.kind == "review-comment"] == ["https://github.com/r/1", "https://github.com/r/2"]


def test_job_comment_found_by_marker_from_agent_only() -> None:
    mine = _commented("2024-08-01", "valkeyrie-ops[bot]", f"{COMMENT_MARKER}\nStill working on it?", kind="Bot")
    fake = _commented("2024-08-02", "contributor", COMMENT_MARKER)
    facts = build_facts(_pr(), [*TIMELINE, mine, fake], repo=REPO)
    assert facts.job_comment_url == mine["html_url"]
    assert build_facts(_pr(), [*TIMELINE, fake], repo=REPO).job_comment_url is None


def test_linked_issue_numbers() -> None:
    body = (
        "Fixes #12, closes: #13 and resolves https://github.com/valkey-io/valkey/issues/14.\n"
        "Fixes https://github.com/other/repo/issues/15. Related to #16. Fixes #12 again."
    )
    assert linked_issue_numbers(body, repo=REPO) == [12, 13, 14]


def test_long_bodies_are_truncated() -> None:
    facts = build_facts(_pr(body="x" * 10000), [], repo=REPO)
    assert len(facts.body) < 5000
    assert facts.body.endswith("[truncated]")


def test_fetch_facts_reads_pr_timeline_and_linked_issue() -> None:
    def event(raw):
        return SimpleNamespace(raw_data=raw)

    timelines = {42: TIMELINE, 10: [_xref(99, pr=True, state="open")]}
    gh_repo = SimpleNamespace(
        full_name=REPO,
        get_pull=lambda n: SimpleNamespace(raw_data=_pr(), get_review_comments=lambda: []),
        get_issue=lambda n: SimpleNamespace(
            raw_data={"number": n, "title": "Need stats", "state": "open"},
            get_timeline=lambda: [event(e) for e in timelines[n]],
        ),
    )
    facts = fetch_facts(gh_repo, 42)
    assert facts.maintainers == ("maintainer",)
    assert facts.linked_issues[0].other_open_prs == (99,)


def test_recorded_responses_of_a_real_pr() -> None:
    """A real PR's responses, with names and text replaced: its review comments are missing from the timeline."""
    import json
    from pathlib import Path

    data = json.loads((Path(__file__).parent / "fixtures" / "stale_pr" / "recorded_pr.json").read_text())
    without = build_facts(data["pr"], data["timeline"], repo=REPO)
    assert [c for c in without.comments if c.kind == "review-comment"] == []

    facts = build_facts(data["pr"], data["timeline"], repo=REPO, review_comments=data["review_comments"])
    assert facts.author == "pr-author"
    assert facts.maintainers == ("maintainer-1", "maintainer-2")
    assert [(c.author, c.created_at.date().isoformat()) for c in facts.comments if c.kind == "review-comment"] == [
        ("maintainer-1", "2024-12-17"), ("pr-author", "2024-12-19"), ("maintainer-1", "2024-12-20"),
    ]
    assert facts.activity.last_code_at == datetime(2024, 12, 10, 14, 24, 11, tzinfo=timezone.utc)
    assert facts.activity.last_author_at == datetime(2025, 2, 10, 1, 56, tzinfo=timezone.utc)
    assert facts.activity.last_maintainer_at == datetime(2025, 2, 7, 10, 36, 24, tzinfo=timezone.utc)
    # The mention from valkey-io/valkey-ci-agent (#1003) is left out.
    assert [(r.number, r.is_pr, r.state) for r in facts.cross_references] == [(1001, True, "open"), (1002, False, "open")]
