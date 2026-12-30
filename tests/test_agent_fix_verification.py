from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from scripts.agent_fix import verification as verification_mod
from scripts.agent_fix.models import FailedTest
from scripts.agent_fix.verification import (
    LOOPS,
    JobCommands,
    TestRun,
    VerifyPlan,
    build_plan,
    crash_named,
    failure_report,
    frames_named_in,
    loop_counts,
    plan_for,
    ran_tests,
    shows_failure_of,
    without_crash_lines,
)
from scripts.common.text_utils import strip_ansi

TEST = FailedTest("INCREX BYFLOAT overflow preserves existing TTL", "tests/unit/type/incr.tcl")
UNIT_TEST = FailedTest("Crc64Test.TestCrc64", "src/unit/test_crc64.cpp")


@pytest.fixture
def checkout(tmp_path):
    (tmp_path / "runtest").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_helper.tcl").write_text("} elseif {$opt eq {--fastfail}} {\n", encoding="utf-8")
    return str(tmp_path)


def test_without_the_jobs_commands_plain_make_and_runtest_loop_only_the_failing_test(checkout):
    plan = plan_for(checkout, (TEST,), scheduled=True)

    assert plan.command(20) == (
        'make -j"$(getconf _NPROCESSORS_ONLN)" && ./runtest --dump-logs --accurate --single unit/type/incr '
        "--only 'INCREX BYFLOAT overflow preserves existing TTL' --fastfail --loops 20 --timeout 600"
    )
    assert "plain make and runtest" in plan.notes[-1]


def test_a_pr_run_does_not_use_accurate(checkout):
    assert "--accurate" not in plan_for(checkout, (TEST,), scheduled=False).test


def test_a_timed_out_client_without_a_test_name_runs_its_whole_file(checkout):
    plan = plan_for(checkout, (FailedTest("", TEST.file),), scheduled=False)

    assert "--only" not in plan.test and "--single unit/type/incr" in plan.test
    assert "whole files run" in plan.notes[0]


@pytest.mark.parametrize("tests", [
    (),
    (FailedTest("failover", "tests/sentinel/tests/05-manual.tcl"),),  # another harness
    (FailedTest("x", "tests/unit/../../../../tmp/e.tcl"),),  # leaves the suite
])
def test_only_main_suite_tests_are_planned(checkout, tests):
    assert plan_for(checkout, tests, scheduled=True) is None

    plan = plan_for(checkout, (TEST, *tests), scheduled=True)
    assert plan.tests == (TEST,) and "sentinel" not in plan.test and "../" not in plan.test


def _gtest_checkout(checkout, *, parallel=True):
    (Path(checkout) / "src" / "unit").mkdir(parents=True)
    (Path(checkout) / "src" / "unit" / "Makefile").write_text("test-unit:\n", encoding="utf-8")
    if parallel:
        (Path(checkout) / "deps" / "gtest-parallel").mkdir(parents=True)
        (Path(checkout) / "deps" / "gtest-parallel" / "gtest_parallel.py").write_text("", encoding="utf-8")


def test_a_c_unit_test_is_repeated_by_name_the_way_the_job_ran_it(checkout):
    """Through gtest-parallel, one process per test, with the job's own test arguments."""
    _gtest_checkout(checkout)
    job = JobCommands(build="make all-with-unit-tests SERVER_CFLAGS='-Werror'", runtest="./runtest --dump-logs",
                      unittest="make test-unit accurate=1")

    plan = plan_for(checkout, (UNIT_TEST, TEST), scheduled=True, job=job)

    assert plan.command(20) == (
        "make -j\"$(getconf _NPROCESSORS_ONLN)\" all-with-unit-tests SERVER_CFLAGS='-Werror' && "
        '{ test -x ./src/unit/valkey-unit-gtests || make -j"$(getconf _NPROCESSORS_ONLN)" all-with-unit-tests; } && '
        "(cd src/unit && python3 ../../deps/gtest-parallel/gtest_parallel.py ./valkey-unit-gtests "
        "--timeout_per_test 300 --repeat=20 --gtest_filter=Crc64Test.TestCrc64 -- --accurate)"
    )
    assert plan.tests == (UNIT_TEST,) and plan.notes == () and not plan.valgrind
    # gtest-parallel's own lines, and the binary's for a failed test, are what its runs report.
    assert plan.failed(TestRun(passed=False, output="", report="[  FAILED  ] Crc64Test.TestCrc64 (0 ms)"))
    assert plan.failed(TestRun(passed=False, output="", report="[1/20] Crc64Test.TestCrc64 killed by signal SIGSEGV (3 ms)"))
    assert plan.ran(TestRun(passed=True, output="", report="[20/20] Crc64Test.TestCrc64 (1 ms)"))
    assert not plan.ran(TestRun(passed=True, output="", report="[1/1] Other.Test (0 ms)"))
    # Several unit tests: one filter.
    two = plan_for(checkout, (UNIT_TEST, FailedTest("Sizes/HashtableTest.Grow/2", "test_hashtable.cpp")), scheduled=True)
    assert "--gtest_filter=Crc64Test.TestCrc64:Sizes/HashtableTest.Grow/2 " in two.test


def test_the_jobs_unit_test_arguments_and_make_variables_are_kept_apart(checkout):
    """A large-memory test skips itself without --large-memory; a 32-bit gtest needs the job's libraries."""
    _gtest_checkout(checkout)
    job = JobCommands(
        build="make 32bit SERVER_CFLAGS='-Werror'", runtest="./runtest",
        unittest='make test-unit large_memory=1 seed=7 GTEST_LIBS="/usr/lib32/libgtest.a /usr/lib32/libgmock.a"',
    )

    plan = plan_for(checkout, (UNIT_TEST,), scheduled=True, job=job)

    # The job's build names no unit tests, but makes them: nothing is rebuilt as 64-bit.
    assert plan.build == (
        "make -j\"$(getconf _NPROCESSORS_ONLN)\" 32bit SERVER_CFLAGS='-Werror' && { test -x ./src/unit/valkey-unit-gtests || "
        "make -j\"$(getconf _NPROCESSORS_ONLN)\" all-with-unit-tests 'GTEST_LIBS=/usr/lib32/libgtest.a /usr/lib32/libgmock.a'; }"
    )
    assert plan.test.endswith("-- --large-memory --seed 7)")
    without = plan_for(checkout, (UNIT_TEST,), scheduled=True, job=JobCommands(build="make", runtest="./runtest"))
    assert "--" not in without.test.split("--gtest_filter")[1] and "was not found" in without.notes[0]


def test_a_gtest_runs_output_is_read_the_way_runtests_is(checkout):
    """What run_test_command keeps of the output (failure_report) is what the plan judges."""
    _gtest_checkout(checkout)
    plan = plan_for(checkout, (UNIT_TEST,), scheduled=True)
    failing = (
        "[==========] Running 1 test from 1 test suite.\n[ RUN      ] Crc64Test.TestCrc64\n"
        "src/unit/test_crc64.cpp:29: Failure\nExpected equality of these values:\n"
        "[  FAILED  ] Crc64Test.TestCrc64 (0 ms)\n[  FAILED  ] 1 test, listed below:\n"
        "[  FAILED  ] Crc64Test.TestCrc64\n 1 FAILED TEST\n"
        "[1/1] Crc64Test.TestCrc64 returned with exit code 1 (2 ms)\nFAILED TESTS (1/1):\n       2 ms: Crc64Test.TestCrc64\n"
    )
    passing = "[1/2] Other.Test (3 ms)\n[2/2] Crc64Test.TestCrc64 (1 ms)\n"
    hung = "\x1b[31m[  TIMEOUT ]\x1b[0m Crc64Test.TestCrc64 timed out after 300 s\n"
    unrelated = "[ RUN      ] Other.Test\n[       OK ] Other.Test (1 ms)\n"

    assert plan.failed(TestRun(passed=False, output=failing, report=failure_report(failing)))
    assert plan.ran(TestRun(passed=True, output=passing, report=failure_report(passing)))
    assert plan.failed(TestRun(passed=False, output=hung, report=failure_report(strip_ansi(hung))))
    assert not plan.ran(TestRun(passed=True, output=unrelated, report=failure_report(unrelated)))
    assert not plan.failed(TestRun(passed=False, output="make: *** No rule", report=failure_report("make: *** No rule")))


def test_without_gtest_parallel_the_binary_repeats_in_one_process_and_no_gtest_means_no_plan(checkout):
    assert plan_for(checkout, (UNIT_TEST,), scheduled=True) is None  # no src/unit/Makefile: an older harness
    _gtest_checkout(checkout, parallel=False)

    plan = plan_for(checkout, (UNIT_TEST,), scheduled=False, job=JobCommands(build="make", runtest="./runtest"))

    assert plan.build == 'make -j"$(getconf _NPROCESSORS_ONLN)" && { test -x ./src/unit/valkey-unit-gtests || make -j"$(getconf _NPROCESSORS_ONLN)" all-with-unit-tests; }'
    assert plan.test == "./src/unit/valkey-unit-gtests --gtest_filter=Crc64Test.TestCrc64 --gtest_repeat=\0loops\0"
    assert any("no gtest-parallel" in note for note in plan.notes)


def test_the_jobs_own_runtest_watchdog_is_kept_up_to_the_cap(checkout):
    """A valgrind job's 2400s is kept: lowered to 600s, slow tests timed out instead of failing as CI did."""
    def plan(runtest):
        return plan_for(checkout, (TEST,), scheduled=True, job=JobCommands(build="make", runtest=runtest))

    assert plan("./runtest --timeout 300 --dump-logs").test.endswith("--timeout 300")
    assert plan("./runtest --dump-logs").test.endswith("--timeout 600")
    valgrind = plan("./runtest --valgrind --clients 1 --timeout 2400 --dump-logs")
    assert valgrind.test.endswith("--timeout 2400") and valgrind.notes == ()
    longer = plan("./runtest --timeout 3600 --dump-logs")
    assert longer.test.endswith("--timeout 2400")
    assert longer.notes == ("The job's --timeout 3600 was lowered to 2400s for verification: "
                            "a test that times out at 2400s may be slow here, not hung.",)


def test_there_is_no_plan_without_runtest(tmp_path):
    assert plan_for(str(tmp_path / "missing"), (TEST,), scheduled=True) is None


# --- results ----------------------------------------------------------------

PLAN = VerifyPlan(build="make", test=f"./runtest --loops {LOOPS}", tests=(TEST,))
PASS = TestRun(passed=True, output="all passed", report=f"[ok]: {TEST.name} (5 ms)")
FAIL = TestRun(passed=False, output="", report=f"[err]: {TEST.name} in {TEST.file}")
BROKEN = TestRun(passed=False, output="tclsh: command not found")


def _runner(*results):
    calls = []
    queue = iter(results)

    def run(command, timeout):
        calls.append(command)
        return next(queue)

    run.calls = calls
    return run


def _deadline(seconds=3600):
    return time.monotonic() + seconds


HARNESS_EXCEPTION = """\
# Failed opening Unix socket: unix socket path too long (289), must be under 104
[exception]: Executing test client: error flushing "sock820d74890": broken pipe.
    invoked from within
"send_data_packet $::test_server_fd done "$__testname""
"""


def test_an_exception_inside_the_test_is_its_failure():
    output = (
        "[exception]: Executing test client: I/O error reading reply.\n"
        f'"test "{TEST.name}" {{\n'
    )
    assert shows_failure_of(failure_report(output), (TEST,))


def test_only_the_planned_tests_failing_counts():
    other = "[err]: Some other test in tests/unit/type/incr.tcl"
    mine = f"[err]: {TEST.name} in {TEST.file}"
    assert not shows_failure_of(failure_report(other), (TEST,))
    assert shows_failure_of(failure_report(mine), (TEST,))
    # A client timeout outside any named test is a timeout in its file, not
    # any other test failing there.
    whole_file = (FailedTest("", TEST.file),)
    assert not shows_failure_of(failure_report(other), whole_file)
    assert shows_failure_of(failure_report(f"[TIMEOUT]: pid:4242 in {TEST.file}"), whole_file)
    assert shows_failure_of("*** [err]: Valgrind error in tests/unit/type/incr.tcl", (TEST,))
    assert not shows_failure_of(failure_report("make: *** [Makefile:6: all] Error 2"), (TEST,))


def test_the_loops_a_test_failed_are_counted_once_each():
    """A run to the end prints one line for each loop that passed, and one or two for each that failed."""
    passed, failed = f"[ok]: {TEST.name} (12 ms)\n", f"[err]: {TEST.name} in {TEST.file}\n"

    assert loop_counts(failure_report(passed * 37 + failed * 3), TEST, 40) == (3, 40)
    assert loop_counts(failure_report(passed * 40), TEST, 40) == (0, 40)
    # runtest lists every failure again when it ends.
    listed = "!!! WARNING The following tests failed:\n\n" + f"*** {failed}\n" * 3
    assert loop_counts(failure_report(passed * 37 + failed * 3 + listed), TEST, 40) == (3, 40)
    # Another test failing in the same file is not this one failing.
    other = "[err]: Some other test in tests/unit/type/incr.tcl\n"
    assert loop_counts(failure_report(passed * 40 + other), TEST, 40) == (0, 40)
    # runtest's watchdog ends the whole run: the loops after it did not run.
    hung = f"[TIMEOUT]: {TEST.name} in {TEST.file}\n"
    assert loop_counts(failure_report(passed * 5 + hung), TEST, 40) == (1, 6)
    # gtest-parallel prints a failed run's own line, then one of its own.
    unit_passed = "[1/40] Crc64Test.TestCrc64 (1 ms)\n"
    unit_failed = "[  FAILED  ] Crc64Test.TestCrc64 (0 ms)\n[3/40] Crc64Test.TestCrc64 returned with exit code 1 (2 ms)\n"
    assert loop_counts(failure_report(unit_passed * 38 + unit_failed * 2), UNIT_TEST, 40) == (2, 40)
    # A test its file runs more than once a loop has no count of loops.
    assert loop_counts(failure_report(passed * 79 + failed), TEST, 40) == (0, 79)


def test_runtest_reports_a_hang_well_inside_the_verification_reserve(checkout):
    from scripts.agent_fix.engine import _VERIFY_RESERVE_S

    valgrind = JobCommands(build="make valgrind", runtest="./runtest --valgrind --timeout 2400")
    for job in (None, valgrind):
        test = plan_for(checkout, (TEST,), scheduled=True, job=job).test
        watchdog = int(test.rsplit("--timeout ", 1)[1].split()[0])  # runtest takes the last
        assert watchdog < _VERIFY_RESERVE_S - 5 * 60, job


def test_a_renamed_or_sibling_test_is_not_the_failing_test():
    renamed = f"[ok]: {TEST.name} (deflaked) (12 ms)"
    sibling = f"[err]: {TEST.name} again in {TEST.file}"

    assert not ran_tests(renamed, (TEST,))
    assert not shows_failure_of(sibling, (TEST,))
    assert shows_failure_of(f"[TIMEOUT]: {TEST.name} in {TEST.file}", (TEST,))


def test_a_branch_without_fastfail_runs_its_loops_to_the_end(checkout):
    (Path(checkout) / "tests" / "test_helper.tcl").write_text("} elseif {$opt eq {--loops}} {\n", encoding="utf-8")

    plan = plan_for(checkout, (TEST,), scheduled=False)

    assert "--fastfail" not in plan.test
    assert "no --fastfail" in " ".join(plan.notes)


def test_an_ok_line_from_an_earlier_loop_does_not_make_a_harness_exception_its_failure():
    report = failure_report(f"[ok]: {TEST.name} (12 ms)\n" + HARNESS_EXCEPTION)

    assert not shows_failure_of(report, (TEST,))


def test_a_test_name_with_braces_is_quoted_not_formatted(checkout):
    braced = FailedTest("HSET with {tag} key and {loops}", TEST.file)

    command = plan_for(checkout, (braced,), scheduled=False).command(7)

    assert "--only 'HSET with {tag} key and {loops}'" in command
    assert "--loops 7" in command


def test_a_file_with_run_solo_loops_one_client_at_a_time(checkout):
    (Path(checkout) / "tests" / "unit" / "type").mkdir(parents=True)
    (Path(checkout) / TEST.file).write_text('run_solo {defrag} {\n    test "x" {}\n}\n', encoding="utf-8")

    plan = plan_for(checkout, (TEST,), scheduled=False)

    assert plan.test.endswith("--clients 1")
    assert "run_solo" in " ".join(plan.notes)


_LARGE = FailedTest("ZINTERCARD with a 4GiB set member", TEST.file)
_BESIDE_IT = FailedTest("INCR of a missing key", TEST.file)


def _large_memory_checkout(checkout, monkeypatch, gib):
    """A file whose second block is tagged large-memory, as Valkey writes one, on a machine with ``gib`` GiB."""
    (Path(checkout) / "tests" / "unit" / "type").mkdir(parents=True)
    (Path(checkout) / TEST.file).write_text(
        'start_server {tags {"incr"}} {\n'
        f'    test "{_BESIDE_IT.name}" {{\n        assert_equal 1 [r incr k]\n    }}\n'
        '}\n\n'
        'run_solo {incr-large-memory} {\n'
        'start_server [list overrides [list save ""] tags {"large-memory"}] {\n'
        f'    test {{{_LARGE.name}}} {{\n        r config set proto-max-bulk-len 10000000000 ;#10gb\n    }}\n'
        '}\n'
        '}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(verification_mod, "_memory_gib", lambda: gib)


def test_a_test_tagged_large_memory_is_run_with_the_option_that_runs_it(checkout, monkeypatch):
    """runtest skips a block tagged large-memory without --large-memory: the command passed without running the
    test, which was sent back as a name the command could not select, and a bug that shows only over 4 GiB was
    refused for it."""
    _large_memory_checkout(checkout, monkeypatch, 15.6)

    plan = plan_for(checkout, (_LARGE,), scheduled=False)

    # One copy at a time, as Valkey's own job for these tests runs them: several would not fit.
    assert plan.test.endswith(f"--loops {LOOPS} --timeout 600 --large-memory --clients 1")
    assert "tagged large-memory, so it runs with --large-memory" in " ".join(plan.notes)
    # Whichever command reaches the test runs it: its own block, and its file.
    assert "--large-memory" in plan.fallback.test and "--large-memory" in plan.fallback.fallback.test
    assert not verification_mod.lacks_memory(checkout, (_LARGE,))
    # A job that passes the option is run as it is.
    job = JobCommands(build="make", runtest="./runtest --clients 1 --large-memory --tags large-memory")
    assert plan_for(checkout, (_LARGE,), scheduled=True, job=job).test.count("--large-memory") == 1
    # A test beside the tagged block, and the file run whole, run as the job runs them: without it.
    for other in (_BESIDE_IT, FailedTest("", TEST.file)):
        assert "--large-memory" not in plan_for(checkout, (other,), scheduled=False).test


def test_a_large_memory_test_is_not_run_where_the_memory_for_it_is_not_there(checkout, monkeypatch):
    """The kernel ending the run for want of memory would be read as the test failing."""
    _large_memory_checkout(checkout, monkeypatch, 7.0)

    assert plan_for(checkout, (_LARGE,), scheduled=False) is None
    assert verification_mod.lacks_memory(checkout, (_BESIDE_IT, _LARGE)) == (
        "`ZINTERCARD with a 4GiB set member` runs only with `--large-memory`, and this machine has 7 GiB of memory, "
        "less than the 15 GiB such a test is sized for, so no command here can run it."
    )
    # A little under is under, and is not rounded up to what it is said to be less than.
    monkeypatch.setattr(verification_mod, "_memory_gib", lambda: 14.9)
    assert "this machine has 14 GiB of memory, less than the 15 GiB" in verification_mod.lacks_memory(checkout, (_LARGE,))
    # What needs no such memory is planned as ever, and so is the test in a job that itself passes the option.
    assert plan_for(checkout, (_BESIDE_IT,), scheduled=False) is not None and not verification_mod.lacks_memory(checkout, (_BESIDE_IT,))
    job = JobCommands(build="make", runtest="./runtest --clients 1 --large-memory --tags large-memory")
    assert plan_for(checkout, (_LARGE,), scheduled=True, job=job) is not None


# Tests tagged in their own arguments, in a block that is not tagged, beside tests that are not.
_TAGGED_THEMSELVES = r'''run_solo {bitops-large-memory} {
start_server {tags {"bitops"}} {
    test "BIT pos larger than UINT_MAX" {
        set bytes [expr (1 << 29) + 1]
        r setbit mykey [expr (1 << 32)] 1
        if {$::accurate} {
            for {set i 0} {$i < 64} {incr i} {
                r setrange mykey [expr $i * (1 << 23)] "\xFF"
            }
        }
        r del mykey
    } {1} {large-memory}

    test "SETBIT values larger than UINT32_MAX and lzf_compress/lzf_decompress correctly" {
        r setbit mykey [expr (1 << 35)] 1
        r debug reload ;# lzf_compress/lzf_decompress when RDB saving/loading.
        r del mykey
    } {1} {large-memory needs:debug}

    test {Test LPUSH and LPOP on plain nodes over 4GB} {
        r lpush lst 9
        assert_equal [r rpop lst] "9"
   } {} {large-memory}

    test {EVAL - JSON string encoding a string larger than 2GB} {
        run_script {
            local s = string.rep("a", 1024 * 1024 * 1024)
            return #cjson.encode(s..s..s)
        } 0
    } {3221225474} {large-memory} ;# length includes two double quotes at both ends

    test {Module stream XADD big fields doesn't create empty key} {
        r write "*4\r\n\$10\r\nstream.add\r\n\$8\r\nmystream\r\n\$5\r\nfield\r\n"
        catch {
            write_big_bulk 1073741824 ;#1gb
        } err
        assert {$err eq "ERR StreamAdd failed"}
    } {OK} {large-memory}

    test {FUNCTION - function stats reloaded correctly from rdb} {
        r debug reload
        r function stats
    } {running_script {} engines {LUA {libraries_count 2 functions_count 3}}} {large-memory needs:debug}

    test {SETBIT against non-existing key} {
        r setbit mykey 1 1
    } {0} ;# after the tests tagged {large-memory}

    test {GETBIT against string-encoded key} {
        r getbit mykey 0
    } {0} {needs:debug}

    test {BITCOUNT returns 0 against non existing key} {
        assert {[r bitcount no-key] == 0}
    }
}
} ;#run_solo
'''


@pytest.mark.parametrize(("name", "large"), [
    ("BIT pos larger than UINT_MAX", True),
    ("SETBIT values larger than UINT32_MAX and lzf_compress/lzf_decompress correctly", True),
    ("Test LPUSH and LPOP on plain nodes over 4GB", True),
    ("EVAL - JSON string encoding a string larger than 2GB", True),
    ("Module stream XADD big fields doesn't create empty key", True),
    ("FUNCTION - function stats reloaded correctly from rdb", True),
    # The result a test expects is not its tags, nor is a comment after it, and its tags may be others.
    ("SETBIT against non-existing key", False),
    ("GETBIT against string-encoded key", False),
    ("BITCOUNT returns 0 against non existing key", False),
])
def test_a_test_tagged_large_memory_in_its_own_arguments_is_run_with_the_option_too(checkout, monkeypatch, name, large):
    """A test's own tags follow its body and the result it expects. One tagged there, in a block that is not, was
    skipped by the command that was to run it, and its author was told not to rename, skip or tag out the test."""
    (Path(checkout) / "tests" / "unit" / "type").mkdir(parents=True)
    (Path(checkout) / TEST.file).write_text(_TAGGED_THEMSELVES, encoding="utf-8")
    monkeypatch.setattr(verification_mod, "_memory_gib", lambda: 15.6)

    plan = plan_for(checkout, (FailedTest(name, TEST.file),), scheduled=False)

    assert ("--large-memory" in plan.test) is large


def test_a_c_unit_test_that_skips_itself_without_large_memory_is_run_with_the_argument(checkout, monkeypatch):
    """Without it such a test skips itself, which reads as a pass. One that only takes its size from it ran in the
    job that failed, at the size it is run at again."""
    _gtest_checkout(checkout)
    (Path(checkout) / UNIT_TEST.file).write_text(
        "TEST(Crc64Test, Small) {\n    size_t count = large_memory ? 7000 : 400;\n    EXPECT_EQ(1, 1);\n}\n\n"
        'TEST(Crc64Test, TestCrc64) {\n    if (!large_memory) GTEST_SKIP() << "Skipping large memory test";\n}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(verification_mod, "_memory_gib", lambda: 15.6)

    assert plan_for(checkout, (UNIT_TEST,), scheduled=False).test.endswith("--gtest_filter=Crc64Test.TestCrc64 -- --large-memory)")
    assert "--large-memory" not in plan_for(checkout, (FailedTest("Crc64Test.Small", UNIT_TEST.file),), scheduled=False).test
    monkeypatch.setattr(verification_mod, "_memory_gib", lambda: 7.0)
    assert plan_for(checkout, (UNIT_TEST,), scheduled=False) is None


def test_a_large_memory_c_unit_test_is_repeated_one_at_a_time(checkout, monkeypatch):
    """gtest-parallel starts the repeats side by side, in the memory one of them is sized for."""
    _gtest_checkout(checkout)
    (Path(checkout) / UNIT_TEST.file).write_text(
        "TEST(Crc64Test, Small) {\n    EXPECT_EQ(1, 1);\n}\n\n"
        'TEST(Crc64Test, TestCrc64) {\n    if (!large_memory) GTEST_SKIP() << "Skipping large memory test";\n}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(verification_mod, "_memory_gib", lambda: 15.6)
    one_at_a_time = f"./valkey-unit-gtests --workers 1 --timeout_per_test 300 --repeat={LOOPS} "
    small = FailedTest("Crc64Test.Small", UNIT_TEST.file)

    assert one_at_a_time in plan_for(checkout, (UNIT_TEST,), scheduled=False).test
    # Where the job passes the option itself, too: its tests are as large.
    job = JobCommands(build="make", runtest="./runtest", unittest="make test-unit large_memory=1")
    assert one_at_a_time in plan_for(checkout, (small,), scheduled=True, job=job).test
    assert "--workers" not in plan_for(checkout, (small,), scheduled=False).test


def test_valgrind_verification_stays_short_even_after_a_deterministic_failure():
    valgrind = VerifyPlan(build="make valgrind", test=f"./runtest --loops {LOOPS}", valgrind=True, tests=(TEST,))

    assert valgrind.loops == valgrind.loops == 4


# --- inside the failed job: its own commands ------------------------------------

JOB = JobCommands(
    build="export CC='clang'\nmake all-with-unit-tests SANITIZER=address \\\n  USE_LIBBACKTRACE=yes",
    runtest="./runtest --accurate --verbose --dump-logs --tls",
    moduleapi="CFLAGS='-Werror' ./runtest-moduleapi --verbose --dump-logs",
)


def test_in_the_job_its_own_build_and_runtest_run_the_failing_test(checkout):
    plan = plan_for(checkout, (TEST,), scheduled=True, job=JOB)

    # One line: every report quotes the command, and a code span holds no newline.
    assert plan.build == (
        "export CC='clang' && make -j\"$(getconf _NPROCESSORS_ONLN)\" all-with-unit-tests SANITIZER=address USE_LIBBACKTRACE=yes"
    )
    assert plan.test.replace(LOOPS, "20") == (
        "./runtest --accurate --verbose --dump-logs --tls --single unit/type/incr "
        "--only 'INCREX BYFLOAT overflow preserves existing TTL' --fastfail --loops 20 --timeout 600"
    )
    assert not plan.valgrind and plan.notes == ()


def test_a_jobs_multi_line_build_becomes_one_command(checkout):
    """A report quotes the command in a code span, which holds no newline."""
    job = JobCommands(
        build="apt-get update && apt-get install -y make gcc-13\nupdate-alternatives --install x\nmake CC=gcc",
        runtest="./runtest --dump-logs",
    )

    plan = plan_for(checkout, (TEST,), scheduled=True, job=job)

    assert plan.build == (
        "apt-get update && apt-get install -y make gcc-13 && update-alternatives --install x"
        " && make -j\"$(getconf _NPROCESSORS_ONLN)\" CC=gcc"
    )
    assert "\n" not in plan.command(3)


def test_in_the_job_a_module_api_test_runs_through_runtest_moduleapi(checkout):
    module = FailedTest("blocking", "tests/unit/moduleapi/blockonkeys.tcl")

    plan = plan_for(checkout, (module, TEST), scheduled=True, job=JOB)

    assert plan.test.startswith("CFLAGS='-Werror' ./runtest-moduleapi --verbose --dump-logs --single unit/moduleapi/")
    assert plan.tests == (module,)


def test_in_a_valgrind_job_its_own_options_are_kept(checkout):
    job = JobCommands(build="make valgrind", runtest="./runtest --valgrind --no-latency --clients 1 --dump-logs")
    (Path(checkout) / "tests" / "unit" / "type").mkdir(parents=True)
    (Path(checkout) / TEST.file).write_text("run_solo {x} {}\n", encoding="utf-8")

    plan = plan_for(checkout, (TEST,), scheduled=True, job=job)

    assert plan.valgrind and plan.test.count("--clients") == 1


@pytest.mark.parametrize(("result", "failed"), [
    (TestRun(passed=False, output="hyperloglog.c:1224:5: error: unknown type name 'bool'"), True),
    (TestRun(passed=True, output="built"), False),
    (TestRun(passed=False, output="killed", timed_out=True), False),
])
def test_a_build_break_is_checked_by_the_jobs_build_alone_and_once(result, failed):
    plan = build_plan(JobCommands(build="export CC=gcc\nmake MALLOC=libc", runtest="./runtest", failed_step="make"))

    assert plan.command(10) == 'export CC=gcc && make -j"$(getconf _NPROCESSORS_ONLN)" MALLOC=libc'  # no runtest, no loops
    assert plan.loops == 1 and plan.failed(result) is failed
    assert plan.ran(TestRun(passed=True, output="")) and not plan.tests
    assert plan.notes == ("No test failed: the job failed in its step `make`, so the check is the job's build and "
                          "its setup from that step on, and the step's output in the log is the failure.",)


def test_a_setup_step_that_failed_after_make_is_checked_with_the_rebuild_before_it():
    """7.2's `check allocator`: make passed, the check did not. A fix is a rebuild that passes the check."""
    job = JobCommands(build="make MALLOC=system-jemalloc\nldd src/valkey-server | grep libjemalloc",
                      runtest="./runtest", failed_step="check allocator")
    plan = build_plan(job)

    assert plan.command(1) == 'make -j"$(getconf _NPROCESSORS_ONLN)" MALLOC=system-jemalloc && ldd src/valkey-server | grep libjemalloc'
    assert plan.build_only and "its step `check allocator`" in plan.notes[0]


_FILE_WITH_SETUP_BETWEEN_TESTS = """\
proc helper {} { return helped }
set shared 1

start_server {tags {"repl"}} {
    test {Earlier test that starts replication} { r slaveof 127.0.0.1 1 }
    wait_for_sync r
}

start_server {tags {"repl"}} {
    foreach mode {disabled swapdb} {
        test "[string toupper flushdb] during sync replays (load=$mode)" { helper }
    }
}
"""


@pytest.mark.skipif(shutil.which("tclsh") is None, reason="needs tclsh")
def test_a_test_that_only_cannot_reach_runs_alone_in_its_own_block(checkout):
    """--only skips the earlier test but still runs wait_for_sync, which then never syncs."""
    path = Path(checkout) / "tests" / "integration" / "replication.tcl"
    path.parent.mkdir()
    path.write_text(_FILE_WITH_SETUP_BETWEEN_TESTS, encoding="utf-8")
    test = FailedTest("FLUSHDB during sync replays (load=swapdb)", "tests/integration/replication.tcl")

    plan = plan_for(checkout, (test,), scheduled=False,
                    job=JobCommands(build="true", runtest="./runtest --valgrind --clients 1"))
    isolated = plan.fallback

    assert isolated is not None and isolated.valgrind
    assert isolated.tests == (FailedTest(test.name, "tests/integration/replication.agent-fix-isolated.tcl"),)
    # Generate the copy the way a run does, then stop before runtest.
    command = isolated.command(1).replace("./runtest", "cat tests/integration/replication.agent-fix-isolated.tcl; true")
    out = subprocess.run(["bash", "-c", command], cwd=checkout,
                         capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr
    assert "proc helper" in out.stdout and "set shared 1" in out.stdout
    assert "foreach mode" in out.stdout and "wait_for_sync" not in out.stdout
    assert "--single integration/replication.agent-fix-isolated --fastfail --loops 1" in isolated.command(1)
    assert not (path.parent / "replication.agent-fix-isolated.tcl").exists()  # removed after the run


def test_the_fallbacks_are_the_tests_own_block_then_its_whole_file_once(checkout):
    (Path(checkout) / "tests" / "unit").mkdir()
    (Path(checkout) / "tests" / "unit" / "a.tcl").write_text("", encoding="utf-8")
    (Path(checkout) / "tests" / "unit" / "b.tcl").write_text("", encoding="utf-8")
    one = FailedTest("first named test", "tests/unit/a.tcl")
    other = FailedTest("second named test", "tests/unit/b.tcl")

    isolated = plan_for(checkout, (one,), scheduled=False).fallback
    assert ".agent-fix-isolated" in isolated.test
    whole = isolated.fallback
    assert whole.single_run and whole.fallback is None and whole.tests == (one,)
    assert whole.command(20).endswith("--single unit/a --loops 1 --timeout 600")
    assert "--only" not in whole.command(20) and whole.loops == 1

    # Two files have no single block: their whole files run, both at once.
    both = plan_for(checkout, (one, other), scheduled=False).fallback
    assert both.single_run and "--single unit/a --single unit/b --loops 1" in both.command(1)


def test_a_whole_file_run_is_one_loop(checkout):
    (Path(checkout) / "tests" / "unit").mkdir(exist_ok=True)
    (Path(checkout) / "tests" / "unit" / "a.tcl").write_text("", encoding="utf-8")
    whole = plan_for(checkout, (FailedTest("first named test", "tests/unit/a.tcl"),), scheduled=False).fallback.fallback

    assert whole.single_run and whole.loops == 1
    assert whole.failed(TestRun(passed=False, output="", report="[err]: first named test in tests/unit/a.tcl"))
    assert not whole.ran(TestRun(passed=True, output="", report=""))


def test_a_plan_that_already_runs_whole_files_has_no_fallback(checkout):
    """A client timeout outside any test runs its whole file; rerunning it would repeat it."""
    (Path(checkout) / "tests" / "unit").mkdir(exist_ok=True)
    (Path(checkout) / "tests" / "unit" / "a.tcl").write_text("", encoding="utf-8")
    timed_out = FailedTest("", "tests/unit/a.tcl")

    assert plan_for(checkout, (timed_out,), scheduled=False).fallback is None


@pytest.mark.skipif(shutil.which("tclsh") is None, reason="needs tclsh")
def test_top_level_setup_in_an_if_or_foreach_is_kept_in_the_copy(checkout):
    """Dropping setup made the copy fail where the file passes."""
    from scripts.agent_fix.verification import _ISOLATE_TCL

    path = Path(checkout) / "tests" / "unit" / "setup.tcl"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        "if {1} { set ::needed 42 }\n"
        "foreach v {a b} { set ::seen($v) 1 }\n"
        "start_server {} { test {other test} { r ping } }\n"
        "start_server {} { test {target} { assert_equal 42 $::needed } }\n",
        encoding="utf-8",
    )
    out = subprocess.run(["tclsh", "/dev/stdin", "tests/unit/setup.tcl", "target"], input=_ISOLATE_TCL,
                         cwd=checkout, capture_output=True, text=True, check=True).stdout

    assert "set ::needed 42" in out and "set ::seen" in out
    assert "target" in out and "other test" not in out


def test_a_fallback_counts_only_the_named_tests_own_failure(checkout):
    """A sibling's valgrind report is not the target failing."""
    (Path(checkout) / "tests" / "unit").mkdir(exist_ok=True)
    (Path(checkout) / "tests" / "unit" / "a.tcl").write_text("", encoding="utf-8")
    target = FailedTest("first named test", "tests/unit/a.tcl")
    plan = plan_for(checkout, (target,), scheduled=False)
    sibling = TestRun(passed=False, output="", report=failure_report("[err]: Valgrind error: Invalid read\n"))

    assert plan.failed(sibling)  # --only ran the target alone: the report is its
    for fallback in (plan.fallback, plan.fallback.fallback):
        assert fallback.attributed and not fallback.failed(sibling)
    own = TestRun(passed=False, output="", report=f"[err]: first named test in {plan.fallback.tests[0].file}")
    assert plan.fallback.failed(own)


def test_a_report_quotes_the_isolated_run_without_the_script_that_writes_its_file(tmp_path):
    """An isolated run once put a thirty-line Tcl script into the report, a bullet a line."""
    (tmp_path / "runtest").write_text("#!/bin/sh\n", encoding="utf-8")
    test_file = tmp_path / "tests" / "integration" / "replication.tcl"
    test_file.parent.mkdir(parents=True)
    test_file.write_text('test "a test with a long name" {}\n', encoding="utf-8")
    plan = plan_for(str(tmp_path), (FailedTest("a test with a long name", "tests/integration/replication.tcl"),),
                    scheduled=False)

    isolated = plan.fallback
    assert "info complete" in isolated.command(40)  # what runs writes the file
    quoted = isolated.quoted(40)
    assert "\n" not in quoted and "info complete" not in quoted
    assert quoted.startswith('make -j"$(getconf _NPROCESSORS_ONLN)" && ./runtest ')
    # By the test file's own name: the copy that runs is the bot's own, and no reader of a report has it.
    assert "--single integration/replication --" in quoted and "--loops 40" in quoted
    assert "agent-fix" not in quoted and "agent-fix" not in " ".join(isolated.notes)
    assert isolated.notes[-1].startswith("With --only, tests/integration/replication.tcl failed before reaching the test")
    assert "--single integration/replication.agent-fix-isolated" in isolated.command(40)
    # A plan that needs no script is quoted as it runs.
    assert plan.quoted(40) == plan.command(40)


def test_evidence_runs_to_the_end_and_reports_an_error_reply_as_the_test_failing(checkout):
    """A test for behaviour that is not there fails by a command's error reply: with --durable that is an [err]."""
    from scripts.agent_fix.verification import to_the_end

    tests = (FailedTest("NEWCMD replies OK", "tests/integration/replication.tcl"),)
    plan = plan_for(checkout, tests, scheduled=False)
    assert "--fastfail" in plan.test and plan.fallback is not None

    without = to_the_end(plan, checkout)
    assert "--fastfail" not in without.test and "--durable" not in without.test

    helper = Path(checkout) / "tests" / "test_helper.tcl"
    helper.write_text(helper.read_text() + "} elseif {$opt eq {--durable}} {\n", encoding="utf-8")
    durable = to_the_end(plan, checkout)

    assert " --durable --loops" in durable.test and "--fastfail" not in durable.test
    # Its fallback too, which runs the whole file.
    assert " --durable --loops 1" in durable.fallback.test
    assert durable.tests == plan.tests and durable.loops == plan.loops
    # A unit test's command takes neither option.
    unit = VerifyPlan(build="make", test="./src/unit/valkey-unit-gtests --gtest_repeat=1")
    assert to_the_end(unit, checkout) == unit


_CRASH_REPORT = """\
[err]: XTRIM after RESTORE in tests/unit/type/stream.tcl
=== VALKEY BUG REPORT START: Cut & paste starting from here ===
Valkey 9.1.2 crashed by signal: 6, si_code: 0
=== ASSERTION FAILED ===
==> t_stream.c:282 'ret != 0' is not true
Crashed running the instruction at: 0x55d0c3a1f2b2
------ STACK TRACE ------
/usr/bin/valkey-server *:21111(streamTrim+0x1a2)[0x55d0c3a1f2b2]
------ REGISTERS ------
RAX:0000000000000000 RBX:000055d0c4b2a2c0
------ INFO OUTPUT ------
# Server
redis_version:9.1.2
=== VALKEY BUG REPORT END. Make sure to include from START to END. ===
==12345==ERROR: AddressSanitizer: heap-use-after-free on address 0x60200000eff0
    #0 0x7f3a1 in lpGetIntegerIfValid src/listpack.c:120
SUMMARY: AddressSanitizer: heap-use-after-free src/listpack.c:120 in lpGetIntegerIfValid
"""


def test_the_lines_of_a_crash_report_are_left_out_of_what_is_posted():
    """What a line says in words stays: the pasted report, whole, and a sanitizer's lines go."""
    kept = without_crash_lines(f"{_CRASH_REPORT}The server crashed by signal 6 in streamTrim, as the issue reports.")

    assert kept.splitlines() == [
        "[err]: XTRIM after RESTORE in tests/unit/type/stream.tcl",
        "The server crashed by signal 6 in streamTrim, as the issue reports.",
    ]
    assert without_crash_lines("The fix: check ret before reading the entry.") == "The fix: check ret before reading the entry."


def test_the_lines_of_a_crash_report_pasted_in_part_are_left_out_too():
    """A report cut short of its END line, UBSan's line and a macOS frame have no span to go with: the lines go."""
    pasted = (
        "The trim reads past the entry.\n"
        "=== VALKEY BUG REPORT START: Cut & paste starting from here ===\n"
        "Valkey 9.1.2 crashed by signal: 11, si_code: 1\n"
        "------ STACK TRACE ------\n"
        "0   valkey-server                       0x0000000104a1f2b2 streamTrim + 418\n"
        "src/t_stream.c:821:5: runtime error: member access within null pointer of type 'stream'\n"
        "So the cursor is stale.\n"
    )

    assert without_crash_lines(pasted) == "The trim reads past the entry.\nSo the cursor is stale."
    # A sanitizer's frame whose number was kept from linking an issue is still a frame.
    frames = "The trim reads past the entry.\n    #\u200b0 0x55d0c1 in streamTrim t_stream.c:712\nSo the cursor is stale."
    assert without_crash_lines(frames) == "The trim reads past the entry.\nSo the cursor is stale."



@pytest.mark.parametrize(("frame", "named"), [
    ("/usr/bin/valkey-server *:21111(streamTrim+0x1a2)[0x55d0c3a1f2b2]", True),  # glibc's backtrace
    ("#3 0x55d0c3a1f2b2 streamTrim at src/t_stream.c:821", True),  # libbacktrace's
    ("    #0 0x7f3a1 in lpGetIntegerIfValid src/listpack.c:120", True),  # AddressSanitizer's
    ("#3 0x55d0c3a1f2b2 lpValidateNext at src/listpack.c:1501", False),  # code the issue does not name
    ("#9 0x55d0c3a1f2b2 processCommand at src/server.c:4120", False),  # every crash passes through it
])
def test_a_crash_is_the_one_an_issue_reports_when_it_is_in_code_the_issue_names(frame, named):
    issue = "XTRIM after RESTORE aborts in streamTrim(): lpGetIntegerIfValid asserts, via processCommand."

    assert crash_named(f"=== VALKEY BUG REPORT START\n------ STACK TRACE ------\n{frame}\n", issue) is named
    assert not crash_named("=== VALKEY BUG REPORT START\n", issue)


@pytest.mark.parametrize(("text", "names"), [
    ("XTRIM after RESTORE aborts in streamTrim().", True),
    ("/usr/bin/valkey-server *:6379(streamTrim+0x1a2)[0x55d0c3a1f2b2]", True),
    ("    #3 0x55d0c3a1f2b2 streamTrim at src/t_stream.c:821", True),
    ("XTRIM MAXLEN 0 after RESTORE crashes the server.", False),
])
def test_an_issue_that_names_no_function_has_said_all_it_can_and_its_words_name_the_crash(text, names):
    """The gate on the crashing function holds for an issue that names one; an issue that names none is believed."""
    report = "=== VALKEY BUG REPORT START\n#3 0x55d0c3a1f2b2 lpValidateNext at src/listpack.c:1501\n"

    assert frames_named_in(text) is names
    assert crash_named(report, text) is not names
