# CI health

Valkey's Daily CI gives every test a verdict every night, and the
[Test Failure Detector](test-failure-detector.md) turns each failing test into
an issue. What neither of them keeps is the history: how often a test has
failed over the last month, whether it is flaky or simply broken, and which
commits turned it from green to red. CI health is that history. It records
every night of the Daily workflow on `unstable` in a local store and computes
per-test statistics over it.

## Status

This is the statistics layer only. It reads and writes a SQLite file and never
calls GitHub, so it is tested without stubs. The workflow that fills the store
from Daily runs, the published dashboard and JSON, and the Slack report follow
as separate changes. The design is in
[issue 115](https://github.com/valkey-io/valkey-ci-agent/issues/115). This first
version covers the Daily workflow on `unstable` only; the per-commit CI and
release-branch views can follow.

## What it computes

The store keeps runs, their jobs, and the failures parsed from each failed
job's log. It never keeps the logs themselves, so the file stays small.

A night counts when its run was scheduled and ended in `success` or `failure`.
Manual runs and cancelled, skipped or unfinished runs have no place in the
history. A failed run that says nothing about which tests failed is `unknown`
and is left out instead of counting as a clean night: it has no stored failure
at all (the logs expired, or its jobs failed in a setup step), or one of its
failed jobs has no parsed log (not yet, expired, or unreadable). Storing the
failures of a job again replaces the ones stored before, so a parser change
applies to the jobs parsed after it; older nights keep their old names.

The log parser reads a failed job's log with the detector's own reader,
`findings_in_log` in `scripts/test_failure_detector/job_failures.py`, and names
each finding the way the detector does, so a failure that has a detector issue
has the same name here. It adds two kinds of row the detector does not file: a
failed sentinel or legacy-cluster test, and one `unattributed failure` row for a
failed job that printed no cause. A job that failed in a setup step gets no row.

A scorecard per test gives its current streak, failure rate, trend, and a
classification: `persistent` when it fails at least half of its last 30 runs or
has failed every run for several consecutive days, `rare` when it failed on at
most one of them, and `flaky` for everything in between. The class and the sort
order use the last 30 runs, so a test fixed long ago drops down the list; the
rate over all history is kept for context. The bands are counts rather than a
rate threshold because with one run a day the smallest nonzero rate is one
over the number of runs counted.

Blame finds each test's latest green-to-red switch: the last run it passed and
the run it then failed, and the commits between those two heads. The failure
that sets the onset is not counted as evidence that the regression persists;
only the runs after it are. How sure it is
that this is a regression rather than the test's usual flakiness comes from a
Beta-Bernoulli model: the test's baseline failure rate is learned from its own
history before the onset, and the confidence is how surprising the failures
after the onset are under that baseline. Blame takes the commit comparison
through a `CommitComparer` protocol, so the statistics have no GitHub
dependency; the sync change supplies the real comparer.

## Shared failure identity

A scorecard row and the detector's issue for the same failure should share one
id, so the dashboard can link to the issue and the issue can link back to the
history. `fingerprint.py` is that contract, and it reaches the detector's key
through the detector's own functions rather than a copied formula.

The detector keys a `[TEST-FAILURE]` issue by the `(test_name, test_file)` pair
runtest prints as `<name> in tests/<file>.tcl`. An attributed display name is
split with the detector's `test_in_file`, which folds a test client's `pid:NNN`
and `port NNN` state the same way, and hashed with
`issue_renderer.fingerprint_for`.

Any other display name (a cause such as an exception or a valgrind report, or a
per-job `unattributed failure` row) gets a ci_health-local id under its own
namespace element. It is stable for deep links and can never collide with a
detector id, but it is not one.

## Where the code lives

```text
scripts/ci_health/
  store.py        SQLite history: runs, jobs, parsed failures
  log_parser.py   names a job log's failures from the detector's reader
  fingerprint.py  the detector's [TEST-FAILURE] key, reached through the
                  detector's own functions, so a scorecard row and its
                  issue share one id
  scorecard.py    per-test streak, failure rate, classification, trend
  blame.py        green-to-red onset per test, commit range, confidence
  stats.py        Beta-Bernoulli regression confidence
  windowing.py    which runs count as nights, and their date keys
```

Tests live in `tests/test_ci_health_*.py`, one module per source module.
