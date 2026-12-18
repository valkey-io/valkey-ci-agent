"""Tests for the test-failure-detector entry point (mocked GitHub + I/O)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# PyGithub requires urllib3 v2 + OpenSSL 1.1.1+. On older dev hosts the import
# fails at collection time. Guard with a skip so the test file is still valid.
try:
    from scripts.test_failure_detector import main as detector_main

    _SKIP_REASON = None
except ImportError as _exc:
    _SKIP_REASON = f"PyGithub import failed: {_exc}"

pytestmark = pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or "")


class TestRunArtifactJSONGuard:
    """A malformed artifact must be reported, not crash the run."""

    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_malformed_artifact_returns_nonzero_and_reports(
        self, _mock_gh, _mock_client, mock_download, mock_emit,
    ) -> None:
        # A truncated/invalid artifact body — json.loads would raise.
        mock_download.return_value = b"{not valid json"

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 1
        # The failure is surfaced in the job summary rather than crashing.
        mock_emit.assert_called_once()
        summary = mock_emit.call_args.args[0]
        assert "Could not parse" in summary

    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_scalar_json_artifact_returns_nonzero_and_reports(
        self, _mock_gh, _mock_client, mock_download, mock_emit,
    ) -> None:
        # A bare scalar: json.loads succeeds, then len() would crash. Reported
        # as malformed rather than propagating a TypeError.
        mock_download.return_value = b"123"

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 1
        mock_emit.assert_called_once()
        assert "unexpected format" in mock_emit.call_args.args[0]

    @patch("scripts.test_failure_detector.main.parse_and_deduplicate")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_list_json_artifact_returns_nonzero_and_reports(
        self, _mock_gh, _mock_client, mock_download, mock_emit,
        mock_job_urls, mock_parse,
    ) -> None:
        # A top-level list parses fine but is the wrong shape: without the guard
        # it slips past parse_and_deduplicate as "no failures" and exits 0.
        mock_download.return_value = b"[1, 2, 3]"

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 1
        # Bailed before parsing the wrong-shaped artifact.
        mock_parse.assert_not_called()
        mock_emit.assert_called_once()
        assert "unexpected format" in mock_emit.call_args.args[0]


class TestRunProcessingErrorsExitCode:
    """Per-failure processing errors must exit non-zero so CI does not stay
    green while issue updates were skipped."""

    @patch("scripts.test_failure_detector.main.process_failures")
    @patch("scripts.test_failure_detector.main.parse_and_deduplicate")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_returns_nonzero_when_process_failures_reports_errors(
        self, _mock_gh, _mock_client, mock_download, mock_emit,
        mock_job_urls, mock_parse, mock_process,
    ) -> None:
        mock_download.return_value = b'{"job": {"suite": []}}'
        mock_parse.return_value = [MagicMock(display_name="t", jobs=[])]
        mock_process.return_value = {
            "created": 1, "updated": 0, "skipped": 0, "errors": 1,
        }

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 1
        # Summary still emitted before exiting non-zero.
        mock_emit.assert_called_once()

    @patch("scripts.test_failure_detector.main.process_failures")
    @patch("scripts.test_failure_detector.main.parse_and_deduplicate")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_returns_zero_when_no_processing_errors(
        self, _mock_gh, _mock_client, mock_download, mock_emit,
        mock_job_urls, mock_parse, mock_process,
    ) -> None:
        mock_download.return_value = b'{"job": {"suite": []}}'
        mock_parse.return_value = [MagicMock(display_name="t", jobs=[])]
        mock_process.return_value = {
            "created": 1, "updated": 1, "skipped": 0, "errors": 0,
        }

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 0


class TestRunIncompleteArtifact:
    """An artifact with unreadable members means the run was only partly
    analyzed, so the detector must report that and exit non-zero even when
    every readable failure got an issue."""

    @patch("scripts.test_failure_detector.main.process_failures")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_damaged_member_fails_run_and_is_surfaced(
        self, _mock_gh, _mock_client, mock_download, mock_emit,
        mock_urls, mock_process,
    ) -> None:
        def _download(*_args, **kwargs):
            kwargs["damaged"].append("bad.bin: NotImplementedError: nope")
            return b'{"job": {"valkey": [{"test_name": "t", "test_file": "f.tcl", "error": "e"}]}}'

        mock_download.side_effect = _download
        mock_urls.return_value = ()
        mock_process.return_value = {
            "created": 1, "updated": 0, "skipped": 0, "skipped_closed": 0, "errors": 0,
        }

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 1
        summary = mock_emit.call_args.args[0]
        assert "Incomplete artifact" in summary
        assert "was not analyzed" in summary
        # The issue really was filed; the non-zero exit is about coverage.
        assert "| Issues created | 1 |" in summary

    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_damaged_archive_with_no_content_still_fails(
        self, _mock_gh, _mock_client, mock_download, mock_emit,
    ) -> None:
        """Nothing readable plus recorded damage is a failure, not a clean pass."""
        def _download(*_args, **kwargs):
            kwargs["damaged"].append("whole archive: BadZipFile: bad")
            return None

        mock_download.side_effect = _download

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 1
        assert "Incomplete artifact" in mock_emit.call_args.args[0]

    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt", return_value=())
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_missing_artifact_without_damage_still_passes(
        self, _mock_gh, _mock_client, mock_download, mock_emit, _jobs,
    ) -> None:
        """A run with no artifact and no damage keeps the clean-pass path."""
        mock_download.return_value = None

        rc = detector_main.run(
            github_token="t", repo_full_name="valkey-io/valkey", run_id=123,
        )

        assert rc == 0
        assert "Incomplete artifact" not in mock_emit.call_args.args[0]

    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_unusable_artifact_is_not_reported_as_a_clean_run(
        self, _mock_gh, _mock_client, mock_download, mock_emit, caplog,
    ) -> None:
        def _download(*_args, **kwargs):
            kwargs["unusable"].append("artifact 'all-test-failures' (id=9) has expired")
            return None

        mock_download.side_effect = _download
        rc = detector_main.run(github_token="t", repo_full_name="valkey-io/valkey", run_id=123)

        # Nothing was analyzed: the job must not finish green.
        assert rc == 1

        summary = mock_emit.call_args.args[0]
        assert "Run not analyzed" in summary and "has expired" in summary
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert any("Run 123 was NOT analyzed" in m for m in warnings)
        assert not any("no test failures" in r.getMessage() for r in caplog.records)


class TestJobSummaryIncompleteSection:
    """The incomplete-artifact section is only for runs that actually lost
    part of the artifact; a healthy run's summary must not mention it."""

    def test_section_absent_without_damage(self) -> None:
        for damaged in (None, []):
            summary = detector_main._build_job_summary(
                1, "owner/repo", 2, {"created": 2}, damaged,
            )
            assert "Incomplete artifact" not in summary

    def test_section_lists_each_damaged_entry(self) -> None:
        summary = detector_main._build_job_summary(
            1, "owner/repo", 2, {"created": 2}, ["a.json: X", "b.json: Y"],
        )
        assert "### Incomplete artifact" in summary
        assert "2 part(s)" in summary
        assert "- `a.json: X`" in summary
        assert "- `b.json: Y`" in summary

    def test_section_entries_stay_inside_one_code_span(self) -> None:
        """Entries carry a member name and an exception message, so a backtick
        or newline in either must not break the markdown list."""
        summary = detector_main._build_job_summary(
            1, "owner/repo", 0, {}, ["we`ird.json: X", "multi\nline: Y"],
        )
        items = [l for l in summary.split("\n") if l.startswith("- `")]
        assert len(items) == 2
        for item in items:
            assert item.count("`") == 2
            assert "\n" not in item


from scripts.test_failure_detector import main as detector_main  # noqa: E402


class TestFailurePathsAreAnnotated:
    """Every early failure exit pins its reason to the run page."""

    @staticmethod
    def _errors(capsys) -> list[str]:
        return [line for line in capsys.readouterr().err.splitlines()
                if line.startswith("::error::")]

    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.get_latest_daily_run", return_value=None)
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_no_qualifying_run(self, _gh, _client, _latest, _emit, monkeypatch, capsys) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        assert detector_main.run(github_token="t", repo_full_name="valkey-io/valkey") == 1
        assert self._errors(capsys) == [
            "::error::No qualifying Daily run found on valkey-io/valkey (branch unstable)"]

    @pytest.mark.parametrize("content, expected", [
        (b"{not json", "Could not parse the all-test-failures artifact from run 123"),
        (b"[]", "expected a JSON object, got list"),
    ])
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_bad_artifact(self, _gh, _client, download, _emit, content, expected,
                          monkeypatch, capsys) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        download.return_value = content
        assert detector_main.run(github_token="t", repo_full_name="valkey-io/valkey",
                                 run_id=123) == 1
        errors = self._errors(capsys)
        assert len(errors) == 1 and expected in errors[0]


class TestUnrecordedJobFailures:
    """Failed jobs that record no test failure still reach an issue."""

    @patch("scripts.test_failure_detector.main.process_failures")
    @patch("scripts.test_failure_detector.main.find_unrecorded_failures")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_a_run_without_an_artifact_still_files_job_failures(
        self, _gh, _client, mock_download, mock_emit, _urls, mock_find, mock_process,
    ) -> None:
        from scripts.test_failure_detector.job_failures import JobFailure

        mock_download.return_value = None
        job = JobFailure(job="test-freebsd", url="https://job/1", step="make")
        mock_find.return_value = ([], [job])
        mock_process.return_value = {"created": 1}

        rc = detector_main.run(github_token="t", repo_full_name="valkey-io/valkey", run_id=5)

        assert rc == 0
        assert mock_process.call_args.kwargs["job_failures"] == [job]
        assert "| Job failures without a test record | 1 |" in mock_emit.call_args.args[0]

    @patch("scripts.test_failure_detector.main.process_failures")
    @patch("scripts.test_failure_detector.main.parse_and_deduplicate")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_issues_are_processed_with_the_commit_and_branch_the_run_tested(
        self, mock_gh, _client, mock_download, mock_emit, _jobs, mock_parse, mock_process,
    ) -> None:
        mock_gh.return_value.get_repo.return_value.get_workflow_run.return_value = SimpleNamespace(
            run_attempt=1, head_sha="019ec0bc275bbf7917e2cd6ce1a6d88232e51a34", head_branch="unstable",
        )
        mock_download.return_value = b'{"job": {"suite": []}}'
        mock_parse.return_value = [MagicMock(display_name="t", jobs=[])]
        mock_process.return_value = {"skipped_fixed": 1}

        rc = detector_main.run(github_token="t", repo_full_name="valkey-io/valkey", run_id=35937777413)

        assert rc == 0
        assert mock_process.call_args.kwargs["tested_sha"] == "019ec0bc275bbf7917e2cd6ce1a6d88232e51a34"
        assert mock_process.call_args.kwargs["branch"] == "unstable"
        assert "| Issues skipped (fixed since the run) | 1 |" in mock_emit.call_args.args[0]

    @patch("scripts.test_failure_detector.main.process_failures")
    @patch("scripts.test_failure_detector.main.find_unrecorded_failures")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_unread_job_logs_are_reported_and_the_run_is_not_a_pass(
        self, _gh, _client, mock_download, mock_emit, _urls, mock_find, mock_process,
    ) -> None:
        from scripts.test_failure_detector.job_failures import JobFailure

        mock_download.return_value = None
        job = JobFailure(job="test-alpine-jemalloc", url="https://job/2", step="test")

        def find(*_args, unread, unexplained, **_kwargs):
            unread.append("test-freebsd")
            unexplained.append("test-macos-latest (unittest)")
            return [], [job]

        mock_find.side_effect = find
        mock_process.return_value = {"created": 1}

        rc = detector_main.run(github_token="t", repo_full_name="valkey-io/valkey", run_id=5)

        # What could be read is still filed; the unread job is not.
        assert rc == 1
        assert mock_process.call_args.kwargs["job_failures"] == [job]
        summary = mock_emit.call_args.args[0]
        assert "### Unread job logs" in summary and "- `test-freebsd`" in summary
        assert "### Failed jobs with no recorded cause (not filed)" in summary
        assert "- `test-macos-latest (unittest)`" in summary

    @patch("scripts.test_failure_detector.main.find_unrecorded_failures")
    @patch("scripts.test_failure_detector.main.jobs_for_run_attempt")
    @patch("scripts.test_failure_detector.main.emit_job_summary")
    @patch("scripts.test_failure_detector.main.download_all_test_failures")
    @patch("scripts.test_failure_detector.main.ArtifactClient")
    @patch("scripts.test_failure_detector.main.Github")
    def test_a_job_check_error_fails_instead_of_reporting_clean(
        self, _gh, _client, mock_download, mock_emit, _urls, mock_find,
    ) -> None:
        mock_download.return_value = b'{"job": {"valkey": [{"test_name": "t", "test_file": "tests/a.tcl"}]}}'
        mock_find.side_effect = RuntimeError("jobs API down")
        with patch("scripts.test_failure_detector.main.process_failures",
                   return_value={"created": 1}) as mock_process:
            rc = detector_main.run(github_token="t", repo_full_name="valkey-io/valkey", run_id=5)
        assert rc == 1
        mock_find.assert_called_once()
        mock_process.assert_not_called()
        assert "Incomplete CI inspection" in mock_emit.call_args.args[0]
        assert "jobs API down" in mock_emit.call_args.args[0]


@patch("scripts.test_failure_detector.main.process_failures")
@patch("scripts.test_failure_detector.main.jobs_for_run_attempt", return_value=())
@patch("scripts.test_failure_detector.main.emit_job_summary")
@patch("scripts.test_failure_detector.main.download_all_test_failures", return_value=b"{}")
@patch("scripts.test_failure_detector.main.ArtifactClient")
@patch("scripts.test_failure_detector.main.Github")
def test_an_unreadable_registry_files_nothing(_gh, _client, _download, mock_emit, _jobs, mock_process, tmp_path):
    """Without the ignored jobs, the aggregator and coverage jobs would be filed."""
    rc = detector_main.run(github_token="t", repo_full_name="valkey-io/valkey", run_id=5,
                           registry_path=str(tmp_path / "missing.yml"))

    assert rc == 1
    mock_process.assert_not_called()
    summary = mock_emit.call_args.args[0]
    assert "Incomplete CI inspection" in summary and "cannot read the ignored jobs" in summary


def test_one_exact_job_snapshot_is_reused_for_urls_and_logs(monkeypatch):
    source_run = SimpleNamespace(run_attempt=3)
    gh = MagicMock()
    gh.get_repo.return_value.get_workflow_run.return_value = source_run
    snapshot = (
        SimpleNamespace(
            id=44,
            name="test-ubuntu",
            html_url="https://job/44",
            conclusion="failure",
            run_attempt=3,
        ),
    )
    load_jobs = MagicMock(return_value=snapshot)
    build_urls = MagicMock(return_value={"test-ubuntu": "https://job/44"})
    inspect_logs = MagicMock(return_value=([], []))

    monkeypatch.setattr(detector_main, "Github", lambda **_kwargs: gh)
    monkeypatch.setattr(detector_main, "ArtifactClient", MagicMock())
    monkeypatch.setattr(
        detector_main,
        "download_all_test_failures",
        lambda *args, **kwargs: b"{}",
    )
    monkeypatch.setattr(detector_main, "jobs_for_run_attempt", load_jobs)
    monkeypatch.setattr(detector_main, "job_urls_for_jobs", build_urls)
    monkeypatch.setattr(detector_main, "find_unrecorded_failures", inspect_logs)
    monkeypatch.setattr(detector_main, "emit_job_summary", MagicMock())

    assert detector_main.run(
        github_token="t",
        repo_full_name="valkey-io/valkey",
        run_id=123,
        dry_run=True,
    ) == 0

    load_jobs.assert_called_once_with(
        gh,
        "valkey-io/valkey",
        123,
        run_attempt=3,
        retries=3,
    )
    build_urls.assert_called_once_with(snapshot, run_id=123)
    assert inspect_logs.call_args.kwargs["jobs"] is snapshot


def test_process_failures_upserts_job_failures_with_their_own_identity():
    from scripts.test_failure_detector import manage_issues
    from scripts.test_failure_detector.issue_renderer import job_fingerprint_for
    from scripts.test_failure_detector.job_failures import JobFailure

    publisher = MagicMock()
    publisher.upsert.return_value = ("created", "https://issue/1")
    freebsd = JobFailure(job="test-freebsd", url="https://job/1", step="test", summary=("[exception]: boom",))
    alpine = JobFailure(job="test-alpine", url="https://job/2", step="test", summary=("[err]: Valgrind error: x",))
    with patch.object(manage_issues, "IssueDedupPublisher", return_value=publisher):
        summary = manage_issues.process_failures(
            MagicMock(),
            "valkey-io/valkey",
            [],
            run_id=9,
            job_failures=[freebsd, alpine],
        )
    assert summary["created"] == 2
    fingerprints = [call.kwargs["fingerprint"] for call in publisher.upsert.call_args_list]
    assert sorted(fingerprints) == sorted([job_fingerprint_for(freebsd), job_fingerprint_for(alpine)])
    assert len(set(fingerprints)) == 2
    kwargs = next(call.kwargs for call in publisher.upsert.call_args_list
                  if call.kwargs["fingerprint"] == job_fingerprint_for(freebsd))
    assert kwargs["idempotency_key"] == "9"
    # Job issues are found by their marker only, never adopted by title.
    assert "title_fallback" not in kwargs
    assert kwargs["render"]("<!-- m -->", 1).title == "[JOB-FAILURE] boom in Daily"
