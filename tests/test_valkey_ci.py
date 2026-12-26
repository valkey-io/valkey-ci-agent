from __future__ import annotations

from types import SimpleNamespace

import pytest

from scripts.common.valkey_ci import (
    FILE_TIMEOUT_TEST_NAME,
    ResultLine,
    Source,
    failed_tests_in_log,
    parse_result_line,
    source_for_run,
)


@pytest.mark.parametrize(("event", "path", "expected"), [
    ("schedule", ".github/workflows/daily.yml", Source.DAILY),
    ("schedule", ".github/workflows/weekly.yml", None),
    ("pull_request", ".github/workflows/daily.yml", None),
    ("schedule", ".github/workflows/ci.yml", None),
])
def test_a_run_is_daily_only_when_scheduled(event, path, expected):
    assert source_for_run(SimpleNamespace(event=event, path=path)) is expected


def test_a_failed_c_unit_test_is_read_from_the_log_by_name_and_file():
    log = (
        "2026-10-19T20:57:53.81Z [ RUN      ] Crc64Test.TestCrc64\n"
        "2026-10-19T20:57:53.81Z /__w/valkey/valkey/src/unit/test_crc64.cpp:29: Failure\n"
        "2026-10-19T20:57:53.81Z Expected equality of these values:\n"
        "2026-10-19T20:57:53.81Z test_helpers.h:12: Failure\n"
        "2026-10-19T20:57:53.81Z [  FAILED  ] Crc64Test.TestCrc64 (0 ms)\n"
        "2026-10-19T20:57:53.81Z [ RUN      ] Sizes/HashtableTest.Grow/2\n"
        "2026-10-19T20:57:53.81Z [       OK ] Sizes/HashtableTest.Grow/2 (12 ms)\n"
        "2026-10-19T20:57:53.81Z [  FAILED  ] Crc64Test.TestCrc64\n"  # the closing list, not a second failure
        "2026-10-19T20:57:53.81Z [err]: TTL in tests/unit/expire.tcl\n"
    )

    assert failed_tests_in_log(log) == [("Crc64Test.TestCrc64", "test_crc64.cpp"), ("TTL", "tests/unit/expire.tcl")]
    assert parse_result_line("[       OK ] Sizes/HashtableTest.Grow/2 (12 ms)") == ResultLine("ok", "Sizes/HashtableTest.Grow/2")
    assert parse_result_line("[  FAILED  ] Crc64Test.TestCrc64 (0 ms)") == ResultLine("err", "Crc64Test.TestCrc64")
    assert parse_result_line("[  FAILED  ] Crc64Test.TestCrc64") is None


def _trace(*frames: str) -> str:
    """A run that ended on an exception, with the stack trace the test suite prints after it."""
    return "\n".join((
        "2026-12-24T09:24:37.50Z [exception]: Executing test client: I/O error reading reply.",
        "2026-12-24T09:24:37.50Z I/O error reading reply",
        "2026-12-24T09:24:37.50Z     while executing",
        '2026-12-24T09:24:37.50Z "R 3 DEBUG LOADAOF"',
        '2026-12-24T09:24:37.50Z     ("uplevel" body line 38)',
        *(f"2026-12-24T09:24:37.50Z {frame}" for frame in frames),
        '2026-12-24T09:24:37.50Z     (file "tests/unit/cluster/cluster-migrateslots.tcl" line 2724)',
        "2026-12-24T09:24:37.50Z     invoked from within",
        '2026-12-24T09:24:37.50Z "source $path"',
        '2026-12-24T09:24:37.50Z     (file "tests/test_helper.tcl" line 201)',
        "Killing still running Valkey server 44692",
    ))


def test_a_test_an_exception_ended_is_read_from_its_stack_trace():
    """An exception ends the run with no ``[err]`` line, so the job was read as naming no test: nothing was
    searched for an open fix of it, and no command ran it."""
    file = "tests/unit/cluster/cluster-migrateslots.tcl"
    quoted = _trace('"test "BGREWRITEAOF during slot import preserves keys" {', "        # Disable RDB preamble...")
    assert failed_tests_in_log(quoted) == [("BGREWRITEAOF during slot import preserves keys", file)]
    assert failed_tests_in_log(_trace('"test {PSYNC2 #3899 regression: setup} {')) == [("PSYNC2 #3899 regression: setup", file)]

    # The innermost test frame is the one the error was raised in.
    nested = _trace('"test "inner" {', '    (procedure "run_case" line 4)', '"test "outer" {')
    assert failed_tests_in_log(nested) == [("inner", file)]
    # Raised while a cluster or a server was set up, outside any test; or in a test whose name the file builds.
    assert failed_tests_in_log(_trace('"cluster_setup 3 3 6 continuous_slot_allocation default_replica_allocation"')) == []
    assert failed_tests_in_log(_trace('"test "Migrate slots in $mode mode" {')) == []
    assert failed_tests_in_log(_trace('"test "Field [expr {$i + 1}] expires" {')) == []


def test_failed_tests_are_read_from_a_job_log_once_each():
    log = (
        "2026-10-15T01:33:46.2219673Z [err]: INCREX BYFLOAT overflow [curr_val, 0] in tests/unit/type/incr.tcl\n"
        "Expected '-1' to be equal to '60'\n"
        "[TIMEOUT]: clients state report follows. in tests/unit/other.tcl\n"
        "[err]: pid:74389 in tests/unit/dump.tcl\n"
        "*** [err]: INCREX BYFLOAT overflow [curr_val, 0] in tests/unit/type/incr.tcl\n"
    )
    assert failed_tests_in_log(log) == [
        ("INCREX BYFLOAT overflow [curr_val, 0]", "tests/unit/type/incr.tcl"),
        ("clients state report follows.", "tests/unit/other.tcl"),
        # A client that timed out outside a test is keyed by its file, as the
        # detector files it.
        (FILE_TIMEOUT_TEST_NAME, "tests/unit/dump.tcl"),
    ]


@pytest.mark.parametrize(("line", "expected"), [
    ("2026-10-15T00:18:04.03Z [ok]: First server should be a replica (1061 ms)",
     ("ok", "First server should be a replica", "")),
    ("[err]: INCREX overflow [curr_val, 0] in tests/unit/type/incr.tcl",
     ("err", "INCREX overflow [curr_val, 0]", "tests/unit/type/incr.tcl")),
    ("*** [TIMEOUT]: slow test in tests/unit/a.tcl", ("TIMEOUT", "slow test", "tests/unit/a.tcl")),
    ("[exception]: Executing test client: broken pipe", ("exception", "", "")),
    # gtest-parallel, as make test-unit runs the C unit tests: one line per test process.
    ("[3/20] Crc64Test.TestCrc64 (12 ms)", ("ok", "Crc64Test.TestCrc64", "")),
    ("[4/20] Crc64Test.TestCrc64 returned with exit code 1 (12 ms)", ("err", "Crc64Test.TestCrc64", "")),
    ("[5/20] Crc64Test.TestCrc64 killed by signal SIGSEGV (12 ms)", ("err", "Crc64Test.TestCrc64", "")),
    ("[  TIMEOUT ] Crc64Test.TestCrc64 timed out after 300 s", ("TIMEOUT", "Crc64Test.TestCrc64", "")),
])
def test_runtest_result_lines_parse(line, expected):
    result = parse_result_line(line)
    assert (result.status, result.name, result.file) == expected
    assert parse_result_line("make: *** [all] Error 2") is None


def test_sentinel_and_legacy_cluster_failures_are_read_by_name() -> None:
    """Their harness names no file: ``09:24:21> <name>: FAILED: <why>`` (valkey job 129734399755)."""
    from scripts.common.valkey_ci import failed_instance_tests_in_log

    log = (
        "2026-11-10T09:24:21.1104887Z 09:24:21> SENTINEL SIMULATE-FAILURE command metadata: OK\n"
        "2026-11-10T09:24:21.1514151Z 09:24:21> SENTINEL SIMULATE-FAILURE valkey-cli hint: FAILED: caught an error in the test \n"
        "2026-11-10T09:24:21.1514999Z ==75987==ERROR: LeakSanitizer: detected memory leaks\n"
        "2026-11-10T09:24:22.0000000Z 09:24:22> SENTINEL SIMULATE-FAILURE valkey-cli hint: FAILED: caught an error in the test \n"
        "2026-11-10T09:25:05.1444444Z 09:25:05> Cluster should eventually be up again: FAILED: timeout\n"
    )

    assert failed_instance_tests_in_log(log) == [
        "SENTINEL SIMULATE-FAILURE valkey-cli hint", "Cluster should eventually be up again",
    ]
    assert failed_instance_tests_in_log("[err]: INCR fails in tests/unit/type/incr.tcl\n") == []
