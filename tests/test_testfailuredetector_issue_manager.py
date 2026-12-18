"""Tests for test-failure issue creation/update (mocked GitHub API)."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# PyGithub requires urllib3 v2 + OpenSSL 1.1.1+. On older dev hosts the import
# fails at collection time. Guard with a skip so the test file is still valid.
try:
    from scripts.test_failure_detector.issue_renderer import (
        MARKER_NAMESPACE,
        _build_body,
        _build_title,
        _extract_environments_from_body,
        _extract_error_from_body,
        _update_environments_in_body,
        fingerprint_for,
        renderer_for,
        title_for,
    )
    from scripts.test_failure_detector.manage_issues import (
        CLOSED_ISSUE_LOOKBACK,
        SEEN_AGAIN_MARKER,
        fixed_since,
        process_failures,
    )
    from scripts.test_failure_detector.parse_failures import JobReference, UniqueFailure
    from tests.git_helpers import commit, git
    from tests.test_issue_dedup import _mock_gh, _mock_issue

    _SKIP_REASON = None
except ImportError as _exc:
    _SKIP_REASON = f"PyGithub import failed: {_exc}"

pytestmark = pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or "")


# --- Helper fixtures ---


def _make_failure(
    test_name: str = "PSYNC2 test",
    test_file: str = "tests/integration/replication-psync.tcl",
    error: str = "Expected replica to be in sync",
    jobs: list[tuple[str, str, str]] | None = None,
) -> UniqueFailure:
    if jobs is None:
        jobs = [("test-ubuntu-latest", "integration", "https://example.com/job/1")]
    return UniqueFailure(
        test_name=test_name,
        test_file=test_file,
        error=error,
        jobs=[JobReference(job=j, url=u) for j, _suite, u in jobs],
    )


# --- Unit tests for the renderer ---


class TestBuildIssueTitle:
    def test_format(self) -> None:
        title = _build_title(_make_failure())
        assert title == "[TEST-FAILURE] PSYNC2 test in tests/integration/replication-psync.tcl"


class TestFingerprint:
    def test_is_stable_hex_token(self) -> None:
        """Hashed, not raw: a fixed-shape lowercase-hex token safe to embed in
        an HTML comment marker and a search query."""
        fp = fingerprint_for(_make_failure())
        assert re.fullmatch(r"[0-9a-f]{20}", fp)

    def test_deterministic(self) -> None:
        assert fingerprint_for(_make_failure()) == fingerprint_for(_make_failure())

    def test_distinguishes_name_and_file(self) -> None:
        base = fingerprint_for(_make_failure())
        assert fingerprint_for(_make_failure(test_name="other")) != base
        assert fingerprint_for(_make_failure(test_file="other.tcl")) != base

    def test_digits_are_significant(self) -> None:
        """PSYNC2 vs PSYNC3 must not collapse; the identity is not normalized."""
        assert (
            fingerprint_for(_make_failure(test_name="PSYNC2"))
            != fingerprint_for(_make_failure(test_name="PSYNC3"))
        )

    def test_unsafe_characters_do_not_leak(self) -> None:
        """Quotes, newlines, and comment-breaking text are hashed away, so the
        marker/query embedding can't be broken by hostile test names."""
        fp = fingerprint_for(_make_failure(
            test_name='evil "--> <!-- ' + "\n" + 'x', test_file="a\"b\nc",
        ))
        assert re.fullmatch(r"[0-9a-f]{20}", fp)


class TestBuildIssueBody:
    def _body(self, failure: UniqueFailure) -> str:
        return _build_body(failure, marker="<!-- m -->", occurrences=1)

    def test_contains_marker_and_occurrences(self) -> None:
        body = self._body(_make_failure())
        assert "<!-- m -->" in body
        assert f"<!-- {MARKER_NAMESPACE}:occurrences:1 -->" in body

    def test_contains_test_name(self) -> None:
        assert "`PSYNC2 test`" in self._body(_make_failure())

    def test_contains_test_file(self) -> None:
        assert "`tests/integration/replication-psync.tcl`" in self._body(_make_failure())

    def test_contains_error_trace(self) -> None:
        assert "assertion failed at line 42" in self._body(
            _make_failure(error="assertion failed at line 42")
        )

    def test_contains_environments_and_links(self) -> None:
        body = self._body(_make_failure(jobs=[
            ("job-a", "suite", "https://example.com/run"),
            ("job-b", "suite", "url2"),
        ]))
        assert "`job-a`" in body
        assert "`job-b`" in body
        assert "[CI link](https://example.com/run)" in body

    def test_contains_auto_created_footer(self) -> None:
        assert "Auto-created by Test Failure Detector" in self._body(_make_failure())


class TestExtractEnvironments:
    def test_extracts_backtick_envs(self) -> None:
        body = "**Environments:** `job-a`, `job-b`, `job-c`"
        assert _extract_environments_from_body(body) == ["job-a", "job-b", "job-c"]

    def test_returns_empty_when_no_match(self) -> None:
        assert _extract_environments_from_body("No environments line here") == []


class TestUpdateEnvironments:
    def test_replaces_environments_line(self) -> None:
        body = "Some text\n**Environments:** `old-job`\nMore text"
        updated = _update_environments_in_body(body, ["old-job", "new-job"])
        assert "**Environments:** `old-job`, `new-job`" in updated
        assert "Some text" in updated
        assert "More text" in updated


class TestMergeEnvironments:
    """The body_transform hook that carries the running env list forward."""

    def test_adds_new_environment(self) -> None:
        renderer = renderer_for(_make_failure(jobs=[("new-job", "suite", "url")]))
        result = renderer.merge_environments("**Environments:** `old-job`")
        assert "`old-job`" in result
        assert "`new-job`" in result

    def test_no_change_when_env_already_present(self) -> None:
        body = "**Environments:** `test-ubuntu-latest`"
        renderer = renderer_for(_make_failure())  # job is test-ubuntu-latest
        assert renderer.merge_environments(body) == body


# --- Integration tests with a mocked publisher ---


class TestProcessFailures:
    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_tallies_actions(self, mock_publisher_cls) -> None:
        publisher = mock_publisher_cls.return_value
        publisher.upsert.side_effect = [
            ("created", "https://x/issues/1"),
            ("updated", "https://x/issues/2"),
            ("skipped-duplicate", "https://x/issues/3"),
            ("skipped-recently-closed", "https://x/issues/4"),
            ("skipped-already-fixed", "4b41ec7fd6e6 Fix the test"),
        ]

        failures = [
            _make_failure(test_name="a"),
            _make_failure(test_name="b"),
            _make_failure(test_name="c"),
            _make_failure(test_name="d"),
            _make_failure(test_name="e"),
        ]
        result = process_failures(MagicMock(), "valkey-io/valkey", failures)

        assert result == {
            "created": 1, "updated": 1, "skipped": 1, "skipped_closed": 1, "skipped_fixed": 1, "errors": 0,
        }

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_one_failing_upsert_does_not_abort_the_batch(self, mock_publisher_cls) -> None:
        """A raised exception on one failure is counted as an error and skipped;
        the failures after it are still processed."""
        publisher = mock_publisher_cls.return_value
        publisher.upsert.side_effect = [
            ("created", "https://x/issues/1"),
            RuntimeError("boom"),  # failure b — must NOT kill the loop
            ("updated", "https://x/issues/3"),
        ]

        failures = [
            _make_failure(test_name="a"),
            _make_failure(test_name="b"),
            _make_failure(test_name="c"),
        ]
        result = process_failures(MagicMock(), "valkey-io/valkey", failures)

        assert result == {
            "created": 1, "updated": 1, "skipped": 0, "skipped_closed": 0, "skipped_fixed": 0, "errors": 1,
        }
        # All three were attempted despite the middle one raising.
        assert publisher.upsert.call_count == 3

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_unexpected_action_is_isolated_as_error(self, mock_publisher_cls) -> None:
        """An unexpected upsert action is contained as a single errored failure
        rather than propagating and aborting the run."""
        publisher = mock_publisher_cls.return_value
        publisher.upsert.side_effect = [
            ("bogus-action", "https://x/issues/1"),
            ("created", "https://x/issues/2"),
        ]

        result = process_failures(
            MagicMock(), "valkey-io/valkey",
            [_make_failure(test_name="a"), _make_failure(test_name="b")],
        )

        assert result == {
            "created": 1, "updated": 0, "skipped": 0, "skipped_closed": 0, "skipped_fixed": 0, "errors": 1,
        }

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_passes_run_id_as_idempotency_key(self, mock_publisher_cls) -> None:
        publisher = mock_publisher_cls.return_value
        publisher.upsert.return_value = ("created", "https://x/issues/1")

        process_failures(MagicMock(), "valkey-io/valkey", [_make_failure()], run_id=12345)

        kwargs = publisher.upsert.call_args.kwargs
        assert kwargs["idempotency_key"] == "12345"
        assert kwargs["fingerprint"] == fingerprint_for(_make_failure())
        assert callable(kwargs["body_transform"])
        # The migration fallback title matches what render produces.
        assert kwargs["title_fallback"] == title_for(_make_failure())
        assert kwargs["title_fallback"] == _build_title(_make_failure())

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_no_run_id_means_no_idempotency_key(self, mock_publisher_cls) -> None:
        publisher = mock_publisher_cls.return_value
        publisher.upsert.return_value = ("created", "https://x/issues/1")

        process_failures(MagicMock(), "valkey-io/valkey", [_make_failure()])

        assert publisher.upsert.call_args.kwargs["idempotency_key"] is None

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_detector_opts_in_to_closed_lookback(self, mock_publisher_cls) -> None:
        """The recently-closed check is off by default on the shared publisher;
        the detector must enable it explicitly with its 1-day window."""
        publisher = mock_publisher_cls.return_value
        publisher.upsert.return_value = ("created", "https://x/issues/1")

        process_failures(MagicMock(), "valkey-io/valkey", [_make_failure()])

        kwargs = mock_publisher_cls.call_args.kwargs
        assert kwargs["closed_lookback"] == CLOSED_ISSUE_LOOKBACK
        assert CLOSED_ISSUE_LOOKBACK == timedelta(days=1)

    def test_render_callable_produces_labelled_content(self) -> None:
        content = renderer_for(_make_failure()).render("<!-- m -->", 1)
        assert content.labels == ("test-failure",)
        assert content.title.startswith("[TEST-FAILURE]")


_BOT = "valkeyrie-ops[bot]"


def _linked(number, *, author=_BOT, body="Fixes #2", state="open"):
    """A timeline event: an open pull request that says it closes issue #2."""
    source = SimpleNamespace(
        number=number, pull_request=object(), state=state, title="Fix the test", body=body,
        user=SimpleNamespace(login=author),
    )
    return SimpleNamespace(event="cross-referenced", source=SimpleNamespace(issue=source))


def _gh(timeline, *, pull_comments=()):
    """A repository whose issue #2 has ``timeline`` and whose pull request #31 has ``pull_comments`` (login, body)."""
    posted: list[str] = []
    pull = SimpleNamespace(
        number=31, get_comments=lambda: [SimpleNamespace(user=SimpleNamespace(login=login), body=body) for login, body in pull_comments],
        create_comment=posted.append,
    )
    issue = SimpleNamespace(number=2, get_timeline=lambda: list(timeline))
    repo = SimpleNamespace(full_name="o/r", get_issue={2: issue, 31: pull}.__getitem__)
    gh = SimpleNamespace(get_repo=lambda _name: repo)
    gh.posted = posted
    return gh


class TestRecurrenceNoteOnTheOpenFix:
    """The fix dispatcher skips an issue an open pull request links: the recurrence is noted on that pull request."""

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_a_recurrence_is_noted_once_on_the_bots_open_pull_request(self, mock_publisher_cls) -> None:
        publisher = mock_publisher_cls.return_value
        publisher.upsert.return_value = ("updated", "https://github.com/o/r/issues/2")
        gh = _gh([_linked(31)])

        result = process_failures(gh, "o/r", [_make_failure()], run_id=12345)

        assert result["updated"] == 1 and result["errors"] == 0
        assert len(gh.posted) == 1
        note = gh.posted[0]
        assert "seen again on" in note and "[run 12345](https://github.com/o/r/actions/runs/12345)" in note
        assert "#2" in note and note.endswith(SEEN_AGAIN_MARKER)
        # The same run seen again (the detector re-run on it) adds no second note.
        again = _gh([_linked(31)], pull_comments=[(_BOT, note)])
        process_failures(again, "o/r", [_make_failure()], run_id=12345)
        assert again.posted == []
        # Nor does another run that sees the failure: the pull request was told once; the issue records every run.
        later = _gh([_linked(31)], pull_comments=[(_BOT, note)])
        process_failures(later, "o/r", [_make_failure()], run_id=12346)
        assert later.posted == []

    @pytest.mark.parametrize("timeline", [
        [],
        [_linked(31, author="someone")],  # a person's pull request is theirs to read the issue for
        [_linked(31, body="Related: #2")],  # a mention is not a fix
        [_linked(31, state="closed")],
    ])
    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_nothing_is_noted_without_an_open_fix_of_the_bots(self, mock_publisher_cls, timeline) -> None:
        publisher = mock_publisher_cls.return_value
        publisher.upsert.return_value = ("updated", "https://github.com/o/r/issues/2")
        gh = _gh(timeline)

        process_failures(gh, "o/r", [_make_failure()], run_id=12345)

        assert gh.posted == []

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_a_new_issue_or_a_skipped_update_notes_nothing(self, mock_publisher_cls) -> None:
        publisher = mock_publisher_cls.return_value
        publisher.upsert.side_effect = [
            ("created", "https://github.com/o/r/issues/2"),
            ("skipped-duplicate", "https://github.com/o/r/issues/2"),
        ]
        gh = _gh([_linked(31)])

        process_failures(gh, "o/r", [_make_failure(test_name="a"), _make_failure(test_name="b")], run_id=1)

        assert gh.posted == []

    @patch("scripts.test_failure_detector.manage_issues.IssueDedupPublisher")
    def test_a_note_that_cannot_be_posted_is_no_error_of_the_issues_update(self, mock_publisher_cls) -> None:
        publisher = mock_publisher_cls.return_value
        publisher.upsert.return_value = ("updated", "https://github.com/o/r/issues/2")

        def down(_name):
            raise RuntimeError("GitHub is down")

        result = process_failures(SimpleNamespace(get_repo=down), "o/r", [_make_failure()], run_id=1)

        assert result == {
            "created": 0, "updated": 1, "skipped": 0, "skipped_closed": 0, "skipped_fixed": 0, "errors": 0,
        }


# Two errors of valkey's tests/integration/logging.tcl. Issues 4227, 4289, 4358
# and 4435 were four of its tests failing with the first, a symbolizer that
# timed out, and were closed by hand as one; issue 4436 was the second, a
# signal mask misread on 32-bit, which a different change fixed.
_LOGGING = "tests/integration/logging.tcl"
_SYMBOLIZER = (
    "Expected '0' to be between to '1' and '999' (context: type proc line 29 cmd "
    "{assert_range [count_log_message 0 \"#. 0x\"] 1 999} proc ::check_log_backtrace_for_debug level 2)"
)
_SIGNAL_MASK = (
    "Expected '0' to be equal to '5' (context: type proc line 25 cmd "
    "{assert_equal [count_log_message 0 \"bio_\"] 5} proc ::check_log_backtrace_for_debug level 2)"
)


def _filed(number: int, failure: UniqueFailure) -> MagicMock:
    """The open issue the detector filed for ``failure``, which keeps what an edit writes."""
    marker = f"<!-- {MARKER_NAMESPACE}:{fingerprint_for(failure)} -->"
    issue = _mock_issue(number, body=_build_body(failure, marker, occurrences=1), title=title_for(failure))

    def edit(body: str, title: str) -> None:
        issue.body, issue.title = body, title

    issue.edit.side_effect = edit
    return issue


def _detect(
    open_issues: list, failures: list[UniqueFailure], *, run_id: int = 1, tested_sha: str = "", branch: str = "",
) -> tuple[list, dict[str, int]]:
    """Process ``failures`` of one run against ``open_issues``: the issues created, and the counts."""
    gh, repo = _mock_gh(open_issues=open_issues)
    created: list = []

    def create_issue(title: str, body: str, labels: list[str]) -> MagicMock:
        issue = _mock_issue(100 + len(open_issues), body=body, title=title)
        issue.edit.side_effect = lambda body, title: setattr(issue, "body", body)
        created.append(issue)
        open_issues.append(issue)
        return issue

    repo.create_issue.side_effect = create_issue
    with patch("scripts.test_failure_detector.manage_issues.note_recurrence"):
        result = process_failures(gh, "o/r", failures, run_id=run_id, tested_sha=tested_sha, branch=branch)
    return created, result


class TestOneIssueForOneCause:
    """One fault fails several tests of a file: they are one issue, not one each."""

    def test_another_test_failing_with_an_open_issues_error_is_added_to_that_issue(self) -> None:
        first = _make_failure("Stacktraces generated on SIGALRM", _LOGGING, _SYMBOLIZER)
        issue = _filed(4289, first)
        second = _make_failure(
            "Crash report generated on DEBUG SEGFAULT", _LOGGING, _SYMBOLIZER,
            jobs=[("test-alpine-32bit", "integration", "https://example.com/job/2")],
        )

        created, result = _detect([issue], [second])

        assert created == [] and result["updated"] == 1 and result["created"] == 0
        # It stays the issue of the test it was opened for, and says which test failed this time.
        assert issue.title == title_for(first)
        assert f"<!-- {MARKER_NAMESPACE}:{fingerprint_for(second)} -->" not in issue.body
        assert "`test-ubuntu-latest`, `test-alpine-32bit`" in issue.body
        comment = issue.create_comment.call_args.kwargs["body"]
        assert comment.startswith(f"`Crash report generated on DEBUG SEGFAULT` in `{_LOGGING}` failed with the same error on ")
        assert "[CI link](https://example.com/job/2)" in comment

    def test_errors_that_differ_only_in_what_varies_between_runs_are_one_cause(self) -> None:
        # Not runtest's output: any test framework's error is compared the same way.
        issue = _filed(7, _make_failure(
            "test_export_trace", "tests/test_trace.py",
            "TimeoutError: symbolizer (pid 4312) gave no answer in 500 ms, buffer at 0x7f3a2c001000, "
            "session 9f8e7d6c5b4a39281706",
        ))
        again = _make_failure(
            "test_export_profile", "tests/test_trace.py",
            "TimeoutError: symbolizer (pid 911) gave no answer in 502 ms, buffer at 0x7f11aa000000, "
            "session 0a1b2c3d4e5f60718293",
        )

        created, result = _detect([issue], [again])

        assert created == [] and result["updated"] == 1
        assert "New error stack trace" not in issue.create_comment.call_args.kwargs["body"]

    def test_a_fault_the_open_issue_was_not_opened_for_gets_its_own_issue(self) -> None:
        """The run of 2026-08-15: the test of an issue opened for the symbolizer
        failed with the signal-mask error, and so did a test with no issue.
        The first is noted on its own issue, as before; the second is a new
        fault and is filed, not folded into an issue about something else."""
        own = _make_failure("Stacktraces generated on SIGALRM", _LOGGING, _SYMBOLIZER)
        issue = _filed(4289, own)
        own_again = _make_failure("Stacktraces generated on SIGALRM", _LOGGING, _SIGNAL_MASK)
        other = _make_failure("Crash report generated on SIGABRT", _LOGGING, _SIGNAL_MASK)

        created, result = _detect([issue], [own_again, other])

        assert result["updated"] == 1 and result["created"] == 1
        assert [new.title for new in created] == [title_for(other)]
        assert issue.create_comment.call_count == 1
        assert "**New error stack trace**" in issue.create_comment.call_args.kwargs["body"]

    def test_two_tests_failing_for_different_reasons_are_two_issues(self) -> None:
        created, result = _detect([], [
            _make_failure("Crash report generated on SIGABRT", _LOGGING, _SIGNAL_MASK),
            _make_failure("Generate stacktrace on assertion", _LOGGING, _SYMBOLIZER),
        ])

        assert result["created"] == 2 and len(created) == 2

    def test_the_same_error_in_another_test_file_gets_its_own_issue(self) -> None:
        # valkey's issues 3979 and 5553: a helper's message, in two files, five months apart.
        issue = _filed(3979, _make_failure(
            "Connect multiple replicas at the same time", "tests/integration/replication.tcl",
            "replica offset didn't match in time",
        ))
        elsewhere = _make_failure(
            "Replica aborts streaming when the primary link breaks mid-stream",
            "tests/integration/dual-channel-replication.tcl", "replica offset didn't match in time",
        )

        created, result = _detect([issue], [elsewhere])

        assert result["created"] == 1 and result["updated"] == 0
        issue.create_comment.assert_not_called()

    @pytest.mark.parametrize("first_error, second_error", [
        # What a job log gives when it has no error text: the line that names the test.
        (
            "[err]: PSYNC2: Set #1 to replicate from #4 in tests/integration/psync2.tcl",
            "[err]: PSYNC2: Set #3 to replicate from #0 in tests/integration/psync2.tcl",
        ),
        ("", ""),
    ])
    def test_an_error_that_says_nothing_of_the_cause_joins_no_issue(self, first_error, second_error) -> None:
        file = "tests/integration/psync2.tcl"
        issue = _filed(7, _make_failure("PSYNC2: Set #1 to replicate from #4", file, first_error))
        other = _make_failure("PSYNC2: Set #3 to replicate from #0", file, second_error)

        created, result = _detect([issue], [other])

        assert result["created"] == 1 and result["updated"] == 0

    def test_a_run_cut_short_after_the_first_of_two_tests_records_the_second_when_it_is_read_again(self) -> None:
        first = _make_failure("Server is able to generate a stack trace on selected systems", _LOGGING, _SIGNAL_MASK)
        second = _make_failure("Crash report generated on SIGABRT", _LOGGING, _SIGNAL_MASK)
        open_issues: list = []

        created, _ = _detect(open_issues, [first], run_id=31852700671)
        _, result = _detect(open_issues, [first, second], run_id=31852700671)

        assert result["skipped"] == 1 and result["updated"] == 1 and result["created"] == 0
        assert "`Crash report generated on SIGABRT`" in created[0].create_comment.call_args.kwargs["body"]

    def test_two_new_tests_with_one_cause_open_one_issue_and_a_second_look_at_the_run_adds_nothing(self) -> None:
        # valkey's issues 4435 and 4436, filed two seconds apart from one run.
        first = _make_failure("Server is able to generate a stack trace on selected systems", _LOGGING, _SIGNAL_MASK)
        second = _make_failure("Crash report generated on SIGABRT", _LOGGING, _SIGNAL_MASK)
        open_issues: list = []

        created, result = _detect(open_issues, [first, second], run_id=31852700671)

        assert result["created"] == 1 and result["updated"] == 1
        assert [new.title for new in created] == [title_for(first)]
        assert "`Crash report generated on SIGABRT`" in created[0].create_comment.call_args.kwargs["body"]

        created_again, result = _detect(open_issues, [first, second], run_id=31852700671)

        assert created_again == [] and result["skipped"] == 2 and result["updated"] == 0
        assert created[0].create_comment.call_count == 1


_RDB = "tests/integration/rdb.tcl"
_TTL = _make_failure(
    "TTL expiration during forkless bgsave", _RDB,
    "Expected '1' to be equal to '0' (context: type eval line 56 cmd {assert_equal [r exists before_${i}] 0} proc ::test)",
) if _SKIP_REASON is None else None


def _target(tmp_path: Path, default_branch: str = "unstable") -> tuple[Path, str]:
    """The repository the detector watches, and the commit its failing run tested."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", default_branch)
    git(upstream, "config", "user.name", "T")
    git(upstream, "config", "user.email", "t@example.com")
    commit(upstream, "src/debug.c", "v1\n", "Add the crash report")
    return upstream, commit(upstream, _RDB, "test v1\n", "Add forkless bgsave (#4300)")


def _cloned_from(upstream: Path, calls: list | None = None):
    """Stands in for the clone from GitHub: the same checkout, made from ``upstream``."""
    def clone(_repo: str, dest: Path, sha: str | None = None) -> bool:
        if calls is not None:
            calls.append(sha)
        git(dest.parent, "clone", "-q", str(upstream), str(dest))
        git(dest, "checkout", "-q", "--detach", str(sha))
        return True

    return clone


def _checkout(tmp_path: Path, upstream: Path, tested: str) -> str:
    dest = tmp_path / "clone"
    _cloned_from(upstream)("o/r", dest, tested)
    return str(dest)


class TestAFailureFixedSinceTheRunIsNotFiled:
    """A run tests one commit; by the time it is read the branch may hold the fix."""

    def test_a_commit_that_names_the_test_merged_after_the_tested_commit_holds_the_issue(self, tmp_path, caplog) -> None:
        upstream, tested = _target(tmp_path)
        fix = commit(
            upstream, _RDB, "test v2\n",
            "Deflake the forkless bgsave expiration test\n\n"
            "`TTL expiration during forkless bgsave` read the keys before the snapshot had expired them.",
        )

        with patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha", _cloned_from(upstream)), \
                caplog.at_level(logging.INFO):
            created, result = _detect([], [_TTL], tested_sha=tested, branch="unstable")

        assert created == [] and result["created"] == 0 and result["skipped_fixed"] == 1
        said = f"Skipped {_TTL.display_name} (fixed since the run by {fix[:12]} Deflake the forkless bgsave"
        assert any(said in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize("message", [
        # A fix to another test of the file: held, it would hide a failure nothing has fixed.
        "Fix an unrelated snapshot test",
        # valkey's issue 4786, filed two days after pull request 4673 had deflaked its test: the
        # commit says which tests it is for in words of its own, so only a reader can tell.
        "Deflake the TTL-expiration and eviction tests for forkless bgsave (#4673)\n\n"
        "Harden forkless expiration/eviction tests.",
    ])
    def test_a_fix_to_the_tests_file_that_does_not_name_the_test_is_filed_as_a_possible_fix(
        self, tmp_path, message,
    ) -> None:
        upstream, tested = _target(tmp_path)
        fix = commit(upstream, _RDB, "test v2\n", message)

        with patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha", _cloned_from(upstream)):
            created, result = _detect([], [_TTL], tested_sha=tested, branch="unstable")

        assert len(created) == 1 and result["created"] == 1 and result["skipped_fixed"] == 0
        subject = message.splitlines()[0]
        assert "**Possible fix**" in created[0].body
        assert f"- {fix[:12]} `{subject}`" in created[0].body

    def test_a_fix_elsewhere_that_names_the_test_holds_the_issue(self, tmp_path) -> None:
        # Not valkey's layout: the fix is to the code, and its message says which test it is for.
        upstream, tested = _target(tmp_path)
        commit(
            upstream, "exporter/handle.py", "fixed\n",
            "Close the export handle before the reader starts\n\n"
            "`test_export_survives_a_restart` read a file that was still being written.",
        )
        failure = _make_failure("test_export_survives_a_restart", "tests/test_export.py", "AssertionError: 3 != 4")

        fix, possible = fixed_since(_checkout(tmp_path, upstream, tested), failure)

        assert fix.endswith("Close the export handle before the reader starts") and possible == ()

    @pytest.mark.parametrize("path, message", [
        # A change to the test's file that fixes nothing: it adds tests, as pull request 4941 did to rdb.tcl.
        (_RDB, "Skip post-snapshot keys when expediting for MOVE and COPY in forkless BGSAVE (#4941)"),
        # A fix to something else.
        ("tests/unit/slowlog.tcl", "Fix flaky EXEC command log tests (#4423)"),
        # A fix that says nothing of the test: pull request 4415 fixed issue 4436's test from src/debug.c.
        ("src/debug.c", "Fix signal mask parsing on 32-bit systems (#4415)"),
    ])
    def test_a_later_commit_that_does_not_say_it_fixes_the_test_holds_nothing(self, tmp_path, path, message) -> None:
        upstream, tested = _target(tmp_path)
        commit(upstream, path, "changed\n", message)

        with patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha", _cloned_from(upstream)):
            created, result = _detect([], [_TTL], tested_sha=tested, branch="unstable")

        assert len(created) == 1 and result["created"] == 1 and result["skipped_fixed"] == 0
        assert "Possible fix" not in created[0].body

    def test_a_fix_the_run_already_tested_holds_nothing(self, tmp_path) -> None:
        upstream, _ = _target(tmp_path)
        tested = commit(upstream, _RDB, "test v2\n", "Deflake the TTL-expiration tests (#4673)")

        assert fixed_since(_checkout(tmp_path, upstream, tested), _TTL) == ("", ())

    def test_an_open_issue_is_updated_without_looking_for_a_fix(self, tmp_path) -> None:
        upstream, tested = _target(tmp_path)
        commit(upstream, _RDB, "test v2\n", "Deflake the TTL-expiration tests (#4673)")
        issue = _filed(4611, _TTL)
        cloned: list = []

        with patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha", _cloned_from(upstream, cloned)):
            created, result = _detect([issue], [_TTL], tested_sha=tested, branch="unstable")

        assert created == [] and result["updated"] == 1 and cloned == []

    def test_the_history_is_cloned_once_for_all_the_new_issues_of_a_run(self, tmp_path) -> None:
        upstream, tested = _target(tmp_path)
        cloned: list = []
        failures = [_TTL, _make_failure("Crash report generated on SIGABRT", _LOGGING, _SIGNAL_MASK)]

        with patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha", _cloned_from(upstream, cloned)):
            created, result = _detect([], failures, tested_sha=tested, branch="unstable")

        assert result["created"] == 2 and cloned == [tested]

    def test_a_history_that_cannot_be_cloned_files_the_issue(self, tmp_path) -> None:
        _, tested = _target(tmp_path)

        with patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha", return_value=False):
            created, result = _detect([], [_TTL], tested_sha=tested, branch="unstable")

        assert len(created) == 1 and result["skipped_fixed"] == 0 and result["errors"] == 0

    def test_a_run_of_another_branch_is_not_held_by_what_the_default_branch_gained(self, tmp_path) -> None:
        # A fix on unstable is no fix on 9.0 until it is backported.
        upstream, tested = _target(tmp_path)
        git(upstream, "branch", "9.0")
        commit(upstream, _RDB, "test v2\n", "Deflake the TTL-expiration tests (#4673)")

        with patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha", _cloned_from(upstream)):
            created, result = _detect([], [_TTL], tested_sha=tested, branch="9.0")

        assert len(created) == 1 and result["skipped_fixed"] == 0

    @patch("scripts.test_failure_detector.manage_issues.shallow_clone_at_sha")
    def test_no_tested_commit_means_no_search(self, clone) -> None:
        created, result = _detect([], [_TTL])

        assert len(created) == 1
        clone.assert_not_called()


class TestRecurrenceCommentNewlyFailing:
    """The recurrence comment calls out environments failing for the first time
    on this run (PR #24 review r3431750542)."""

    def test_names_newly_failing_environments(self) -> None:
        # New job 'test-arm64' is not in the prior body; the body_transform
        # records it, then render names it in the recurrence comment.
        renderer = renderer_for(_make_failure(jobs=[("test-arm64", "suite", "url")]))
        renderer.merge_environments("**Environments:** `test-ubuntu-latest`")
        comment = renderer.render("<!-- m -->", 2).comment
        assert "**Newly failing in:** `test-arm64`" in comment
        assert "Test failed again on" in comment

    def test_omits_newly_failing_line_when_no_new_environment(self) -> None:
        # The only job is already recorded, so there is nothing new to call out.
        renderer = renderer_for(_make_failure())  # job is test-ubuntu-latest
        renderer.merge_environments("**Environments:** `test-ubuntu-latest`")
        comment = renderer.render("<!-- m -->", 2).comment
        assert "Newly failing in" not in comment

    def test_no_newly_failing_line_without_body_transform(self) -> None:
        # On the create path body_transform never runs, so the comment (unused
        # there) carries no newly-failing line rather than a spurious one.
        comment = renderer_for(_make_failure()).render("<!-- m -->", 1).comment
        assert "Newly failing in" not in comment


class TestExtractErrorFromBody:
    """Round-trips the Error stack trace section written by _build_body."""

    def test_extracts_trace_written_by_build_body(self) -> None:
        body = _build_body(
            _make_failure(error="assertion failed at line 42"),
            marker="<!-- m -->", occurrences=1,
        )
        assert _extract_error_from_body(body) == "assertion failed at line 42"

    def test_returns_empty_when_no_error_section(self) -> None:
        # Issues created before the Error stack trace section existed.
        assert _extract_error_from_body("**Environments:** `job-a`") == ""


class TestRecurrenceCommentNewError:
    """The recurrence comment surfaces a changed error trace so a triager can
    notice the failure mode shifted without diffing the issue body."""

    def _body_with_error(self, error: str) -> str:
        return _build_body(
            _make_failure(error=error), marker="<!-- m -->", occurrences=1,
        )

    def test_calls_out_changed_trace(self) -> None:
        # The issue recorded one trace; this run failed with a different one.
        renderer = renderer_for(_make_failure(error="NEW: segfault in dictResize"))
        renderer.merge_environments(self._body_with_error("OLD: timeout waiting for sync"))
        comment = renderer.render("<!-- m -->", 2).comment
        assert "**New error stack trace**" in comment
        assert "NEW: segfault in dictResize" in comment

    def test_stays_quiet_when_trace_unchanged(self) -> None:
        renderer = renderer_for(_make_failure(error="same error every time"))
        renderer.merge_environments(self._body_with_error("same error every time"))
        comment = renderer.render("<!-- m -->", 2).comment
        assert "New error stack trace" not in comment

    def test_normalized_equal_trace_stays_quiet(self) -> None:
        # Differs only in run-specific noise (port, timestamp, hex address);
        # normalization treats these as the same trace.
        old = "conn failed 2026-06-26 10:00:00 port=6379 at 0xdead"
        new = "conn failed 2026-06-27 11:22:33 port=7000 at 0xbeef"
        renderer = renderer_for(_make_failure(error=new))
        renderer.merge_environments(self._body_with_error(old))
        comment = renderer.render("<!-- m -->", 2).comment
        assert "New error stack trace" not in comment

    def test_empty_new_error_stays_quiet(self) -> None:
        renderer = renderer_for(_make_failure(error=""))
        renderer.merge_environments(self._body_with_error("OLD: some trace"))
        comment = renderer.render("<!-- m -->", 2).comment
        assert "New error stack trace" not in comment

    def test_legacy_issue_without_recorded_trace_stays_quiet(self) -> None:
        # A legacy issue with no Error stack trace section has no baseline, so
        # the trace must not be called out. Otherwise it would diff against ""
        # and re-post the same "new" trace on every recurrence.
        legacy_body = "**Environments:** `test-ubuntu-latest`"
        renderer = renderer_for(_make_failure(error="some real trace"))
        renderer.merge_environments(legacy_body)
        comment = renderer.render("<!-- m -->", 2).comment
        assert "New error stack trace" not in comment

    def test_no_new_error_line_without_body_transform(self) -> None:
        # Create path: body_transform never runs, so no spurious callout.
        comment = renderer_for(_make_failure()).render("<!-- m -->", 1).comment
        assert "New error stack trace" not in comment
