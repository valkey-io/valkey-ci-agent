from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from github import GithubException

from scripts.agent_fix.state import save
from scripts.ai.claude_code import assisted_by
from scripts.learning import report
from scripts.learning.models import (
    CI_FIXES,
    KEEP,
    NEEDS_CODE,
    NEEDS_DECISION,
    PROPOSE,
    RELEASE_NOTES,
    SOFTWARE_FACTORY,
    TEST_FAILURES,
    Attempt,
    Collection,
    Feedback,
    FiledPoint,
    Fixes,
    Item,
    LearningPull,
    Point,
    Reflection,
)
from tests.git_helpers import commit, git

_PR = "https://github.com/valkey-io/valkey/pull"
_AGENT = "https://github.com/valkey-io/valkey-ci-agent/issues"
_PR_AGENT = "https://github.com/valkey-io/valkey-ci-agent/pull"


def _item(number: int, *urls: str, workflow: str = RELEASE_NOTES, repo: str = "valkey-io/valkey") -> Item:
    return Item(
        repo=repo, number=number, url=f"https://github.com/{repo}/pull/{number}", title=f"PR {number}",
        is_pull_request=True, workflow=workflow, opened_by_bot=True, created_at="2026-09-16", outcome="merged",
        closed_at="", feedback=tuple(
            Feedback(kind="review comment", url=url, author="madolson", created_at="2026-09-16T20:45:34Z", text="t")
            for url in urls
        ),
    )


def _point(key: str, answer: str, *evidence: str, workflow: str = RELEASE_NOTES, against: tuple[str, ...] = (),
           summary: str = ""):
    return Point(workflow=workflow, key=key, title=key.replace("-", " ").capitalize(), answer=answer,
                 summary=summary or f"What {key} is.", change=f"Change for {key}", where="scripts/x.py",
                 evidence=evidence, against=against)


_A, _B, _C, _D, _E = (f"{_PR}/4717#discussion_r1", f"{_PR}/5278#discussion_r2", f"{_PR}/5437#discussion_r3",
                      "https://github.com/valkey-io/valkey-search/pull/1190#issuecomment-4", f"{_PR}/5440#discussion_r5")
_COLLECTION = Collection(
    since="2026-09-11", collected_at="2026-12-07T05:17:00+00:00",
    items=(
        _item(4717, _A), _item(5278, _B), _item(5437, _C, workflow=CI_FIXES),
        _item(1190, _D, workflow=CI_FIXES, repo="valkey-io/valkey-search"), _item(5440, _E, workflow=CI_FIXES),
    ),
    left_out=3,
)


def test_the_report_says_what_came_back_what_would_avoid_it_and_what_was_not_read() -> None:
    reflection = Reflection(
        since=_COLLECTION.since, collected_at=_COLLECTION.collected_at,
        points=(
            _point("bug-fix-in-any-release", PROPOSE, _A, _B),
            _point("stale-comments", NEEDS_CODE, _C, _E, workflow=CI_FIXES, against=(_D,),
                   summary="@madolson asked for it on #5437, and valkey-io/valkey#5440 too."),
            Point(workflow=CI_FIXES, key="a-rule", title="A rule", answer=NEEDS_CODE, summary="", change="", where="",
                  evidence=(_E,), rule=_E),
        ),
        no_point=(), unaccounted=(f"{_PR}/1#x",), failed=("backports: could not be read (exit 1)",),
    )

    text = report.render_report(_COLLECTION, reflection, week="2026-12-07")

    assert "from 2026-09-11 to 2026-12-07: 5 comments, reviews and commits on 5 pull requests and issues" in text
    assert "| release notes | 2 | 2 | 1 | 0 | 0 | 1 |" in text and "| CI fixes | 3 | 3 | 2 | 2 | 0 | 0 |" in text
    assert (f"**needs code**, from 1 piece(s) of feedback on 1 item(s), stated as a rule in [valkey#5440]({_E}): "
            "review comment by madolson, 2026-09-16.") in text
    assert "## Release notes\n\n### Bug fix in any release\n\n**propose**, from 2 piece(s) of feedback on 2 item(s)." in text
    # The items are counted over the feedback for and against, as the reflection counts them.
    assert "### Stale comments\n\n**needs code**, from 2 piece(s) of feedback and 1 against on 3 item(s)." in text
    assert f"- [valkey#4717]({_A}): review comment by madolson, 2026-09-16" in text
    assert f"- against: [valkey-search#1190]({_D}): review comment by madolson, 2026-09-16" in text
    assert "What would avoid it: Change for stale-comments (`scripts/x.py`)" in text
    assert "- The reflection failed for backports: could not be read (exit 1)." in text
    assert "- 1 piece(s) of feedback were not placed in a point." in text
    assert "set aside" not in text
    assert "3 item(s) of workflows this does not cover were left out." in text
    # What the session wrote mentions nobody and links no number to this repository; a full reference stays.
    assert "@\u200bmadolson asked for it on #⁠5437, and valkey-io/valkey#5440 too." in text
    assert "@madolson" not in text and " #5437" not in text


def test_a_workflow_whose_feedback_was_nearly_all_set_aside_is_flagged() -> None:
    reflection = Reflection(
        since=_COLLECTION.since, collected_at=_COLLECTION.collected_at, points=(),
        # Every piece of the CI fixes' feedback asked nothing; of the release notes', half did.
        no_point=(_C, _D, _E, _A), shown={CI_FIXES: 3, RELEASE_NOTES: 2}, reached=(CI_FIXES, RELEASE_NOTES),
    )

    text = report.render_report(_COLLECTION, reflection, week="2026-12-07")

    assert ("## Not read\n\n- The reflection set aside 3 of the 3 piece(s) of feedback on the CI fixes as asking "
            "nothing of the bot: read its answer before taking its word for it.") in text
    assert "on the release notes as asking nothing" not in text
    assert "4 piece(s) of feedback asked nothing of the bot" in text


def _opened(number: int, created_at: str, outcome: str, *feedback: tuple[str, str], **fields: Any) -> Item:
    """A CI fix's pull request the bot opened, with what a committer did on it as (kind, state)."""
    return Item(**{
        **_item(number, workflow=CI_FIXES).__dict__, "created_at": created_at, "outcome": outcome,
        "feedback": tuple(
            Feedback(kind=kind, url=f"{_PR}/{number}#r{index}", author="madolson", created_at=created_at, text="t",
                     state=state)
            for index, (kind, state) in enumerate(feedback)
        ), **fields,
    })


def test_the_report_counts_how_the_bots_pull_requests_ended_for_each_workflow_and_week_before_the_points() -> None:
    collection = Collection(since="2026-09-11", collected_at="2026-12-07T05:17:00+00:00", items=(
        # Merged as submitted: nothing from a committer, or an approval and a comment in the conversation. A week
        # runs from its Monday to its Sunday.
        _opened(1, "2026-11-30T00:00:00Z", "merged"),
        _opened(2, "2026-12-06T23:59:59Z", "merged", ("review", "APPROVED"), ("comment", "")),
        # Merged after changes: a committer pushed a commit, left a review comment, or asked for changes.
        _opened(3, "2026-12-01T10:00:00Z", "merged", ("commit", "")),
        _opened(4, "2026-12-02T10:00:00Z", "merged", ("review comment", ""), ("review comment", "")),
        _opened(5, "2026-12-03T10:00:00Z", "merged", ("review", "CHANGES_REQUESTED")),
        # Opened as a draft that says what its fix did not get past.
        _opened(6, "2026-12-07T00:00:00Z", "open", ("review comment", ""), unfinished="Not proven"),
        _opened(7, "2026-11-24T10:00:00Z", "closed"),
        # Merged, with the review threads not read: whether a committer asked for changes is not known.
        _opened(13, "2026-11-25T10:00:00Z", "merged", unread="review threads: 502 Bad Gateway"),
        # Not counted: one opened before the window, an issue, and someone else's pull request the bot wrote on.
        _opened(8, "2026-09-10T23:59:59Z", "merged", ("review comment", "")),
        _opened(9, "2026-12-01T10:00:00Z", "completed", is_pull_request=False),
        _opened(10, "2026-12-01T10:00:00Z", "merged", ("review comment", ""), opened_by_bot=False),
        _opened(11, "2026-12-01T10:00:00Z", "open", workflow=SOFTWARE_FACTORY),
        _opened(12, "2026-09-10T23:59:59Z", "merged", workflow=RELEASE_NOTES),
    ))
    reflection = Reflection(since=collection.since, collected_at=collection.collected_at,
                            points=(_point("stale-comments", NEEDS_CODE, f"{_PR}/4#r0", workflow=CI_FIXES),))

    text = report.render_report(collection, reflection, week="2026-12-07")

    header = ("| Week of | Opened | Of those, as an unfinished draft | Merged as submitted | Merged after changes | "
              "Merged, not all read | Closed unmerged | Still open | Review comments |\n"
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    assert (
        f"### CI fixes\n\n{header}"
        "| 2026-12-07 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 |\n"
        "| 2026-11-30 | 5 | 0 | 2 | 3 | 0 | 0 | 0 | 2 |\n"
        "| 2026-11-23 | 2 | 0 | 0 | 0 | 1 | 1 | 0 | 0 |\n"
        "| Total | 8 | 1 | 2 | 3 | 1 | 1 | 1 | 3 |\n"
    ) in text
    assert (f"### Software factory\n\n{header}| 2026-11-30 | 1 | 0 | 0 | 0 | 0 | 0 | 1 | 0 |\n"
            "| Total | 1 | 0 | 0 | 0 | 0 | 0 | 1 | 0 |\n") in text
    # A workflow with no pull request the bot opened in the window has no table.
    assert "### Release notes" not in text
    # One sentence says what is counted, and the tables come before the points.
    assert ("\n\n## How the bot's pull requests ended\n\nThe pull requests the bot opened since 2026-09-11 and the "
            "review comments committers left on them, by the week each was opened in, a week named by its Monday: "
            "merged as submitted means merged with no commit, review comment or request for changes from a "
            "committer, merged, not all read means one of those may be in what could not be read (under Not read), "
            "and a pull request still open may yet merge. An unfinished draft is one whose fix passed its tests "
            "and not its last round: its description says first that it is not proven, or not approved by the "
            "bot's reviewer.\n\n### Software factory\n") in text
    assert text.index("\n## How the bot's pull requests ended\n") < text.index("\n## CI fixes\n")

    # With none to count, the section is left out.
    none = Collection(**{**collection.__dict__, "items": collection.items[8:11]})
    reflection = Reflection(since=collection.since, collected_at=collection.collected_at, points=())
    assert "pull requests ended" not in report.render_report(none, reflection, week="2026-12-07")


class _Issue(SimpleNamespace):
    def edit(self, **fields: Any) -> None:
        self.__dict__.update(fields)

    def create_comment(self, body: str) -> None:
        self.comments.append(body)


class _Repo:
    default_branch = "main"
    owner = SimpleNamespace(login="valkey-io")

    def __init__(self, issues: list[_Issue], branches: dict[str, str] | None = None) -> None:
        self.issues = issues
        self.pulls: list[dict[str, Any]] = []
        self.branches = branches or {}

    def get_branch(self, name: str) -> SimpleNamespace:
        if name not in self.branches:
            raise GithubException(404, {"message": "Branch not found"}, None)
        return SimpleNamespace(commit=SimpleNamespace(sha=self.branches[name]))

    def get_pulls(self, state: str, head: str) -> list[dict[str, Any]]:
        return [pull for pull in self.pulls if f"valkey-io:{pull['head']}" == head]

    def get_issues(self, state: str = "open", creator: str = "", **_kwargs: Any) -> list[_Issue]:
        # An issue is the bot's unless it says who else opened it.
        return [
            issue for issue in self.issues if issue.state == state and getattr(issue, "opened_by", creator) == creator
        ]

    def get_issue(self, number: int) -> _Issue:
        return next(issue for issue in self.issues if issue.number == number)

    def create_pull(self, **fields: Any) -> SimpleNamespace:
        self.pulls.append(fields)
        return SimpleNamespace(html_url=f"https://github.com/valkey-io/valkey-ci-agent/pull/{200 + len(self.pulls)}")

    def create_issue(self, title: str, body: str, **_kwargs: Any) -> _Issue:
        issue = _Issue(number=100 + len(self.issues), title=title, body=body, state="open", _rawData={},
                       html_url=f"{_AGENT}/{100 + len(self.issues)}", comments=[])
        self.issues.append(issue)
        return issue


def _filed_issue(number: int, workflow_slug: str, key: str, *, state: str = "open") -> _Issue:
    return _Issue(number=number, title=key, state=state, _rawData={}, comments=[], html_url=f"{_AGENT}/{number}",
                  body=f"{key}\n<!-- valkey-ci-agent:learning:{workflow_slug}:{key} -->")


def test_a_week_files_its_new_points_and_adds_only_new_feedback_to_open_ones() -> None:
    open_with_news = _filed_issue(9, "ci-fixes", "stale-comments")
    open_without = _filed_issue(10, "ci-fixes", "flaky-waits")
    open_with_old_news = _filed_issue(12, "ci-fixes", "old-news")
    closed = _filed_issue(11, "release-notes", "closed-point", state="closed")
    repo = _Repo([open_with_news, open_without, open_with_old_news, closed])
    collection = Collection(**{**_COLLECTION.__dict__, "filed": (
        FiledPoint(CI_FIXES, "stale-comments", "Stale comments", open_with_news.html_url, open=True, cited=(_C,),
                   filed_at="2026-09-01T00:00:00Z"),
        FiledPoint(CI_FIXES, "flaky-waits", "Flaky waits", open_without.html_url, open=True, cited=(_E,)),
        # Filed after all of this week's feedback was written: what it does not cite is still not news to it.
        FiledPoint(CI_FIXES, "old-news", "Old news", open_with_old_news.html_url, open=True, cited=(),
                   filed_at="2026-10-01T00:00:00Z"),
        FiledPoint(RELEASE_NOTES, "closed-point", "Closed point", closed.html_url, open=False),
    )})
    reflection = Reflection(since=collection.since, collected_at=collection.collected_at, points=(
        _point("bug-fix-in-any-release", NEEDS_CODE, _A, _B),
        _point("one-more", NEEDS_DECISION, _A, _B, summary="Second new point"),
        _point("stale-comments", NEEDS_CODE, _C, _D, workflow=CI_FIXES),
        _point("flaky-waits", NEEDS_CODE, _E, workflow=CI_FIXES),
        _point("old-news", NEEDS_CODE, _C, _E, workflow=CI_FIXES),
        _point("closed-point", NEEDS_DECISION, _A),
        _point("a-preference", KEEP, _B),
        _point("factory-point", NEEDS_CODE, _D, workflow=SOFTWARE_FACTORY),
    ))

    # A point that needs code is filed only once the fix step tried a change for it and was refused.
    fixes = Fixes(attempts=(
        Attempt(RELEASE_NOTES, "bug-fix-in-any-release", "a" * 40, refused="the session made no change: not in code"),
    ))

    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", collection, reflection,
        week="2026-12-07", run_id="47179739608", earlier=collection.filed, fixes=fixes,
    )

    # Every new point that needs a decision, or whose change was refused, is filed; one the fix step did not
    # reach waits for it.
    new_point, one_more = repo.issues[4], repo.issues[5]
    assert filed["release-notes:bug-fix-in-any-release"] == ("created", new_point.html_url)
    assert filed["release-notes:one-more"] == ("created", one_more.html_url)
    assert filed["software-factory:factory-point"] == ("waiting", "")
    assert "<!-- valkey-ci-agent:learning:release-notes:bug-fix-in-any-release -->" in new_point.body
    assert "This needs a change to the bot's code" in new_point.body
    assert "This needs a decision from the maintainers" in one_more.body
    # An open point gets only the feedback it does not cite yet, and nothing when there is none.
    assert filed["ci-fixes:stale-comments"] == ("updated", open_with_news.html_url)
    assert open_with_news.comments == [
        f"This came up again in the week of 2026-12-07:\n\n- [valkey-search#1190]({_D}): review comment by madolson, "
        "2026-09-16",
    ]
    assert filed["ci-fixes:flaky-waits"] == ("unchanged", open_without.html_url) and open_without.comments == []
    assert filed["ci-fixes:old-news"] == ("unchanged", open_with_old_news.html_url) and open_with_old_news.comments == []
    # A point a maintainer closed is not filed again.
    assert filed["release-notes:closed-point"] == ("closed", closed.html_url)
    assert "release-notes:a-preference" not in filed
    # The report is the run's summary, not an issue: only the points were filed.
    assert len(repo.issues) == 6 and "" not in filed
    text = report.render_report(collection, reflection, week="2026-12-07", filed=filed, fixes=fixes)
    assert ("**needs code**, from 2 piece(s) of feedback on 2 item(s); no change was made for it: the session made no "
            f"change: not in code; filed as {new_point.html_url}.") in text

    # The same run again files and adds nothing twice.
    again = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", collection, reflection,
        week="2026-12-07", run_id="47179739608", earlier=collection.filed, fixes=fixes,
    )
    assert again["release-notes:one-more"][0] == "skipped-duplicate"
    assert again["ci-fixes:stale-comments"][0] == "skipped-duplicate"
    assert len(repo.issues) == 6 and len(open_with_news.comments) == 1


def test_an_issue_someone_else_opened_with_a_points_marker_is_not_taken_for_the_bots() -> None:
    """Anyone can open an issue here and copy a marker into it: the bot files its own, and leaves that one alone."""
    copied = _filed_issue(9, "release-notes", "bug-fix-in-any-release")
    copied.opened_by = "someone-else"
    repo = _Repo([copied])
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at, points=(
        _point("bug-fix-in-any-release", NEEDS_DECISION, _A, _B),
    ))

    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="47179739608", earlier=(),
    )

    assert filed["release-notes:bug-fix-in-any-release"] == ("created", repo.issues[1].html_url)
    assert copied.title == "bug-fix-in-any-release" and copied.comments == []


def test_no_more_new_issues_are_filed_in_a_run_than_the_repository_variable_says(tmp_path, monkeypatch) -> None:
    """The best supported first; a point filed before is not counted, and the rest wait for a later week."""
    before = _filed_issue(9, "ci-fixes", "stale-comments")
    repo = _Repo([before])
    collection = Collection(**{**_COLLECTION.__dict__, "filed": (
        FiledPoint(CI_FIXES, "stale-comments", "Stale comments", before.html_url, open=True, cited=(_C,),
                   filed_at="2026-09-01T00:00:00Z"),
    )})
    reflection = Reflection(since=collection.since, collected_at=collection.collected_at, points=(
        _point("least", NEEDS_DECISION, _A),
        _point("stale-comments", NEEDS_DECISION, _C, _D, _E, workflow=CI_FIXES),
        _point("most", NEEDS_DECISION, _A, _B),
    ))

    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", collection, reflection,
        week="2026-12-07", run_id="47179739608", earlier=collection.filed, max_new=1,
    )

    assert filed["release-notes:most"] == ("created", repo.issues[1].html_url)
    assert filed["ci-fixes:stale-comments"] == ("updated", before.html_url) and len(before.comments) == 1
    assert filed["release-notes:least"] == ("later", "") and len(repo.issues) == 2
    text = report.render_report(collection, reflection, week="2026-12-07", filed=filed)
    assert "waits for a later week: this week's new issues are filed." in text
    # The run is given the one number for everything the bot starts on its own: five when the variable is unset.
    given: list[int] = []
    save(tmp_path / "collection.json", collection)
    save(tmp_path / "reflection.json", reflection)
    monkeypatch.setenv("AGENT_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "valkey-io/valkey-ci-agent")
    monkeypatch.setattr(report, "Github", lambda **_kwargs: SimpleNamespace(get_repo=lambda _name: repo))
    monkeypatch.setattr(report, "filed_points", lambda *_args: ((), None))
    monkeypatch.setattr(report, "publish", lambda *_args, **kwargs: given.append(kwargs["max_new"]) or {})
    arguments = ["--collection", str(tmp_path / "collection.json"), "--reflection", str(tmp_path / "reflection.json"),
                 "--out", str(tmp_path / "filed.json"), "--publish"]
    monkeypatch.delenv("AGENT_FIX_MAX_PER_DAY", raising=False)
    report.main(arguments)
    monkeypatch.setenv("AGENT_FIX_MAX_PER_DAY", "2")
    report.main(arguments)
    assert given == [5, 2]


def test_a_report_longer_than_github_takes_is_cut_and_says_where_the_rest_is() -> None:
    body = report._capped("line\n" * 20_000, "<!-- marker -->")

    assert len(body) < 65_536
    assert body.endswith("line\n\nThe rest is in the run's summary.\n\n<!-- marker -->")


def test_the_report_is_kept_in_the_run_when_filing_fails(tmp_path, monkeypatch) -> None:
    save(tmp_path / "collection.json", _COLLECTION)
    save(tmp_path / "reflection.json", Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at,
                                                  points=(_point("x-point", NEEDS_CODE, _A, _B),)))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("AGENT_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "valkey-io/valkey-ci-agent")

    def failing(*_args: Any, **_kwargs: Any) -> dict[str, tuple[str, str]]:
        raise RuntimeError("GitHub is down")

    monkeypatch.setattr(report, "filed_points", lambda *_args: ((), None))
    monkeypatch.setattr(report, "publish", failing)

    with pytest.raises(RuntimeError, match="GitHub is down"):
        report.main(["--collection", str(tmp_path / "collection.json"), "--reflection",
                     str(tmp_path / "reflection.json"), "--out", str(tmp_path / "filed.json"), "--publish"])

    assert "### X point" in summary.read_text(encoding="utf-8")
    assert (tmp_path / "filed.json").read_text(encoding="utf-8") == "{}\n"


def test_a_published_week_files_its_points_and_no_issue_for_the_report(tmp_path, monkeypatch) -> None:
    """The run's summary is the report: an issue of it would say what the points' own say, and never be closed."""
    save(tmp_path / "collection.json", _COLLECTION)
    save(tmp_path / "reflection.json", Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at,
                                                  points=(_point("a-change", NEEDS_CODE, _A, _B),
                                                          _point("a-decision", NEEDS_DECISION, _A, _B))))
    save(tmp_path / "fixes.json", Fixes(attempts=(
        Attempt(RELEASE_NOTES, "a-change", "a" * 40, patch="diff", title="A change", summary="Changed."),
    )))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("AGENT_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "valkey-io/valkey-ci-agent")
    repo = _Repo([])
    monkeypatch.setattr(report, "Github", lambda **_kwargs: SimpleNamespace(get_repo=lambda _name: repo))
    monkeypatch.setattr(report, "filed_points", lambda *_args: ((), None))
    monkeypatch.setattr(report, "_push", lambda _repo, changes, _token, *, onto: (
        {report.fingerprint(tried): "f" * 40 for tried in changes}, "a" * 40))

    assert report.main(["--collection", str(tmp_path / "collection.json"), "--reflection",
                        str(tmp_path / "reflection.json"), "--fixes", str(tmp_path / "fixes.json"),
                        "--fix-result", "success", "--out", str(tmp_path / "filed.json"), "--publish"]) == 0

    # The change opens the review's draft pull request and the decision an issue; nothing else is filed.
    assert [pull["title"] for pull in repo.pulls] == [report.PULL_TITLE]
    assert [issue.title for issue in repo.issues] == ["A decision"]
    assert "learning:report:" not in repo.issues[0].body
    text = summary.read_text(encoding="utf-8")
    assert "### A change" in text and "proposed in https://github.com/valkey-io/valkey-ci-agent/pull/201." in text
    assert "### A decision" in text and f"filed as {repo.issues[0].html_url}." in text
    assert set(json.loads((tmp_path / "filed.json").read_text(encoding="utf-8"))) == {
        "release-notes:a-change", "release-notes:a-decision",
    }


def test_a_dry_run_files_nothing(tmp_path, monkeypatch) -> None:
    save(tmp_path / "collection.json", _COLLECTION)
    save(tmp_path / "reflection.json", Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at,
                                                  points=(_point("x-point", NEEDS_CODE, _A, _B, workflow=TEST_FAILURES),)))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(report, "publish", lambda *_args, **_kwargs: pytest.fail("a dry run files nothing"))

    assert report.main(["--collection", str(tmp_path / "collection.json"), "--reflection",
                        str(tmp_path / "reflection.json"), "--out", str(tmp_path / "filed.json")]) == 0


def test_a_reflection_that_saved_nothing_is_reported_as_a_failure_of_every_workflow(tmp_path, monkeypatch, capsys) -> None:
    save(tmp_path / "collection.json", _COLLECTION)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert report.main(["--collection", str(tmp_path / "collection.json"), "--reflection",
                        str(tmp_path / "reflection.json"), "--out", str(tmp_path / "filed.json")]) == 0

    assert "- The reflection failed for every workflow: the reflection saved no answer." in capsys.readouterr().out


def test_a_reflection_that_ran_out_of_time_says_which_workflows_it_never_reached() -> None:
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at,
                            points=(_point("x-point", NEEDS_CODE, _A, _B, summary="See GH-12 and gh-3."),),
                            reached=(RELEASE_NOTES,))

    text = report.render_report(_COLLECTION, reflection, week="2026-12-07")

    assert "- The reflection stopped before the CI fixes." in text
    assert "stopped before the release notes" not in text and "stopped before the backports" not in text
    # GitHub links GH-12 to this repository's issue 12 as it does #12.
    assert "See GH-⁠12 and gh-⁠3." in text


_PULL = f"{_PR_AGENT}/20"
_MARK = "<!-- valkey-ci-agent:learning"


def _pull_issue(*sections: tuple[str, str, str], number: int = 20, state: str = "open") -> _Issue:
    """The review's pull request as GitHub lists it, with a section for each (workflow slug, key, week)."""
    body = "The changes.\n\n" + "\n\n".join(
        f"### {key.replace('-', ' ').capitalize()}\n{_MARK}:{workflow}:{key} -->\nAdded in the week of {week} by "
        f"commit {'e' * 40}, for the {workflow}.\n\nThe feedback behind it:\n\n- [valkey#5437]({_C}): review comment"
        for workflow, key, week in sections
    ) + f"\n\n{_MARK}:pull-request -->"
    return _Issue(number=number, title=report.PULL_TITLE, state=state, _rawData={"pull_request": {}}, comments=[],
                  html_url=f"{_PR_AGENT}/{number}", body=body)


_HEAD = "c" * 40


def _pushing(monkeypatch, *, conflicts: tuple[str, ...] = ()) -> list[tuple[list[str], bool]]:
    """A fake push: the changes it was given and whether onto the open pull request; ``conflicts`` do not apply."""
    pushed: list[tuple[list[str], bool]] = []

    def push(agent_repo: str, changes: list[Attempt], token: str, *, onto: bool) -> tuple[dict[str, str], str]:
        assert (agent_repo, token) == ("valkey-io/valkey-ci-agent", "t")
        pushed.append(([tried.key for tried in changes], onto))
        return {report.fingerprint(tried): f"{index:040x}" for index, tried in enumerate(changes, 1)
                if tried.key not in conflicts}, _HEAD

    monkeypatch.setattr(report, "_push", push)
    return pushed


def test_the_weeks_changes_go_on_the_open_pull_request_which_says_what_the_week_brought(monkeypatch) -> None:
    base = "b" * 40
    pull_issue = _pull_issue(("ci-fixes", "open-change", "2026-09-01"), ("ci-fixes", "quiet", "2026-09-01"),
                             ("ci-fixes", "stale", "2026-09-01"), ("ci-fixes", "done-already", "2026-09-01"))
    repo = _Repo([pull_issue])
    pull = LearningPull(number=20, url=_PULL, open=True, head=base)
    earlier = tuple(
        FiledPoint(CI_FIXES, key, key, _PULL, open=True, cited=(_C,), number=20, pull_request=True, head=base,
                   filed_at="2026-09-01", commit="e" * 40)
        for key in ("open-change", "quiet", "stale", "done-already")
    )
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at, points=(
        _point("new-change", NEEDS_CODE, _A, _B),
        _point("turned-down", NEEDS_CODE, _A, _B, summary="Turned down."),
        _point("open-change", NEEDS_CODE, _C, _E, workflow=CI_FIXES),
        _point("quiet", NEEDS_CODE, _C, workflow=CI_FIXES),
        # Answered "needs decision" this week: the fix step does not try it, and its news goes on the pull request.
        _point("stale", NEEDS_DECISION, _C, _D, workflow=CI_FIXES),
        _point("a-line", PROPOSE, _A, _B),
        _point("conflicts", PROPOSE, _A, _B),
        _point("crashed", NEEDS_CODE, _A, _B),
        # In the pull request, back with new feedback: tried again on the pull request's head, which has it.
        _point("done-already", PROPOSE, _C, _E, workflow=CI_FIXES),
    ))
    # In the order the fix step made them: each on top of the ones before it.
    fixes = Fixes(attempts=(
        Attempt(RELEASE_NOTES, "conflicts", base, patch="diff-0", title="Conflicts", summary="Conflicts."),
        Attempt(RELEASE_NOTES, "new-change", base, patch="diff-1", title="Call a fix a bug fix in every release",
                summary="Committers asked for it twice.", tests=("tests/test_x.py",), review="Small and tested."),
        Attempt(RELEASE_NOTES, "turned-down", base, refused="the review turned it down: Too broad.\n\nDetails."),
        Attempt(CI_FIXES, "open-change", base, patch="diff-2", title="Wait less", summary="It waits for less."),
        Attempt(RELEASE_NOTES, "a-line", base, refused="the session made no change: already there"),
        Attempt(RELEASE_NOTES, "crashed", base, failed="the session exited 1: throttled"),
        Attempt(CI_FIXES, "done-already", base, refused="the session made no change: the head has it"),
    ))
    pushed = _pushing(monkeypatch, conflicts=("conflicts",))

    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="47179739608", earlier=earlier, pull=pull, fixes=fixes, token="t",
    )

    # One push, onto the open pull request, of the changes in the order they were made.
    assert pushed == [(["conflicts", "new-change", "open-change"], True)]
    assert filed["release-notes:new-change"] == ("opened", _PULL)
    assert filed["ci-fixes:open-change"] == ("pushed", _PULL)
    # A change that no longer applies is made again next week; a refused one is an issue, a broken one nothing.
    assert filed["release-notes:conflicts"] == ("not pushed: conflicts", f"{_PULL} at {_HEAD}")
    turned_down = repo.issues[1]
    assert filed["release-notes:turned-down"] == ("created", turned_down.html_url)
    assert "release-notes:a-line" not in filed and "release-notes:crashed" not in filed
    # A point in the pull request with news and no change is said on it; one with nothing new is left alone.
    assert filed["ci-fixes:stale"] == ("updated", _PULL) and filed["ci-fixes:quiet"] == ("unchanged", _PULL)
    # One the fix step tried again on the pull request's head and left as it was stands by its commit there.
    assert filed["ci-fixes:done-already"] == ("already in", f"{_PULL}/commits/{'e' * 40}")
    assert len(repo.issues) == 2 and repo.pulls == []
    # The body gains a section for the new point, marked and dated, before its own marker; the rest stays.
    body = pull_issue.body
    assert body.startswith("The changes.\n\n### Open change\n") and body.endswith(f"\n\n{_MARK}:pull-request -->")
    assert body.count(f"{_MARK}:ci-fixes:open-change -->") == 1
    # A section is headed by the point's title, as the collection reads it back.
    section = body.split("### New change\n", 1)[1].split(f"\n\n{_MARK}:pull-request", 1)[0]
    assert section.startswith(f"{_MARK}:release-notes:new-change -->\nAdded in the week of 2026-12-07 by commit "
                              f"{2:040x}, for the release notes: Committers asked for it twice.\n")
    assert f"- [valkey#4717]({_A}): review comment by madolson, 2026-09-16" in section
    assert ("`tests/test_x.py` fail without the change to `scripts/` and pass with it, ruff and mypy pass, and a "
            "second Claude session reviewed the change: Small and tested.") in section
    # One comment for the week: the point added, the one changed again with its news, the one with news only.
    assert pull_issue.comments == [
        "The week of 2026-12-07:\n\n"
        f"### New change\n\nAdded by commit {2:040x}: Committers asked for it twice.\n\n"
        f"- [valkey#4717]({_A}): review comment by madolson, 2026-09-16\n"
        f"- [valkey#5278]({_B}): review comment by madolson, 2026-09-16\n\n"
        "### Open change\n\nThis came up again in the week of 2026-12-07:\n\n"
        f"- [valkey#5440]({_E}): review comment by madolson, 2026-09-16\n\n"
        f"A new commit, {3:040x}, changes it for that: It waits for less.\n\n"
        "### Done already\n\nThis came up again in the week of 2026-12-07:\n\n"
        f"- [valkey#5440]({_E}): review comment by madolson, 2026-09-16\n\n"
        "### Stale\n\nThis came up again in the week of 2026-12-07:\n\n"
        f"- [valkey-search#1190]({_D}): review comment by madolson, 2026-09-16",
    ]
    text = report.render_report(_COLLECTION, reflection, week="2026-12-07", filed=filed, fixes=fixes)
    assert f"a change for it passed its checks and review; proposed in {_PULL}." in text
    assert f"a change for it passed its checks and review; added to {_PULL} as a new commit." in text
    assert "no change was made for it: the review turned it down: Too broad.; filed as" in text
    assert (f"already in the open pull request's commit {_PULL}/commits/{'e' * 40}; tried again on its head for the "
            "new feedback, the session made no change: the head has it; the new feedback is said on it.") in text
    assert "no change was made for it: the session made no change: the head has it" not in text
    # The commit it was made on and the one it was applied to are named: a change left out is not one never made.
    assert (f"the change, made on {base}, no longer applies to {_PULL} at {_HEAD}, and is made again next week on "
            "its new head.") in text


def test_a_new_pull_request_is_opened_when_none_is_open_and_a_closed_point_is_not_filed_again(monkeypatch) -> None:
    base = "a" * 40
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at, points=(
        _point("new-change", NEEDS_CODE, _A, _B), _point("merged-change", NEEDS_CODE, _C, _E, workflow=CI_FIXES),
    ))
    fixes = Fixes(attempts=(
        Attempt(RELEASE_NOTES, "new-change", base, patch="diff-1", title="Call a fix a bug fix", summary="Twice."),
    ))
    pushed = _pushing(monkeypatch)

    # Never opened: the first change opens it.
    repo = _Repo([])
    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="1", earlier=(), pull=None, fixes=fixes, token="t",
    )
    assert pushed == [(["new-change"], False)]
    pull = repo.pulls[0]
    assert filed == {"release-notes:new-change": ("opened", f"{_PR_AGENT}/201"),
                     "ci-fixes:merged-change": ("waiting", "")}
    assert (pull["title"], pull["head"], pull["base"], pull["draft"]) == (
        report.PULL_TITLE, "agent/learning/weekly", "main", True,
    )
    assert pull["body"].startswith("The changes the weekly review of committers' feedback proposes")
    assert (f"### New change\n{_MARK}:release-notes:new-change -->\nAdded in the week of 2026-12-07 by "
            f"commit {1:040x}, for the release notes: Twice.") in pull["body"]
    assert pull["body"].endswith(f"\n\n{_MARK}:pull-request -->") and repo.issues == []

    # The last one merged: its points are closed and not filed again, and the next change opens a new one.
    merged = _pull_issue(("ci-fixes", "merged-change", "2026-09-01"), number=19, state="closed")
    repo = _Repo([merged])
    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="2",
        earlier=(FiledPoint(CI_FIXES, "merged-change", "Merged", f"{_PR_AGENT}/19", open=False, number=19,
                            pull_request=True),),
        pull=LearningPull(number=19, url=f"{_PR_AGENT}/19", open=False), fixes=fixes, token="t",
    )
    assert pushed[1:] == [(["new-change"], False)]
    assert filed == {"release-notes:new-change": ("opened", f"{_PR_AGENT}/201"),
                     "ci-fixes:merged-change": ("closed", f"{_PR_AGENT}/19")}
    assert len(repo.pulls) == 1 and merged.comments == [] and merged.body.count(_MARK) == 2

    # A push that fails leaves the points to next week, and opens nothing.
    def failing(*_args: Any, **_kwargs: Any) -> tuple[dict[str, str], str]:
        raise subprocess.CalledProcessError(1, ["git", "push"], stderr="rejected")

    monkeypatch.setattr(report, "_push", failing)
    repo = _Repo([])
    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="3", earlier=(), pull=None, fixes=fixes, token="t",
    )
    assert filed["release-notes:new-change"] == ("not pushed", "") and repo.pulls == []


def test_a_point_the_fix_step_did_not_reach_waits_and_is_not_filed_as_an_issue() -> None:
    """Filed as an issue, a point that needs code would never be tried: the fix step leaves issues to maintainers."""
    open_pr = _filed_issue(20, "ci-fixes", "open-change")
    repo = _Repo([open_pr])
    earlier = (
        FiledPoint(CI_FIXES, "open-change", "Open change", f"{_PR_AGENT}/20", open=True, cited=(_C,), number=20,
                   pull_request=True, head="b" * 40),
    )
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at, points=(
        _point("first", NEEDS_CODE, _A, _B),
        _point("second", NEEDS_CODE, _A, _B),
        _point("a-line", PROPOSE, _A, _B),
        _point("a-decision", NEEDS_DECISION, _A, _B),
        _point("open-change", NEEDS_CODE, _C, _E, workflow=CI_FIXES),
    ))
    # The fix step died after one point: it tried the first and was refused, and never reached the rest.
    fixes = Fixes(attempts=(Attempt(RELEASE_NOTES, "first", "a" * 40, refused="the review turned it down: No."),))

    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="1", earlier=earlier, pull=LearningPull(number=20, url=f"{_PR_AGENT}/20", open=True,
                                                                             head="b" * 40), fixes=fixes,
    )

    # Only the refused point and the decision are issues; the points the fix step did not reach wait, including the
    # open pull request's, whose new feedback is kept for the commit that answers it.
    assert filed["release-notes:first"][0] == "created" and filed["release-notes:a-decision"][0] == "created"
    assert filed["release-notes:second"] == ("waiting", "") and filed["release-notes:a-line"] == ("waiting", "")
    assert filed["ci-fixes:open-change"] == ("waiting", "") and open_pr.comments == []
    assert len(repo.issues) == 3
    text = report.render_report(_COLLECTION, reflection, week="2026-12-07", filed=filed, fixes=fixes, fix_result="success")
    assert "**needs code**, from 2 piece(s) of feedback on 2 item(s); waits for the fix step to try it, next week." in text

    # A fix step that failed before saving anything files no issue for a point that needs code.
    repo = _Repo([])
    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="2", earlier=(), fixes=None,
    )
    assert [issue.title for issue in repo.issues] == ["A decision"]
    assert filed["release-notes:first"] == ("waiting", "") and filed["release-notes:second"] == ("waiting", "")
    text = report.render_report(_COLLECTION, reflection, week="2026-12-07", filed=filed, fix_result="failure")
    assert "- The fix step ended in failure: a point it did not reach waits for next week." in text


def test_a_dry_run_reports_what_the_fix_step_made_of_each_point() -> None:
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at, points=(
        _point("ready", NEEDS_CODE, _A, _B), _point("broke", PROPOSE, _A, _B),
    ))
    fixes = Fixes(attempts=(
        Attempt(RELEASE_NOTES, "ready", "a" * 40, patch="diff"),
        Attempt(RELEASE_NOTES, "broke", "a" * 40, failed="OSError: no space left on device"),
    ))

    text = report.render_report(_COLLECTION, reflection, week="2026-12-07", fixes=fixes)

    assert "from 2 piece(s) of feedback on 2 item(s); a change for it passed its checks and review." in text
    assert "; the attempt at a change for it failed, and is made again next week." in text


def test_the_weeks_changes_are_committed_in_order_on_the_branch_and_pushed_once_more_when_someone_pushed_meanwhile(
    tmp_path: Path, monkeypatch,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "user.email", "t@example.com")
    git(origin, "config", "user.name", "t")
    base = commit(origin, "scripts/thing.py", "x = 1\n", "thing")
    # The default branch moved on in the same line since the fix step made its changes on ``base``.
    moved = commit(origin, "scripts/thing.py", "x = 0\n", "moved on")
    git(origin, "config", "receive.denyCurrentBranch", "ignore")
    monkeypatch.setattr(report, "github_https_url", lambda _repo: str(origin))
    branch = "refs/heads/agent/learning/weekly"

    def change(key: str, before: str, after: str, path: str = "scripts/thing.py", made_on: str = base) -> Attempt:
        patch = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{before}\n+{after}\n"
        return Attempt(CI_FIXES, key, made_on, patch=patch, title=f"Make {key}", summary=f"Committers asked for {key}.")

    # No pull request open: the branch is made from the commit the changes were made on, not the default branch's
    # head, one commit for each change, in order, each on top of the one before; a change that does not apply is
    # left out.
    committed, head = report._push("valkey-io/valkey-ci-agent", [
        change("x-is-2", "x = 1", "x = 2"), change("x-is-3", "x = 2", "x = 3"), change("stale", "x = 1", "x = 9"),
    ], "", onto=False)

    assert list(committed) == ["ci-fixes:x-is-2", "ci-fixes:x-is-3"] and head == base
    head = git(origin, "rev-parse", branch)
    assert head == committed["ci-fixes:x-is-3"] and git(origin, "rev-parse", f"{head}^") == committed["ci-fixes:x-is-2"]
    assert git(origin, "rev-parse", f"{head}^^") == base and git(origin, "rev-parse", "main") == moved
    message = git(origin, "log", "-1", "--format=%an <%ae>%n%B", head)
    assert message.startswith("valkeyrie-ops[bot]")
    # The trailer that names the point, and the model's in the same block. No sign-off: a committer signs it.
    assert f"Make x-is-3\n\nCommitters asked for x-is-3.\n\nLearning-Point: ci-fixes:x-is-3\n{assisted_by()}" in message
    assert "Signed-off-by" not in message
    assert git(origin, "show", f"{head}:scripts/thing.py") == "x = 3"

    # The pull request is open: the next week's change goes on top of the branch as it is, with a plain push.
    committed, applied_to = report._push("valkey-io/valkey-ci-agent", [change("x-is-4", "x = 3", "x = 4")], "",
                                         onto=True)
    assert git(origin, "rev-parse", branch) == committed["ci-fixes:x-is-4"] and applied_to == head
    assert git(origin, "rev-parse", f"{committed['ci-fixes:x-is-4']}^") == head

    # Someone pushed to it between the fetch and the push: the push is refused, and made again on the new head.
    real_run_git, pushes = report.run_git, 0

    def run_git(repo_dir: str | None, *args: str, **kwargs: Any) -> Any:
        nonlocal pushes
        if args and args[0] == "push":
            pushes += 1
            if pushes == 1:
                git(origin, "checkout", "-q", "agent/learning/weekly")
                commit(origin, "docs/note.md", "theirs\n", "someone's commit")
                git(origin, "checkout", "-q", "main")
        return real_run_git(repo_dir, *args, **kwargs)

    monkeypatch.setattr(report, "run_git", run_git)
    committed, applied_to = report._push("valkey-io/valkey-ci-agent", [change("x-is-5", "x = 4", "x = 5")], "",
                                         onto=True)
    monkeypatch.setattr(report, "run_git", real_run_git)
    assert pushes == 2 and git(origin, "rev-parse", branch) == committed["ci-fixes:x-is-5"]
    assert git(origin, "log", "--format=%s", "-3", branch) == "Make x-is-5\nsomeone's commit\nMake x-is-4"
    assert git(origin, "show", f"{branch}:docs/note.md") == "theirs"
    # The commit the changes were applied to is the new head, someone's commit.
    assert applied_to == git(origin, "rev-parse", f"{branch}^")

    # The pull request was merged or closed: the branch is made anew from the commit the change was made on,
    # replacing what it held.
    committed, _ = report._push("valkey-io/valkey-ci-agent", [change("x-is-6", "x = 1", "x = 6")], "", onto=False)
    assert git(origin, "rev-parse", f"{committed['ci-fixes:x-is-6']}^") == base
    assert git(origin, "rev-parse", branch) == committed["ci-fixes:x-is-6"]

    # Nothing goes in outside what the bot may change, nor in the review's own gates, nor a deleted test, whatever
    # the fix step let through: such a change is left out, and the rest go.
    test_base = commit(origin, "tests/test_thing.py", "def test_x():\n    assert True\n", "a test")
    workflow = Attempt(CI_FIXES, "ci", test_base, title="t", summary="s",
                       patch="--- /dev/null\n+++ b/.github/workflows/x.yml\n@@ -0,0 +1 @@\n+on: push\n")
    gate = Attempt(CI_FIXES, "gate", test_base, title="t", summary="s",
                   patch="--- /dev/null\n+++ b/scripts/learning/models.py\n@@ -0,0 +1 @@\n+CHANGEABLE = ()\n")
    gone = Attempt(CI_FIXES, "gone", test_base, title="t", summary="s",
                   patch="--- a/tests/test_thing.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def test_x():\n-    assert True\n")
    committed, _ = report._push("valkey-io/valkey-ci-agent",
                                [workflow, gate, gone, change("x-is-7", "x = 0", "x = 7", made_on=test_base)], "",
                                onto=False)
    assert list(committed) == ["ci-fixes:x-is-7"]
    assert git(origin, "ls-tree", "--name-only", branch, ".github/", "scripts/learning/") == ""
    assert git(origin, "show", f"{branch}:tests/test_thing.py") == "def test_x():\n    assert True"
    assert report._push("valkey-io/valkey-ci-agent", [workflow], "", onto=False) == ({}, test_base)


def test_what_a_session_wrote_cannot_plant_a_marker_mention_anyone_or_link_an_issue_here() -> None:
    quiet = report._quiet("See <!-- valkey-ci-agent:learning:ci-fixes:other --> and &#64;madolson, fixes #12.")
    message = report._commit_message(Attempt(CI_FIXES, "k", "a" * 40, title="Follow #12", summary="As @madolson said"))

    assert "<!--" not in quiet and "&#64;" not in quiet and "#12" not in quiet
    assert "#12" not in message and "@madolson" not in message
