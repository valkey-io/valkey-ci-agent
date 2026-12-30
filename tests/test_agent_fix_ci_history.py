"""The record in CI of a failed job and its failing tests, as the plan step gathers it and the fix job shows it."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from scripts.agent_fix import ci_history
from scripts.agent_fix.ci_history import find_ci_history, render_ci_history
from scripts.agent_fix.models import CiHistory, CiRun, FailedTest, Failure
from scripts.agent_fix.state import load, save
from tests.git_helpers import commit, git

REPO = "valkey-io/valkey"
JOB = "test-ubuntu-jemalloc"
TEST = FailedTest("Replica reconnects after the primary restarts", "tests/unit/replication.tcl")
_SHOWS_TEST = f"[err]: {TEST.name} in {TEST.file}\n"
_SHOWS_ANOTHER = "[err]: Keys expire on time in tests/unit/expire.tcl\n"


def _job(job_id: int, name: str, conclusion: str = "success", *, attempt: int = 1) -> SimpleNamespace:
    return SimpleNamespace(id=job_id, name=name, conclusion=conclusion, run_attempt=attempt)


def _run(
    run_id: int, day: int, jobs: list[SimpleNamespace], *, rerun_on: int = 0, fork: str = REPO,
) -> SimpleNamespace:
    """A scheduled run of daily.yml on ``unstable``, created on ``day`` of the month; run again on ``rerun_on``."""
    created = datetime(2026, 3, day, 0, 10, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=run_id, created_at=created, run_started_at=created.replace(day=rerun_on or day),
        run_attempt=2 if rerun_on else 1, head_sha=f"{day:040x}", head_branch="unstable", event="schedule",
        path=".github/workflows/daily.yml", workflow_id=7, head_repository=SimpleNamespace(full_name=fork),
        jobs=lambda *, _filter: jobs,
    )


def _github(runs: list[SimpleNamespace], logs: dict[int, str | Exception]):
    """GitHub with ``runs``, newest first, and the job logs it still has; what was asked of it is recorded."""
    asked = SimpleNamespace(listing={}, logs=[])

    def get_runs(**filters):
        asked.listing = filters
        return iter(runs)

    def download_job_log(_repo, job_id):
        asked.logs.append(job_id)
        log = logs.get(job_id, "")
        if isinstance(log, Exception):
            raise log
        return log

    repo = SimpleNamespace(
        get_workflow_run=lambda run_id: next(run for run in runs if run.id == run_id),
        get_workflow=lambda _workflow_id: SimpleNamespace(get_runs=get_runs),
    )
    return SimpleNamespace(get_repo=lambda _name: repo), SimpleNamespace(download_job_log=download_job_log), asked


def _failure(run_id: int, job_id: int) -> Failure:
    return Failure(repo_full_name=REPO, run_id=run_id, head_sha="a" * 40, job_id=job_id, job_name=JOB)


def test_each_run_says_how_the_job_ended_and_in_which_jobs_the_test_failed(tmp_path):
    runs = [
        _run(30, 3, [_job(301, JOB, "failure"), _job(302, "test-ubuntu-tls", "failure"), _job(303, "test-alpine", "failure")]),
        _run(20, 2, [_job(201, JOB), _job(202, "test-ubuntu-tls", "failure"), _job(203, "test-alpine", "cancelled")]),
        _run(10, 1, [_job(101, JOB, "timed_out"), _job(102, "test-ubuntu-tls", "skipped")]),
    ]
    gh, artifacts, asked = _github(runs, {302: _SHOWS_TEST, 303: _SHOWS_ANOTHER, 202: _SHOWS_ANOTHER, 101: _SHOWS_TEST})

    history = find_ci_history(gh, artifacts, _failure(30, 301), (TEST,))

    assert history == CiHistory(
        workflow="daily", event="schedule", branch="unstable", job=JOB, caller="", tests=(TEST,),
        runs=(
            CiRun(run_id=30, created="2026-03-03 00:10", sha=f"{3:040x}", job="failure", failed_in=((JOB, "test-ubuntu-tls"),)),
            CiRun(run_id=20, created="2026-03-02 00:10", sha=f"{2:040x}", job="success", failed_in=((),)),
            CiRun(run_id=10, created="2026-03-01 00:10", sha=f"{1:040x}", job="timed_out", failed_in=((JOB,),)),
        ),
    )
    # Only the runs of the same workflow that the same event started on the same branch, none created later.
    assert asked.listing == {"branch": "unstable", "event": "schedule", "created": "<=2026-03-03T00:10:00Z"}
    # Only a job that failed has its log read, and not the failed job's own, which the tests were read from:
    # the job's log in every run first, then the other jobs'.
    assert asked.logs == [101, 302, 303, 202]
    # The plan carries it to the fix job as JSON.
    save(tmp_path / "history.json", history)
    assert load(tmp_path / "history.json", CiHistory) == history


def test_a_failure_whose_log_names_no_test_has_how_its_job_ended_and_reads_no_log():
    runs = [
        _run(30, 3, [_job(301, JOB, "failure"), _job(302, "test-alpine", "failure")]),
        # Still running, and then not in the run at all: neither is a result.
        _run(20, 2, [_job(201, JOB, "")]),
        _run(10, 1, [_job(102, "test-alpine")]),
    ]
    gh, artifacts, asked = _github(runs, {})

    history = find_ci_history(gh, artifacts, _failure(30, 301), ())

    assert [(run.job, run.failed_in, run.unread) for run in history.runs] == [("failure", (), ()), ("", (), ()), ("", (), ())]
    assert asked.logs == []
    assert f"- 2026-03-02 00:10 run 20 on `{'0' * 12}`: `{JOB}` has no result in this run\n" in render_ci_history("", history)


def test_a_past_failures_record_has_nothing_that_came_after_it():
    """A replay of an old failure is shown what there was to see then."""
    runs = [
        _run(40, 4, [_job(401, JOB, "failure")]),
        # Run again a day after the failure: what it shows now is that later attempt's.
        _run(30, 3, [_job(301, JOB, "failure", attempt=2)], rerun_on=5),
        # Run again before it: its last attempt is what there was to see.
        _run(20, 1, [_job(201, JOB, attempt=2)], rerun_on=2),
        _run(10, 1, [_job(101, JOB)]),
    ]
    gh, artifacts, asked = _github(runs, {301: _SHOWS_TEST})

    history = find_ci_history(gh, artifacts, _failure(40, 401), (TEST,))

    # GitHub is asked for no run created after the failed one.
    assert asked.listing["created"] == "<=2026-03-04T00:10:00Z"
    assert [(run.run_id, run.attempt) for run in history.runs] == [(40, 1), (20, 2), (10, 1)] and asked.logs == []
    assert "- 2026-03-01 00:10 run 20, attempt 2 on " in render_ci_history("", history)


def test_another_forks_branch_of_the_same_name_is_not_in_the_record(monkeypatch):
    """GitHub lists a pull request's runs by the name of its branch, and many forks have a branch of one name."""
    others = [_run(day, day, [_job(day * 100, JOB, "failure")], fork="bob/server") for day in range(28, 8, -1)]
    runs = [_run(300, 30, [_job(301, JOB, "failure")], fork="alice/server"), *others, _run(1, 1, [_job(11, JOB)], fork="alice/server")]
    gh, artifacts, asked = _github(runs, {})

    history = find_ci_history(gh, artifacts, _failure(300, 301), (TEST,))

    # However many of the others' runs are newer than this fork's earlier one.
    assert [run.run_id for run in history.runs] == [300, 1] and asked.logs == []
    # No more of GitHub's list is looked through than a bound.
    monkeypatch.setattr(ci_history, "_SCANNED_RUNS", 5)
    assert [run.run_id for run in find_ci_history(gh, artifacts, _failure(300, 301), (TEST,)).runs] == [300]


def test_a_job_of_a_called_workflow_is_followed_among_its_callers_jobs_and_has_no_commit(tmp_path):
    """A run of every release branch is started on the default branch and calls the scheduled workflow once a
    branch: another branch's job of the same name is another branch's code, and the run's commit is no branch's."""
    ours, theirs = "run-daily-for-release-branches (8.0)", "run-daily-for-release-branches (9.0)"
    runs = [
        _run(20, 8, [
            _job(201, f"{ours} / {JOB}", "failure"), _job(202, f"{ours} / test-alpine", "failure"),
            _job(203, f"{theirs} / {JOB}", "failure"),
        ]),
        _run(10, 1, [_job(101, f"{ours} / {JOB}"), _job(102, f"{theirs} / {JOB}", "failure")]),
    ]
    gh, artifacts, asked = _github(runs, {202: _SHOWS_TEST, 203: _SHOWS_TEST, 102: _SHOWS_TEST})

    history = find_ci_history(gh, artifacts, _failure(20, 201), (TEST,))

    assert (history.job, history.caller) == (JOB, ours)
    assert history.runs == (
        CiRun(run_id=20, created="2026-03-08 00:10", sha="", job="failure", failed_in=((JOB, "test-alpine"),)),
        CiRun(run_id=10, created="2026-03-01 00:10", sha="", job="success", failed_in=((),)),
    )
    assert asked.logs == [202]
    rendered = render_ci_history(str(tmp_path), history)
    assert f"`{JOB}` is a job of the workflow that `{ours}` calls in each run" in rendered
    assert "- 2026-03-08 00:10 run 20 (the failed run): " in rendered
    # Without the commits the runs tested, nothing is listed between them.
    assert "the commits between" not in rendered


def test_a_failed_job_whose_log_was_not_read_is_named_as_that(monkeypatch, caplog):
    runs = [
        _run(30, 3, [_job(301, JOB, "failure"), _job(302, "test-alpine", "failure"), _job(303, "test-ubuntu-tls", "failure")]),
        _run(20, 2, [_job(201, JOB, "failure"), _job(202, "test-alpine", "failure")]),
        _run(10, 1, [_job(101, JOB, "failure"), _job(102, "test-alpine", "failure")]),
    ]
    # The oldest run's log has expired, and one of the newest's cannot be downloaded.
    gh, artifacts, asked = _github(runs, {201: _SHOWS_TEST, 302: RuntimeError("the download failed"), 303: _SHOWS_TEST})
    monkeypatch.setattr(ci_history, "_MAX_LOGS", 4)

    with caplog.at_level(logging.INFO):
        history = find_ci_history(gh, artifacts, _failure(30, 301), (TEST,))

    # The failed job's own log in every run comes before any other job's, and a log that cannot be had costs
    # only itself.
    assert asked.logs == [201, 101, 302, 303]
    assert [(run.failed_in, run.unread) for run in history.runs] == [
        (((JOB, "test-ubuntu-tls"),), ("test-alpine",)), (((JOB,),), ("test-alpine",)), (((),), (JOB, "test-alpine")),
    ]
    assert "Could not read the log of job 302: the download failed" in caplog.text
    assert "  - failed jobs whose log was not read: `test-ubuntu-jemalloc`, `test-alpine`" in render_ci_history("", history)


def test_listing_the_runs_leaves_time_for_their_logs_and_the_lookup_stops_when_its_time_is_up(monkeypatch, caplog):
    runs = [_run(day * 10, day, [_job(day * 100 + 1, JOB, "failure"), _job(day * 100 + 2, "test-alpine", "failure")])
            for day in (3, 2, 1)]
    gh, artifacts, asked = _github(runs, {201: _SHOWS_TEST})
    half = ci_history._LOOKUP_S // 2
    # The time when the lookup starts, before each run's jobs are listed, before the first log is read, and
    # from then on.
    clock = iter([0, 1, 2, half + 1, half + 2])
    monkeypatch.setattr(ci_history, "time", SimpleNamespace(monotonic=lambda: next(clock, ci_history._LOOKUP_S + 1)))

    with caplog.at_level(logging.INFO):
        history = find_ci_history(gh, artifacts, _failure(30, 301), (TEST,))

    assert [(run.run_id, run.failed_in, run.unread) for run in history.runs] == [
        (30, ((JOB,),), ("test-alpine",)), (20, ((JOB,),), ("test-alpine",)),
    ]
    assert asked.logs == [201] and f"Stopped listing the runs before 30 after {half} s" in caplog.text

    # With no log to read, listing has all of the time.
    clock = iter([0, half + 1, half + 2, half + 3])
    assert [run.run_id for run in find_ci_history(gh, artifacts, _failure(30, 301), ()).runs] == [30, 20, 10]


def test_a_record_that_cannot_be_looked_up_is_no_reason_to_fail_the_fix(caplog):
    def unreachable(_name):
        raise RuntimeError("GitHub is down")

    with caplog.at_level(logging.INFO):
        assert find_ci_history(SimpleNamespace(get_repo=unreachable), None, _failure(30, 301), (TEST,)) is None
        # Nor is a failed run that was run again since: its jobs are no longer the ones that failed.
        gh, artifacts, _asked = _github([_run(30, 3, [_job(399, JOB, attempt=2)], rerun_on=4)], {})
        assert find_ci_history(gh, artifacts, _failure(30, 301), (TEST,)) is None

    said = [(record.levelname, record.getMessage()) for record in caplog.records if record.name == ci_history.__name__]
    assert said == [
        ("INFO", "Could not look up the CI history of test-ubuntu-jemalloc: GitHub is down"),
        ("INFO", "Could not look up the CI history of test-ubuntu-jemalloc: run 30 is currently attempt 2, not expected attempt 1"),
    ]


def _history(runs: tuple[CiRun, ...], tests: tuple[FailedTest, ...] = (TEST,)) -> CiHistory:
    return CiHistory(workflow="daily", event="schedule", branch="unstable", job=JOB, caller="", tests=tests, runs=runs)


def _repo(tmp_path) -> tuple[str, list[str]]:
    """A checkout, and its commits oldest first: one to the server, one to a test, one to neither."""
    git(tmp_path, "init", "-q", "-b", "unstable")
    git(tmp_path, "config", "user.name", "T")
    git(tmp_path, "config", "user.email", "t@example.com")
    return str(tmp_path), [
        commit(tmp_path, "README.md", "v1\n", "Start"),
        commit(tmp_path, "src/replication.c", "v1\n", "Send the offset with the reply"),
        commit(tmp_path, "tests/unit/expire.tcl", "v1\n", "Wait for the key to expire"),
        commit(tmp_path, "README.md", "v2\n", "Say how to build"),
    ]


def test_the_commits_between_the_last_run_without_the_failure_and_the_first_with_it_are_listed(tmp_path, monkeypatch):
    repo_dir, (start, server, test, readme) = _repo(tmp_path)
    history = _history((
        CiRun(run_id=40, created="2026-03-04 00:10", sha=readme, job="failure", failed_in=((JOB,),)),
        CiRun(run_id=30, created="2026-03-03 00:10", sha=test, job="success", failed_in=(("test-alpine",),)),
        # Cancelled, so it says neither that the test failed nor that it did not.
        CiRun(run_id=20, created="2026-03-02 00:10", sha=server, job="cancelled", failed_in=((),)),
        CiRun(run_id=10, created="2026-03-01 00:10", sha=start, job="success", failed_in=((),)),
    ))

    rendered = render_ci_history(repo_dir, history)

    assert f"- 2026-03-04 00:10 run 40 (the failed run) on `{readme[:12]}`: `{JOB}` ended as `failure`\n" in rendered
    assert f"- 2026-03-03 00:10 run 30 on `{test[:12]}`: `{JOB}` ended as `success`\n  - the test failed in `test-alpine`" in rendered
    assert "  - the test failed in no job whose log was read\n" in rendered
    assert "This is a record: nothing has decided what it means." in rendered
    assert "\nThe test failed in 1 job of the failed run, and in 1 of 3 earlier runs.\n" in rendered
    # From the run before the first that shows the test failing, in whichever job, to that one.
    assert f"## `{TEST.name}` in `{TEST.file}`: the commits between runs 10 and 30\n" in rendered
    assert f"Run 10 (2026-03-01 00:10, `{start[:12]}`) is the last listed in which `{JOB}` succeeded, or failed" in rendered
    assert f"Run 30 (2026-03-03 00:10, `{test[:12]}`) is the first after it in which a log does." in rendered
    listed = rendered[rendered.index("the commits between"):].splitlines()
    assert [line for line in listed if line.startswith("- ")] == [
        f"- `{test[:12]}` {git(tmp_path, 'show', '-s', '--format=%cs', test)} Wait for the key to expire: changes `tests/`",
        f"- `{server[:12]}` {git(tmp_path, 'show', '-s', '--format=%cs', server)} Send the offset with the reply: changes `src/`",
    ]

    # No more of them than the cap, and the list says that there are more.
    monkeypatch.setattr(ci_history, "_RANGE_COMMITS", 1)
    capped = render_ci_history(repo_dir, history)
    assert "Wait for the key to expire" in capped and "Send the offset" not in capped
    assert "There are more than these 1: the older ones are left out." in capped

    # A pull request's runs are of its head merged into its base branch, which the commits between do not show.
    merged = "tests the pull request's head merged into its base branch"
    assert merged in render_ci_history(repo_dir, replace(history, event="pull_request")) and merged not in rendered


def test_two_runs_of_one_commit_have_no_commit_between_them(tmp_path):
    repo_dir, (start, *_rest) = _repo(tmp_path)
    history = _history((
        CiRun(run_id=20, created="2026-03-02 00:10", sha=start, job="failure", failed_in=((JOB,),)),
        CiRun(run_id=10, created="2026-03-01 00:10", sha=start, job="success", failed_in=((),)),
    ))

    assert render_ci_history(repo_dir, history).endswith("changes `src/` or `tests/`:\n\nThere are none.\n")


def test_a_failure_with_no_test_is_followed_by_how_its_job_ended(tmp_path):
    repo_dir, (start, server, _test, readme) = _repo(tmp_path)
    history = _history((
        CiRun(run_id=30, created="2026-03-03 00:10", sha=readme, job="failure"),
        CiRun(run_id=20, created="2026-03-02 00:10", sha=server, job="failure"),
        CiRun(run_id=10, created="2026-03-01 00:10", sha=start, job="success"),
    ), tests=())

    rendered = render_ci_history(repo_dir, history)

    assert "The failed job's log names no failing test: only how the job ended is listed." in rendered
    assert f"## `{JOB}`: the commits between runs 10 and 20\n" in rendered
    assert f"is the last listed in which `{JOB}` succeeded.\nRun 20 (2026-03-02 00:10, `{server[:12]}`) is the first after it in which it failed." in rendered
    assert "Send the offset with the reply: changes `src/`" in rendered and "Say how to build" not in rendered


def test_commits_the_checkout_lacks_leave_the_runs_without_a_list_between_them(tmp_path, caplog):
    repo_dir, (start, *_rest) = _repo(tmp_path)
    runs = (
        CiRun(run_id=20, created="2026-03-02 00:10", sha="c" * 40, job="failure", failed_in=((JOB,),)),
        CiRun(run_id=10, created="2026-03-01 00:10", sha=start, job="success", failed_in=((),)),
    )

    with caplog.at_level(logging.INFO):
        rendered = render_ci_history(repo_dir, _history(runs))

    assert "run 20 (the failed run)" in rendered and "the commits between" not in rendered
    assert "Could not list the commits between runs 10 and 20" in caplog.text
    # Nor is there one where the failure shows in every run listed, or no record at all.
    assert "the commits between" not in render_ci_history(repo_dir, _history(runs[:1]))
    assert render_ci_history(repo_dir, None) == ""


def test_each_of_several_failing_tests_has_its_own_jobs_and_its_own_runs(tmp_path):
    """A job that has failed one test for weeks fails another for the first time: the two started on different
    commits, and the job did not succeed on either."""
    repo_dir, (start, server, test, readme) = _repo(tmp_path)
    old, new = TEST, FailedTest("Keys expire on time", "tests/unit/expire.tcl")
    beside, file = FailedTest("Keys expire in order", "tests/unit/expire.tcl"), FailedTest("", "tests/unit/dump.tcl")
    history = _history((
        CiRun(run_id=40, created="2026-03-04 00:10", sha=readme, job="failure", failed_in=((JOB,), (JOB, "test-alpine"), (JOB,), (JOB,))),
        CiRun(run_id=30, created="2026-03-03 00:10", sha=test, job="failure", failed_in=((JOB,), (), (), ()), passed=(new, beside)),
        # Its log was not read, so it does not say that the older test did not fail in it.
        CiRun(run_id=20, created="2026-03-02 00:10", sha=server, job="failure", failed_in=((), (), (), ()), unread=(JOB,)),
        CiRun(run_id=10, created="2026-03-01 00:10", sha=start, job="success", failed_in=((), (), (), ())),
    ), tests=(old, new, beside, file))

    rendered = render_ci_history(repo_dir, history)

    assert (
        f"The failing tests: `{old.name}` in `{old.file}`, `{new.name}` in `{new.file}`, "
        f"`{beside.name}` in `{beside.file}`, `{file.file}`\n"
    ) in rendered
    assert f"  - `{old.name}` in `{old.file}` failed in `{JOB}`\n  - `{new.name}` in `{new.file}` failed in `{JOB}`, `test-alpine`\n" in rendered
    # One list for the two that started failing between the same runs. The older one's is from the last run
    # that says it did not fail, past the one whose log was not read.
    assert rendered.count("the commits between") == 3
    both = f"`{new.name}` in `{new.file}`, `{beside.name}` in `{beside.file}`"
    assert f"## {both}: the commits between runs 30 and 40\n" in rendered
    assert f"or failed with a log that shows {both} passing, and in which no log that was read shows {both} failing.\n" in rendered
    # A log does not say of a file whose client timed out that it passed: only the job's success does.
    assert f"## `{file.file}`: the commits between runs 10 and 40\n" in rendered
    assert f"## `{old.name}` in `{old.file}`: the commits between runs 10 and 30\n" in rendered


def test_a_failed_jobs_log_says_which_of_the_tests_passed_in_it():
    """A job can fail before it runs the test, and its log then has nothing of it, or has another file's test of
    the same name: the line that says one passed names no file."""
    instance = FailedTest("Sentinel fails over a stopped primary", "")
    namesake = f"2026-03-02T00:20:00.0000000Z [ok]: {TEST.name} (12 ms)\n"
    passes = f"{namesake}2026-03-02T00:20:01.0000000Z [ 7/91 done]: {TEST.unit} (3 seconds)\n"
    runs = [_run(day * 10, day, [_job(day * 100 + 1, JOB, "failure"), _job(day * 100 + 2, "test-alpine", "failure")])
            for day in (5, 4, 3, 2, 1)]
    gh, artifacts, _asked = _github(runs, {
        401: passes + _SHOWS_ANOTHER + f"09:24:21> {instance.name}: OK\n",
        301: f"{namesake}2026-03-02T00:20:01.0000000Z [1/91 done]: unit/another (3 seconds)\n",
        # Passed in one of the job's steps, and failed in another.
        201: passes + _SHOWS_TEST + f"09:24:21> {instance.name}: OK\n09:25:21> {instance.name}: FAILED: it hung\n",
        # Another job's log says nothing of the failed job.
        101: _SHOWS_ANOTHER, 102: passes,
    })

    # The harness of the sentinel tests names a test's file where it fails, and nowhere that the file is done.
    named = replace(instance, file="tests/sentinel/tests/05-manual.tcl")

    history = find_ci_history(gh, artifacts, _failure(50, 501), (TEST, instance, named))

    assert [run.passed for run in history.runs] == [(), (TEST, instance, named), (), (), ()]
    assert history.runs[3].failed_in == ((JOB,), (JOB,), ())


def test_a_job_that_failed_before_it_ran_the_test_is_no_run_without_the_failure(tmp_path):
    """The commits between were counted from a run whose build had broken, though the test failed in the run before
    it as well: its cause was looked for among commits that came after it."""
    repo_dir, (start, server, test, readme) = _repo(tmp_path)
    history = _history((
        CiRun(run_id=40, created="2026-03-04 00:10", sha=readme, job="failure", failed_in=((JOB,),)),
        CiRun(run_id=30, created="2026-03-03 00:10", sha=test, job="failure", failed_in=((),)),
        CiRun(run_id=20, created="2026-03-02 00:10", sha=server, job="failure", failed_in=((JOB,),)),
        CiRun(run_id=10, created="2026-03-01 00:10", sha=start, job="failure", failed_in=((),), passed=(TEST,)),
    ))

    rendered = render_ci_history(repo_dir, history)

    assert f"  - the test failed in no job whose log was read, and the log of `{JOB}` does not show it passing\n" in rendered
    assert f"  - the test failed in no job whose log was read, and passed in `{JOB}`\n" in rendered
    # From the run whose log shows it passing, past the one that says nothing of it.
    assert rendered.count("the commits between") == 1 and "the commits between runs 10 and 20\n" in rendered
    assert "Send the offset with the reply" in rendered and "Wait for the key to expire" not in rendered
    # With no such run listed, there is nothing to count from.
    assert "the commits between" not in render_ci_history(repo_dir, replace(history, runs=history.runs[:3]))


def test_the_counts_say_where_a_log_was_not_read():
    """A count of the logs that were read is not one of the failures there were."""
    failed = CiRun(
        run_id=40, created="2026-03-04 00:10", sha="", job="failure", failed_in=((JOB,),), unread=("test-alpine", "test-ubuntu-tls"),
    )
    earlier = (
        # A log was not read here either, but another shows the test failing: the count has this run.
        CiRun(run_id=30, created="2026-03-03 00:10", sha="", job="failure", failed_in=((JOB,),), unread=("test-alpine",)),
        CiRun(run_id=20, created="2026-03-02 00:10", sha="", job="success", failed_in=((),), unread=("test-alpine",)),
        CiRun(run_id=10, created="2026-03-01 00:10", sha="", job="success", failed_in=((),)),
    )

    def counted(*runs: CiRun) -> str:
        return next(line for line in render_ci_history("", _history(runs)).splitlines() if line.startswith("The test failed in"))

    assert counted(failed, *earlier) == (
        "The test failed in 1 job of the failed run (the log of 2 more of its failed jobs was not read), and in 1 of 3 "
        "earlier runs (the log of a failed job was not read in 1 of the others)."
    )
    # With every log read there is nothing to add, and one earlier run is one, not "runs".
    assert counted(replace(failed, unread=()), earlier[2]) == (
        "The test failed in 1 job of the failed run, and in 0 of 1 earlier run."
    )


def test_two_tests_of_one_name_are_told_apart_by_their_files():
    """Test files copied from one another keep the names of their tests."""
    here, there = TEST, replace(TEST, file="tests/integration/replication.tcl")
    rendered = render_ci_history("", _history((
        CiRun(run_id=20, created="2026-03-02 00:10", sha="", job="failure", failed_in=((JOB,), (JOB, "test-alpine"))),
    ), tests=(here, there)))

    assert f"`{here.name}` in `{here.file}` failed in 1 job of the failed run." in rendered
    assert f"`{there.name}` in `{there.file}` failed in 2 jobs of the failed run." in rendered
    assert f"  - `{here.name}` in `{here.file}` failed in `{JOB}`\n" in rendered
    assert f"  - `{there.name}` in `{there.file}` failed in `{JOB}`, `test-alpine`\n" in rendered
