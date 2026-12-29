"""Tests for the PR-side publish primitives (mocked GitHub)."""

from __future__ import annotations

from unittest.mock import MagicMock

from scripts.release_notes import publish as publish_mod
from scripts.release_notes.publish import escape_cell, find_existing_pr, open_or_update_pr


class TestFindExistingPr:
    def test_returns_first_open_pr(self) -> None:
        repo = MagicMock()
        existing = MagicMock(number=5)
        repo.get_pulls.return_value = [existing]
        found = find_existing_pr(repo, base_repo="valkey-io/valkey", push_repo=None,
                                 branch="agent/release-cut/9.1.0-rc1", base_branch="9.1")
        assert found is existing

    def test_returns_none_when_no_open_pr(self) -> None:
        repo = MagicMock()
        repo.get_pulls.return_value = []
        assert find_existing_pr(repo, base_repo="valkey-io/valkey", push_repo=None,
                                branch="agent/release-cut/9.1.0-rc1", base_branch="9.1") is None

    def test_queries_open_state_owner_qualified_head_and_base(self) -> None:
        # The search must be scoped to open PRs whose head is the OWNER-qualified
        # branch ("owner:branch") AND whose base is the target release line. A bare
        # branch head would match nothing, state != "open" would resurface a stale
        # closed/merged cut as reusable, and omitting base could reuse a same-named
        # branch's PR aimed at a different line. Assert the exact get_pulls kwargs
        # so a wrong filter can't pass silently.
        repo = MagicMock()
        repo.get_pulls.return_value = []
        find_existing_pr(repo, base_repo="valkey-io/valkey", push_repo=None,
                         branch="agent/release-cut/9.1.0-rc1", base_branch="9.1")
        repo.get_pulls.assert_called_once_with(
            state="open", head="valkey-io:agent/release-cut/9.1.0-rc1", base="9.1"
        )

    def test_head_uses_push_repo_owner_for_cross_repo(self) -> None:
        # When the prep branch lives on a fork, the head filter must carry the
        # fork's owner, not the base repo's, or the cross-repo PR is never found.
        repo = MagicMock()
        repo.get_pulls.return_value = []
        find_existing_pr(repo, base_repo="valkey-io/valkey", push_repo="fork/valkey",
                         branch="agent/release-cut/9.1.0-rc1", base_branch="9.1")
        repo.get_pulls.assert_called_once_with(
            state="open", head="fork:agent/release-cut/9.1.0-rc1", base="9.1"
        )


class TestOpenOrUpdatePr:
    def test_updates_existing(self) -> None:
        repo = MagicMock()
        existing = MagicMock(number=5, html_url="https://x/5")
        url = open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                                branch="agent/release-cut/9.1.0-rc1", base_branch="pre-release-9.1.0",
                                title="t", body="b", existing=existing)
        assert url == "https://x/5"
        existing.edit.assert_called_once()
        repo.create_pull.assert_not_called()

    def test_creates_when_absent(self) -> None:
        repo = MagicMock()
        repo.create_pull.return_value = MagicMock(number=9, html_url="https://x/9")
        url = open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                                branch="agent/release-cut/9.1.0-rc1", base_branch="pre-release-9.1.0",
                                title="t", body="b", existing=None)
        assert url == "https://x/9"
        repo.create_pull.assert_called_once()

    def test_notifies_release_owner_once(self) -> None:
        repo = MagicMock()
        pr = MagicMock(number=9, html_url="https://x/9")
        pr.get_issue_comments.return_value = []
        repo.create_pull.return_value = pr
        open_or_update_pr(
            repo, base_repo="o/r", push_repo=None,
            branch="agent/release-cut/9.1.0-rc1", base_branch="9.1",
            title="t", body="b", existing=None, release_owner="alice",
        )
        comment = pr.create_issue_comment.call_args.args[0]
        assert "@alice, please review this automated release PR." in comment
        assert publish_mod._OWNER_NOTIFICATION_MARKER in comment

    def test_rerun_recovers_missing_owner_notification(self) -> None:
        # A comment post that failed after PR creation must be reconciled on
        # the next run, which finds the PR and takes the existing path.
        repo = MagicMock()
        existing = MagicMock(number=5, html_url="https://x/5", draft=False)
        existing.get_issue_comments.return_value = []
        open_or_update_pr(
            repo, base_repo="o/r", push_repo=None,
            branch="agent/release-cut/9.1.0-rc1", base_branch="9.1",
            title="t", body="b", existing=existing, release_owner="alice",
        )
        comment = existing.create_issue_comment.call_args.args[0]
        assert "@alice" in comment
        assert publish_mod._OWNER_NOTIFICATION_MARKER in comment

    def test_existing_owner_notification_is_never_duplicated(self) -> None:
        repo = MagicMock()
        existing = MagicMock(number=5, html_url="https://x/5", draft=False)
        posted = MagicMock()
        posted.body = f"{publish_mod._OWNER_NOTIFICATION_MARKER}\n@alice, please review this automated release PR."
        existing.get_issue_comments.return_value = [posted]
        open_or_update_pr(
            repo, base_repo="o/r", push_repo=None,
            branch="agent/release-cut/9.1.0-rc1", base_branch="9.1",
            title="t", body="b", existing=existing, release_owner="bob",
        )
        existing.create_issue_comment.assert_not_called()

    def test_create_passes_draft_true_to_hold(self) -> None:
        # A held cut opens the PR as a draft so GitHub refuses to merge it.
        repo = MagicMock()
        repo.create_pull.return_value = MagicMock(number=9, html_url="https://x/9")
        open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                          branch="agent/release-cut/9.1.0-rc1", base_branch="pre-release-9.1.0",
                          title="t", body="b", existing=None, draft=True)
        assert repo.create_pull.call_args.kwargs["draft"] is True

    def test_create_defaults_to_ready(self) -> None:
        repo = MagicMock()
        repo.create_pull.return_value = MagicMock(number=9, html_url="https://x/9")
        open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                          branch="agent/release-cut/9.1.0-rc1", base_branch="pre-release-9.1.0",
                          title="t", body="b", existing=None)
        assert repo.create_pull.call_args.kwargs["draft"] is False

    def test_update_converts_ready_pr_to_draft(self) -> None:
        # A re-cut that now flags issues must flip a previously-ready PR to draft.
        repo = MagicMock()
        existing = MagicMock(number=5, html_url="https://x/5", draft=False)
        open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                          branch="agent/release-cut/9.1.0-rc1", base_branch="pre-release-9.1.0",
                          title="t", body="b", existing=existing, draft=True)
        existing.convert_to_draft.assert_called_once()
        existing.mark_ready_for_review.assert_not_called()

    def test_update_marks_draft_pr_ready(self) -> None:
        # A re-cut with the flags cleared flips a held draft PR back to ready.
        repo = MagicMock()
        existing = MagicMock(number=5, html_url="https://x/5", draft=True)
        open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                          branch="agent/release-cut/9.1.0-rc1", base_branch="pre-release-9.1.0",
                          title="t", body="b", existing=existing, draft=False)
        existing.mark_ready_for_review.assert_called_once()
        existing.convert_to_draft.assert_not_called()

    def test_update_no_draft_toggle_when_state_matches(self) -> None:
        # Re-cut with the same state is a no-op on the draft flag (each toggle is a
        # one-way transition that errors from the wrong state).
        repo = MagicMock()
        existing = MagicMock(number=5, html_url="https://x/5", draft=True)
        open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                          branch="agent/release-cut/9.1.0-rc1", base_branch="pre-release-9.1.0",
                          title="t", body="b", existing=existing, draft=True)
        existing.convert_to_draft.assert_not_called()
        existing.mark_ready_for_review.assert_not_called()


class TestEscapeCell:
    def test_escapes_pipe_and_newline(self) -> None:
        assert escape_cell("a | b\nc") == "a \\| b c"

    def test_plain_text_unchanged(self) -> None:
        assert escape_cell("normal title") == "normal title"

    def test_collapses_cr_and_crlf(self) -> None:
        # A raw \r (CRLF or lone CR) in a contributor PR title must not survive
        # into the cell, or it breaks the Markdown table row. Any run of CR/LF
        # collapses to one space.
        assert escape_cell("fix\r\nbug") == "fix bug"      # CRLF
        assert escape_cell("fix\rbug") == "fix bug"        # lone CR
        assert escape_cell("a\r\n\r\nb") == "a b"          # consecutive breaks
        assert "\r" not in escape_cell("fix\r\nbug")

    def test_backslash_before_pipe_stays_escaped(self) -> None:
        # A pre-existing backslash right before a pipe must not consume the pipe's
        # escape. "a\|b" -> "a\\\|b" renders as literal "a\|b" (no cell break),
        # not "a\\|b" (literal backslash + a live delimiter that splits the row).
        assert escape_cell("a\\|b") == "a\\\\\\|b"

    def test_cell_points_to_none_of_redis_sources(self) -> None:
        # A cell holds what a pull request's title or the model says.
        assert escape_cell("Port redis/redis#123 to redis-cli") == "Port (reference removed) to redis-cli"

    def test_lone_backslash_escaped(self) -> None:
        assert escape_cell("C:\\path") == "C:\\\\path"


class TestClampBody:
    def test_short_body_is_unchanged(self) -> None:
        assert publish_mod.clamp_body("notes\n") == "notes\n"

    def test_oversized_body_is_clamped_and_marked(self) -> None:
        # GitHub rejects a body over 65536 chars with a 422, which would fail the
        # cut after the notes commit is already pushed.
        body = "x" * 200_000
        clamped = publish_mod.clamp_body(body)
        assert len(clamped) <= 65_000
        assert clamped.endswith("*")
        assert "truncated" in clamped

    def test_create_and_update_paths_clamp(self) -> None:
        repo = MagicMock()
        pr = MagicMock(number=9, html_url="https://x/9")
        pr.get_issue_comments.return_value = []
        repo.create_pull.return_value = pr
        open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                          branch="agent/release-cut/9.2.0-rc1", base_branch="9.2",
                          title="t", body="y" * 200_000, existing=None)
        assert len(repo.create_pull.call_args.kwargs["body"]) <= 65_000

        existing = MagicMock(number=5, html_url="https://x/5", draft=False)
        existing.get_issue_comments.return_value = []
        open_or_update_pr(repo, base_repo="o/r", push_repo=None,
                          branch="agent/release-cut/9.2.0-rc1", base_branch="9.2",
                          title="t", body="y" * 200_000, existing=existing)
        assert len(existing.edit.call_args.kwargs["body"]) <= 65_000
