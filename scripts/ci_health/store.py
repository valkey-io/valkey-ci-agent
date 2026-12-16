"""SQLite-backed history store for Daily CI runs, jobs, and parsed failures."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Dict, List, Optional

from scripts.common.workflow_jobs import FAILED_JOB_CONCLUSIONS

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    run_id        INTEGER PRIMARY KEY,
    repo          TEXT    NOT NULL DEFAULT 'valkey-io/valkey',
    workflow_file TEXT    NOT NULL,
    status        TEXT    NOT NULL,
    event         TEXT    NOT NULL,
    branch        TEXT    NOT NULL,
    commit_sha    TEXT    NOT NULL,
    run_date      TEXT    NOT NULL,
    duration_secs INTEGER
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id     INTEGER PRIMARY KEY,
    run_id     INTEGER NOT NULL REFERENCES workflow_runs(run_id),
    name       TEXT    NOT NULL,
    status     TEXT    NOT NULL,
    conclusion TEXT
);

-- kind: test, cause, sentinel or unattributed (see log_parser.TestFailure).
CREATE TABLE IF NOT EXISTS test_failures (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL REFERENCES jobs(job_id),
    test_name     TEXT    NOT NULL,
    error_summary TEXT    NOT NULL,
    kind          TEXT    NOT NULL DEFAULT 'test',
    UNIQUE(job_id, test_name)
);

-- status: parsed, unparseable, or log_expired (GitHub keeps logs ~90 days).
CREATE TABLE IF NOT EXISTS parse_status (
    job_id    INTEGER PRIMARY KEY REFERENCES jobs(job_id),
    status    TEXT    NOT NULL,
    parsed_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_workflow ON workflow_runs(workflow_file);
CREATE INDEX IF NOT EXISTS idx_runs_date ON workflow_runs(run_date);
CREATE INDEX IF NOT EXISTS idx_runs_status ON workflow_runs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_run ON jobs(run_id);
CREATE INDEX IF NOT EXISTS idx_jobs_conclusion ON jobs(conclusion);
CREATE INDEX IF NOT EXISTS idx_failures_job ON test_failures(job_id);
CREATE INDEX IF NOT EXISTS idx_failures_name ON test_failures(test_name);
"""


_FAILED_SQL = ", ".join(f"'{c}'" for c in sorted(FAILED_JOB_CONCLUSIONS))


def _now_iso() -> str:
    """Return current UTC time as ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


class Cache:
    """SQLite store for workflow runs, jobs, and the failures parsed from their logs.

    Only the parsed failures are kept, never the logs themselves.
    """

    def __init__(self, db_path: str) -> None:
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA_SQL)

    # ------------------------------------------------------------------
    # Workflow Runs
    # ------------------------------------------------------------------

    def has_run(self, run_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM workflow_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return row is not None

    def store_runs(self, runs: List[Dict]) -> None:
        self._conn.executemany(
            """INSERT OR IGNORE INTO workflow_runs
               (run_id, repo, workflow_file, status, event, branch, commit_sha, run_date, duration_secs)
               VALUES (:run_id, :repo, :workflow_file, :status, :event, :branch, :commit_sha, :run_date, :duration_secs)""",
            [
                {
                    "run_id": r["run_id"],
                    "repo": r.get("repo", "valkey-io/valkey"),
                    "workflow_file": r["workflow_file"],
                    "status": r["status"],
                    "event": r["event"],
                    "branch": r["branch"],
                    "commit_sha": r["commit_sha"],
                    "run_date": r["run_date"],
                    "duration_secs": r.get("duration_secs"),
                }
                for r in runs
            ],
        )
        # A run stored while it was still going gets its final status later.
        self._conn.executemany(
            "UPDATE workflow_runs SET status = ?, duration_secs = ? WHERE run_id = ?",
            [(r["status"], r.get("duration_secs"), r["run_id"]) for r in runs],
        )
        self._conn.commit()

    def query_runs(
        self,
        repo: Optional[str] = None,
        workflow: Optional[str] = None,
        status: Optional[str] = None,
        branch: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
    ) -> List[Dict]:
        clauses: List[str] = []
        params: List[object] = []
        if repo is not None:
            clauses.append("repo = ?")
            params.append(repo)
        if workflow is not None:
            clauses.append("workflow_file = ?")
            params.append(workflow)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if branch is not None:
            clauses.append("branch = ?")
            params.append(branch)
        if since is not None:
            clauses.append("run_date >= ?")
            params.append(since)
        if until is not None:
            clauses.append("run_date <= ?")
            params.append(until)

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT run_id, repo, workflow_file, status, event, branch, commit_sha, run_date, duration_secs,"
            # A failed run that says nothing about which tests failed is neither
            # a clean night nor a failure of any test: no stored failure at all
            # (logs expired, or the jobs failed in a setup step), or a failed
            # job whose log was not parsed (not yet, expired, or unreadable).
            " (status = 'failure'"
            "  AND (NOT EXISTS (SELECT 1 FROM jobs j JOIN test_failures tf ON tf.job_id = j.job_id"
            "                   WHERE j.run_id = workflow_runs.run_id)"
            "       OR EXISTS (SELECT 1 FROM jobs j"
            "                  WHERE j.run_id = workflow_runs.run_id AND j.conclusion IN (" + _FAILED_SQL + ")"
            "                    AND NOT EXISTS (SELECT 1 FROM parse_status ps"
            "                                    WHERE ps.job_id = j.job_id AND ps.status = 'parsed')))) AS unknown"
            " FROM workflow_runs"
            + where
            + " ORDER BY run_date DESC"
        )
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------

    def has_jobs_for_run(self, run_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM jobs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return row is not None

    def has_incomplete_jobs(self, run_id: int) -> bool:
        """Return True if any cached job for *run_id* is still in progress."""
        row = self._conn.execute(
            "SELECT 1 FROM jobs WHERE run_id = ? AND status != 'completed' LIMIT 1",
            (run_id,),
        ).fetchone()
        return row is not None

    def store_jobs(self, run_id: int, jobs: List[Dict]) -> None:
        self._conn.executemany(
            """INSERT OR REPLACE INTO jobs
               (job_id, run_id, name, status, conclusion)
               VALUES (:job_id, :run_id, :name, :status, :conclusion)""",
            [
                {
                    "job_id": j["job_id"],
                    "run_id": run_id,
                    "name": j["name"],
                    "status": j["status"],
                    "conclusion": j.get("conclusion"),
                }
                for j in jobs
            ],
        )
        self._conn.commit()

    def get_job_name(self, job_id: int) -> Optional[str]:
        """Return the job name for *job_id*, or None if unknown."""
        row = self._conn.execute(
            "SELECT name FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return row["name"] if row else None

    def query_jobs(self, run_id: int, failed_only: bool = False) -> List[Dict]:
        clauses = ["run_id = ?"]
        params: List[object] = [run_id]
        if failed_only:
            clauses.append(f"conclusion IN ({_FAILED_SQL})")
        where = " WHERE " + " AND ".join(clauses)
        sql = "SELECT job_id, run_id, name, status, conclusion FROM jobs" + where
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Test Failures
    # ------------------------------------------------------------------

    def has_failures_for_job(self, job_id: int) -> bool:
        """True when the job has a parse_status row: parsed, unparseable or log_expired."""
        row = self._conn.execute(
            "SELECT 1 FROM parse_status WHERE job_id = ?", (job_id,)
        ).fetchone()
        return row is not None

    def store_failures(self, job_id: int, failures: List[Dict]) -> None:
        """Replace the job's stored failures with *failures* (a re-parse replaces)."""
        now = _now_iso()
        self._conn.execute("DELETE FROM test_failures WHERE job_id = ?", (job_id,))
        self._conn.executemany(
            """INSERT OR IGNORE INTO test_failures
               (job_id, test_name, error_summary, kind)
               VALUES (:job_id, :test_name, :error_summary, :kind)""",
            [
                {
                    "job_id": job_id,
                    "test_name": f["test_name"],
                    "error_summary": f["error_summary"],
                    "kind": f.get("kind", "test"),
                }
                for f in failures
            ],
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO parse_status (job_id, status, parsed_at) VALUES (?, 'parsed', ?)",
            (job_id, now),
        )
        self._conn.commit()

    def mark_unparseable(self, job_id: int) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO parse_status (job_id, status, parsed_at) VALUES (?, 'unparseable', ?)",
            (job_id, _now_iso()),
        )
        self._conn.commit()

    def mark_log_expired(self, job_id: int) -> None:
        """Record that a job's log is gone from GitHub (~90-day retention).

        Stored in parse_status so the job is never re-fetched; distinct
        from 'unparseable' (log present but no test names recognised).
        A run that has such a job and no stored failure counts as unknown.
        Use it only for an expired log, not for other download errors: a job
        marked here makes its run unknown only while no job of the run has a
        stored failure.
        """
        self._conn.execute(
            "INSERT OR REPLACE INTO parse_status (job_id, status, parsed_at) VALUES (?, 'log_expired', ?)",
            (job_id, _now_iso()),
        )
        self._conn.commit()

    def query_failures(
        self,
        job_id: Optional[int] = None,
        test_name_pattern: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
    ) -> List[Dict]:
        clauses: List[str] = []
        params: List[object] = []

        # Always join with parse_status for date filtering
        base = (
            "SELECT tf.job_id, tf.test_name, tf.error_summary, tf.kind "
            "FROM test_failures tf "
            "JOIN parse_status ps ON tf.job_id = ps.job_id"
        )

        if job_id is not None:
            clauses.append("tf.job_id = ?")
            params.append(job_id)
        if test_name_pattern is not None:
            clauses.append("tf.test_name LIKE ?")
            params.append(test_name_pattern)
        if since is not None:
            clauses.append("ps.parsed_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("ps.parsed_at <= ?")
            params.append(until)

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = base + where
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]
