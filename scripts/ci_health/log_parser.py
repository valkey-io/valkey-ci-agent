"""Name the failures a Valkey CI job log shows.

The reading is the Test Failure Detector's: ``findings_in_log`` in
``scripts/test_failure_detector/job_failures.py`` returns what runtest and the
gtest binary printed, and the names here are built from those findings the
way ``find_unrecorded_failures`` builds its test failures and job causes. A
failure that has an issue in the detector therefore has the same name here.

Two kinds of row are not in the detector, and ``TestFailure.kind`` says which:

* ``sentinel``: a failed sentinel or legacy-cluster test, which prints
  ``<time>> <name>: FAILED`` and no runtest summary.
* ``unattributed``: a failed job that printed no cause at all, kept as one row
  per job so it stays visible. The detector lists these as unexplained.

A job that failed in a setup step (installing packages, checking out,
uploading results) and printed no cause gets no row.

The other kinds come from the detector's own split: ``test`` is a failure that
names a test and its file, ``cause`` is anything else (an exception, a valgrind
or sanitizer report, a failed C unit test, the shutdown leak check).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

from scripts.common.valkey_ci import strip_log_prefix, test_in_file
from scripts.test_failure_detector.job_failures import (
    LEAK_CHECK_RE,
    SETUP_STEP_RE,
    findings_in_log,
)


@dataclass
class TestFailure:
    """A single failure extracted from a CI job log."""

    test_name: str
    error_summary: str
    kind: str = "test"


# The sentinel and legacy cluster harnesses report ``09:24:21> <name>: FAILED``.
_INSTANCE_FAILURE_RE = re.compile(r"^\d\d:\d\d:\d\d> (?P<name>.+?): FAILED\b")

# Generic CI-runner banners that are never a test identity. Matched
# case-insensitively as substrings.
_GENERIC_NOISE = (
    "clients state report follows",
    "process completed with exit code",
    "the runner has received a shutdown signal",
    "the operation was canceled",
)


def _scrub_volatile(text: str) -> str:
    """Replace run-specific volatile tokens with stable placeholders.

    Two otherwise-identical failures reported on different days must not
    split into separate rows just because a pid, port or address differs.
    """
    s = text
    s = re.sub(r"\d{1,3}(?:\.\d{1,3}){3}:\d+", "<host:port>", s)  # ip:port
    s = re.sub(r"\bpid[:=]\s*\d+", "pid:<pid>", s)  # pid:12345 / pid=12345
    s = re.sub(r"\bpid \d+", "pid <pid>", s)  # pid 12345
    s = re.sub(r"==\d+==", "==<pid>==", s)  # valgrind's pid prefix
    s = re.sub(r"\bProcess \d+", "Process <pid>", s)
    s = re.sub(r"\bsock[0-9a-f]{6,}", "sock<id>", s)  # sock55f0a1b2c3d0
    s = re.sub(r"server\.\d+\.\d+", "server.<pid>.<n>", s)  # tmp dir server.10822.103
    s = re.sub(r"0x[0-9a-fA-F]{4,}", "0x<addr>", s)  # memory addresses
    return s


def _is_valid_test_name(name: str) -> bool:
    """Return False for strings that are not real test identities.

    Filters generic runner banners and volatile-only tokens (e.g. a bare
    ``pid:12345``). Kept deliberately narrow: a genuine test name never
    contains a ``:`` in its name portion, so these rules cannot reject one.
    """
    n = name.strip()
    if not n:
        return False
    low = n.lower()
    if any(sub in low for sub in _GENERIC_NOISE):
        return False
    if n.startswith("pid:") or re.fullmatch(r"pid[:=]\s*\d+", n):
        return False
    return True


def sanitize_cached_failure(test_name: str) -> Optional[str]:
    """Clean a stored failure name for display and for blame.

    * volatile tokens (pids/ports/addresses) are normalized so incidents
      aggregate into one row
    * generic runner banners and volatile-only tokens are dropped (return
      None); the run still shows as failed through its job conclusion

    Returns the cleaned name, or None if the row should be dropped as noise.
    """
    cleaned = _scrub_volatile(test_name)
    if not _is_valid_test_name(cleaned):
        return None
    return cleaned


def parse_job_log(
    raw_log: str, job_name: Optional[str] = None, failed_step: str = ""
) -> List[TestFailure]:
    """Parse a raw CI job log and return the failures it shows.

    *job_name* keys the per-job "unattributed failure" row. *failed_step* is
    the name of the step the job failed in: a job that failed in a setup step
    and printed no failure gets no row.

    Returns an empty list when the log shows no failure.
    """
    if not raw_log or not raw_log.strip():
        return []

    failures: List[TestFailure] = []
    seen: set[str] = set()

    def add(name: str, summary: str, kind: str) -> None:
        name = name.strip()
        if name in seen or not _is_valid_test_name(name):
            return
        seen.add(name)
        failures.append(TestFailure(name, summary.strip(), kind))

    for finding in findings_in_log(raw_log):
        test = test_in_file(finding.data)
        if test is None or finding.status == "exception" or LEAK_CHECK_RE.match(finding.data):
            add(f"[{finding.status}]: {finding.data}", finding.error or finding.data, "cause")
        else:
            add(
                f"{test[0]} in {test[1]}",
                finding.error or f"[{finding.status}]: {finding.data}",
                "test",
            )

    if failures:
        return failures

    plain = [strip_log_prefix(raw) for raw in raw_log.splitlines()]
    for line in plain:
        match = _INSTANCE_FAILURE_RE.match(line)
        if match:
            add(match.group("name"), "FAILED", "sentinel")
    if failures:
        return failures

    error = next((line for line in plain if "##[error]" in line), None)
    if error is not None and not SETUP_STEP_RE.search(failed_step):
        # The job failed and said why nowhere: one row per job keeps it visible.
        bucket = f"{job_name}: unattributed failure" if job_name else "unattributed failure"
        add(bucket, error.split("##[error]", 1)[1], "unattributed")
    return failures
