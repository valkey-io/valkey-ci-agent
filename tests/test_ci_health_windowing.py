"""Tests for which runs count as nights."""

from scripts.ci_health.windowing import run_key, select_runs


def _run(run_id, date, status="success", event="schedule", **extra):
    return {"run_id": run_id, "run_date": f"{date}T06:00:00Z", "status": status, "event": event, **extra}


def test_only_scheduled_success_and_failure_runs_count():
    runs = [
        _run(1, "2026-12-01", "success"),
        _run(2, "2026-12-02", "failure"),
        _run(3, "2026-12-03", "cancelled"),
        _run(4, "2026-12-04", "skipped"),
        _run(5, "2026-12-05", "in_progress"),
        _run(6, "2026-12-06", "success", event="workflow_dispatch"),
        _run(7, "2026-12-07", "failure", unknown=1),
        _run(8, "2026-12-08", "failure", unknown=0),
    ]
    assert [r["run_id"] for r in select_runs(runs)] == [1, 2, 8]


def test_the_first_counted_run_of_a_day_is_kept_and_a_manual_one_does_not_hide_it():
    runs = [
        _run(10, "2026-12-01", "success", event="workflow_dispatch"),
        _run(11, "2026-12-01", "cancelled"),
        _run(12, "2026-12-01", "failure"),
        _run(13, "2026-12-01", "success"),
    ]
    assert [r["run_id"] for r in select_runs(runs)] == [12]


def test_runs_are_oldest_first_and_keyed_by_date():
    runs = [_run(2, "2026-12-02"), _run(1, "2026-12-01")]
    selected = select_runs(runs)
    assert [run_key(r) for r in selected] == ["2026-12-01", "2026-12-02"]
