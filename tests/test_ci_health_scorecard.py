"""Tests for the scorecard module."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from scripts.ci_health.log_parser import parse_job_log
from scripts.ci_health.scorecard import (
    RESOLVED_QUIET_RUNS,
    _classify,
    _extract_category,
    _trend,
    compute_scorecards,
)
from scripts.ci_health.store import Cache

# Anchor test runs to a recent window so they fall inside compute_scorecards'
# rolling `days` window regardless of the calendar date the suite runs on.
_BASE = datetime.now(timezone.utc) - timedelta(days=15)

# --- Unit tests for helpers ---


class TestClassify:
    def test_persistent_by_rate(self):
        assert _classify(5, 10) == "persistent"  # 50% boundary
        assert _classify(8, 10) == "persistent"
        assert _classify(10, 10) == "persistent"

    def test_persistent_by_recent_streak(self):
        # Low all-history rate, but broken every run for the last week.
        assert _classify(7, 100, recent_streak=7) == "persistent"
        assert _classify(10, 300, recent_streak=9) == "persistent"

    def test_flaky(self):
        assert _classify(5, 100) == "flaky"  # 5%, multiple days, short streak
        assert _classify(2, 50, recent_streak=1) == "flaky"

    def test_rare_one_off(self):
        assert _classify(1, 90) == "rare"  # single one-off failure
        assert _classify(1, 300) == "rare"
        assert _classify(0, 90) == "rare"


class TestTrend:
    def test_insufficient_data(self):
        assert _trend([]) == 0.0
        assert _trend([1]) == 0.0
        assert _trend([1, 2]) == 0.0

    def test_increasing(self):
        # Clearly increasing: 0, 1, 2, 3
        slope = _trend([0, 1, 2, 3])
        assert slope > 0

    def test_decreasing(self):
        slope = _trend([3, 2, 1, 0])
        assert slope < 0

    def test_flat(self):
        assert _trend([1, 1, 1, 1]) == 0.0


class TestExtractCategory:
    def test_tcl_unit_dir_is_integration(self):
        # tcl tests under tests/unit still boot a server -> integration.
        assert _extract_category("some test in tests/unit/foo.tcl") == "integration"

    def test_tcl_unit_type_is_integration(self):
        assert _extract_category("t in tests/unit/type/list.tcl") == "integration"

    def test_tcl_integration_dir(self):
        assert (
            _extract_category("t in tests/integration/replication.tcl") == "integration"
        )

    def test_cluster(self):
        assert _extract_category("some test in tests/cluster/bar.tcl") == "cluster"

    def test_cluster_nested_under_unit(self):
        assert _extract_category("t in tests/unit/cluster/slot.tcl") == "cluster"

    def test_sentinel(self):
        assert _extract_category("some test in tests/sentinel/baz.tcl") == "sentinel"

    def test_gtest_is_unit(self):
        # The name the parser gives a failed gtest case (kind "cause").
        name = "[err]: Unit test Suite.Case failed in test_foo.cpp"
        assert _extract_category(name, "cause") == "unit"

    def test_other_cause_is_not_unit(self):
        name = "[err]: Valgrind error: Invalid read of size 8 at memcpy"
        assert _extract_category(name, "cause") == "other"

    def test_sentinel_kind(self):
        # A sentinel test is named by its description alone.
        assert _extract_category("Sentinel ignores hello messages", "sentinel") == (
            "sentinel"
        )

    def test_other(self):
        assert _extract_category("random test name") == "other"

    def test_a_test_name_that_holds_in_tests_is_classed_by_its_file(self):
        assert _extract_category("x in tests/cluster/fake in tests/unit/a.tcl") == "integration"

    def test_leak_check_cause_is_other_even_with_a_test_file(self):
        name = "[err]: Check for memory leaks (pid <pid>) in tests/unit/x.tcl"
        assert _extract_category(name, "cause") == "other"

    def test_job_bucket_is_other(self):
        assert _extract_category("test-sanitizer (gcc): unattributed failure") == (
            "other"
        )


# --- Integration tests with real Cache ---


@pytest.fixture
def cache(tmp_path):
    return Cache(str(tmp_path / "test.db"))


def _make_run(run_id, date_str, status="failure", event="schedule"):
    return {
        "run_id": run_id,
        "repo": "valkey-io/valkey",
        "workflow_file": "daily.yml",
        "status": status,
        "event": event,
        "branch": "unstable",
        "commit_sha": f"abc{run_id}",
        "run_date": f"{date_str}T06:00:00Z",
    }


def _make_job(job_id, run_id, conclusion="failure"):
    return {
        "job_id": job_id,
        "name": f"test-job-{job_id}",
        "status": "completed",
        "conclusion": conclusion,
    }


class TestComputeScorecards:
    def test_empty_cache(self, cache):
        result = compute_scorecards(cache, days=14)
        assert result["meta"]["total_runs"] == 0
        assert result["scorecards"] == []

    def test_parsed_gtest_and_sentinel_rows_get_their_class(self, cache):
        """Rows from the parser keep their kind through the store."""
        logs = [
            "[ RUN      ] Suite.Case\n"
            "src/unit/test_foo.cpp:41: Failure\n"
            "[  FAILED  ] Suite.Case (12 ms)\n",
            "03:49:26> Sentinel ignores hello messages: FAILED: nope\n",
        ]
        date = _BASE.strftime("%Y-%m-%d")
        cache.store_runs([_make_run(100, date)])
        cache.store_jobs(100, [_make_job(200, 100), _make_job(201, 100)])
        for job_id, log in zip((200, 201), logs):
            rows = [
                {
                    "test_name": f.test_name,
                    "error_summary": f.error_summary,
                    "kind": f.kind,
                }
                for f in parse_job_log(log, job_name="test-ubuntu")
            ]
            if job_id == 200:
                # A tcl failure stored without a kind keeps the default.
                rows.append({"test_name": "t in tests/unit/foo.tcl", "error_summary": "x"})
            cache.store_failures(job_id, rows)
        cats = {
            s["test_name"]: s["category"]
            for s in compute_scorecards(cache, days=30)["scorecards"]
        }
        assert cats == {
            "[err]: Unit test Suite.Case failed in test_foo.cpp": "unit",
            "Sentinel ignores hello messages": "sentinel",
            "t in tests/unit/foo.tcl": "integration",
        }

    def test_cancelled_run_is_not_a_clean_night(self, cache):
        """A cancelled run has no verdict, so it is not a run a test passed."""
        for i, status in enumerate(["failure", "cancelled", "success"]):
            date = (_BASE + timedelta(days=i)).strftime("%Y-%m-%d")
            cache.store_runs([_make_run(100 + i, date, status)])
            if status == "failure":
                cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i)])
                cache.store_failures(
                    200 + i,
                    [{"test_name": "t in tests/unit/foo.tcl", "error_summary": "e"}],
                )
        result = compute_scorecards(cache, days=30)
        assert result["meta"]["total_runs"] == 2
        assert result["scorecards"][0]["failure_rate"] == 0.5

    def test_pid_in_a_name_is_one_row(self, cache):
        """The scorecard cleans names, so a pid does not split one failure into many rows."""
        for i in range(3):
            date = (_BASE + timedelta(days=i)).strftime("%Y-%m-%d")
            cache.store_runs([_make_run(100 + i, date)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i)])
            cache.store_failures(
                200 + i,
                [{"test_name": f"Check for memory leaks (pid {4000 + i})", "error_summary": "e"}],
            )
        cards = compute_scorecards(cache, days=30)["scorecards"]
        assert [(c["test_name"], c["days_failed"]) for c in cards] == [
            ("Check for memory leaks (pid <pid>)", 3)
        ]

    def test_manual_run_is_not_a_night(self, cache):
        date = _BASE.strftime("%Y-%m-%d")
        cache.store_runs([_make_run(100, date, "success", event="workflow_dispatch")])
        assert compute_scorecards(cache, days=30)["meta"]["total_runs"] == 0

    def test_run_with_expired_logs_and_no_failure_is_not_a_clean_night(self, cache):
        for i, status in enumerate(["failure", "failure", "success"]):
            date = (_BASE + timedelta(days=i)).strftime("%Y-%m-%d")
            cache.store_runs([_make_run(100 + i, date, status)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i)])
        cache.store_failures(
            200, [{"test_name": "t in tests/unit/foo.tcl", "error_summary": "e"}]
        )
        cache.mark_log_expired(201)  # the second night: logs gone, nothing stored
        result = compute_scorecards(cache, days=30)
        assert result["meta"]["total_runs"] == 2
        assert result["scorecards"][0]["failure_rate"] == 0.5

    def test_class_and_rank_use_the_recent_runs(self, cache):
        """A test fixed long ago drops below tests that fail now."""
        start = datetime.now(timezone.utc) - timedelta(days=101)
        for i in range(100):
            date = (start + timedelta(days=i)).strftime("%Y-%m-%d")
            names = []
            if i < 60:
                names.append("fixed_long_ago in tests/unit/a.tcl")
            if i >= 70 and i % 2 == 0:
                names.append("half_of_recent in tests/unit/b.tcl")
            if i % 12 == 0:
                names.append("steady_flake in tests/unit/c.tcl")
            cache.store_runs([_make_run(1000 + i, date, "failure" if names else "success")])
            cache.store_jobs(1000 + i, [_make_job(2000 + i, 1000 + i, "failure" if names else "success")])
            cache.store_failures(
                2000 + i, [{"test_name": n, "error_summary": "e"} for n in names]
            )
        cards = compute_scorecards(cache, days=30)["scorecards"]
        assert [s["test_name"].split()[0] for s in cards] == [
            "half_of_recent",
            "steady_flake",
            "fixed_long_ago",
        ]
        by = {s["test_name"].split()[0]: s for s in cards}
        assert by["half_of_recent"]["recent_rate"] == 0.5
        assert by["half_of_recent"]["recent_runs"] == 30
        assert by["half_of_recent"]["classification"] == "persistent"
        # The all-history rate is still reported.
        assert by["fixed_long_ago"]["failure_rate"] == 0.6
        assert by["fixed_long_ago"]["recent_rate"] == 0.0
        assert by["fixed_long_ago"]["classification"] != "persistent"

    def test_basic_scorecard(self, cache):
        # Create 5 runs over 5 days, test fails on 3 of them
        base = _BASE
        for i in range(5):
            date = (base + timedelta(days=i)).strftime("%Y-%m-%d")
            run = _make_run(100 + i, date, "failure" if i < 3 else "success")
            cache.store_runs([run])
            if i < 3:
                job = _make_job(200 + i, 100 + i)
                cache.store_jobs(100 + i, [job])
                cache.store_failures(
                    200 + i,
                    [
                        {
                            "test_name": "flaky test in tests/unit/foo.tcl",
                            "error_summary": "assertion failed",
                        }
                    ],
                )
            else:
                # Passing run still needs jobs stored for completeness
                cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i, "success")])

        result = compute_scorecards(cache, days=30)
        assert result["meta"]["total_runs"] == 5
        assert len(result["scorecards"]) == 1

        sc = result["scorecards"][0]
        assert sc["test_name"] == "flaky test in tests/unit/foo.tcl"
        assert sc["category"] == "integration"
        assert sc["days_failed"] == 3
        assert sc["total_hits"] == 3
        assert sc["total_runs"] == 5
        assert sc["failure_rate"] == 0.6
        assert sc["classification"] == "persistent"  # 0.6 >= 0.5 band
        assert len(sc["daily_series"]) == 5

    def test_multiple_tests_sorted_by_rate(self, cache):
        base = _BASE
        for i in range(10):
            date = (base + timedelta(days=i)).strftime("%Y-%m-%d")
            cache.store_runs([_make_run(100 + i, date)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i)])

            failures = []
            # "always_fails" fails every day
            failures.append(
                {
                    "test_name": "always_fails in tests/cluster/x.tcl",
                    "error_summary": "err",
                }
            )
            # "sometimes_fails" fails on even days only
            if i % 2 == 0:
                failures.append(
                    {
                        "test_name": "sometimes_fails in tests/unit/y.tcl",
                        "error_summary": "err",
                    }
                )
            cache.store_failures(200 + i, failures)

        result = compute_scorecards(cache, days=30)
        assert len(result["scorecards"]) == 2
        # First should be the one with higher failure rate
        assert (
            result["scorecards"][0]["test_name"]
            == "always_fails in tests/cluster/x.tcl"
        )
        assert result["scorecards"][0]["failure_rate"] == 1.0
        assert result["scorecards"][0]["classification"] == "persistent"
        assert result["scorecards"][1]["failure_rate"] == 0.5

    def test_trend_positive_when_getting_worse(self, cache):
        base = _BASE
        for i in range(7):
            date = (base + timedelta(days=i)).strftime("%Y-%m-%d")
            night = "failure" if i >= 4 else "success"
            cache.store_runs([_make_run(100 + i, date, night)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i, night)])
            # Only fails on later days (getting worse)
            if i >= 4:
                cache.store_failures(
                    200 + i,
                    [
                        {
                            "test_name": "worsening in tests/unit/z.tcl",
                            "error_summary": "err",
                        }
                    ],
                )

        result = compute_scorecards(cache, days=30)
        assert len(result["scorecards"]) == 1
        assert result["scorecards"][0]["trend"] > 0

    def test_first_last_seen(self, cache):
        base = _BASE
        for i in range(5):
            date = (base + timedelta(days=i)).strftime("%Y-%m-%d")
            cache.store_runs([_make_run(100 + i, date)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i)])
            # Fails only on days 1 and 3
            if i in (1, 3):
                cache.store_failures(
                    200 + i,
                    [
                        {
                            "test_name": "sporadic",
                            "error_summary": "err",
                        }
                    ],
                )

        result = compute_scorecards(cache, days=30)
        sc = result["scorecards"][0]
        assert sc["first_seen"] == (base + timedelta(days=1)).strftime("%Y-%m-%d")
        assert sc["last_seen"] == (base + timedelta(days=3)).strftime("%Y-%m-%d")

    def test_resolved_after_quiet_period(self, cache):
        # Fails once, then stays quiet for well over the resolved threshold.
        n = RESOLVED_QUIET_RUNS + 3
        base = datetime.now(timezone.utc) - timedelta(days=n)
        for i in range(n):
            date = (base + timedelta(days=i)).strftime("%Y-%m-%d")
            night = "failure" if i == 0 else "success"
            cache.store_runs([_make_run(100 + i, date, night)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i, night)])
            if i == 0:
                cache.store_failures(
                    200 + i,
                    [
                        {
                            "test_name": "old in tests/unit/a.tcl",
                            "error_summary": "err",
                        }
                    ],
                )

        sc = compute_scorecards(cache, days=90)["scorecards"][0]
        assert sc["days_failed"] == 1
        assert sc["runs_since_last_fail"] == n - 1
        assert sc["resolved"] is True

    def test_active_when_failed_recently(self, cache):
        # Fails on the most recent run -> zero quiet runs -> not resolved.
        base = _BASE
        for i in range(5):
            date = (base + timedelta(days=i)).strftime("%Y-%m-%d")
            cache.store_runs([_make_run(100 + i, date)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i)])
            if i == 4:
                cache.store_failures(
                    200 + i,
                    [
                        {
                            "test_name": "fresh in tests/unit/a.tcl",
                            "error_summary": "err",
                        }
                    ],
                )

        sc = compute_scorecards(cache, days=90)["scorecards"][0]
        assert sc["runs_since_last_fail"] == 0
        assert sc["resolved"] is False

    def test_json_serializable(self, cache):
        """Ensure the output is fully JSON-serializable."""
        base = _BASE
        for i in range(3):
            date = (base + timedelta(days=i)).strftime("%Y-%m-%d")
            cache.store_runs([_make_run(100 + i, date)])
            cache.store_jobs(100 + i, [_make_job(200 + i, 100 + i)])
            cache.store_failures(
                200 + i,
                [
                    {
                        "test_name": "test",
                        "error_summary": "err",
                    }
                ],
            )

        result = compute_scorecards(cache, days=30)
        # Should not raise
        serialized = json.dumps(result)
        assert "scorecards" in serialized
