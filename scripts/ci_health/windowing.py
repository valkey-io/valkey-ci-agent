"""Run selection and column keying shared by the blame and scorecard views.

The history of the nightly Daily workflow is an ordered series of nights, one
per calendar day, keyed ``YYYY-MM-DD``. The key sorts in chronological order
and is safe as a dict key, so all downstream logic (timeline maps, ``key <
onset`` comparisons, credible-interval series) works on plain strings.
"""

from __future__ import annotations

from typing import Dict, List

# Only a run that ended in one of these says whether the tests passed. A
# cancelled or skipped run has no verdict, and a run that never finished is not
# over, so none of them is a clean night.
SETTLED_STATUSES = ("success", "failure")

# Only the nightly schedule is a Daily night. A manual run (workflow_dispatch)
# tests whatever ref its author chose.
NIGHTLY_EVENT = "schedule"


def run_key(run: Dict) -> str:
    """Column key for a run: its calendar date."""
    return run["run_date"][:10]


def select_runs(all_runs: List[Dict]) -> List[Dict]:
    """Return the nights that count, oldest first, one per calendar day.

    A night counts when its run was scheduled, ended in ``success`` or
    ``failure``, and is not ``unknown``: a failed run whose job logs have
    expired and that has no stored failure says nothing about any test, so it
    must not read as a clean night. The first run seen per day is kept.
    """
    counted = [
        r
        for r in all_runs
        if r["event"] == NIGHTLY_EVENT
        and r["status"] in SETTLED_STATUSES
        and not r.get("unknown")
    ]
    counted.sort(key=lambda r: (r["run_date"], r["run_id"]))
    seen: set = set()
    out: List[Dict] = []
    for r in counted:
        day = run_key(r)
        if day in seen:
            continue
        seen.add(day)
        out.append(r)
    return out
