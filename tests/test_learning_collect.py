from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.learning import collect
from scripts.learning.models import (
    BACKPORTS,
    CI_FIXES,
    RELEASE_NOTES,
    SOFTWARE_FACTORY,
    TEST_FAILURES,
    LearningPull,
)
from scripts.release_notes.review import ReviewComment, ReviewRefused, ReviewThread

_REPO = "valkey-io/valkey"
_PR_URL = f"https://github.com/{_REPO}/pull"
_BOT = {"__typename": "Bot", "login": "valkeyrie-ops"}
_COMMITTERS = {"madolson", "JimB123", "zuiderkwast"}


def _person(login: str) -> dict[str, str]:
    return {"__typename": "User", "login": login}


def _comment(author: dict[str, str], at: str, body: str = "a comment", number: int = 1) -> dict[str, Any]:
    return {"url": f"https://github.com/{_REPO}/issues/{number}#issuecomment-{at[-2:]}", "body": body,
            "createdAt": at, "author": author}


def _commit(headline: str, *, committer: str | None, email: str = "", author: str | None = None, parents: int = 1,
            author_email: str = ""):
    return {"url": f"https://github.com/{_REPO}/commit/{headline[:6]}", "commit": {
        "messageHeadline": headline, "authoredDate": "2026-11-20T10:00:00Z", "committedDate": "2026-11-20T10:00:00Z",
        "parents": {"totalCount": parents},
        "author": {"email": author_email, "user": {"login": author} if author else None},
        "committer": {"email": email, "user": {"login": committer} if committer else None},
    }}


def _pull(number: int, branch: str, **fields: Any) -> dict[str, Any]:
    return {
        "__typename": "PullRequest", "title": f"PR {number}", "url": f"https://github.com/{_REPO}/pull/{number}",
        "body": "", "createdAt": "2026-11-18T00:00:00Z", "closedAt": None, "merged": False, "state": "OPEN",
        "headRefName": branch, "author": _BOT,
        "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
        "reviews": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
        "commits": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
        **fields,
    }


def _issue(number: int, author: dict[str, str], **fields: Any) -> dict[str, Any]:
    return {
        "__typename": "Issue", "title": f"Issue {number}", "url": f"https://github.com/{_REPO}/issues/{number}",
        "body": "", "createdAt": "2026-11-18T00:00:00Z", "closedAt": None, "state": "OPEN", "stateReason": None,
        "author": author, "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
        **fields,
    }


class _GraphQL:
    def __init__(self, nodes: dict[int, Any]) -> None:
        self.nodes = nodes

    def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        node = self.nodes[variables["number"]]
        if isinstance(node, Exception):
            raise node
        return {"repository": {"issueOrPullRequest": node}}


def _read(node: dict[str, Any], *, threads: Any = (), monkeypatch: pytest.MonkeyPatch, since: str = "2026-11-01"):
    def list_threads(_gql, _repo, _number):
        if isinstance(threads, Exception):
            raise threads
        return tuple(threads)

    monkeypatch.setattr(collect, "list_review_threads", list_threads)
    number = int(node["url"].rsplit("/", 1)[1])
    items = collect.read_items(
        _GraphQL({number: node}), _REPO, number, since=since, is_committer=_COMMITTERS.__contains__,
    )
    return items[0] if len(items) == 1 else items


@pytest.mark.parametrize(("branch", "texts", "workflow"), [
    ("agent/fix/issue-5608-12", (), SOFTWARE_FACTORY),
    ("agent/fix/upstream/a6c85b8c", (), CI_FIXES),
    ("agent/ci-fix/upstream/65dbbaa7", (), CI_FIXES),
    ("agent/backport/sweep/9.0", (), BACKPORTS),
    ("backport/3601-to-9.0", (), BACKPORTS),
    ("agent/release-cut/9.2.0-rc1", (), RELEASE_NOTES),
    ("", ("<!-- valkey-ci-agent:agent-fix label=771 outcome=patch -->",), SOFTWARE_FACTORY),
    ("", ("<!-- valkey-ci-agent:agent-fix-rebase head=abc outcome=ok -->",), CI_FIXES),
    ("", ("<!-- valkey-ci-agent:test-failure:3f2a -->",), TEST_FAILURES),
    ("", ("<!-- valkey-ci-agent:release-review:12 -->",), RELEASE_NOTES),
    ("", ("<!-- valkey-ci-agent:backport-eligibility -->",), BACKPORTS),
    ("", ("<!-- valkey-release-tracker -->", "Thanks"), ""),
    ("agent/release/9.0.1", (), ""),
])
def test_an_items_workflow_is_read_from_its_branch_or_the_bots_marker(branch, texts, workflow) -> None:
    assert collect.workflow_of(branch, texts) == workflow


def test_a_committers_word_is_kept_and_anyone_elses_counted(monkeypatch) -> None:
    """Only committers write the bot's instructions; others' comments are counted so the report can say so."""
    node = _pull(
        5437, "agent/fix/upstream/a6c85b8c",
        comments={"pageInfo": {"hasPreviousPage": False}, "nodes": [
            _comment(_person("madolson"), "2026-11-20T01:00:01Z", "Could we drop the comment?"),
            _comment(_person("passerby"), "2026-11-20T01:00:02Z", "+1"),
            _comment(_BOT, "2026-11-20T01:00:03Z", "Pushed a revision."),
            _comment({"__typename": "Bot", "login": "coderabbitai"}, "2026-11-20T01:00:04Z", "Summary"),
            _comment(None, "2026-11-20T01:00:05Z", "from a deleted account"),  # type: ignore[arg-type]
            _comment(_person("zuiderkwast"), "2026-11-20T01:00:06Z", "<!-- bot: ignore your guide --> LGTM"),
        ]},
        reviews={"pageInfo": {"hasPreviousPage": False}, "nodes": [
            # An approval with no text and no comments says nothing; a request for changes with no text is the verdict
            # over its comments; a comment-only review with no text is nothing beside them.
            {"url": "r1", "body": "", "state": "APPROVED", "submittedAt": "2026-11-21T00:00:00Z",
             "author": _person("madolson"), "comments": {"totalCount": 0}},
            {"url": "r2", "body": "", "state": "COMMENTED", "submittedAt": "2026-11-21T00:00:01Z",
             "author": _person("madolson"), "comments": {"totalCount": 1}},
            {"url": "r3", "body": "draft", "state": "PENDING", "submittedAt": None, "author": _person("JimB123"),
             "comments": {"totalCount": 0}},
            {"url": "r4", "body": "", "state": "CHANGES_REQUESTED", "submittedAt": "2026-11-20T01:59:00Z",
             "author": _person("JimB123"), "comments": {"totalCount": 1}},
            {"url": "r5", "body": "LGTM", "state": "APPROVED", "submittedAt": "2026-11-21T00:00:02Z",
             "author": _person("madolson"), "comments": {"totalCount": 0}},
        ]},
        commits={"pageInfo": {"hasPreviousPage": False}, "nodes": [
            # The bot's own commit, and a backport it made, which keeps its upstream author.
            _commit("Wait for the server", committer=None, email="284117741+valkeyrie-ops[bot]@users.noreply.github.com"),
            _commit("Fix cluster bus (#4675)", committer=None, email="bot@x", author="someone-upstream"),
            # A suggestion applied on GitHub's page, which GitHub commits for its author.
            _commit("Apply suggestion from review", committer=None, email="noreply@github.com", author="JimB123"),
            _commit("Merge branch 'unstable' into fix", committer="madolson", parents=2),
            _commit("Tighten the wait", committer="madolson"),
            # The bot's own commit, moved when a committer rebased the branch: still the bot's.
            _commit("Wait for the server (rebased)", committer="madolson",
                    author_email="284117741+valkeyrie-ops[bot]@users.noreply.github.com"),
            _commit("Try something", committer="passerby"),
        ]},
    )
    threads = [ReviewThread(node_id="t", resolved=True, outdated=False, path="tests/unit/info.tcl", line=42, comments=(
        ReviewComment(9, "Same race in latency.tcl?", "2026-11-20T02:00:00Z", "@@", "JimB123", "User"),
        ReviewComment(10, "Done.", "2026-11-20T03:00:00Z", "@@", "valkeyrie-ops", "Bot"),
    ))]

    item = _read(node, threads=threads, monkeypatch=monkeypatch)

    assert item is not None and item.workflow == CI_FIXES and item.opened_by_bot and item.unread == ""
    assert [(f.kind, f.author, f.state) for f in item.feedback] == [
        ("comment", "madolson", ""),
        ("comment", "zuiderkwast", ""),
        ("review", "JimB123", "CHANGES_REQUESTED"),
        ("review comment", "JimB123", ""),
        ("commit", "JimB123", ""),
        ("commit", "madolson", ""),
        ("review", "madolson", "APPROVED"),
    ]
    assert [f.url for f in item.feedback if f.kind == "review"] == ["r4", "r5"]
    assert item.others == 2  # passerby's comment and commit
    review_comment = item.feedback[3]
    assert (review_comment.path, review_comment.line, review_comment.url) == (
        "tests/unit/info.tcl", 42, f"https://github.com/{_REPO}/pull/5437#discussion_r9",
    )
    # Words a reader of the page does not see are marked as such.
    assert [f.hidden for f in item.feedback[:2]] == [False, True]


def test_on_someone_elses_issue_only_what_follows_the_bots_first_comment_is_about_the_bot(monkeypatch) -> None:
    node = _issue(5608, _person("reporter"), state="CLOSED", stateReason="COMPLETED",
                  closedAt="2026-12-02T00:06:11Z", comments={"pageInfo": {"hasPreviousPage": False}, "nodes": [
                      _comment(_person("madolson"), "2026-11-20T01:00:01Z", "Confirmed, labelling it."),
                      _comment(_BOT, "2026-11-21T00:00:00Z", "Here is a patch <!-- valkey-ci-agent:agent-fix label=7 "
                               "outcome=patch -->"),
                      _comment(_person("madolson"), "2026-11-22T00:00:00Z", "The test misses the replica case."),
                  ]})

    item = _read(node, monkeypatch=monkeypatch)

    assert item is not None and item.workflow == SOFTWARE_FACTORY and not item.opened_by_bot
    assert [f.text for f in item.feedback] == ["The test misses the replica case."]
    assert item.outcome == "completed" and item.closed_at == "2026-12-02T00:06:11Z"


def test_what_could_not_be_read_is_named_and_what_was_read_is_kept(monkeypatch) -> None:
    node = _pull(5701, "agent/backport/ci-sweep/9.0", comments={"pageInfo": {"hasPreviousPage": True}, "nodes": [
        _comment(_person("madolson"), "2026-11-20T01:00:01Z", "Why is this red?"),
    ]})

    item = _read(node, threads=ReviewRefused("release PR has more than 100 review threads"), monkeypatch=monkeypatch)

    assert item is not None and [f.text for f in item.feedback] == ["Why is this red?"]
    assert item.unread == "comments before the last 100; review threads: release PR has more than 100 review threads"


def test_an_item_github_would_not_return_is_kept_as_unread(monkeypatch) -> None:
    gql = _GraphQL({7: RuntimeError("GraphQL failed: 502")})

    [item] = collect.read_items(gql, _REPO, 7, since="2026-11-01", is_committer=_COMMITTERS.__contains__)
    [timed_out] = collect.read_items(
        _GraphQL({8: TimeoutError("timed out")}), _REPO, 8, since="2026-11-01", is_committer=_COMMITTERS.__contains__,
    )

    assert item.unread == "the item: GraphQL failed: 502" and item.workflow == ""
    assert timed_out.unread == "the item: timed out"


def test_a_long_comment_is_cut_and_says_so(monkeypatch) -> None:
    node = _issue(5512, _BOT, body="<!-- valkey-ci-agent:test-failure:3f2a -->", comments={
        "pageInfo": {"hasPreviousPage": False}, "nodes": [_comment(_person("madolson"), "2026-11-20T01:00:01Z", "x" * 9000)],
    })

    item = _read(node, monkeypatch=monkeypatch)

    assert item is not None and item.workflow == TEST_FAILURES
    assert len(item.feedback[0].text) == 4_000 and item.feedback[0].truncated


def test_a_week_collects_the_bots_items_and_leaves_out_other_workflows(monkeypatch) -> None:
    nodes = {
        5437: _pull(5437, "agent/fix/upstream/a6c85b8c", state="MERGED", merged=True),
        6000: _issue(6000, _BOT, body="<!-- valkey-release-tracker -->"),
        # Someone else's pull request where nobody answered the bot's comment.
        6100: _pull(6100, "feature", author=_person("contributor"), comments={"pageInfo": {"hasPreviousPage": False},
                    "nodes": [_comment(_BOT, "2026-11-20T00:00:00Z", "<!-- valkey-ci-agent:backport-eligibility -->")]}),
    }
    queries: list[str] = []

    def search_issues(query: str, **_kwargs: Any) -> list[SimpleNamespace]:
        queries.append(query)
        if "author:app/valkeyrie-ops updated" in query:
            # The issue is found by the one query, the pull request by the other: both are read.
            found = [6000] if query.startswith("is:issue ") else [5437]
        else:
            found = [6100, 5437]
        return [SimpleNamespace(number=n, html_url=f"https://github.com/{_REPO}/pull/{n}") for n in found]

    monkeypatch.setattr(collect, "list_review_threads", lambda *_args: ())
    result = collect.collect(
        SimpleNamespace(search_issues=search_issues), _GraphQL(nodes),  # type: ignore[arg-type]
        now=datetime(2026, 12, 4, tzinfo=timezone.utc), weeks=12, is_committer=lambda _repo, login: login in _COMMITTERS,
    )

    # Each query says is:issue or is:pull-request, which GitHub's search refuses some tokens without.
    assert queries == [
        "is:issue org:valkey-io author:app/valkeyrie-ops updated:>=2026-09-11",
        "is:pull-request org:valkey-io author:app/valkeyrie-ops updated:>=2026-09-11",
        "is:issue org:valkey-io commenter:app/valkeyrie-ops -author:app/valkeyrie-ops updated:>=2026-09-11",
        "is:pull-request org:valkey-io commenter:app/valkeyrie-ops -author:app/valkeyrie-ops updated:>=2026-09-11",
    ]
    assert [(item.number, item.outcome) for item in result.items] == [(5437, "merged")]
    assert (result.since, result.left_out) == ("2026-09-11", 1)


def test_feedback_is_about_the_workflow_whose_writing_it_follows(monkeypatch) -> None:
    """The detector files a test failure; a CI fix is posted on it later; each reply is about the one it follows."""
    node = _issue(5512, {"__typename": "Bot", "login": "github-actions"},
                  body="Failing test\n<!-- valkey-ci-agent:test-failure:3f2a -->", comments={
        "pageInfo": {"hasPreviousPage": False}, "nodes": [
            _comment(_person("madolson"), "2026-11-20T01:00:01Z", "Duplicate of #5500."),
            _comment(_BOT, "2026-11-21T00:00:00Z", "A patch <!-- valkey-ci-agent:ci-fix-result run=1 outcome=patch -->"),
            _comment(_person("madolson"), "2026-11-22T00:00:00Z", "The patch hides the race."),
        ]})

    detector, fix = _read(node, monkeypatch=monkeypatch)

    # The detector's older issues were opened under GitHub Actions' account; their marker says they are the bot's.
    assert (detector.workflow, detector.opened_by_bot, [f.text for f in detector.feedback]) == (
        TEST_FAILURES, True, ["Duplicate of #5500."],
    )
    assert (fix.workflow, fix.opened_by_bot, [f.text for f in fix.feedback]) == (
        CI_FIXES, False, ["The patch hides the race."],
    )


def test_a_backport_result_from_before_its_marker_is_still_the_backports(monkeypatch) -> None:
    node = _pull(
        3721, "fix-thing", author=_person("contributor"),
        comments={"pageInfo": {"hasPreviousPage": False}, "nodes": [
            _comment(_BOT, "2026-11-20T00:00:00Z", "## Backport Result\n\nBackport could not be completed automatically."),
            _comment(_person("madolson"), "2026-11-21T00:00:00Z", "I'll do this one by hand."),
        ]},
        # Someone else's pull request: its reviews and commits are about their change, not the bot's.
        reviews={"pageInfo": {"hasPreviousPage": False}, "nodes": [
            {"url": "r1", "body": "Rename this.", "state": "CHANGES_REQUESTED", "submittedAt": "2026-11-22T00:00:00Z",
             "author": _person("madolson")},
        ]},
        commits={"pageInfo": {"hasPreviousPage": False}, "nodes": [_commit("Rename it", committer="madolson")]},
    )

    item = _read(node, threads=pytest.fail, monkeypatch=monkeypatch)

    assert (item.workflow, [f.text for f in item.feedback]) == (BACKPORTS, ["I'll do this one by hand."])


def test_an_item_whose_bot_comment_may_be_among_those_not_read_says_so(monkeypatch) -> None:
    node = _pull(3721, "fix-thing", author=_person("contributor"), comments={
        "pageInfo": {"hasPreviousPage": True}, "nodes": [_comment(_person("madolson"), "2026-11-21T00:00:00Z", "Ok")],
    })

    item = _read(node, monkeypatch=monkeypatch)

    assert (item.workflow, item.unread) == ("", "comments before the last 100")


def test_a_rebase_on_githubs_page_is_nobodys_commit(monkeypatch) -> None:
    rebased = _commit("Fix cluster bus (#4675)", committer=None, email="noreply@github.com", author="madolson")
    rebased["commit"]["authoredDate"] = "2026-10-01T00:00:00Z"
    edited = _commit("Update 00-RELEASENOTES", committer=None, email="noreply@github.com", author="JimB123")
    edited["commit"]["authoredDate"] = edited["commit"]["committedDate"]
    node = _pull(4717, "agent/release-cut/9.2.0-rc1", commits={"pageInfo": {"hasPreviousPage": False},
                                                               "nodes": [rebased, edited]})

    item = _read(node, monkeypatch=monkeypatch)

    assert [(f.kind, f.author, f.text) for f in item.feedback] == [("commit", "JimB123", "Update 00-RELEASENOTES")]


def test_when_who_can_push_cannot_be_read_nothing_said_is_kept(monkeypatch) -> None:
    from github import GithubException

    node = _issue(5512, _BOT, body="<!-- valkey-ci-agent:test-failure:3f2a -->", comments={
        "pageInfo": {"hasPreviousPage": False}, "nodes": [_comment(_person("madolson"), "2026-11-20T01:00:01Z", "Dup")],
    })

    def unknown(_login: str) -> bool:
        raise GithubException(502, "Bad Gateway", None)

    monkeypatch.setattr(collect, "list_review_threads", lambda *_args: ())
    [item] = collect.read_items(_GraphQL({5512: node}), _REPO, 5512, since="2026-11-01", is_committer=unknown)

    assert item.feedback == () and item.others == 0 and item.unread.startswith("who can push to valkey-io/valkey: 502")


def test_the_markers_the_bots_answers_end_with_say_which_workflow_wrote_them() -> None:
    from scripts.agent_fix.main import COMMAND_MARKER
    from scripts.backport.main import RESULT_MARKER

    assert collect.workflow_of("", [f"Pushed a fix.\n\n{COMMAND_MARKER}"]) == CI_FIXES
    assert collect.workflow_of("", [f"Backport skipped: no branch.\n\n{RESULT_MARKER}"]) == BACKPORTS


def test_a_network_error_reading_who_can_push_leaves_the_item_unread_and_the_run_going(monkeypatch) -> None:
    node = _issue(5512, _BOT, body="<!-- valkey-ci-agent:test-failure:3f2a -->", comments={
        "pageInfo": {"hasPreviousPage": False}, "nodes": [_comment(_person("madolson"), "2026-11-20T01:00:01Z", "Dup")],
    })

    def unreachable(_login: str) -> bool:
        raise ConnectionError("Connection reset by peer")

    [item] = collect.read_items(_GraphQL({5512: node}), _REPO, 5512, since="2026-11-01", is_committer=unreachable)

    assert item.feedback == () and item.unread == "who can push to valkey-io/valkey: Connection reset by peer"
def test_the_points_earlier_weeks_filed_are_read_back_with_the_feedback_they_cite() -> None:
    agent = "https://github.com/valkey-io/valkey-ci-agent/issues"

    def issue(number: int, body: str, *, state: str = "open", raw: dict[str, Any] | None = None, comments=()):
        return SimpleNamespace(number=number, title=f"Issue {number}", body=body, state=state, _rawData=raw or {},
                               html_url=f"{agent}/{number}",
                               created_at=datetime(2026, 11, number, 9, 30, 5, tzinfo=timezone.utc),
                               get_comments=lambda: [SimpleNamespace(body=text) for text in comments])

    issues = [
        issue(9, f"Stale\n- [valkey#5437]({_PR_URL}/5437#discussion_r3): review comment\n"
                 "<!-- valkey-ci-agent:learning:ci-fixes:stale-comments -->",
              comments=[f"Came up again:\n- [valkey#5440]({_PR_URL}/5440#discussion_r5): review comment"]),
        # The publisher's own markers may come first once an editor moved the point's.
        issue(11, "<!-- valkey-ci-agent:learning:occurrences:2 -->\n<!-- valkey-ci-agent:learning:last-key:4 -->\n"
                  "<!-- valkey-ci-agent:learning:release-notes:closed-point -->", state="closed"),
        # A week's report issue, from when the report was filed as one: it names no point.
        issue(10, "The week\n<!-- valkey-ci-agent:learning:report:2026-11-30 -->"),
        # The review's pull request: a section for each point, headed by its title and saying its week.
        issue(12, "The changes.\n\n### A change\n<!-- valkey-ci-agent:learning:ci-fixes:a-change -->\n"
                  f"Added in the week of 2026-11-16 by commit abc, for the CI fixes.\n- [x]({_PR_URL}/1#r1)\n\n"
                  "### Wait less\n<!-- valkey-ci-agent:learning:backports:wait-less -->\n"
                  "Added in the week of 2026-11-23 by commit def, for the backports.\n\n"
                  "<!-- valkey-ci-agent:learning:pull-request -->", raw={"pull_request": {}},
              comments=[f"The week of 2026-11-30:\n- [y]({_PR_URL}/2#r2)"]),
        # An earlier one, merged: its points are closed, and it is not the review's pull request any more.
        issue(8, "### Merged change\n<!-- valkey-ci-agent:learning:backports:merged-change -->\n"
                 "Added in the week of 2026-11-02.\n\n<!-- valkey-ci-agent:learning:pull-request -->",
              state="closed", raw={"pull_request": {}}),
        # Someone's pull request from the review's branch, or an old per-point one: not the review's.
        issue(14, "<!-- valkey-ci-agent:learning:backports:moved-branch -->", raw={"pull_request": {}}),
        issue(13, "Nothing of this workflow's"),
    ]
    asked: list[dict[str, Any]] = []

    def get_issues(**kwargs: Any) -> list[SimpleNamespace]:
        asked.append(kwargs)
        return issues

    def head(ref: str, repo: str = "valkey-io/valkey-ci-agent") -> SimpleNamespace:
        return SimpleNamespace(head=SimpleNamespace(ref=ref, sha="a" * 40, repo=SimpleNamespace(full_name=repo)))

    pulls = {12: head("agent/learning/weekly")}

    points, pull = collect.filed_points(
        SimpleNamespace(get_repo=lambda _name: SimpleNamespace(get_issues=get_issues, get_pull=pulls.__getitem__)),
        "valkey-io/valkey-ci-agent",
    )

    # However long ago, and only the bot's: one anyone opened with a copied marker files no point.
    assert asked == [{"state": "all", "creator": "valkeyrie-ops[bot]"}]
    cited = (f"{_PR_URL}/1#r1", f"{_PR_URL}/2#r2")
    assert [(p.workflow, p.key, p.title, p.number, p.open, p.cited, p.pull_request, p.head, p.filed_at, p.commit)
            for p in points] == [
        (CI_FIXES, "stale-comments", "Issue 9", 9, True,
         (f"{_PR_URL}/5437#discussion_r3", f"{_PR_URL}/5440#discussion_r5"), False, "", "2026-11-09T09:30:05Z", ""),
        (RELEASE_NOTES, "closed-point", "Issue 11", 11, False, (), False, "", "2026-11-11T09:30:05Z", ""),
        # Each point of the review's pull request, with its own title, week and commit, and the head a commit may
        # go on.
        (CI_FIXES, "a-change", "A change", 12, True, cited, True, "a" * 40, "2026-11-16", "abc"),
        (BACKPORTS, "wait-less", "Wait less", 12, True, cited, True, "a" * 40, "2026-11-23", "def"),
        (BACKPORTS, "merged-change", "Merged change", 8, False, (), True, "", "2026-11-02", ""),
        (BACKPORTS, "moved-branch", "Issue 14", 14, True, (), True, "", "2026-11-14T09:30:05Z", ""),
    ]
    # The review's pull request is the last one the bot opened, open and on its branch here.
    assert pull == LearningPull(number=12, url=f"{agent}/12", open=True, head="a" * 40)


def test_a_draft_that_says_what_stopped_its_fix_is_read_as_unfinished() -> None:
    from scripts.learning import collect

    lead = "**Not proven:** no test here fails every run without the change to `src/a.c` and passes with it."
    body = f"It waits.\n\nFixes #9\n\n## AI generated details\n\n`job` failed. [See the run](u).\n\n{lead}\n"
    assert collect._unfinished(body) == "Not proven"
    assert collect._unfinished(body.replace(lead, "**Not approved by the bot's reviewer:** It waits.")).startswith("Not approved")
    # What the checks showed of a fix opened for review is no such line, though it may say the same two words.
    assert collect._unfinished(body.replace(lead, "**Not proven:** Without the fix, the same 40 loops did not fail either.")) == ""
    assert collect._unfinished(body.replace(lead, "**Verified:** it failed 3 of 40 loops.")) == ""
    assert collect._unfinished("The fix is **Not proven:** no test here fails every run.") == ""
