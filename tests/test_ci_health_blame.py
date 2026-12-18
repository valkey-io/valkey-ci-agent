"""Tests for the blame module."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from scripts.ci_health.blame import compute_blame
from scripts.ci_health.store import Cache

# Anchor test runs to a recent window so they fall inside compute_blame's
# rolling `days` window regardless of the calendar date the suite runs on.
_BASE = datetime.now(timezone.utc) - timedelta(days=15)


def _day(offset):
    return (_BASE + timedelta(days=offset)).strftime("%Y-%m-%d")


@pytest.fixture
def cache(tmp_path):
    return Cache(str(tmp_path / "test.db"))


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.repo = "valkey-io/valkey"
    client.compare_commits.return_value = [
        {
            "sha": "aaa111",
            "message": "fix: something",
            "author": "dev1",
            "date": "2026-05-03T10:00:00Z",
        },
        {
            "sha": "bbb222",
            "message": "feat: new thing",
            "author": "dev2",
            "date": "2026-05-03T11:00:00Z",
        },
    ]
    return client


def _make_run(run_id, date_str, status="failure", sha=None, event="schedule"):
    return {
        "run_id": run_id,
        "repo": "valkey-io/valkey",
        "workflow_file": "daily.yml",
        "status": status,
        "event": event,
        "branch": "unstable",
        "commit_sha": sha or f"sha{run_id}",
        "run_date": f"{date_str}T06:00:00Z",
    }


def _make_job(job_id, run_id, conclusion="failure"):
    return {
        "job_id": job_id,
        "name": f"job-{job_id}",
        "status": "completed",
        "conclusion": conclusion,
    }


def _store(cache, rid, off, fail_test=None):
    """Store one CI day; fails `fail_test` if given, else a clean run."""
    status = "failure" if fail_test else "success"
    cache.store_runs([_make_run(rid, _day(off), status, f"s{rid}")])
    if fail_test:
        cache.store_jobs(rid, [_make_job(rid + 1000, rid)])
        cache.store_failures(
            rid + 1000,
            [{"test_name": fail_test, "error_summary": "e"}],
        )
    else:
        cache.store_jobs(rid, [_make_job(rid + 1000, rid, "success")])


class TestComputeBlame:
    def test_empty_cache(self, cache, mock_client):
        result = compute_blame(cache, mock_client, days=14)
        assert result == []

    def test_green_to_red_transition(self, cache, mock_client):
        """Test that a green-to-red transition identifies blame commits."""
        # Day 1: passing
        cache.store_runs([_make_run(100, _day(0), "success", "aaa")])
        cache.store_jobs(100, [_make_job(200, 100, "success")])

        # Day 2: passing
        cache.store_runs([_make_run(101, _day(1), "success", "bbb")])
        cache.store_jobs(101, [_make_job(201, 101, "success")])

        # Day 3: failing with a new test failure
        cache.store_runs([_make_run(102, _day(2), "failure", "ccc")])
        cache.store_jobs(102, [_make_job(202, 102)])
        cache.store_failures(
            202,
            [
                {
                    "test_name": "flaky test in tests/unit/foo.tcl",
                    "error_summary": "assertion failed",
                }
            ],
        )

        result = compute_blame(cache, mock_client, days=30)
        assert len(result) == 1

        rec = result[0]
        assert rec["test_name"] == "flaky test in tests/unit/foo.tcl"
        assert rec["regression_date"] == _day(2)
        assert rec["last_pass_date"] == _day(1)
        assert rec["last_pass_sha"] == "bbb"
        assert rec["first_fail_sha"] == "ccc"
        assert rec["commit_count"] == 2
        mock_client.compare_commits.assert_called_once_with("bbb", "ccc")

    def test_already_failing_at_window_start(self, cache, mock_client):
        """Test that tests failing from the start get a note."""
        cache.store_runs([_make_run(100, _day(0), "failure", "aaa")])
        cache.store_jobs(100, [_make_job(200, 100)])
        cache.store_failures(
            200,
            [
                {
                    "test_name": "old_flaky",
                    "error_summary": "err",
                }
            ],
        )

        result = compute_blame(cache, mock_client, days=30)
        assert len(result) == 1
        assert result[0]["last_pass_sha"] is None
        assert result[0]["confidence"] == "unknown"
        assert "extend days" in result[0]["note"]
        mock_client.compare_commits.assert_not_called()

    def test_multiple_tests_different_regression_dates(self, cache, mock_client):
        """Tests regressing on different days are sorted newest first."""
        # Day 1: all green
        cache.store_runs([_make_run(100, _day(0), "success", "a1")])
        cache.store_jobs(100, [_make_job(200, 100, "success")])

        # Day 2: test_A starts failing
        cache.store_runs([_make_run(101, _day(1), "failure", "a2")])
        cache.store_jobs(101, [_make_job(201, 101)])
        cache.store_failures(
            201,
            [
                {
                    "test_name": "test_A",
                    "error_summary": "err",
                }
            ],
        )

        # Day 3: test_B also starts failing
        cache.store_runs([_make_run(102, _day(2), "failure", "a3")])
        cache.store_jobs(102, [_make_job(202, 102)])
        cache.store_failures(
            202,
            [
                {"test_name": "test_A", "error_summary": "err"},
                {"test_name": "test_B", "error_summary": "err"},
            ],
        )

        result = compute_blame(cache, mock_client, days=30)
        assert len(result) == 2
        # Newest regression first
        assert result[0]["test_name"] == "test_B"
        assert result[0]["regression_date"] == _day(2)
        assert result[1]["test_name"] == "test_A"
        assert result[1]["regression_date"] == _day(1)

    def test_api_error_gracefully_handled(self, cache, mock_client):
        """If compare_commits fails, blame_commits is empty."""
        mock_client.compare_commits.side_effect = Exception("API error")

        cache.store_runs([_make_run(100, _day(0), "success", "aaa")])
        cache.store_jobs(100, [_make_job(200, 100, "success")])
        cache.store_runs([_make_run(101, _day(1), "failure", "bbb")])
        cache.store_jobs(101, [_make_job(201, 101)])
        cache.store_failures(
            201,
            [
                {
                    "test_name": "test_X",
                    "error_summary": "err",
                }
            ],
        )

        result = compute_blame(cache, mock_client, days=30)
        assert len(result) == 1
        assert result[0]["blame_commits"] == []
        assert result[0]["commit_count"] == 0

    def test_confidence_high_for_novel_durable_regression(self, cache, mock_client):
        """Clean history then durable failures -> high confidence, low p0_hat."""
        rid = 100
        for off in range(0, 15):  # 15 clean days
            _store(cache, rid, off)
            rid += 1
        for off in range(15, 20):  # then fails every day (novel + durable)
            _store(cache, rid, off, "novel_test")
            rid += 1

        result = compute_blame(cache, mock_client, days=60)
        rec = next(r for r in result if r["test_name"] == "novel_test")
        assert rec["post_onset_rate"] == 1.0
        assert rec["confidence"] == "high", rec
        assert rec["p0_hat"] < 0.05
        assert rec["ongoing"] is True  # still failing on the most recent run

    def test_daily_series_and_onset_index(self, cache, mock_client):
        """Record carries a chronological 0/1 window series marked at onset."""
        rid = 100
        for off in range(0, 6):  # 6 clean days
            _store(cache, rid, off)
            rid += 1
        for off in range(6, 10):  # then 4 failing days
            _store(cache, rid, off, "novel_test")
            rid += 1

        result = compute_blame(cache, mock_client, days=60)
        rec = next(r for r in result if r["test_name"] == "novel_test")

        series = rec["daily_series"]
        onset = rec["onset_index"]
        assert len(series) == 10  # one entry per in-window run
        assert onset == 6
        assert series[onset] == 1
        assert all(v == 0 for v in series[:onset])  # clean before onset
        assert all(v == 1 for v in series[onset:])  # failing from onset on

    def test_regression_marked_fixed_when_quiet(self, cache, mock_client):
        """A regression whose test goes quiet for >= threshold runs is fixed."""
        from scripts.ci_health.blame import REGRESSION_ONGOING_QUIET_RUNS as q

        rid = 100
        for off in range(0, 3):  # clean
            _store(cache, rid, off)
            rid += 1
        for off in range(3, 5):  # breaks
            _store(cache, rid, off, "brk")
            rid += 1
        for off in range(5, 5 + q + 2):  # then quiet for q+2 runs
            _store(cache, rid, off)
            rid += 1

        result = compute_blame(cache, mock_client, days=90)
        rec = next(r for r in result if r["test_name"] == "brk")
        assert rec["runs_since_last_fail"] >= q
        assert rec["ongoing"] is False

    def test_single_failure_is_no_evidence_of_a_regression(self, cache, mock_client):
        """A failure with no later run is the onset, not proof it persists.

        The test is a known ~30% flake outside the detection window and fails
        once in the window. The failure that sets the onset must not also
        count as evidence, or one flake would read as a durable regression.
        """
        rid = 100
        for i, off in enumerate(range(-40, -28)):  # old flaky history
            _store(cache, rid, off, "flaky_test" if i % 3 == 0 else None)
            rid += 1
        _store(cache, rid, 0)
        rid += 1
        _store(cache, rid, 1, "flaky_test")

        result = compute_blame(cache, mock_client, days=20)  # excludes old days
        rec = next(r for r in result if r["test_name"] == "flaky_test")
        assert rec["post_onset_rate"] == 0.0  # no run after the onset yet
        assert rec["confidence"] == "unknown", rec

    def test_known_flake_that_fails_again_gets_low_confidence(self, cache, mock_client):
        """The all-history baseline knows a ~30% flake, so a repeat is not surprising."""
        rid = 100
        for i, off in enumerate(range(-40, -28)):
            _store(cache, rid, off, "flaky_test" if i % 3 == 0 else None)
            rid += 1
        # One green day, the onset, then one later failure and one green day.
        for off, fails in enumerate([0, 1, 1, 0]):
            _store(cache, rid, off, "flaky_test" if fails else None)
            rid += 1

        result = compute_blame(cache, mock_client, days=20)
        rec = next(r for r in result if r["test_name"] == "flaky_test")
        assert rec["post_onset_rate"] == 0.5
        assert rec["confidence"] == "low", rec
        assert rec["p0_hat"] > 0.1

    def test_onset_is_the_latest_green_to_red_switch(self, cache, mock_client):
        """An old one-off failure does not set the onset of a later break."""
        rid = 100
        test = "t in tests/unit/foo.tcl"
        # fail, 3 green, fail, 2 green, then red from here on
        for off, fails in enumerate([1, 0, 0, 0, 1, 0, 0, 1, 1, 1]):
            _store(cache, rid, off, test if fails else None)
            rid += 1

        (rec,) = compute_blame(cache, mock_client, days=60)
        assert rec["onset_index"] == 7
        assert rec["last_pass_sha"] == "s106"  # the run before the break
        assert rec["post_onset_rate"] == 1.0  # the two runs after the onset

    def test_pid_in_a_name_does_not_start_a_new_regression(self, cache, mock_client):
        """Blame uses the scorecard's cleaned name, so pids do not split a test."""
        rid = 100
        for off in range(0, 6):
            _store(cache, rid, off)
            rid += 1
        for n, off in enumerate(range(6, 10)):
            _store(cache, rid, off, f"Check for memory leaks (pid {4000 + n})")
            rid += 1

        result = compute_blame(cache, mock_client, days=60)
        assert [r["test_name"] for r in result] == [
            "Check for memory leaks (pid <pid>)"
        ]
        assert result[0]["post_onset_rate"] == 1.0

    def test_cancelled_run_is_not_the_last_green_run(self, cache, mock_client):
        """The commit range starts at the last run that passed, not a cancelled one."""
        cache.store_runs([_make_run(100, _day(0), "success", "green")])
        cache.store_jobs(100, [_make_job(1100, 100, "success")])
        cache.store_runs([_make_run(101, _day(1), "cancelled", "cancelled")])
        _store(cache, 102, 2, "t in tests/unit/foo.tcl")

        (rec,) = compute_blame(cache, mock_client, days=60)
        assert rec["last_pass_sha"] == "green"

    def test_manual_run_is_not_the_last_green_run(self, cache, mock_client):
        cache.store_runs([_make_run(100, _day(0), "success", "green")])
        cache.store_jobs(100, [_make_job(1100, 100, "success")])
        cache.store_runs([_make_run(101, _day(1), "success", "manual", event="workflow_dispatch")])
        _store(cache, 102, 2, "t in tests/unit/foo.tcl")

        (rec,) = compute_blame(cache, mock_client, days=60)
        assert rec["last_pass_sha"] == "green"

    def test_run_with_expired_logs_is_not_a_clean_night(self, cache, mock_client):
        """A failed run whose logs are gone says nothing, so it is not the last green run."""
        cache.store_runs([_make_run(100, _day(0), "success", "green")])
        cache.store_jobs(100, [_make_job(1100, 100, "success")])
        cache.store_runs([_make_run(101, _day(1), "failure", "expired")])
        cache.store_jobs(101, [_make_job(1101, 101)])
        cache.mark_log_expired(1101)
        _store(cache, 102, 2, "t in tests/unit/foo.tcl")

        (rec,) = compute_blame(cache, mock_client, days=60)
        assert rec["last_pass_sha"] == "green"

    def test_night_with_no_verdict_does_not_move_the_onset(self, cache, mock_client):
        """A failed night with no stored failure (a setup step failed) is not a pass."""
        test = "t in tests/unit/a.tcl"
        for rid, (off, name) in enumerate([(0, None), (1, None), (2, test), (3, test)], start=100):
            _store(cache, rid, off, name)
        # Night 4: the job failed in a setup step, so the parser stored no row.
        cache.store_runs([_make_run(104, _day(4), "failure", "s104")])
        cache.store_jobs(104, [_make_job(1104, 104)])
        cache.store_failures(1104, [])
        for rid, off in ((105, 5), (106, 6)):
            _store(cache, rid, off, test)

        (rec,) = compute_blame(cache, mock_client, days=60)
        assert rec["last_pass_sha"] == "s101"
        assert rec["first_fail_sha"] == "s102"
