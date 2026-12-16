"""The parser names failures the way the Test Failure Detector does.

Fixtures are short excerpts of real valkey-io/valkey Daily logs, with the
GitHub timestamp prefix kept on some lines.
"""

from __future__ import annotations

from scripts.ci_health.log_parser import parse_job_log, sanitize_cached_failure

TS = "2026-12-16T01:43:00.1992378Z "


def names(log: str, **kwargs) -> list:
    return [f.test_name for f in parse_job_log(log, **kwargs)]


def kinds(log: str, **kwargs) -> dict:
    return {f.test_name: f.kind for f in parse_job_log(log, **kwargs)}


def test_summary_line_names_test_and_file() -> None:
    log = (
        f"{TS}[ok]: fine (3 ms)\n"
        f"{TS}[err]: ignored inline line in tests/unit/a.tcl\n"
        f"{TS}*** [err]: Slot export fails in tests/unit/cluster/x.tcl\n"
    )
    assert names(log) == ["Slot export fails in tests/unit/cluster/x.tcl"]


def test_inline_err_without_summary_is_not_read() -> None:
    # runtest prints the summary last; the detector reads only that.
    assert names("[err]: A in tests/unit/a.tcl\n") == []


def test_client_timeout_state_is_one_name_per_file() -> None:
    log = "*** [TIMEOUT]: pid:74389 in tests/unit/foo.tcl\n"
    assert names(log) == ["test client timed out in tests/unit/foo.tcl"]


def test_tags_wrapper_is_not_taken_as_the_test_name() -> None:
    log = (
        "[exception]: Executing test client: ERR boom.\n"
        'ERR boom\n    while executing\n"r debug stuff"\n'
        '    ("uplevel" body line 2)\n'
        '"test {Multi Part AOF fails closed} {\n'
        '    ("uplevel" body line 1)\n'
        "    invoked from within\n"
        '"tags {"external:skip"} {\n'
        "    in test at tests/integration/aof-multi-part.tcl:12\n"
        "\n"
    )
    assert names(log) == [
        "Multi Part AOF fails closed in tests/integration/aof-multi-part.tcl"
    ]


def test_exception_without_a_test_is_a_cause_keyed_by_file() -> None:
    log = (
        "[exception]: Executing test client: I/O error reading reply.\n"
        "    in foo at tests/unit/cluster/cluster-migrateslots.tcl:44\n"
    )
    assert names(log) == [
        "[exception]: Executing test client: I/O error reading reply."
        " at tests/unit/cluster/cluster-migrateslots.tcl"
    ]


def test_gtest_failure_names_test_and_assertion_file() -> None:
    log = (
        "[ RUN      ] Suite.Case\n"
        "src/unit/test_foo.cpp:41: Failure\n"
        "[  FAILED  ] Suite.Case (12 ms)\n"
    )
    assert names(log) == ["[err]: Unit test Suite.Case failed in test_foo.cpp"]


def test_passing_crash_report_tests_do_not_make_a_crash_row() -> None:
    log = (
        "[ok]: Crash report generated on SIGABRT (301 ms)\n"
        "# valkey 255.255.255 crashed by signal: 6, si_code: -6\n"
        "##[error]Process completed with exit code 1.\n"
    )
    result = parse_job_log(log, job_name="test-ubuntu")
    assert [(f.test_name, f.kind) for f in result] == [
        ("test-ubuntu: unattributed failure", "unattributed")
    ]


def test_setup_step_failure_gets_no_row() -> None:
    log = "##[error]Unable to download the package\n"
    assert parse_job_log(log, job_name="j", failed_step="Install packages") == []
    assert names(log, job_name="j", failed_step="Run tests") == [
        "j: unattributed failure"
    ]


def test_sentinel_failure_is_named() -> None:
    log = "03:49:26> Sentinel ignores hello messages: FAILED: nope\n"
    assert kinds(log) == {"Sentinel ignores hello messages": "sentinel"}


def test_valgrind_key_is_first_error_and_frames() -> None:
    log = (
        "*** [err]: Valgrind error: ==77== Memcheck, a memory error detector\n"
        "==77== Invalid read of size 8\n"
        "==77==    at 0x4A1: memcpy (x.c:1)\n"
        "==77==    by 0x4A2: sdscat (sds.c:9)\n"
        "==77==    by 0x4A3: main (server.c:7)\n"
    )
    assert names(log) == [
        "[err]: Valgrind error: Invalid read of size 8 at memcpy < sdscat < main"
    ]


def test_leak_check_name_loses_its_pid_for_the_scorecard() -> None:
    log = "*** [err]: Check for memory leaks (pid 4321) in tests/unit/x.tcl\n"
    (name,) = names(log)
    assert sanitize_cached_failure(name) == (
        "[err]: Check for memory leaks (pid <pid>) in tests/unit/x.tcl"
    )


def test_a_failed_c_unit_test_is_a_cause() -> None:
    log = (
        "[ RUN      ] Suite.Case\n"
        "src/unit/test_foo.cpp:41: Failure\n"
        "[  FAILED  ] Suite.Case (12 ms)\n"
    )
    assert kinds(log) == {"[err]: Unit test Suite.Case failed in test_foo.cpp": "cause"}


def test_a_named_test_is_kind_test() -> None:
    log = "*** [err]: Slot export fails in tests/unit/cluster/x.tcl\n"
    assert kinds(log) == {"Slot export fails in tests/unit/cluster/x.tcl": "test"}


def test_the_shutdown_leak_check_is_a_cause_not_a_test() -> None:
    log = "*** [err]: Check for memory leaks (pid 4321) in tests/unit/x.tcl\n"
    assert kinds(log) == {
        "[err]: Check for memory leaks (pid 4321) in tests/unit/x.tcl": "cause"
    }


def test_helper_files_in_an_exception_stack_make_no_row() -> None:
    """An exception whose stack stays in the framework is named by its message only."""
    log = (
        "[exception]: Executing test client: ERR boom.\n"
        " in valkey::__dispatch__ at tests/support/valkey.tcl:116\n"
        " in r at tests/test_helper.tcl:196\n"
        ' (file "tests/helpers/bg_complex_data.tcl" line 7)\n'
        "\n"
    )
    result = parse_job_log(log)
    assert [f.test_name for f in result] == [
        "[exception]: Executing test client: ERR boom."
    ]
    assert not any("tests/" in f.test_name for f in result)


def test_a_log_with_no_failure_has_no_rows() -> None:
    assert parse_job_log("") == []
    assert parse_job_log("   \n") == []
    assert parse_job_log("[ok]: fine (3 ms)\nAll tests passed without errors!\n") == []


def test_volatile_pids_are_scrubbed_for_display() -> None:
    assert sanitize_cached_failure("pid:12345") is None
    assert sanitize_cached_failure("##[error]Process completed with exit code 1.") is None
    assert sanitize_cached_failure("A in tests/x.tcl (pid 77 at 10.0.0.1:6379)") == (
        "A in tests/x.tcl (pid <pid> at <host:port>)"
    )


def test_sentinel_lines_are_read_only_when_runtest_printed_no_finding() -> None:
    log = (
        "03:49:26> Sentinel ignores hello messages: FAILED: nope\n"
        "*** [err]: Slot export fails in tests/unit/cluster/x.tcl\n"
    )
    assert kinds(log) == {"Slot export fails in tests/unit/cluster/x.tcl": "test"}


def _detector_names(log: str) -> list:
    """What the detector files for one failed job with this log."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from scripts.test_failure_detector.job_failures import find_unrecorded_failures

    client = MagicMock()
    client.download_job_log.return_value = log
    job = SimpleNamespace(
        id=1, name="test-valgrind", conclusion="failure", html_url="u",
        steps=[SimpleNamespace(name="test", conclusion="failure")],
    )
    tests, causes = find_unrecorded_failures(client, "valkey-io/valkey", {}, jobs=[job])
    return [f"{t.test_name} in {t.test_file}" for t in tests] + [c.summary[0] for c in causes]


def test_names_and_ids_equal_the_detectors_on_one_log() -> None:
    from scripts.ci_health.fingerprint import fingerprint_for_name
    from scripts.test_failure_detector.issue_renderer import fingerprint_for

    log = (
        f"{TS}*** [TIMEOUT]: pid:74389 in tests/integration/repl.tcl\n"
        f"{TS}*** [err]: Slot export fails in tests/unit/cluster/x.tcl\n"
        f"{TS}*** [err]: Check for memory leaks (pid 4321) in tests/unit/y.tcl\n"
        f"{TS}*** [err]: Valgrind error: ==77== Memcheck, a memory error detector\n"
        f"{TS}==77== Invalid read of size 8\n"
        f"{TS}==77==    at 0x4A1: memcpy (x.c:1)\n"
        f"{TS}==77==    by 0x4A2: sdscat (sds.c:9)\n"
        f"{TS}[exception]: Executing test client: ERR boom.\n"
        f"{TS} in r at tests/unit/z.tcl:12\n"
        "\n"
    )
    mine = parse_job_log(log, job_name="test-valgrind")
    assert sorted(f.test_name for f in mine) == sorted(_detector_names(log))
    # A row the detector files as a test has the detector's id.
    from scripts.common.valkey_ci import test_in_file
    from scripts.test_failure_detector.parse_failures import UniqueFailure

    for failure in mine:
        if failure.kind == "test":
            name, file = test_in_file(failure.test_name)
            assert fingerprint_for_name(failure.test_name) == fingerprint_for(
                UniqueFailure(test_name=name, test_file=file)
            )
    assert {f.test_name for f in mine if f.kind == "test"} == {
        "test client timed out in tests/integration/repl.tcl",
        "Slot export fails in tests/unit/cluster/x.tcl",
    }


def test_valgrind_banner_reports_with_different_pids_are_one_name() -> None:
    def name(pid: int) -> str:
        log = f"*** [err]: Valgrind error: =={pid}== Memcheck, a memory error detector\n"
        (row,) = parse_job_log(log)
        return sanitize_cached_failure(row.test_name)

    assert name(10502) == name(99001) == "[err]: Valgrind error: ==<pid>== Memcheck, a memory error detector"
