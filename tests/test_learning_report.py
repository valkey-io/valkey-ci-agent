from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from scripts.agent_fix.state import save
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
    Collection,
    Feedback,
    FiledPoint,
    Item,
    Point,
    Reflection,
)

_PR = "https://github.com/valkey-io/valkey/pull"
_AGENT = "https://github.com/valkey-io/valkey-ci-agent/issues"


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
        ),
        no_point=(), unaccounted=(f"{_PR}/1#x",), failed=("backports: could not be read (exit 1)",),
    )

    text = report.render_report(_COLLECTION, reflection, week="2026-12-07")

    assert "from 2026-09-11 to 2026-12-07: 5 comments, reviews and commits on 5 pull requests and issues" in text
    assert "| release notes | 2 | 2 | 1 | 0 | 0 | 1 |" in text and "| CI fixes | 3 | 3 | 1 | 1 | 0 | 0 |" in text
    assert "## Release notes\n\n### Bug fix in any release\n\n**propose**, from 2 piece(s) of feedback on 2 item(s)." in text
    assert f"- [valkey#4717]({_A}): review comment by madolson, 2026-09-16" in text
    assert f"- against: [valkey-search#1190]({_D}): review comment by madolson, 2026-09-16" in text
    assert "What would avoid it: Change for stale-comments (`scripts/x.py`)" in text
    assert "- The reflection failed for backports: could not be read (exit 1)." in text
    assert "- 1 piece(s) of feedback were not placed in a point." in text
    assert "3 item(s) of workflows this does not cover were left out." in text
    # What the session wrote mentions nobody and links no number to this repository; a full reference stays.
    assert "@⁠madolson asked for it on #⁠5437, and valkey-io/valkey#5440 too." in text
    assert "@madolson" not in text and " #5437" not in text


class _Issue(SimpleNamespace):
    def edit(self, **fields: Any) -> None:
        self.__dict__.update(fields)

    def create_comment(self, body: str) -> None:
        self.comments.append(body)


class _Repo:
    def __init__(self, issues: list[_Issue]) -> None:
        self.issues = issues

    def get_issues(self, state: str = "open", **_kwargs: Any) -> list[_Issue]:
        return [issue for issue in self.issues if issue.state == state]

    def get_issue(self, number: int) -> _Issue:
        return next(issue for issue in self.issues if issue.number == number)

    def create_issue(self, title: str, body: str, **_kwargs: Any) -> _Issue:
        issue = _Issue(number=100 + len(self.issues), title=title, body=body, state="open", _rawData={},
                       html_url=f"{_AGENT}/{100 + len(self.issues)}", comments=[])
        self.issues.append(issue)
        return issue


def _filed_issue(number: int, workflow_slug: str, key: str, *, state: str = "open") -> _Issue:
    return _Issue(number=number, title=key, state=state, _rawData={}, comments=[], html_url=f"{_AGENT}/{number}",
                  body=f"{key}\n<!-- valkey-ci-agent:learning:{workflow_slug}:{key} -->")


def test_a_week_files_new_points_up_to_its_limit_and_adds_only_new_feedback_to_open_ones() -> None:
    open_with_news = _filed_issue(9, "ci-fixes", "stale-comments")
    open_without = _filed_issue(10, "ci-fixes", "flaky-waits")
    closed = _filed_issue(11, "release-notes", "closed-point", state="closed")
    repo = _Repo([open_with_news, open_without, closed])
    collection = Collection(**{**_COLLECTION.__dict__, "filed": (
        FiledPoint(CI_FIXES, "stale-comments", "Stale comments", open_with_news.html_url, open=True, cited=(_C,)),
        FiledPoint(CI_FIXES, "flaky-waits", "Flaky waits", open_without.html_url, open=True, cited=(_E,)),
        FiledPoint(RELEASE_NOTES, "closed-point", "Closed point", closed.html_url, open=False),
    )})
    reflection = Reflection(since=collection.since, collected_at=collection.collected_at, points=(
        _point("bug-fix-in-any-release", NEEDS_CODE, _A, _B),
        _point("one-more", NEEDS_DECISION, _A, _B, summary="Second new point"),
        _point("stale-comments", NEEDS_CODE, _C, _D, workflow=CI_FIXES),
        _point("flaky-waits", NEEDS_CODE, _E, workflow=CI_FIXES),
        _point("closed-point", NEEDS_DECISION, _A),
        _point("a-preference", KEEP, _B),
        _point("factory-point", NEEDS_CODE, _D, workflow=SOFTWARE_FACTORY),
    ))

    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", collection, reflection,
        week="2026-12-07", run_id="47179739608", max_new=1,
    )

    # The best supported new point is filed, and the others wait for a later week.
    new_point = repo.issues[3]
    assert filed["release-notes:bug-fix-in-any-release"] == ("created", new_point.html_url)
    assert filed["release-notes:one-more"] == ("waiting", "") and filed["software-factory:factory-point"][0] == "waiting"
    assert "<!-- valkey-ci-agent:learning:release-notes:bug-fix-in-any-release -->" in new_point.body
    assert "This needs a change to the bot's code" in new_point.body
    # An open point gets only the feedback it does not cite yet, and nothing when there is none.
    assert filed["ci-fixes:stale-comments"] == ("updated", open_with_news.html_url)
    assert open_with_news.comments == [
        f"This came up again in the week of 2026-12-07:\n\n- [valkey-search#1190]({_D}): review comment by madolson, "
        "2026-09-16",
    ]
    assert filed["ci-fixes:flaky-waits"] == ("unchanged", open_without.html_url) and open_without.comments == []
    # A point a maintainer closed is not filed again.
    assert filed["release-notes:closed-point"] == ("closed", closed.html_url)
    assert "release-notes:a-preference" not in filed
    weekly = repo.issues[4]
    assert filed[""] == ("created", weekly.html_url) and len(repo.issues) == 5
    assert weekly.title == "Learning from review: the week of 2026-12-07"
    assert f"**needs code**, from 2 piece(s) of feedback on 2 item(s); filed as {new_point.html_url}." in weekly.body
    assert "<!-- valkey-ci-agent:learning:report:2026-12-07 -->" in weekly.body

    # The same run again files and adds nothing twice.
    again = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", collection, reflection,
        week="2026-12-07", run_id="47179739608", max_new=1,
    )
    assert again["release-notes:one-more"] == ("waiting", "")
    assert again["ci-fixes:stale-comments"][0] == "skipped-duplicate" and again[""][0] == "skipped-duplicate"
    assert len(repo.issues) == 5 and len(open_with_news.comments) == 1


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

    monkeypatch.setattr(report, "publish", failing)

    with pytest.raises(RuntimeError, match="GitHub is down"):
        report.main(["--collection", str(tmp_path / "collection.json"), "--reflection",
                     str(tmp_path / "reflection.json"), "--out", str(tmp_path / "filed.json"), "--publish"])

    assert "### X point" in summary.read_text(encoding="utf-8")
    assert (tmp_path / "filed.json").read_text(encoding="utf-8") == "{}\n"


def test_a_dry_run_files_nothing(tmp_path, monkeypatch) -> None:
    save(tmp_path / "collection.json", _COLLECTION)
    save(tmp_path / "reflection.json", Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at,
                                                  points=(_point("x-point", NEEDS_CODE, _A, _B, workflow=TEST_FAILURES),)))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(report, "publish", lambda *_args, **_kwargs: pytest.fail("a dry run files nothing"))

    assert report.main(["--collection", str(tmp_path / "collection.json"), "--reflection",
                        str(tmp_path / "reflection.json"), "--out", str(tmp_path / "filed.json")]) == 0


def test_a_reflection_that_ran_out_of_time_says_which_workflows_it_never_reached() -> None:
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at,
                            points=(_point("x-point", NEEDS_CODE, _A, _B, summary="See GH-12 and gh-3."),),
                            reached=(RELEASE_NOTES,))

    text = report.render_report(_COLLECTION, reflection, week="2026-12-07")

    assert "- The reflection stopped before the CI fixes." in text
    assert "stopped before the release notes" not in text and "stopped before the backports" not in text
    # GitHub links GH-12 to this repository's issue 12 as it does #12.
    assert "See GH-⁠12 and gh-⁠3." in text
