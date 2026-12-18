"""Per-test flakiness scorecards computed from cached CI data."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from scripts.ci_health.fingerprint import fingerprint_for_name
from scripts.ci_health.log_parser import sanitize_cached_failure
from scripts.ci_health.store import Cache
from scripts.ci_health.windowing import run_key, select_runs
from scripts.common.valkey_ci import test_in_file

# A test failing this many most-recent CI days in a row is treated as an
# active regression ("persistent") rather than a flake, even if its
# all-history rate is still low (e.g. a newly-broken test).
PERSISTENT_STREAK_DAYS = 7

# A test with no failure for this many consecutive clean runs (CI days) is
# treated as presumed-fixed and moved to the collapsed "Resolved" sub-list.
# It reappears in the active roster the moment it fails again.
RESOLVED_QUIET_RUNS = 30

# A test quiet for at least this many clean runs (but not yet resolved) is
# "cooling off" -- greyed in the active roster as a soft fixed signal.
COOLING_QUIET_RUNS = 7

# The class and the rank use the last this many runs (CI days). Thirty matches
# the rolling 30-run green rate the project tracks and RESOLVED_QUIET_RUNS: a
# test with no failure in this window is also the one moved to the resolved list.
RECENT_RUNS = 30


def _recent_streak(daily_series: List[int]) -> int:
    """Count trailing consecutive days with >=1 failure (most-recent first)."""
    streak = 0
    for v in reversed(daily_series):
        if v > 0:
            streak += 1
        else:
            break
    return streak


def _classify(days_failed: int, total_runs: int, recent_streak: int = 0) -> str:
    """Classify flakiness from failure *counts* + recent streak.

    The counts are over the last ``RECENT_RUNS`` runs, so a test fixed long
    ago does not stay persistent.

    Bands:
      * persistent: fails the majority of those runs (rate >= 50%) OR
        has failed every run for the last ``PERSISTENT_STREAK_DAYS``
        consecutive CI days -- actively/consistently broken, so it reads as
        a real regression rather than a flake.
      * rare: failed on at most one of those runs -- a one-off; effectively
        noise.
      * flaky: everything else -- recurring but intermittent.

    We classify on counts rather than a sub-1% rate because with ~daily CI
    the smallest expressible nonzero rate is 1/N (N = runs counted), so a
    hardcoded "< 1%" band is unreachable.
    """
    rate = (days_failed / total_runs) if total_runs else 0.0
    if rate >= 0.5 or recent_streak >= PERSISTENT_STREAK_DAYS:
        return "persistent"
    if days_failed <= 1:
        return "rare"
    return "flaky"


def _trend(daily_hits: List[int]) -> float:
    """Simple linear regression slope over daily failure counts.

    Positive = getting worse, negative = improving.
    Returns 0.0 if insufficient data.
    """
    n = len(daily_hits)
    if n < 3:
        return 0.0
    x_mean = (n - 1) / 2.0
    y_mean = sum(daily_hits) / n
    num = sum((i - x_mean) * (y - y_mean) for i, y in enumerate(daily_hits))
    den = sum((i - x_mean) ** 2 for i in range(n))
    return round(num / den, 4) if den else 0.0


def _extract_category(test_name: str, kind: str = "test") -> str:
    """Categorize a failure by its test *harness*, not its directory.

    Valkey's tcl suites all boot a real server, so they are integration-
    level regardless of whether they live under ``tests/unit``,
    ``tests/unit/type`` or ``tests/integration`` -- the ``unit`` directory
    name is historical and misleading. Only the C/C++ gtest suite contains
    true unit tests, so ``unit`` is reserved for those.

    *kind* is the row kind the log parser returned for the failure
    (``TestFailure.kind``). The parser names a failed gtest case
    ``[err]: Unit test <Suite.Test> failed in <file>`` and a failed sentinel
    test by its description alone, so only the kind (and for gtest the
    ``Unit test`` cause) identifies them.

      * unit        -- C/C++ gtest unit tests (the only real unit tests)
      * cluster     -- tcl tests exercising cluster mode
      * sentinel    -- sentinel tests (kind ``sentinel``, or a tcl file
                       under tests/sentinel)
      * modules     -- tcl module-API tests
      * integration -- all other server-booting tcl tests
      * other       -- job-level buckets (unattributed failures, sanitizer
                       / build jobs) with no tcl file
    """
    name = test_name
    if kind == "sentinel":
        return "sentinel"
    if kind == "cause":
        return "unit" if name.startswith("[err]: Unit test ") else "other"
    pair = test_in_file(name)
    if pair is not None:
        segs = pair[1][len("tests/") :].split("/")
        if "cluster" in segs:
            return "cluster"
        if "sentinel" in segs:
            return "sentinel"
        if "modules" in segs:
            return "modules"
        # unit/, unit/type/, integration/, ... are all server-booting tcl.
        return "integration"
    return "other"


def compute_scorecards(
    cache: Cache,
    days: int = 30,
    branch: str = "unstable",
    workflow: str = "daily.yml",
    repo: str = "valkey-io/valkey",
) -> Dict:
    """Compute per-test flakiness scorecards.

    The classification and the sort order use the last ``RECENT_RUNS`` runs
    (``recent_rate``), so a test fixed long ago drops down the list and one
    failing half of its recent runs ranks first. ``failure_rate`` is over ALL
    cached history and is only shown, for context. The trend, sparkline and
    the recent-streak that drives the "persistent" badge use the recent
    ``days``-day window. ``runs_since_last_fail`` counts clean runs since the
    last failure; ``resolved`` (>= RESOLVED_QUIET_RUNS) flags presumed-fixed
    tests for the collapsed sub-list, and ``stale`` greys cooling-off rows.

    Returns a dict with metadata and a list of test scorecards sorted by
    recent rate (descending).
    """
    runs = cache.query_runs(repo=repo, workflow=workflow, branch=branch)
    valid_runs = select_runs(runs)

    if not valid_runs:
        return {"meta": {"days": days, "total_runs": 0}, "scorecards": []}

    all_dates = [run_key(r) for r in valid_runs]
    total_runs = len(valid_runs)
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%d"
    )
    recent_dates = [d for d in all_dates if d >= recent_cutoff]
    rank_dates = all_dates[-RECENT_RUNS:]

    # Gather failures per test per date
    # test_name -> {date -> count}
    test_failures: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    # Track first/last seen
    test_first_seen: Dict[str, str] = {}
    test_last_seen: Dict[str, str] = {}
    test_kind: Dict[str, str] = {}

    for run in valid_runs:
        date_key = run_key(run)
        jobs = cache.query_jobs(run["run_id"], failed_only=True)
        for job in jobs:
            failures = cache.query_failures(job_id=job["job_id"])
            for f in failures:
                name = sanitize_cached_failure(f["test_name"])
                if name is None:
                    continue
                test_failures[name][date_key] += 1
                test_kind.setdefault(name, f.get("kind", "test"))
                if name not in test_first_seen or date_key < test_first_seen[name]:
                    test_first_seen[name] = date_key
                if name not in test_last_seen or date_key > test_last_seen[name]:
                    test_last_seen[name] = date_key

    # Build scorecards
    scorecards: List[Dict] = []
    for test_name, date_counts in test_failures.items():
        days_failed = len(date_counts)  # over ALL history
        total_hits = sum(date_counts.values())
        failure_rate = round(days_failed / total_runs, 4)
        recent_failed = sum(1 for d in rank_dates if d in date_counts)
        recent_hits = sum(date_counts.get(d, 0) for d in rank_dates)
        recent_rate = round(recent_failed / len(rank_dates), 4)

        # Recent series drives trend + sparkline + persistent streak.
        daily_series = [date_counts.get(d, 0) for d in recent_dates]
        streak = _recent_streak(daily_series)
        last_seen = test_last_seen[test_name]
        # Clean CI runs (deduped days) since the test last failed. Because we
        # only record failures, this "quiet run count" is our proxy for fixed.
        runs_since_last_fail = sum(1 for d in all_dates if d > last_seen)
        resolved = runs_since_last_fail >= RESOLVED_QUIET_RUNS
        # "stale" (greyed) = cooling off: quiet for a while but not resolved.
        stale = runs_since_last_fail >= COOLING_QUIET_RUNS

        scorecards.append(
            {
                "test_name": test_name,
                "fingerprint": fingerprint_for_name(test_name),
                "category": _extract_category(test_name, test_kind[test_name]),
                "first_seen": test_first_seen[test_name],
                "last_seen": last_seen,
                "days_failed": days_failed,
                "total_hits": total_hits,
                "total_runs": total_runs,
                "failure_rate": failure_rate,
                "recent_days_failed": recent_failed,
                "recent_runs": len(rank_dates),
                "recent_rate": recent_rate,
                "recent_hits": recent_hits,
                "recent_streak": streak,
                "runs_since_last_fail": runs_since_last_fail,
                "resolved": resolved,
                "stale": stale,
                "classification": _classify(recent_failed, len(rank_dates), streak),
                "trend": _trend(daily_series),
                "daily_series": daily_series,
            }
        )

    # Rank by the recent window; all-history rate and hits break ties.
    scorecards.sort(
        key=lambda s: (
            -s["recent_rate"],
            -s["recent_hits"],
            -s["failure_rate"],
            -s["total_hits"],
        )
    )

    return {
        "meta": {
            "days": days,
            "branch": branch,
            "workflow": workflow,
            "repo": repo,
            "total_runs": total_runs,
            "trend_days": days,
            "recent_runs": len(rank_dates),
            "window_start": all_dates[0],
            "window_end": all_dates[-1],
            "generated": datetime.now(timezone.utc).isoformat(),
        },
        "scorecards": scorecards,
    }
