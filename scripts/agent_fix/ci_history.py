"""The record in CI of a failed job and its failing tests, for the fix agent.

Whoever meets a failing test asks first since when it has failed, in which
jobs it fails and in which it does not, and what was merged just before it
started. The log of the one failed job answers none of that, and the agent
can look nothing up: the fix job has no GitHub token and its sessions cannot
run git. So the plan step reads the last runs of the failed job's workflow
(:func:`find_ci_history`), and the fix job adds from its checkout the commits
between two of them (:func:`render_ci_history`).

The result is a record for the agent and its reviewer, never a finding:
nothing here says why a test fails, or which commit made it fail.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from itertools import islice
from typing import Any

from scripts.agent_fix.github_runs import timestamp, workflow_file
from scripts.agent_fix.models import CiHistory, CiRun, FailedTest, Failure
from scripts.common.git_clone import is_full_sha
from scripts.common.github_client import retry_github_call
from scripts.common.proc import git_output
from scripts.common.valkey_ci import (
    failed_instance_tests_in_log,
    failed_tests_in_log,
    parse_result_line,
    strip_log_prefix,
)
from scripts.common.workflow_jobs import FAILED_JOB_CONCLUSIONS, jobs_for_run_attempt

logger = logging.getLogger(__name__)

# How many runs are listed, the failed one included, and how many job logs are read for them.
_MAX_RUNS = 14
_MAX_LOGS = 40
# How many of the runs GitHub lists under the branch's name are looked through for them: other forks have
# a branch of the same name.
_SCANNED_RUNS = 100
# The whole lookup's time, which the plan job's own limit has to leave room for. Listing the runs' jobs has
# half of it when there are logs to read after: a run of every release branch has several hundred jobs,
# and listing them took half a minute a run.
_LOOKUP_S = 3 * 60
# How many of the commits between two runs are listed.
_RANGE_COMMITS = 30
# How the sentinel and legacy cluster harnesses report a test that passed (tests/instances.tcl).
_INSTANCE_OK_RE = re.compile(r"^\d\d:\d\d:\d\d> (?P<name>.+?): OK$")
# How runtest reports that it is through with a test file (tests/test_helper.tcl).
_FILE_DONE_RE = re.compile(r"^\[\s*\d+/\d+ done\]: (?P<unit>\S+)")


def find_ci_history(
    gh: Any, artifact_client: Any, failure: Failure, tests: tuple[FailedTest, ...],
) -> CiHistory | None:
    """How ``failure``'s job ended, and where ``tests`` failed, in the last runs of its workflow; None when
    they cannot be looked up.

    The runs are the failed one and those created before it that the same
    event started on the same branch of the same repository, ``_MAX_RUNS``
    in all. The record is as of the failure, so that an old failure can be
    replayed with what there was to see then: no run created later is
    listed, and none run again since. Whether a test failed in a job, and
    whether it passed in the failed job, is read from the job's log, as the
    engine reads the failed job's, and only a job that failed has its log
    read: the failed job's own in every run first, then the others', newest
    run first, ``_MAX_LOGS`` at most. A failed job whose log was not read, or
    could not be, is named as that, never passed over. The lookup has
    ``_LOOKUP_S``: it lists the runs it can in its share of that, and reads
    the logs it can in the rest.
    """
    try:
        return _find(gh, artifact_client, failure, tests)
    except Exception as exc:  # noqa: BLE001 - without it the agent simply is not shown one
        logger.info("Could not look up the CI history of %s: %s", failure.job_name, exc)
        return None


def _find(gh: Any, artifact_client: Any, failure: Failure, tests: tuple[FailedTest, ...]) -> CiHistory:
    listing_s = _LOOKUP_S // 2 if tests else _LOOKUP_S
    listed_by = time.monotonic() + listing_s
    stop = listed_by + _LOOKUP_S - listing_s
    repo_full_name = failure.repo_full_name

    def _fetch() -> tuple[Any, list[Any]]:
        repo = gh.get_repo(repo_full_name)
        failed = repo.get_workflow_run(failure.run_id)
        # By the branch the run was started on, which is how GitHub lists runs and not always what it tested.
        named = repo.get_workflow(failed.workflow_id).get_runs(
            branch=failed.head_branch, event=failed.event, created=f"<={failed.created_at:%Y-%m-%dT%H:%M:%SZ}",
        )
        before = (
            run for run in islice(named, _SCANNED_RUNS)
            if int(run.id) != failure.run_id
            # A pull request from another fork may have a branch of the same name.
            and _head_repository(run) == _head_repository(failed)
            # One run again since the failure shows what was not there to see then.
            and timestamp(run.run_started_at) <= timestamp(failed.run_started_at)
        )
        return failed, list(islice(before, _MAX_RUNS - 1))

    failed, before = retry_github_call(_fetch, description=f"list the runs up to {failure.run_id}")
    own = jobs_for_run_attempt(gh, repo_full_name, failure.run_id, run_attempt=failure.run_attempt)
    name = next((str(job.name) for job in own if int(job.id) == failure.job_id), "")
    if not name:
        raise LookupError(f"run {failure.run_id} has no job {failure.job_id}")
    # A job of a workflow the run calls is named ``caller / job``. Its siblings are that caller's jobs, and
    # it tests what the caller hands it: a run of every release branch is started on the default branch.
    caller, separator, job_name = name.rpartition(" / ")
    prefix = caller + separator

    listed: list[tuple[Any, list[Any]]] = []
    for run in (failed, *before):
        if time.monotonic() > listed_by:
            logger.info("Stopped listing the runs before %d after %d s", failure.run_id, listing_s)
            break
        jobs = own if run is failed else jobs_for_run_attempt(
            gh, repo_full_name, int(run.id), run_attempt=int(run.run_attempt),
        )
        listed.append((run, [job for job in jobs if str(job.name).startswith(prefix)]))

    failed_in: list[list[list[str]]] = [[[] for _ in tests] for _ in listed]
    passed: list[tuple[FailedTest, ...]] = [() for _ in listed]
    unread: list[list[str]] = [[] for _ in listed]
    to_read = sorted(
        (
            (index, job) for index, (_run, jobs) in enumerate(listed) for job in jobs
            if tests and str(getattr(job, "conclusion", "") or "") in FAILED_JOB_CONCLUSIONS
        ),
        # The failed job's own log in every run first: what the cap leaves unread is then other jobs of the
        # oldest runs, and not since when this job has failed the test.
        key=lambda item: (str(item[1].name) != name, item[0]),
    )
    read = 0
    for index, job in to_read:
        if int(job.id) == failure.job_id:
            # The log ``tests`` were read from.
            failing = set(tests)
        else:
            log = ""
            if read < _MAX_LOGS and time.monotonic() < stop:
                read += 1
                try:
                    log = str(artifact_client.download_job_log(repo_full_name, int(job.id)) or "")
                except Exception as exc:  # noqa: BLE001 - the other logs are read all the same
                    logger.info("Could not read the log of job %d: %s", int(job.id), exc)
            if not log:
                unread[index].append(str(job.name).removeprefix(prefix))
                continue
            failing = _failing(log)
            if str(job.name) == name:
                # By its name alone too, which is all the sentinel harness gives of one that failed.
                passed[index] = tuple(
                    test for test in _passing(log, tests) if not failing & {test, FailedTest(test.name, "")}
                )
        for at, test in enumerate(tests):
            if test in failing:
                failed_in[index][at].append(str(job.name).removeprefix(prefix))
    logger.info("CI history of %s: %d run(s) listed, %d job log(s) read", failure.job_name, len(listed), read)
    return CiHistory(
        workflow=workflow_file(failed), event=str(failed.event), branch=str(failed.head_branch),
        job=job_name, caller=caller, tests=tests,
        runs=tuple(
            CiRun(
                run_id=int(run.id),
                created=f"{run.created_at:%Y-%m-%d %H:%M}",
                sha="" if caller else str(run.head_sha),
                job=next((str(getattr(job, "conclusion", "") or "") for job in jobs if str(job.name) == name), ""),
                failed_in=tuple(tuple(jobs_of_test) for jobs_of_test in failed_in[index]),
                passed=passed[index],
                unread=tuple(unread[index]),
                attempt=int(run.run_attempt),
            )
            for index, (run, jobs) in enumerate(listed)
        ),
    )


def _head_repository(run: Any) -> str:
    return str(getattr(getattr(run, "head_repository", None), "full_name", "") or "")


def _failing(log: str) -> set[FailedTest]:
    """The tests ``log`` shows failing, each as the engine names one of the failed job's (``engine.failed_tests``)."""
    return {
        *(FailedTest.from_report(name, file) for name, file in failed_tests_in_log(log)),
        *(FailedTest(name, "") for name in failed_instance_tests_in_log(log)),
    }


def _passing(log: str, tests: tuple[FailedTest, ...]) -> tuple[FailedTest, ...]:
    """Those of ``tests`` that ``log`` shows passing.

    The line that says so names no file, and test files share names: one of
    runtest's counts only where the log also says that the test's file is
    done. The sentinel and legacy cluster harnesses say nothing of that.
    """
    names, by_instances, done = set(), set(), set()
    for line in log.splitlines():
        plain = strip_log_prefix(line)
        result = parse_result_line(line)
        if result is not None and result.status == "ok":
            names.add(result.name)
        elif instance := _INSTANCE_OK_RE.match(plain):
            by_instances.add(instance.group("name"))
        elif file := _FILE_DONE_RE.match(plain):
            done.add(file.group("unit"))
    return tuple(
        test for test in tests
        if test.name in by_instances or test.name in names and (test.is_unit_test or test.unit in done)
    )


def render_ci_history(repo_dir: str, history: CiHistory | None) -> str:
    """Markdown for the agent: each run of ``history``, then the commits between two of them.

    The two are the last listed run in which a failing test did not fail and
    the first after it in which it did (:func:`_turn`), for each test, where
    the record has each run's commit and the checkout has both.
    ``_RANGE_COMMITS`` of them at most, each with whether it changes ``src/``
    or ``tests/``: the agent cannot run git, and the list says when there are
    more.
    """
    if history is None or not history.runs:
        return ""
    job = f"`{history.job}`"
    named = ", ".join(_named(test) for test in history.tests)
    lines = [
        "# The failure's record in CI",
        "",
        f"The failed run and the runs of the workflow `{history.workflow}` created before it that",
        f"`{history.event}` started on `{history.branch}`, {len(history.runs)} in all, newest first. Older runs are",
        "not listed, nor is one that was run again after the failed run; a run that was run again before it",
        f"is listed as its last attempt. Each with when it was created, its commit, how the job that failed, {job},",
        "ended in it, and the jobs whose log shows a failing test failing. Only the log of a job that failed",
        "or timed out is read: a job that succeeded did not fail the test, and may not have run it, and the",
        f"log of a job that was cancelled is not read. Where {job} failed without failing the test, the list says",
        "whether its log shows the test passing: a job that failed before it ran the test says nothing about",
        "it. This is a record: nothing has decided what it means.",
        "",
        f"The failing test{'s' if len(history.tests) > 1 else ''}: {named}" if named
        else "The failed job's log names no failing test: only how the job ended is listed.",
        *_in_short(history),
    ]
    if history.caller:
        lines += [
            "",
            f"{job} is a job of the workflow that `{history.caller}` calls in each run. Only that caller's jobs",
            "are listed, and no commit: a called workflow is handed the branch it checks out, which need not be",
            f"`{history.branch}`, where the runs were started.",
        ]
    elif history.event.startswith("pull_request"):
        lines += [
            "",
            "A run that a pull request starts tests the pull request's head merged into its base branch. The",
            "commit given is that head: what the base branch gained between two runs is not listed.",
        ]
    lines.append("")
    for run in history.runs:
        again = f", attempt {run.attempt}" if run.attempt > 1 else ""
        which = " (the failed run)" if run is history.runs[0] else ""
        on = f" on `{run.sha[:12]}`" if run.sha else ""
        ended = f"ended as `{run.job}`" if run.job else "has no result in this run"
        lines.append(f"- {run.created} run {run.run_id}{again}{which}{on}: {job} {ended}")
        for test, jobs in zip(history.tests, run.failed_in):
            what = "the test" if len(history.tests) == 1 else _named(test)
            where = ", ".join(f"`{name}`" for name in jobs) or "no job whose log was read"
            own = ""
            if run.job in FAILED_JOB_CONCLUSIONS and history.job not in (*jobs, *run.unread):
                own = f", and passed in {job}" if test in run.passed else f", and the log of {job} does not show it passing"
            lines.append(f"  - {what} failed in {where}{own}")
        if run.unread:
            lines.append(f"  - failed jobs whose log was not read: {', '.join(f'`{name}`' for name in run.unread)}")
    # One list for the tests that share its two runs: several often start failing in one run.
    turns: dict[tuple[CiRun, CiRun], list[int]] = {}
    for at in range(len(history.tests)) or (-1,):
        turn = _turn(history, at)
        if turn is not None and is_full_sha(turn[0].sha) and is_full_sha(turn[1].sha):
            turns.setdefault(turn, []).append(at)
    for (last, first), of in turns.items():
        tests = ", ".join(_named(history.tests[at]) for at in of if at >= 0)
        lines += _between(repo_dir, job, tests, last, first)
    return "\n".join(lines) + "\n"


def _in_short(history: CiHistory) -> list[str]:
    """Markdown lines: for each failing test, how many jobs of the failed run and how many earlier runs it failed in.

    Counted from the list that follows, which has a line for each run with
    its jobs' names. Beside each count, what it may lack: the failed jobs of
    the failed run whose log was not read, and the earlier runs that have one
    and show the test failing in no other.
    """
    failed, earlier = history.runs[0], history.runs[1:]
    lines = []
    for at, test in enumerate(history.tests):
        what = "The test" if len(history.tests) == 1 else _named(test)
        jobs = len(failed.failed_in[at])
        line = f"{what} failed in {jobs} job{'' if jobs == 1 else 's'} of the failed run"
        line += f" (the log of {len(failed.unread)} more of its failed jobs was not read)" if failed.unread else ""
        if earlier:
            before = sum(1 for run in earlier if run.failed_in[at])
            unread = sum(1 for run in earlier if run.unread and not run.failed_in[at])
            line += f", and in {before} of {len(earlier)} earlier run{'' if len(earlier) == 1 else 's'}"
            line += f" (the log of a failed job was not read in {unread} of the others)" if unread else ""
        lines.append(line + ".")
    return lines and ["", *lines]


def _named(test: FailedTest) -> str:
    """``test`` by its name and file, or by the one of them it has."""
    return f"`{test.name}` in `{test.file}`" if test.name and test.file else f"`{test.name or test.file}`"


def _turn(history: CiHistory, at: int) -> tuple[CiRun, CiRun] | None:
    """The last listed run in which a failure did not show, and the first after it in which it did; or None.

    The failure is of the test at ``at`` of ``history.tests``. It shows in a
    run where a job's log shows the test failing, and did not where the
    failed job succeeded, or failed with a log that shows the test passing.
    With -1, for a failure whose log names no test, it is the job's own. A
    run the job was not in, did not finish in, or failed in before it ran the
    test, says neither.
    """
    first = None
    for run in history.runs:
        if at < 0:
            shows, clear = run.job in FAILED_JOB_CONCLUSIONS, run.job == "success"
        else:
            shows = bool(run.failed_in[at])
            clear = run.job == "success" or history.tests[at] in run.passed
        if shows:
            first = run
        elif clear and first is not None:
            return run, first
    return None


def _between(repo_dir: str, job: str, tests: str, last: CiRun, first: CiRun) -> list[str]:
    """Markdown lines: the commits ``first``'s commit has and ``last``'s lacks, newest first; none when git cannot say.

    ``tests`` are the tests the two runs are the turn of, as they are
    written; "" when they are the turn of ``job`` itself.
    """
    try:
        output = git_output(
            repo_dir, "log", "--no-merges", f"--max-count={_RANGE_COMMITS + 1}", "--name-only",
            "--format=%x00%H %cs %s", f"{last.sha}..{first.sha}",
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        # A commit the checkout does not have: a pull request's earlier head, say.
        logger.info("Could not list the commits between runs %d and %d: %s", last.run_id, first.run_id, exc)
        return []
    lines = [
        "",
        f"## {tests or job}: the commits between runs {last.run_id} and {first.run_id}",
        "",
        f"Run {last.run_id} ({last.created}, `{last.sha[:12]}`) is the last listed in which {job} succeeded"
        + (f", or failed with a log that shows {tests} passing, and in which no log that was read shows {tests} failing."
           if tests else "."),
        f"Run {first.run_id} ({first.created}, `{first.sha[:12]}`) is the first after it in which "
        + ("a log does." if tests else "it failed."),
        "The commits the second run's commit has and the first's lacks, newest first, each with whether it",
        "changes `src/` or `tests/`:",
        "",
    ]
    entries = output.split("\x00")[1:]
    for entry in entries[:_RANGE_COMMITS]:
        header, *files = (line for line in entry.splitlines() if line.strip())
        sha, _, rest = header.partition(" ")
        changed = [f"`{root}`" for root in ("src/", "tests/") if any(file.startswith(root) for file in files)]
        lines.append(f"- `{sha[:12]}` {rest}: changes {' and '.join(changed) or 'neither'}")
    if not entries:
        lines.append("There are none.")
    if len(entries) > _RANGE_COMMITS:
        lines += ["", f"There are more than these {_RANGE_COMMITS}: the older ones are left out."]
    return lines
