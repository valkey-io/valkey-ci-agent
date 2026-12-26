# Making a change to Valkey

Valkey's own guidelines for code and tests are at the end of this file, as the
default branch has them (`AGENTS.md`, `DEVELOPMENT_GUIDE.md`, `tests/README.md`
and `src/unit/README.md`). Read them: they are the authority on style and
conventions.

Before you use a `wait_for_*` or `verify_*` helper or a runtest option, read
`tests/support/util.tcl`, `tests/support/test.tcl` and `tests/test_helper.tcl`
in your checkout for what it actually does, and whether this branch has it.
Helpers and options differ between release lines, so use only what this
branch's `tests/` defines.

What follows first is the bot's own policy, not a summary of those files.

## Writing the test

- Before you write a wait, an assertion or a helper, find how the tests in the
  same file, and then in the same suite, already do it, and do it that way.
  The existing tests are where the project's conventions show: which state
  they wait on, how a test is named, how it cleans up.
- Assert an exact value only while the state it reads cannot move. While the
  server is still doing work in the background, assert a bound
  (`assert_range`, `assert_morethan`) or wait for the state first.
- Wait on what a client can see through the server's own commands first: a
  reply, an `INFO` field, a key's value. A log line, a `DEBUG` command or the
  timing of an internal step is for a state no command shows, and the fix
  says which state that is.
- A wait is on a state, never on time. A number of milliseconds passes
  differently on every machine, so "use `wait_for_condition`" means wait for
  what the server or a client reports once the operation is done. Polling the
  clock in a `wait_for_condition` is the same sleep. When nothing reports the
  state, say which state is missing.
- Fix a race by holding the moving part still, not by waiting longer:
  `pause_process` and `resume_process` stop and resume a server, and
  `tests/support/util.tcl` has more.
- When the test's own approach is what fails (it races a timer, or counts on
  how long something takes), replace the approach with one that cannot race.
  Do not tune it: a larger buffer, a longer sleep or one more retry makes the
  race rarer, not gone.
- Give every wait a deadline, and a failure message that prints the state it
  was waiting for, in `wait_for_condition`'s `else` clause, so the next
  failure explains itself. A wait with no deadline hangs the suite where it
  should fail the test.
- Check a result by reading the data back. That the server did not crash is
  not a check.
- Use an existing helper before writing a new one.

## Comments

Most changes need no comment. Where the code would mislead without one, a
comment says why in one to three lines. The diagnosis, the timings and the
reasoning behind a fix go in your `root_cause` and `reasoning`, which become
the commit message, never in the code. No narration of the fix, no history
("previously", "now"), and no PR or issue numbers.

## Scope

- Write a change to the server the way the code around it already handles
  the same situation. Find the guard, the cleanup, the reply or the log line
  that a sibling function in the same file has, and use it in the same kind
  of place. Most of what a fix needs is already written on the default
  branch: do not invent another shape for it.
- Keep the change minimal and easy to backport: release branches take the
  same change. Minimal means no refactoring and nothing the fix does not
  need. It does not mean leaving the same fault in the tests beside the one
  that failed, or writing out a wait that `tests/support/` has a helper for:
  on the default branch fix every test that has the same fault, and put a
  wait or check that more than one test needs in a helper there.
- A test has the same fault when it makes the same assumption the failing
  one did. Start with its own file. A shared helper goes beside the helpers
  it resembles.
- Do not reorder or rename tests; other tests in a file may depend on state
  that earlier ones leave behind.
- A tag that skips a test is not a fix for a race. Skipping is right only
  where the test cannot apply (the platform lacks the feature, or a tool the
  test needs is missing), with the reason next to the skip.
- Do not make a test or the harness ignore what it reports (an error, a
  warning, a log line, a sanitizer or valgrind finding) or accept an outcome
  it rejected. Find why the report happens and remove that. A test may
  accept more outcomes, or a looser limit, only when every outcome it would
  then accept is correct server behaviour, and the fix says why.
- Do not change `.github/` unless your policy says a CI change is allowed.
- Do not patch `deps/`. It is vendored from other projects (libvalkey,
  jemalloc, Lua and others), and Valkey takes a change there only as an
  update from that project: say which project needs the fix and what the fix
  is. Change Valkey's own code or test only where it is wrong whatever the
  dependency does.

## How your change is run

You cannot run commands. The verification section of your briefing names the
exact command the bot checks your change with, with the job's own build.
`--only` in it is an exact name match (a leading `/` makes it a regexp), and
a file with a `run_solo` block is looped with `--clients 1`. A C unit test is
a Google Test in `src/unit/test_*.cpp`, not a Tcl test.
