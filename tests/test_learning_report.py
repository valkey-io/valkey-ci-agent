from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from github import GithubException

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
    Attempt,
    Collection,
    Feedback,
    FiledPoint,
    Fixes,
    Item,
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
    assert "@\u200bmadolson asked for it on #⁠5437, and valkey-io/valkey#5440 too." in text
    assert "@madolson" not in text and " #5437" not in text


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

    def get_issues(self, state: str = "open", **_kwargs: Any) -> list[_Issue]:
        return [issue for issue in self.issues if issue.state == state]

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
        week="2026-12-07", run_id="47179739608", max_new=1, earlier=collection.filed,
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
        week="2026-12-07", run_id="47179739608", max_new=1, earlier=collection.filed,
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

    monkeypatch.setattr(report, "filed_points", lambda *_args: ())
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


def test_a_change_is_proposed_as_a_draft_pull_request_and_added_to_one_that_is_open(monkeypatch) -> None:
    base, head = "a" * 40, "b" * 40
    open_pr = _filed_issue(20, "ci-fixes", "open-change")
    moved_pr = _filed_issue(21, "ci-fixes", "moved-change")
    # An earlier run pushed this branch, then failed to open its pull request.
    repo = _Repo([open_pr, moved_pr], branches={"agent/learning/release-notes/left-behind": "d" * 40})
    earlier = (
        FiledPoint(CI_FIXES, "open-change", "Open change", f"{_PR_AGENT}/20", open=True, cited=(_C,), number=20,
                   pull_request=True, head=head),
        # Someone pushed to it since the change was made on it.
        FiledPoint(CI_FIXES, "moved-change", "Moved change", f"{_PR_AGENT}/21", open=True, cited=(_C,), number=21,
                   pull_request=True, head="c" * 40),
    )
    reflection = Reflection(since=_COLLECTION.since, collected_at=_COLLECTION.collected_at, points=(
        _point("new-change", NEEDS_CODE, _A, _B),
        _point("turned-down", NEEDS_CODE, _A, _B, summary="Turned down."),
        _point("open-change", NEEDS_CODE, _C, _E, workflow=CI_FIXES),
        _point("moved-change", NEEDS_CODE, _C, _D, workflow=CI_FIXES),
        _point("a-line", PROPOSE, _A, _B),
        _point("not-pushed", PROPOSE, _A, _B),
        _point("left-behind", PROPOSE, _A, _B),
        _point("crashed", NEEDS_CODE, _A, _B),
    ))
    fixes = Fixes(attempts=(
        Attempt(RELEASE_NOTES, "new-change", base, patch="diff-1", title="Call a fix a bug fix in every release",
                summary="Committers asked for it twice.", tests=("tests/test_x.py",), review="Small and tested."),
        Attempt(RELEASE_NOTES, "turned-down", base, refused="the review turned it down: Too broad.\n\nDetails."),
        Attempt(CI_FIXES, "open-change", head, patch="diff-2", title="Wait less", summary="It waits for less."),
        Attempt(CI_FIXES, "moved-change", head, patch="diff-3", title="Moved", summary="Moved."),
        Attempt(RELEASE_NOTES, "a-line", base, refused="the session made no change: already there"),
        Attempt(RELEASE_NOTES, "not-pushed", base, patch="diff-4", title="Not pushed", summary="Not pushed."),
        Attempt(RELEASE_NOTES, "left-behind", base, patch="diff-5", title="Left behind", summary="Again."),
        Attempt(RELEASE_NOTES, "crashed", base, failed="the session exited 1: throttled"),
    ))
    pushed: list[tuple[str, str, str, str]] = []

    def push(agent_repo: str, branch: str, tried: Attempt, token: str, *, replaces: str = "") -> str:
        if tried.key == "not-pushed":
            raise subprocess.CalledProcessError(1, ["git", "push"], stderr="rejected")
        pushed.append((branch, tried.base, token, replaces))
        return "f" * 40

    monkeypatch.setattr(report, "_push", push)

    filed = report.publish(
        SimpleNamespace(get_repo=lambda _name: repo), "valkey-io/valkey-ci-agent", _COLLECTION, reflection,
        week="2026-12-07", run_id="47179739608", max_new=3, earlier=earlier, fixes=fixes, token="t",
    )

    # The best supported first; only a branch no pull request was ever opened from is replaced.
    assert pushed == [
        ("agent/learning/release-notes/left-behind", base, "t", "d" * 40),
        ("agent/learning/release-notes/new-change", base, "t", ""),
        ("agent/learning/ci-fixes/open-change", head, "t", ""),
    ]
    assert filed["release-notes:left-behind"] == ("opened", "https://github.com/valkey-io/valkey-ci-agent/pull/201")
    # A new point's change is a draft pull request from its own branch, with the marker that finds it again.
    pull = repo.pulls[1]
    assert filed["release-notes:new-change"] == ("opened", "https://github.com/valkey-io/valkey-ci-agent/pull/202")
    assert (pull["title"], pull["head"], pull["base"], pull["draft"]) == (
        "Call a fix a bug fix in every release", "agent/learning/release-notes/new-change", "main", True,
    )
    assert pull["body"].startswith("Committers asked for it twice.\n\n")
    assert f"- [valkey#4717]({_A}): review comment by madolson, 2026-09-16" in pull["body"]
    assert "`tests/test_x.py` fail without the change to `scripts/` and pass with it, ruff and mypy pass, and a second Claude " \
           "session reviewed the change: Small and tested." in pull["body"]
    assert pull["body"].endswith("<!-- valkey-ci-agent:learning:release-notes:new-change -->")
    # An open pull request gets the new commit and the feedback it does not cite yet.
    assert filed["ci-fixes:open-change"] == ("pushed", f"{_PR_AGENT}/20")
    assert open_pr.comments == [
        f"This came up again in the week of 2026-12-07:\n\n- [valkey#5440]({_E}): review comment by madolson, "
        f"2026-09-16\n\nA new commit, {'f' * 40}, changes it for that: It waits for less.",
    ]
    # One that moved on since gets the feedback only, and none is filed as an issue.
    assert filed["ci-fixes:moved-change"] == ("updated", f"{_PR_AGENT}/21")
    assert moved_pr.comments[0].startswith("This came up again in the week of 2026-12-07:")
    # A change turned down leaves the point as it was: needing code, it is an issue; a line, it is in the report.
    turned_down = repo.issues[2]
    assert filed["release-notes:turned-down"] == ("created", turned_down.html_url)
    assert "release-notes:a-line" not in filed
    # A change that could not be pushed, or an attempt that broke, is made again next week, and not filed meanwhile.
    assert filed["release-notes:not-pushed"] == ("not pushed", "")
    assert "release-notes:crashed" not in filed
    weekly = repo.issues[3]
    assert len(repo.issues) == 4 and filed[""] == ("created", weekly.html_url)
    assert ("**needs code**, from 2 piece(s) of feedback on 2 item(s); a change for it passed its checks and review; "
            "proposed in https://github.com/valkey-io/valkey-ci-agent/pull/202.") in weekly.body
    assert ("no change was made for it: the review turned it down: Too broad.; "
            f"filed as {turned_down.html_url}.") in weekly.body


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


def test_a_change_is_pushed_on_its_base_and_never_over_someone_elses_commit(tmp_path: Path, monkeypatch) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "user.email", "t@example.com")
    git(origin, "config", "user.name", "t")
    base = commit(origin, "scripts/thing.py", "x = 1\n", "thing")
    git(origin, "config", "receive.denyCurrentBranch", "ignore")
    monkeypatch.setattr(report, "github_https_url", lambda _repo: str(origin))
    patch = "--- a/scripts/thing.py\n+++ b/scripts/thing.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    tried = Attempt(CI_FIXES, "x-is-2", base, patch=patch, title="Make x 2", summary="Committers asked for 2.")

    pushed = report._push("valkey-io/valkey-ci-agent", "agent/learning/ci-fixes/x-is-2", tried, "")

    assert git(origin, "rev-parse", "refs/heads/agent/learning/ci-fixes/x-is-2") == pushed
    assert git(origin, "rev-parse", f"{pushed}^") == base
    message = git(origin, "log", "-1", "--format=%an <%ae>%n%B", pushed)
    assert message.startswith("valkeyrie-ops[bot]") and "Make x 2\n\nCommitters asked for 2.\n\nSigned-off-by:" in message
    # The branch is now past the base: another change made on the base is refused, not forced over it.
    with pytest.raises(subprocess.CalledProcessError):
        report._push("valkey-io/valkey-ci-agent", "agent/learning/ci-fixes/x-is-2", Attempt(
            CI_FIXES, "x-is-2", base, patch=patch.replace("x = 2", "x = 3"), title="Make x 3", summary="Or 3."), "")
    assert git(origin, "rev-parse", "refs/heads/agent/learning/ci-fixes/x-is-2") == pushed
    # A branch no pull request was opened from is replaced, but only while it is at the commit seen.
    again = Attempt(CI_FIXES, "x-is-2", base, patch=patch.replace("x = 2", "x = 4"), title="Make x 4", summary="4.")
    with pytest.raises(subprocess.CalledProcessError):
        report._push("valkey-io/valkey-ci-agent", "agent/learning/ci-fixes/x-is-2", again, "", replaces=base)
    replaced = report._push("valkey-io/valkey-ci-agent", "agent/learning/ci-fixes/x-is-2", again, "", replaces=pushed)
    assert git(origin, "rev-parse", "refs/heads/agent/learning/ci-fixes/x-is-2") == replaced != pushed
    workflow = "--- /dev/null\n+++ b/.github/workflows/x.yml\n@@ -0,0 +1 @@\n+on: push\n"
    with pytest.raises(ValueError, match=r"\.github/workflows/x\.yml"):
        report._push("valkey-io/valkey-ci-agent", "agent/learning/ci-fixes/ci", Attempt(
            CI_FIXES, "ci", base, patch=workflow, title="t", summary="s"), "")
    assert git(origin, "branch", "--list", "agent/learning/ci-fixes/ci") == ""


def test_what_a_session_wrote_cannot_plant_a_marker_mention_anyone_or_link_an_issue_here() -> None:
    quiet = report._quiet("See <!-- valkey-ci-agent:learning:ci-fixes:other --> and &#64;madolson, fixes #12.")
    message = report._commit_message(Attempt(CI_FIXES, "k", "a" * 40, title="Follow #12", summary="As @madolson said"))

    assert "<!--" not in quiet and "&#64;" not in quiet and "#12" not in quiet
    assert "#12" not in message and "@madolson" not in message
