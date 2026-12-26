"""Plan how code verifies a fix: the failing test, run the way its CI job ran it.

The CI job's failure is the evidence; this module only plans the command that
checks a candidate. Code (not the agent) builds it from what the job ran:
inside the failed job itself (``scripts/agent_fix/job.sh``), the job's own
``make`` and ``runtest`` commands (:class:`JobCommands`); anywhere else, plain
``make`` and ``runtest``. For a Tcl test, ``runtest`` runs only the failing
tests (``--single <unit> --only <name>``) many times in one invocation
(``--loops N --fastfail``). For a C unit test (Google Test), the unit-test
binary runs only the failing tests (``--gtest_filter``) as many times
(``--gtest_repeat``). When a test cannot run alone, a plan's fallbacks run
its own top-level block, then its whole file once.
"""

from __future__ import annotations

import os
import re
import shlex
from collections import Counter
from dataclasses import dataclass, replace
from itertools import dropwhile, takewhile
from pathlib import Path
from typing import Optional

from scripts.agent_fix.ci_job import JobCommands
from scripts.agent_fix.models import FailedTest
from scripts.common.valkey_ci import FAILURE_MARKERS, FILE_TIMEOUT_TEST_NAME, ResultLine, parse_result_line

# Valkey's Google Test binary, the make target that builds it with the server,
# and the runner ``make test-unit`` starts it through: one process per test,
# as the job ran them.
UNIT_TEST_BINARY = "./src/unit/valkey-unit-gtests"
UNIT_TEST_BUILD = "make all-with-unit-tests"
UNIT_TEST_RUNNER = "deps/gtest-parallel/gtest_parallel.py"
# ``make test-unit``'s own per-test watchdog (src/unit/Makefile).
_UNIT_TEST_TIMEOUT_S = 300

# Loops a fix must pass. Valgrind is ~20x slower and runs one client at a
# time, as the Daily job does.
VERIFY_LOOPS = 40
VALGRIND_VERIFY_LOOPS = 4
# Stands for the loop count in ``VerifyPlan.test``; no test name can hold a NUL.
LOOPS = "\0loops\0"

# The lines of a run's output that say what failed: the failure lines, and
# the Tcl stack frames that name the test an exception happened in. ``[ok]``
# lines say which tests ran at all.
_FAILURE_LINE_RE = re.compile(
    "|".join(map(re.escape, FAILURE_MARKERS)) + r"|\btest [\"{]"
    # gtest-parallel's line for a test that crashed or hung, which has no [  FAILED  ] line of its own.
    + r"|^\[\d+/\d+\] \S+ (?:returned with exit code|killed by signal|aborted after)"
)
# gtest-parallel prints ``[3/20] Suite.Test (12 ms)`` for each test that passed.
_OK_LINE_RE = re.compile(r"\[ok\]:|\[       OK \]|^\[\d+/\d+\] \S+ \(\d+ ms\)$")
_TEST_FRAME_RE = re.compile(r"\btest [\"{]")
_MAX_FAILURE_LINES = 200
MAX_OK_LINES = 20_000
# The passing results kept for one test: more than a looped run prints for it, so the loops a test
# finished can be counted whatever else its command ran. Cut by lines alone, a report of a looped
# block kept the first tests' results and none of the last one's.
_MAX_OK_PER_TEST = 400
# What differs between two results of one test: gtest-parallel's place in the run, and the time taken.
_RESULT_NOISE_RE = re.compile(r"^\[\d+/\d+\] | \(\d+ ms\)$")
# runtest's no-progress watchdog (``--timeout``) in verification: the job's
# own, up to the cap, else 600s rather than runtest's 20-minute default (a
# hang without valgrind shows well before 600s). Daily's valgrind jobs pass
# 2400: a test under valgrind is slow, not hung. The watchdog must fire inside
# the verification budget, or a hanging test is killed from outside before
# runtest can report it as ``[TIMEOUT]``; past the cap, the notes say a
# ``[TIMEOUT]`` may be verification's own.
_RUNTEST_TIMEOUT_S = 600
_MAX_RUNTEST_TIMEOUT_S = 2400
# The memory a test Valkey tags ``large-memory`` is run with: its CI runs them on GitHub's 16 GB runners, which
# report a little less, and they are sized to fit there. Such a test is skipped without ``--large-memory``.
LARGE_MEMORY_GIB = 15

@dataclass(frozen=True)
class VerifyPlan:
    """How to build and run the failing tests the way their CI job did."""

    build: str
    test: str  # with a ``LOOPS`` placeholder
    valgrind: bool = False
    notes: tuple[str, ...] = ()
    tests: tuple[FailedTest, ...] = ()
    # The failure is the job's build itself (``build_plan``): no test runs.
    build_only: bool = False
    # What to try when this plan cannot run the tests: for ``--only``, the
    # test's own top-level block (a file whose code between tests relies on
    # the tests it skips), then the whole file once, as backport validation
    # runs it (``_isolated_plan``, ``_whole_file_plan``).
    fallback: Optional["VerifyPlan"] = None
    # Run once, never looped: a whole file is too slow to loop.
    single_run: bool = False
    # Other tests run too (a fallback), so only the named tests' own results
    # count: a valgrind or sanitizer report cannot be told apart from theirs.
    attributed: bool = False
    # The test command as a report quotes it, when the one that runs is not
    # for reading (the isolated plan writes its file with an inline script,
    # and runs it under a name that no reader has).
    shown: str = ""

    def command(self, loops: int) -> str:
        """The build and test command, the test looped ``loops`` times."""
        if self.build_only:
            return self.build
        return f"{self.build} && {self.test.replace(LOOPS, str(loops))}"

    def quoted(self, loops: int) -> str:
        """``command`` as a report or the agent's feedback quotes it."""
        if self.build_only or not self.shown:
            return self.command(loops)
        return f"{self.build} && {self.shown.replace(LOOPS, str(loops))}"

    @property
    def loops(self) -> int:
        """How many loops a fix must pass."""
        if self.build_only or self.single_run:
            return 1
        return VALGRIND_VERIFY_LOOPS if self.valgrind else VERIFY_LOOPS

    def failed(self, result: TestRun) -> bool:
        """Whether ``result`` shows one of the planned tests failing.

        A build break, or a harness error outside the tests, is a failed
        command but not a failed test.
        """
        if self.build_only:
            return not result.passed and not result.timed_out
        return not result.passed and shows_failure_of(result.report, self.tests, attributed=self.attributed)

    def ran(self, result: TestRun) -> bool:
        """Whether ``result`` shows the planned tests running at all."""
        return self.build_only or ran_tests(result.report, self.tests)


@dataclass(frozen=True)
class TestRun:
    """One command's result: its exit status, an excerpt, and its ``failure_report``."""

    __test__ = False  # not a pytest test class

    passed: bool
    output: str
    report: str = ""
    # The command ran out of time and was killed, so it says nothing.
    timed_out: bool = False
    # How long the command took: one loop's time sizes the looped run.
    seconds: float = 0.0
    # The command failed and its output shows a server crashing (``shows_crash``).
    crashed: bool = False


# A server that crashed: its crash report, a failed assertion or panic, or
# AddressSanitizer stopping it; and a C unit test, which runs the server's
# code in its own process, killed by a signal.
_CRASH_RE = re.compile(
    r"BUG REPORT START|crashed by signal|killed by signal|ASSERTION FAILED|Guru Meditation|ERROR: AddressSanitizer"
)


def shows_crash(output: str) -> bool:
    """Whether ``output`` shows the server's code crashing, not a test's assertion failing."""
    return bool(_CRASH_RE.search(output))


# The whole crash report, START to END, as the server writes it: registers,
# info and client sections and all. The line list below is for a report
# pasted in part.
_CRASH_REPORT_RE = re.compile(r"=== \w+ BUG REPORT START.*?BUG REPORT END[^\n]*\n?", re.DOTALL)
# A line of a crash report as the server or a sanitizer writes it, and no
# sentence anyone writes: the report's start and end, a section heading, the
# assertion line, a stack frame (glibc's, libbacktrace's, a sanitizer's,
# macOS's), a sanitizer's error, runtime error or summary.
_CRASH_LINE_RE = re.compile(
    r"=== .*BUG REPORT (?:START|END)|=== ASSERTION FAILED ===|^\s*==> \S+\.[ch]:\d+ |^\s*------ [A-Z][A-Z /]+ ------\s*$|"
    r"\(\+?\w*\+?0x[0-9a-f]+\)\s*\[0x[0-9a-f]+\]|==\d+==\s*(?:ERROR|WARNING): |^\s*#\u200b?\d+ 0x[0-9a-f]+ |"
    r"^\s*\d+\s+\S+\s+0x[0-9a-f]+ \w+ \+ \d+|: runtime error: |"
    r"SUMMARY: \w*Sanitizer|Guru Meditation|(?:crashed|killed) by signal: \d+",
    re.MULTILINE,
)


def without_crash_lines(text: str) -> str:
    """``text`` without a server's crash report, and the stray lines of one, a stack trace or sanitizer output.

    For what the bot posts of an agent's words: a crash the issue reports is
    worked on in the open, and its report is not. A whole report goes as a
    span; what a line says in words stays, and the pasted lines of a report
    cut short go.
    """
    text = _CRASH_REPORT_RE.sub("", text)
    return "\n".join(line for line in text.splitlines() if not _CRASH_LINE_RE.search(line))


# A frame of a crash report's stack trace, by its function: glibc's (``valkey-server *:6379(streamTrim+0x1a2)``),
# libbacktrace's (``#3 0x55d0 streamTrim at src/t_stream.c:821``) and a sanitizer's (``#0 0x7f3a in streamTrim``).
_FRAME_RE = re.compile(r"\((\w+)\+0x[0-9a-f]+\)|^\s*#\d+ 0x[0-9a-f]+ (?:in )?(\w+)", re.MULTILINE)
# Frames every crash, or every thread of the report, passes through: naming one names no crash.
_EVERY_CRASH = frozenset({
    "main", "call", "processCommand", "processCommandAndResetClient", "processInputBuffer", "readQueryFromClient",
    "aeMain", "aeProcessEvents", "connSocketEventHandler", "callHandler", "_serverAssert", "serverAssert",
    "bugReportStart", "sigsegvHandler", "mutexQueuePop", "bioProcessBackgroundJobs", "asan_thread_start",
    "start_thread", "clone", "clone3", "_start", "__libc_start_main", "__libc_start_call_main", "unknown",
})


# Text that names a function or a stack frame: ``streamTrim()``, a glibc frame, a numbered frame.
_NAMES_A_FRAME_RE = re.compile(r"\b\w+\(\)|\(\w+\+0x|^\s*#\d+ 0x", re.MULTILINE)


def frames_named_in(text: str) -> bool:
    """Whether ``text`` names a function or a frame of a stack trace."""
    return bool(_NAMES_A_FRAME_RE.search(text))


def crash_named(output: str, text: str) -> bool:
    """Whether the crash ``output``'s report shows is the one ``text``, an issue that says the server crashes, reports.

    For an issue whose text names a function or a frame, its test's crash
    on the unchanged code is the reported one only where it is in code the
    issue names, not anywhere the test happened to reach. An issue that
    names none, and only says the server crashes, has said all it can: its
    words are enough.
    """
    if not frames_named_in(text):
        return True
    frames = {name for match in _FRAME_RE.findall(output) for name in match if name} - _EVERY_CRASH
    return any(re.search(rf"\b{re.escape(name)}\b", text) for name in frames)


def failure_report(output: str) -> str:
    """The lines of ``output`` that say which tests failed and how, then which passed."""
    failures: list[str] = []
    passed: list[str] = []
    kept: Counter[str] = Counter()
    for line in output.splitlines():
        if _FAILURE_LINE_RE.search(line):
            failures.append(line.strip())
        elif _OK_LINE_RE.search(line):
            text = line.strip()
            test = _RESULT_NOISE_RE.sub("", text)
            kept[test] += 1
            if kept[test] <= _MAX_OK_PER_TEST and len(passed) < MAX_OK_LINES:
                passed.append(text)
    return "\n".join(failures[:_MAX_FAILURE_LINES] + passed)


def ran_tests(report: str, tests: tuple[FailedTest, ...]) -> bool:
    """Whether ``report`` shows every named test in ``tests`` running.

    ``--only`` selects nothing when a test was renamed or tagged out, and
    runtest then passes without running it: that is no evidence at all.
    """
    results = [result for result in map(parse_result_line, report.splitlines()) if result]
    finished = [result for result in results if result.status in ("ok", "err")]
    # An ``[ok]`` line does not name its file, so a client timeout's file ran
    # when anything did; every named test must still show up itself.
    return all(
        any(test.whole_file or _is(result, test) for result in finished) for test in tests
    )


def _is(result: ResultLine, test: FailedTest) -> bool:
    """Whether a result line is about exactly ``test``, not a renamed or sibling one.

    A test client that timed out outside any named test is that: a timeout in
    its file, not any other test failing there.
    """
    if test.whole_file:
        return result.name == FILE_TIMEOUT_TEST_NAME and result.file == test.file
    return result.name == test.name and result.file in ("", test.file)


def loop_counts(report: str, test: FailedTest, loops: int) -> tuple[int, int]:
    """Of ``loops`` loops run to the end, how many ``report`` shows ``test`` failing, and how many finishing.

    A loop that passed prints the test's result once. One that failed prints
    it twice (runtest lists every failure again when it ends, and
    gtest-parallel adds its own line to the test's), so no more loops failed
    than did not pass. A run that stopped early (runtest's watchdog) finished
    fewer loops than it was asked for. A test its file runs more than once a
    loop passes more often than there are loops, and none of its failures
    can be given a loop.
    """
    results = [result for result in map(parse_result_line, report.splitlines()) if result and _is(result, test)]
    passed = sum(result.status == "ok" for result in results)
    failed = min(sum(result.status in ("err", "TIMEOUT") for result in results), max(loops - passed, 0))
    return failed, passed + failed


def shows_failure_of(report: str, tests: tuple[FailedTest, ...], *, attributed: bool = False) -> bool:
    """Whether ``report`` shows one of ``tests`` failing, not something else.

    A server that cannot start, or a test client that loses its connection,
    raises an ``[exception]`` outside any test: that is the harness failing,
    not the test failing. A valgrind or sanitizer report is the failure itself.
    """
    for line in report.splitlines():
        if not attributed and ("Valgrind error" in line or "Sanitizer error" in line):
            return True
        result = parse_result_line(line)
        if result and result.status in ("err", "TIMEOUT") and any(_is(result, test) for test in tests):
            return True
    if "[exception]:" in report:
        # Only the Tcl stack frame of the test an exception happened in names
        # it; an ``[ok]`` line from an earlier loop does not.
        frames = [line for line in report.splitlines() if _TEST_FRAME_RE.search(line)]
        return any(
            not test.whole_file
            and any(f'test "{test.name}"' in line or f"test {{{test.name}}}" in line for line in frames)
            for test in tests
        )
    return False


def plan_for(
    repo_dir: str,
    tests: tuple[FailedTest, ...],
    *,
    scheduled: bool,
    job: JobCommands | None = None,
) -> VerifyPlan | None:
    """The plan that rebuilds and runs ``tests`` the way their CI ``job`` did, or None.

    Tests in the main Tcl suite (sentinel and the legacy cluster suite use
    other harnesses) and C unit tests are planned; None when none is, or the
    checkout has no ``runtest``. Without the job's own commands, plain
    ``make`` and ``runtest`` stand in for them; scheduled runs pass
    ``--accurate``. The module API tests run through ``runtest-moduleapi``,
    which builds the test modules; a plan runs one suite, the first test's.
    A test that runs only with ``--large-memory`` is run with it where the
    job did not pass it, and is not planned where the memory for it is not
    there (:func:`lacks_memory`): a command that skips the test shows
    nothing of it.
    """
    unit_tests = tuple(test for test in tests if test.is_unit_test)
    tcl_tests = tuple(test for test in tests if _in_main_suite(test.file))
    if unit_tests and (not tcl_tests or tests[0].is_unit_test):
        return _unit_test_plan(repo_dir, unit_tests, scheduled=scheduled, job=job)
    tests = tcl_tests
    if not tests or not (Path(repo_dir) / "runtest").is_file():
        return None
    notes: list[str] = []
    default = job is None
    if job is None:
        job = default_commands(scheduled=scheduled)
    moduleapi = bool(job.moduleapi) and _in_moduleapi(tests[0].file)
    tests = tuple(test for test in tests if _in_moduleapi(test.file) == moduleapi)
    base = job.moduleapi if moduleapi else job.runtest
    if not base:
        # A job with only some of the suites (Daily's valgrind "misc" jobs run only the module API tests).
        return None
    # runtest keeps the last --timeout.
    job_timeout = _job_timeout(base)
    options = ["--timeout", str(min(job_timeout or _RUNTEST_TIMEOUT_S, _MAX_RUNTEST_TIMEOUT_S))]
    if job_timeout > _MAX_RUNTEST_TIMEOUT_S:
        notes.append(
            f"The job's --timeout {job_timeout} was lowered to {_MAX_RUNTEST_TIMEOUT_S}s for verification: "
            f"a test that times out at {_MAX_RUNTEST_TIMEOUT_S}s may be slow here, not hung."
        )
    large = "--large-memory" not in base.split() and any(_large_memory(repo_dir, test) for test in tests)
    if large:
        if lacks_memory(repo_dir, tests):
            return None
        options += ["--large-memory"]
        notes.append("A test the command runs is tagged large-memory, so it runs with --large-memory, one loop at a time.")
    if "--clients" not in base.split() and (large or any(_runs_solo(repo_dir, test) for test in tests)):
        # Under --loops, runtest runs a run_solo block inline, so with several
        # clients its copies would run side by side: a race of the bot's own
        # making, which no fix could pass. And several copies of a large-memory
        # test would not fit in the memory one of them is sized for.
        options += ["--clients", "1"]
        if not large:
            notes.append("A file the command runs uses run_solo, so its loops run one at a time.")
    selection = _selection(repo_dir, tests, notes)
    if default:
        notes.append("The failed job could not host the fix, so plain make and runtest stand in for it.")
    command = " ".join([base, *selection, "--loops", LOOPS, *options])
    return VerifyPlan(build=_one_line_build(job.build), test=command, valgrind="--valgrind" in base.split(),
                     notes=tuple(notes), tests=tests,
                     # Without --only the files already run whole: nothing else to try.
                     fallback=(_isolated_plan(repo_dir, tests, base, options, job.build, notes)
                               or _whole_file_plan(repo_dir, tests, base, options, job.build, notes))
                     if "--only" in selection else None)


def default_commands(*, scheduled: bool) -> JobCommands:
    """Plain ``make`` and ``runtest``, which stand in for a job that cannot host the fix."""
    accurate = " --accurate" if scheduled else ""
    return JobCommands(
        build="make",
        runtest=f"./runtest --dump-logs{accurate}",
        moduleapi=f"./runtest-moduleapi --dump-logs{accurate}",
    )


def _one_line_build(build: str) -> str:
    """The job's build as one line that stops at its first failure, on every core.

    One line because every report quotes the command it ran.
    """
    return " && ".join(
        _MAKE_LINE_RE.sub(rf"\1 {_ALL_CORES}", line.strip())
        for line in _CONTINUATION_RE.sub(" ", build).splitlines() if line.strip()
    )


def _unit_test_plan(
    repo_dir: str, tests: tuple[FailedTest, ...], *, scheduled: bool, job: JobCommands | None,
) -> VerifyPlan | None:
    """The plan that builds the unit-test binary like the job and repeats only ``tests`` as it ran them.

    None without ``src/unit/Makefile`` in the checkout (a branch before Google
    Test, whose own harness runs the whole suite). The job's build should
    produce the binary (``make 32bit`` does, under another name); one that
    did not gets ``make all-with-unit-tests`` after it, with the make
    variables the job's ``make test-unit`` passed. The tests run through the
    job's runner, one process each, with the job's own test arguments
    (``accurate=1`` is ``--accurate``): without them a large-memory test
    skips itself, and an accurate-only case runs at its small size.
    """
    if not (Path(repo_dir) / "src" / "unit" / "Makefile").is_file():
        return None
    notes: list[str] = []
    build = job.build if job is not None else UNIT_TEST_BUILD
    test_args, make_vars = _unit_test_invocation(job.unittest if job is not None else "")
    if job is None:
        # Daily runs ``make test-unit accurate=1``, as the Tcl suite gets --accurate.
        test_args = ["--accurate"] if scheduled else []
        notes.append("The failed job could not host the fix, so a plain build stands in for it.")
    if job is not None and not job.unittest:
        notes.append("The job's unit-test step was not found, so the tests run without its arguments.")
    if "--large-memory" not in test_args and any(_large_memory(repo_dir, test) for test in tests):
        if lacks_memory(repo_dir, tests):
            return None
        test_args.append("--large-memory")
        notes.append("A test the command runs skips itself without large_memory, so it runs with --large-memory.")
    fallback = " ".join([UNIT_TEST_BUILD, *make_vars])
    build = f"{_one_line_build(build)} && {{ test -x {UNIT_TEST_BINARY} || {_one_line_build(fallback)}; }}"
    names = ":".join(test.name for test in tests)
    if (Path(repo_dir) / UNIT_TEST_RUNNER).is_file():
        command = " ".join([
            f"(cd src/unit && python3 ../../{UNIT_TEST_RUNNER} ./valkey-unit-gtests",
            # One at a time: gtest-parallel starts the repeats side by side, and they would not fit in the
            # memory one of them is sized for.
            *(["--workers 1"] if "--large-memory" in test_args else []),
            f"--timeout_per_test {_UNIT_TEST_TIMEOUT_S} --repeat={LOOPS} --gtest_filter={shlex.quote(names)}",
            *(["--", *test_args] if test_args else []),
        ]) + ")"
    else:
        notes.append("This branch has no gtest-parallel, so the repeats run in one process.")
        command = " ".join([f"{UNIT_TEST_BINARY} --gtest_filter={shlex.quote(names)} --gtest_repeat={LOOPS}", *test_args])
    return VerifyPlan(build=build, test=command, notes=tuple(notes), tests=tests)


# ``make test-unit``'s variables that become the binary's arguments
# (src/unit/Makefile TEST_ARGS); any other NAME=value is a make variable.
_UNIT_TEST_FLAGS = {"accurate": "--accurate", "large_memory": "--large-memory", "valgrind": "--valgrind"}


def _unit_test_invocation(line: str) -> tuple[list[str], list[str]]:
    """The test arguments and the make variables of a job's ``make test-unit`` line."""
    try:
        words = shlex.split(line)
    except ValueError:
        words = line.split()
    test_args: list[str] = []
    make_vars: list[str] = []
    for word in words:
        name, equals, value = word.partition("=")
        if not equals:
            continue
        if name in _UNIT_TEST_FLAGS:
            if value:
                test_args.append(_UNIT_TEST_FLAGS[name])
        elif name == "seed":
            if value:
                test_args += ["--seed", shlex.quote(value)]
        else:
            make_vars.append(shlex.quote(word))
    return test_args, make_vars


# macOS has no nproc; getconf answers on every runner and container the jobs use.
_ALL_CORES = '-j"$(getconf _NPROCESSORS_ONLN)"'
_MAKE_LINE_RE = re.compile(r"^(\s*make)(?=\s|$)(?!.*\s-j)", re.MULTILINE)
# A line the job's own script continued on the next one.
_CONTINUATION_RE = re.compile(r"\s*\\\n\s*")


def _selection(repo_dir: str, tests: tuple[FailedTest, ...], notes: list[str]) -> list[str]:
    """The runtest options that run only ``tests``; why it runs more goes to ``notes``."""
    selection: list[str] = []
    for unit in dict.fromkeys(test.unit for test in tests):
        selection += ["--single", shlex.quote(unit)]
    if any(test.whole_file for test in tests):
        notes.append("No single test could be named for a file; the whole files run.")
    elif any(test.name.startswith("/") for test in tests):
        # ``--only`` would read a leading "/" as a regexp; run the files whole.
        notes.append("A test name starts with '/', which runtest reads as a regexp; the whole files run.")
    else:
        for test in tests:
            selection += ["--only", shlex.quote(test.name)]
    # Valkey 7.2's runtest has no --fastfail; its loops then run to the end,
    # which costs time but still fails the run.
    if _runtest_supports(repo_dir, "--fastfail"):
        selection += ["--fastfail"]
    else:
        notes.append("This branch's runtest has no --fastfail, so every loop runs to the end.")
    return selection


# Writes a copy of a Tcl test file with every top-level command that runs no
# test (procs, settings, setup in an ``if`` or ``foreach``) but, of those that
# do, only the one that holds the named tests. ``--only`` skips the other
# tests but still runs the code between them, which in some files (like
# integration/replication.tcl) waits on what a skipped test did, so the run
# fails before it reaches the test at all. A name built from a variable is
# found by the longest run of its words that one block alone contains.
_ISOLATE_TCL = r"""
set f [open [lindex $argv 0]]; set src [read $f]; close $f
set prelude ""; set blocks {}; set cmd ""
foreach line [split $src \n] {
    append cmd $line \n
    if {![info complete $cmd]} continue
    if {[regexp {(^|[\s\[\{;])test\s+[\{"]} $cmd]} {
        lappend blocks $cmd
    } elseif {[string trim $cmd] ne ""} {
        append prelude $cmd
    }
    set cmd ""
}
set kept {}
foreach name [lrange $argv 1 end] {
    set words [split $name]
    set found ""
    for {set n [llength $words]} {$n >= min(3, [llength $words]) && $found eq ""} {incr n -1} {
        for {set start 0} {$start + $n <= [llength $words]} {incr start} {
            set fragment [join [lrange $words $start [expr {$start + $n - 1}]]]
            set hits {}
            foreach block $blocks { if {[string first $fragment $block] >= 0} { lappend hits $block } }
            if {[llength $hits] == 1} { set found [lindex $hits 0]; break }
        }
    }
    if {$found ne "" && $found ni $kept} { lappend kept $found }
}
if {![llength $kept]} { puts stderr "no block of [lindex $argv 0] holds the failing test"; exit 1 }
puts -nonewline $prelude[join $kept ""]
"""
_ISOLATED_SUFFIX = ".agent-fix-isolated"
# The fallback copies, for .git/info/exclude (scripts/agent_fix/engine.py).
ISOLATED_COPY_PATTERN = f"tests/**/*{_ISOLATED_SUFFIX}.tcl"


def _isolated_plan(
    repo_dir: str,
    tests: tuple[FailedTest, ...],
    base: str,
    options: list[str],
    build: str,
    notes: list[str],
) -> Optional["VerifyPlan"]:
    """``tests`` run in their own top-level block of their file, whole, or None.

    Only for named tests in one Tcl file. The copy is written next to the file
    for each run, from the file as it is then, and removed after it, so it
    never reaches the patch; a fix to the test file is tested in its block.
    """
    files = {test.file for test in tests}
    if len(files) != 1 or any(test.whole_file or test.is_unit_test for test in tests):
        return None
    source = next(iter(files))
    if not (Path(repo_dir) / source).is_file():
        return None
    copy = source.removesuffix(".tcl") + _ISOLATED_SUFFIX + ".tcl"
    unit = copy.removeprefix("tests/").removesuffix(".tcl")
    tclsh = 'for v in 8.5 8.6 9.0; do t=$(command -v "tclsh$v") && agent_fix_tclsh=$t; done; '
    generate = (
        f"{tclsh}printf '%s' {shlex.quote(_ISOLATE_TCL)} | \"${{agent_fix_tclsh:-tclsh}}\" /dev/stdin "
        f"{shlex.quote(source)} {' '.join(shlex.quote(test.name) for test in tests)} > {shlex.quote(copy)}"
    )
    fastfail = ["--fastfail"] if _runtest_supports(repo_dir, "--fastfail") else []

    def run(unit: str) -> str:
        return " ".join([base, "--single", shlex.quote(unit), *fastfail, "--loops", LOOPS, *options])

    test = f"{{ {generate} && {run(unit)}; }}; agent_fix_status=$?; rm -f {shlex.quote(copy)}; exit $agent_fix_status"
    return VerifyPlan(
        build=_one_line_build(build), test=test, valgrind="--valgrind" in base.split(),
        notes=(*notes, f"With --only, {source} failed before reaching the test, so the test's command runs a copy "
                       "of its own top-level block of the file, whole, and not the rest of the file."),
        tests=tuple(replace(test, file=copy) for test in tests),
        fallback=_whole_file_plan(repo_dir, tests, base, options, build, notes),
        attributed=True,
        # By the file's own name: the copy is written for the run and removed after it, and nobody else has it.
        shown=run(source.removeprefix("tests/").removesuffix(".tcl")),
    )


def _whole_file_plan(
    repo_dir: str,
    tests: tuple[FailedTest, ...],
    base: str,
    options: list[str],
    build: str,
    notes: list[str],
) -> Optional["VerifyPlan"]:
    """``tests``' files run whole, once, as backport validation runs them, or None.

    Every test the file depends on runs, so this works whatever the file's
    layout; it is the last resort because a whole file is too slow to loop.
    """
    files = tuple(dict.fromkeys(test.file for test in tests))
    if not files or any(test.is_unit_test for test in tests):
        return None
    units = [arg for file in files for arg in ("--single", shlex.quote(file.removeprefix("tests/").removesuffix(".tcl")))]
    test = " ".join([base, *units, "--loops", "1", *options])
    return VerifyPlan(
        build=_one_line_build(build), test=test, valgrind="--valgrind" in base.split(), single_run=True,
        attributed=True,
        notes=(*notes, "The test could not run alone, so its whole file runs once, without loops."),
        tests=tests,
    )


def to_the_end(plan: VerifyPlan, repo_dir: str) -> VerifyPlan:
    """``plan`` with its tests run to the end, not stopping at the first that fails.

    With runtest's ``--durable`` where the branch has it. A test for
    behaviour that is not there yet often fails by an error a command
    replies, not by an assertion, and runtest then ends the whole run with
    an exception whose stack names no test. With ``--durable`` it reports
    that test as failed and goes on to the next.
    """
    durable = " --durable" if _runtest_supports(repo_dir, "--durable") else ""

    def to_end(command: str) -> str:
        # A runtest command passes --loops; a unit test's stops at nothing and takes neither option.
        return command.replace(" --fastfail", "").replace(" --loops ", f"{durable} --loops ", 1)

    return replace(
        plan, test=to_end(plan.test), shown=to_end(plan.shown),
        fallback=to_the_end(plan.fallback, repo_dir) if plan.fallback is not None else None,
    )


def build_plan(job: JobCommands) -> VerifyPlan:
    """The plan for a failure no test names: the failed job's own setup, from the step it failed in.

    A job that broke in its setup (its ``make`` step, a check after it)
    names no test, so there is nothing to loop: that step failing on the
    unfixed code is the failure, and the job's build and setup from that
    step on passing with a change is its fix (``JobCommands.build``).
    """
    return VerifyPlan(
        build=_one_line_build(job.build), test="", build_only=True,
        notes=(f"No test failed: the job failed in its step `{job.failed_step}`, so the check is the job's build "
               "and its setup from that step on, and the step's output in the log is the failure.",),
    )


def upstream_plan(job: JobCommands | None) -> VerifyPlan:
    """The plan for a failure no command here can run: the build alone.

    A change already merged upstream ran in the default branch's CI, and the
    pull request's own CI runs the failing check here. A patch written here
    has run nowhere, and is not pushed (``scripts/agent_fix/publish.py``).
    """
    return VerifyPlan(
        build=_one_line_build(job.build if job is not None and job.build else "make"), test="", build_only=True,
        notes=("No command here can run the failing check, so code only checks that the change builds. "
               "A port of a merged upstream commit is pushed, for the pull request's own CI to run the check; "
               "a patch written here is posted for a person to apply, not pushed.",),
    )


def _job_timeout(command: str) -> int:
    """The ``--timeout`` seconds a runtest command passes, or 0."""
    words = command.split()
    for index, word in enumerate(words[:-1]):
        if word == "--timeout" and words[index + 1].isdigit():
            return int(words[index + 1])
    return 0


def _runs_solo(repo_dir: str, test: FailedTest) -> bool:
    try:
        return "run_solo" in (Path(repo_dir) / test.file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


# A block's ``large-memory`` tag, as ``start_server {tags {"bitops large-memory"}}`` or ``tags {"large-memory"}``
# writes it: not a ``run_solo`` block's own name.
_LARGE_MEMORY_TAG_RE = re.compile(r"\btags\s+\{[^{}]*(?<![\w:-])large-memory(?![\w:-])")
# A test's own, last on the line its body closes on and after the result it expects, as
# ``} {1} {large-memory needs:debug}`` writes it: not a word of that result, nor of a comment.
_OWN_LARGE_MEMORY_TAG_RE = re.compile(
    r"\s*(?=[^\s;])(?:(?!;\s*#).)+\s\{[^{}]*(?<![\w:-])large-memory(?![\w:-])[^{}]*\}\s*(?:;|$)"
)
_BRACE_RE = re.compile(r"\\.|[{}]")


def _large_memory(repo_dir: str, test: FailedTest) -> bool:
    """Whether ``test`` runs only with ``--large-memory``, by Valkey's convention for a test over 100MB.

    A Tcl test in a block tagged ``large-memory``, or tagged so itself,
    which runtest skips without the option; a C unit test that skips itself
    unless ``large_memory`` is set. Such a test ran in no job that did not
    pass the option, so passing it runs no failing test another way than its
    job did: not one that only reads ``large_memory`` for its size, nor a
    file run whole, whose other tests run as the job runs them.
    """
    if test.whole_file:
        return False
    try:
        source = (Path(repo_dir) / test.file).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    if test.is_unit_test:
        suite, _, case = test.name.partition(".")
        starts = re.compile(rf"\s*TEST(?:_F)?\(\s*{re.escape(suite)}\s*,\s*{re.escape(case)}\s*\)")
        body = takewhile(lambda line: not line.startswith("}"), dropwhile(lambda line: not starts.match(line), source))
        return any("large_memory" in line and "GTEST_SKIP" in line for line in body)
    name = re.escape(test.name)
    starts = re.compile(rf'\s*test\s+(?:"{name}"|\{{{name}\}})')
    # The line that opened each block still open: the blocks the test is in, once its own line is reached.
    opened: list[str] = []
    for number, line in enumerate(source):
        named = starts.match(line)
        if named:
            in_block = any(_LARGE_MEMORY_TAG_RE.search(opener) for opener in opened)
            return in_block or _tagged_itself(source[number:], named.end())
        for brace in _BRACE_RE.findall(line):
            if brace == "{":
                opened.append(line)
            elif brace == "}" and opened:
                opened.pop()
    return False


def _tagged_itself(lines: list[str], begin: int) -> bool:
    """Whether the test whose name ends at ``begin`` of the first of ``lines`` has ``large-memory`` among its own tags.

    They are the test's last argument, on the line its body closes on: a
    test may be tagged there and the block it is in not.
    """
    depth = 0
    for line in lines:
        for brace in _BRACE_RE.finditer(line, begin):
            depth += {"{": 1, "}": -1}.get(brace.group(), 0)
            if brace.group() == "}" and depth <= 0:
                return bool(_OWN_LARGE_MEMORY_TAG_RE.match(line, brace.end()))
        begin = 0
    return False


def _memory_gib() -> float:
    """The machine's memory in GiB, or 0 where it cannot be read."""
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2**30
    except (AttributeError, OSError, ValueError):
        return 0.0


def lacks_memory(repo_dir: str, tests: tuple[FailedTest, ...]) -> str:
    """Why code does not run ``tests`` on this machine for want of memory, or "".

    Code passes ``--large-memory`` for a test that runs only with it
    (:func:`_large_memory`) where Valkey's own CI could run the test. On
    less, a run that the kernel ends for want of memory would be read as
    the test failing.
    """
    large = [test for test in tests if _large_memory(repo_dir, test)]
    memory = _memory_gib()
    if not large or memory >= LARGE_MEMORY_GIB:
        return ""
    return (
        ", ".join(f"`{test.name}`" for test in large) + " runs only with `--large-memory`, and this machine has "
        f"{int(memory)} GiB of memory, less than the {LARGE_MEMORY_GIB} GiB such a test is sized for, so no command "
        "here can run it."
    )


def _runtest_supports(repo_dir: str, option: str) -> bool:
    try:
        helper = (Path(repo_dir) / "tests" / "test_helper.tcl").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return f"{{{option}}}" in helper


def _in_moduleapi(test_file: str) -> bool:
    return test_file.startswith("tests/unit/moduleapi/")


def _in_main_suite(test_file: str) -> bool:
    return (
        test_file.startswith(("tests/unit/", "tests/integration/"))
        and test_file.endswith(".tcl")
        and ".." not in Path(test_file).parts
    )
