from __future__ import annotations

import json
import os
import sys

import pytest

import scripts.backport.mark_done as mark_done
from scripts.backport.mark_done import (
    BackportStatusUpdateResult,
    add_to_board,
    backport_board,
    mark_backport_items_done,
    queue_on_board,
    reconcile_project_board,
)
from scripts.common.polling import PollLoopError


def test_mark_backport_items_done_updates_matching_to_be_backported_items() -> None:
    gql = FakeGraphQLClient(
        project_items=[
            _project_item(101, "valkey-io/valkey", "item-101", "To be backported"),
            _project_item(102, "valkey-io/valkey", "item-102", "Done"),
            _project_item(103, "valkey-io/valkey", "item-103", "Needs review"),
            _project_item(104, "valkey-io/valkey-bloom", "item-104", "To be backported"),
        ]
    )

    result = mark_backport_items_done(
        gql,
        project_owner="valkey-io",
        project_number=14,
        source_repo="valkey-io/valkey",
        source_pr_numbers=[101, 102, 103, 104, 105],
        verified_pr_numbers={101, 102, 103, 104, 105},
    )

    assert result.updated == [101]
    assert result.already_done == [102]
    assert result.missing == [104, 105]
    assert result.skipped == {103: "Status is 'Needs review', not 'To be backported'"}
    assert gql.mutations == [
        {
            "projectId": "project-1",
            "itemId": "item-101",
            "fieldId": "status-field",
            "optionId": "done-option",
        }
    ]


def test_mark_backport_items_done_gates_on_verified_set() -> None:
    gql = FakeGraphQLClient(
        project_items=[
            _project_item(101, "valkey-io/valkey", "item-101", "To be backported"),
            _project_item(102, "valkey-io/valkey", "item-102", "To be backported"),
        ]
    )

    result = mark_backport_items_done(
        gql,
        project_owner="valkey-io",
        project_number=14,
        source_repo="valkey-io/valkey",
        source_pr_numbers=[101, 102],
        verified_pr_numbers={101},
    )

    assert result.updated == [101]
    assert result.unverified == [102]
    assert [m["itemId"] for m in gql.mutations] == ["item-101"]


def test_reconcile_marks_only_branch_present_items(monkeypatch) -> None:
    gql = FakeGraphQLClient(
        project_items=[
            _project_item(201, "valkey-io/valkey", "item-201", "To be backported"),
            _project_item(202, "valkey-io/valkey", "item-202", "To be backported"),
            _project_item(203, "valkey-io/valkey", "item-203", "Done"),
            _project_item(204, "valkey-io/valkey-bloom", "item-204", "To be backported"),
        ]
    )

    captured: dict = {}

    def fake_verify(repo, branch, pr_merged_at, *, token="", git_env=None):
        captured["repo"] = repo
        captured["branch"] = branch
        captured["pr_merged_at"] = dict(pr_merged_at)
        return {201}  # only 201 actually landed on the branch

    monkeypatch.setattr(mark_done, "verify_prs_on_branch", fake_verify)

    result = reconcile_project_board(
        gql,
        project_owner="valkey-io",
        project_number=14,
        source_repo="valkey-io/valkey",
        target_branch="9.1",
    )

    # Only valkey-io/valkey items still "To be backported" are candidates.
    assert set(captured["pr_merged_at"]) == {201, 202}
    assert captured["repo"] == "valkey-io/valkey"
    assert captured["branch"] == "9.1"
    assert result.updated == [201]
    assert result.unverified == [202]
    assert [m["itemId"] for m in gql.mutations] == ["item-201"]


def test_reconcile_no_candidates_is_noop(monkeypatch) -> None:
    gql = FakeGraphQLClient(
        project_items=[_project_item(301, "valkey-io/valkey", "item-301", "Done")]
    )
    monkeypatch.setattr(
        mark_done, "verify_prs_on_branch",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not verify")),
    )

    result = reconcile_project_board(
        gql,
        project_owner="valkey-io",
        project_number=14,
        source_repo="valkey-io/valkey",
        target_branch="9.1",
    )

    assert result == BackportStatusUpdateResult(requested=[])
    assert gql.mutations == []


def test_reconcile_ignores_unmerged_project_items(monkeypatch) -> None:
    gql = FakeGraphQLClient(
        project_items=[
            _project_item(
                302,
                "valkey-io/valkey",
                "item-302",
                "To be backported",
                merged_at=None,
            )
        ]
    )
    monkeypatch.setattr(
        mark_done, "verify_prs_on_branch",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not verify")),
    )

    result = reconcile_project_board(
        gql,
        project_owner="valkey-io",
        project_number=51,
        source_repo="valkey-io/valkey",
        target_branch="9.2",
    )

    assert result == BackportStatusUpdateResult(requested=[])
    assert gql.mutations == []


def test_pr_numbers_from_subjects_ignores_body_only_mentions() -> None:
    from scripts.backport.utils import pr_numbers_from_commit_subjects

    # Each element is a commit *subject*. A (#N) here means that commit is PR N.
    subjects = [
        "Fix a thing (#3801)",
        "Unrelated work without a ref",
        "Another fix (#3920)",
    ]
    assert pr_numbers_from_commit_subjects(subjects) == {3801, 3920}


def test_pr_numbers_from_subjects_uses_trailing_pr_only() -> None:
    from scripts.backport.utils import pr_numbers_from_commit_subjects

    # A revert names the reverted PR mid-subject; only the trailing (#N) is the
    # commit's own PR. Must be 3756 (the revert), not 3544 (what it reverts).
    subjects = ['Revert "IO-Threads redesign cleanup work (#3544)" (#3756)']
    assert pr_numbers_from_commit_subjects(subjects) == {3756}


def test_pr_numbers_from_commit_messages_supports_merges_and_trailers() -> None:
    from scripts.backport.utils import pr_numbers_from_commit_messages

    messages = [
        "Merge pull request #42 from owner/feature\n\nMerge feature",
        "Backport adjustment\n\nBackport-Source-PR: 77\n",
    ]

    assert pr_numbers_from_commit_messages(messages) == {42, 77}


def test_pr_numbers_from_commit_messages_ignores_body_prose() -> None:
    from scripts.backport.utils import pr_numbers_from_commit_messages

    messages = [
        (
            "Backport summary\n\n"
            "Backport-Source-PR: 88\n"
            "This line is explanatory prose, not a trailer block.\n"
        ),
        (
            "Sweep result\n\n"
            "## Needs attention\n\n"
            "Backport-Source-PR: 99\n"
            "| PR | Result |\n"
        ),
        "No separator\nBackport-Source-PR: 111\n",
    ]

    assert pr_numbers_from_commit_messages(messages) == set()


def test_verify_counts_subject_but_not_body_mention(tmp_path, monkeypatch) -> None:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, env=env,
            capture_output=True, text=True,
        ).stdout.strip()

    git("init", "-q")
    (repo / "f").write_text("1")
    git("add", "f")
    git("commit", "-qm", "Cherry-picked fix (#3801)")

    (repo / "f").write_text("2")
    git(
        "commit", "-aqm",
        "Some later work\n\nThis follows up on (#3920) but does not apply it.",
    )

    # Clone is the local repo (skip network). verify operates on the checked-out tree.
    def fake_clone(repo_full_name, target_branch, dest_dir, git_env):
        subprocess.run(["git", "clone", "-q", str(repo), dest_dir], check=True, env=env)

    monkeypatch.setattr(mark_done, "_shallow_clone", fake_clone)

    present = mark_done.verify_prs_on_branch(
        "valkey-io/valkey",
        "9.1",
        {
            3801: "2000-01-01T00:00:00Z",  # present via subject (#3801)
            3920: "2000-01-01T00:00:00Z",  # only mentioned in a body -> NOT present
            4242: "2000-01-01T00:00:00Z",  # never referenced -> absent
        },
    )

    assert present == {3801}


def test_verify_detects_squash_merged_applied_table(tmp_path, monkeypatch) -> None:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, env=env, capture_output=True, text=True)

    # A squash-merged backport sweep: subject names the backport PR (#3774);
    # the source PRs it applied live only in the ## Applied table.
    body = (
        "[backport] Backport sweep for 9.1 (#3774)\n\n"
        "## Applied\n\n"
        "| Source PR | Title | Detail |\n"
        "|---|---|---|\n"
        "| #3801 | Validate DB clause | |\n"
        "| #3847 | Revert work (#7777) | depends on #8888 |\n\n"
        "## Needs attention\n\n"
        "| Source PR | Title | Outcome | Reason |\n"
        "|---|---|---|---|\n"
        "| #9999 | Failed one | skipped-conflict | conflict |\n"
    )
    git("init", "-q")
    (repo / "f").write_text("1")
    git("add", "f")
    git("commit", "-qm", body)

    def fake_clone(repo_full_name, target_branch, dest_dir, git_env):
        subprocess.run(["git", "clone", "-q", str(repo), dest_dir], check=True, env=env)

    monkeypatch.setattr(mark_done, "_shallow_clone", fake_clone)

    present = mark_done.verify_prs_on_branch(
        "valkey-io/valkey",
        "9.1",
        {
            number: "2000-01-01T00:00:00Z"
            for number in (3801, 3847, 7777, 8888, 9999)
        },  # the ## Applied table is the only signal
    )

    # Only Source-PR-column entries of the Applied table count: the #7777 in a
    # Title cell, the #8888 in a Detail cell, and the Needs-attention #9999 are
    # all excluded.
    assert present == {3801, 3847}


def test_verify_ignores_imported_history_pr_number_collision(tmp_path, monkeypatch) -> None:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }

    def commit(message: str, committed_at: str, content: str) -> None:
        (repo / "f").write_text(content)
        subprocess.run(["git", "add", "f"], cwd=repo, check=True, env=env)
        subprocess.run(
            ["git", "commit", "-qm", message],
            cwd=repo,
            check=True,
            env={
                **env,
                "GIT_AUTHOR_DATE": committed_at,
                "GIT_COMMITTER_DATE": committed_at,
            },
        )

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    commit(
        "Merge pull request #4607 from oranagra/psync2_backlog",
        "2018-01-16T15:32:58+01:00",
        "old\n",
    )
    commit("Current backport (#5000)", "2026-09-21T10:00:00Z", "new\n")

    def fake_clone(repo_full_name, target_branch, dest_dir, git_env):
        subprocess.run(["git", "clone", "-q", str(repo), dest_dir], check=True, env=env)

    monkeypatch.setattr(mark_done, "_shallow_clone", fake_clone)

    present = mark_done.verify_prs_on_branch(
        "valkey-io/valkey",
        "9.2",
        {
            4607: "2026-09-21T09:24:51Z",
            5000: "2026-09-21T09:30:00Z",
        },
    )

    assert present == {5000}


def test_prs_present_in_history_reads_the_requested_ref(tmp_path) -> None:
    """The sweep asks about origin/<branch>, not whatever HEAD has checked out."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }

    def git(*args: str, committed_at: str | None = None) -> None:
        run_env = dict(env)
        if committed_at:
            run_env["GIT_AUTHOR_DATE"] = committed_at
            run_env["GIT_COMMITTER_DATE"] = committed_at
        subprocess.run(["git", *args], cwd=repo, check=True, env=run_env, capture_output=True)

    git("init", "-q", "-b", "release")
    (repo / "f").write_text("1")
    git("add", "f")
    git(
        "commit", "-qm",
        "Deflake forkless bgsave tests (#4673)\n\n"
        "Signed-off-by: A <a@example.com>\n"
        "Backport-Source-PR: 4673",
        committed_at="2026-09-28T15:53:05Z",
    )
    (repo / "f").write_text("2")
    git(
        "commit", "-qam",
        "[backport] Backport sweep for 9.2 (#4763)\n\n"
        "## Applied\n\n"
        "| Source PR | Title | Detail |\n"
        "|---|---|---|\n"
        "| #4778 | Fix throttle-repl deadlock | |\n",
        committed_at="2026-09-28T15:53:06Z",
    )
    (repo / "f").write_text("manual backport")
    git(
        "commit", "-qam",
        "[9.0] Fix lua-enable-insecure-api default value "
        "cannot be changed to yes (#3548) (#4182)",
        committed_at="2026-09-28T15:53:07Z",
    )
    # A sweep branch checked out on top must not change the answer for the
    # release ref.
    git("checkout", "-qb", "agent/backport/sweep/9.2")
    (repo / "f").write_text("3")
    git("commit", "-qam", "Deflake corrupt-dump-fuzzer (#4746)", committed_at="2026-09-28T16:29:50Z")

    present = mark_done.prs_present_in_history(
        str(repo),
        "release",
        {
            4673: "2026-09-25T17:21:22Z",  # trailer and subject
            4778: "2026-09-27T00:00:00Z",  # sweep Applied table
            3548: "2026-04-27T03:04:15Z",  # manual backport subject
            4746: "2026-09-28T13:17:01Z",  # only on the sweep branch
            4800: "2026-09-28T00:00:00Z",  # never landed
        },
    )
    assert present == {3548, 4673, 4778}

    # A matching commit older than the source PR's merge is a collision.
    assert mark_done.prs_present_in_history(
        str(repo), "release", {4673: "2026-09-29T00:00:00Z"}
    ) == set()
    assert mark_done.prs_present_in_history(str(repo), "release", {}) == set()


def test_dry_run_reports_without_mutating() -> None:
    gql = FakeGraphQLClient(
        project_items=[
            _project_item(101, "valkey-io/valkey", "item-101", "To be backported"),
        ]
    )

    result = mark_backport_items_done(
        gql,
        project_owner="valkey-io",
        project_number=14,
        source_repo="valkey-io/valkey",
        source_pr_numbers=[101],
        verified_pr_numbers={101},
        dry_run=True,
    )

    assert result.updated == [101]
    assert gql.mutations == []


def test_main_surfaces_sustained_poll_failure(monkeypatch, capsys) -> None:
    class FakeRegistry:
        pass

    monkeypatch.setattr(
        "scripts.backport.registry.load_registry",
        lambda _path: FakeRegistry(),
    )
    monkeypatch.setattr(mark_done, "GitHubGraphQLClient", lambda _token: object())

    def fail_after_success(*_args, **_kwargs):
        raise PollLoopError(
            results=[{"repo": "valkey-io/valkey", "action": "checked"}],
            last_error=RuntimeError("transient graphql failure"),
        )

    monkeypatch.setattr(mark_done, "run_poll_loop_from_args", fail_after_success)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mark_done",
            "--repo", "valkey-io/valkey",
            "--target-branch", "9.1",
            "--target-token", "tok",
        ],
    )

    with pytest.raises(SystemExit) as raised:
        mark_done.main()

    assert raised.value.code == 1
    output = json.loads(capsys.readouterr().out)
    assert output["runs"] == [
        {"repo": "valkey-io/valkey", "action": "checked"},
        {
            "repo": "valkey-io/valkey",
            "target_branch": "9.1",
            "action": "error",
            "error": "transient graphql failure",
        },
    ]


class _Board:
    """One project behind the GraphQL API: its settings, and the status of the item added to it."""

    def __init__(
        self, *, rules: tuple[str, ...] = (), rule_runs_after: int | None = None, second_runs_after: int | None = None, **project,
    ) -> None:
        self.project = {
            "id": "project-1",
            "closed": False,
            "fields": {"nodes": [{
                "__typename": "ProjectV2SingleSelectField", "id": "status-field", "name": "Status",
                "options": [{"id": "todo-option", "name": "Todo"}, {"id": "queue-option", "name": "To Be Backported"}],
            }]},
            # Every board has each of GitHub's rules, switched on or off.
            "workflows": {"nodes": [
                {"name": "Item added to project", "enabled": "Item added to project" in rules},
                {"name": "Pull request merged", "enabled": "Pull request merged" in rules},
                {"name": "Item closed", "enabled": True},
            ]},
            **project,
        }
        # The board's own rule sets "Todo" once the item's status was read this many times, over what was set.
        self.rule_runs_after = rule_runs_after
        # The other rule sets "Done" in the same way.
        self.second_runs_after = second_runs_after
        self.status = ""
        self.calls: list[str] = []

    def execute(self, query: str, variables: dict) -> dict:
        if "addProjectV2ItemById" in query:
            assert variables == {"projectId": "project-1", "contentId": "PR_7"}
            self.calls.append("add")
            return {"addProjectV2ItemById": {"item": {"id": "item-7"}}}
        if "updateProjectV2ItemFieldValue" in query:
            assert variables == {"projectId": "project-1", "itemId": "item-7",
                                 "fieldId": "status-field", "optionId": "queue-option"}
            self.calls.append("set")
            self.status = "To Be Backported"
            return {}
        if "fieldValueByName" in query:
            assert variables == {"item": "item-7", "field": self.project["fields"]["nodes"][0]["name"]}
            self.calls.append("read")
            if self.calls.count("read") == self.rule_runs_after:
                self.status = "Todo"
            if self.calls.count("read") == self.second_runs_after:
                self.status = "Done"
            return {"node": {"fieldValueByName": {"name": self.status} if self.status else None}}
        owner = "user" if "user(login" in query else "organization"
        return {owner: {"projectV2": self.project}}


def queue_backport(gql: _Board) -> None:
    board = backport_board(gql, project_owner="valkey-io", project_number=14)
    queue_on_board(gql, board, add_to_board(gql, board, "PR_7"))


def test_queue_backport_adds_the_pull_request_and_sets_its_status(monkeypatch) -> None:
    gql = _Board()
    monkeypatch.setattr(mark_done.time, "sleep", lambda _: pytest.fail("nothing to wait for"))

    queue_backport(gql)

    assert gql.calls == ["add", "set"] and gql.status == "To Be Backported"


def test_queue_backport_sets_its_status_after_the_boards_own_rule_has_set_one(monkeypatch) -> None:
    """The rule for a new item runs a moment after the add, and writes over a status set before it."""
    gql = _Board(rules=("Item added to project",), rule_runs_after=3)
    slept: list[float] = []
    monkeypatch.setattr(mark_done.time, "sleep", slept.append)

    queue_backport(gql)

    assert gql.calls == ["add", "read", "read", "read", "set"] and slept == [2, 2]
    assert gql.status == "To Be Backported"


def test_queue_backport_reads_the_status_by_the_boards_own_name_for_its_field(monkeypatch) -> None:
    """A field is found whatever its case, and an item's value is asked for by name."""
    gql = _Board(rules=("Item added to project",), rule_runs_after=1)
    gql.project["fields"]["nodes"][0]["name"] = "status"
    monkeypatch.setattr(mark_done.time, "sleep", lambda _: None)

    queue_backport(gql)

    assert gql.calls == ["add", "read", "set"] and gql.status == "To Be Backported"


def test_queue_backport_sets_its_status_again_where_a_second_rule_replaces_it(monkeypatch) -> None:
    """GitHub ran one rule two seconds after another on a board that has both, and its "Done" stood over the status the
    sweep looks for: the pull request was never picked, and nothing said so."""
    gql = _Board(rules=("Item added to project", "Pull request merged"), rule_runs_after=1, second_runs_after=3)
    monkeypatch.setattr(mark_done.time, "sleep", lambda _: None)

    queue_backport(gql)

    assert gql.calls == ["add", "read", "set", "read", "read", "set", "read", "read"] and gql.status == "To Be Backported"


def test_queue_backport_waits_for_the_rule_for_merged_pull_requests_alone(monkeypatch) -> None:
    """A board with that rule only was not waited for at all. Once it has run, no other can."""
    gql = _Board(rules=("Pull request merged",), second_runs_after=2)
    monkeypatch.setattr(mark_done.time, "sleep", lambda _: None)

    queue_backport(gql)

    assert gql.calls == ["add", "read", "read", "set"] and gql.status == "To Be Backported"


def test_queue_backport_stops_waiting_for_a_rule_that_does_not_run(monkeypatch) -> None:
    gql = _Board(rules=("Item added to project",))
    clock = iter(range(0, 10_000, 25))
    monkeypatch.setattr(mark_done.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(mark_done.time, "sleep", lambda _: None)

    queue_backport(gql)

    # The clock reads 0, 25, 50 and 75 seconds: three looks within the minute, and then its own status.
    assert gql.calls == ["add", "read", "read", "read", "set"] and gql.status == "To Be Backported"


def test_queue_backport_says_that_the_status_could_not_be_set(monkeypatch) -> None:
    gql = _Board()
    monkeypatch.setattr(mark_done, "_set_project_item_status", lambda *_, **__: (_ for _ in ()).throw(
        RuntimeError("GraphQL failed: 502")))

    with pytest.raises(RuntimeError, match="^its status could not be set: GraphQL failed: 502$"):
        queue_backport(gql)
    assert gql.calls == ["add"]


def test_backport_board_reads_a_users_project() -> None:
    board = backport_board(_Board(), project_owner="someone", project_number=3, project_owner_type="user")

    assert (board["id"], board["field_id"], board["option_id"]) == ("project-1", "status-field", "queue-option")
    assert board["rules_on_add"] == 0


@pytest.mark.parametrize(("gql", "why"), [
    (_Board(id=""), "Project valkey-io/14 not found"),
    (_Board(closed=True), "Project valkey-io/14 is closed"),
    (_Board(fields={"nodes": []}), "Project has no single-select status field 'Status'"),
])
def test_backport_board_refuses_a_project_that_cannot_take_a_backport(gql, why) -> None:
    with pytest.raises(RuntimeError, match=why):
        backport_board(gql, project_owner="valkey-io", project_number=14)


class FakeGraphQLClient:
    def __init__(self, *, project_items: list[dict]) -> None:
        self._project_items = project_items
        self.mutations: list[dict] = []

    def execute(self, query: str, variables: dict) -> dict:
        if "updateProjectV2ItemFieldValue" in query:
            self.mutations.append(dict(variables))
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["itemId"]}}}

        return {
            "organization": {
                "projectV2": {
                    "id": "project-1",
                    "fields": {
                        "nodes": [
                            {
                                "__typename": "ProjectV2SingleSelectField",
                                "id": "status-field",
                                "name": "Status",
                                "options": [
                                    {"id": "todo-option", "name": "To be backported"},
                                    {"id": "done-option", "name": "Done"},
                                ],
                            }
                        ]
                    },
                    "items": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": self._project_items,
                    },
                }
            }
        }


def _project_item(
    number: int,
    repo: str,
    item_id: str,
    status: str,
    merged_at: str | None = "2000-01-01T00:00:00Z",
) -> dict:
    return {
        "id": item_id,
        "content": {
            "__typename": "PullRequest",
            "number": number,
            "mergedAt": merged_at,
            "repository": {"nameWithOwner": repo},
        },
        "fieldValues": {
            "nodes": [
                {
                    "__typename": "ProjectV2ItemFieldSingleSelectValue",
                    "name": status,
                    "field": {"name": "Status"},
                }
            ]
        },
    }
