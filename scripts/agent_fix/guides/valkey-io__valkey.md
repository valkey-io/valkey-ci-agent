# Making a change to Valkey

Valkey's own guidelines for code and tests are at the end of this file, as the
default branch has them. They decide style and conventions, and this page does
not repeat them: it holds what the bot adds, and where it is stricter it says
why.

Helpers and runtest options differ between release lines. Before you use a
`wait_for_*` or `verify_*` helper or an option, read `tests/support/util.tcl`,
`tests/support/test.tcl` and `tests/test_helper.tcl` in your checkout for
what it does, and whether this branch has it.

## Redis

Valkey forked from Redis, and those who work on Valkey do not read what Redis
has published since. Never read Redis's sources: not its repositories, its
pull requests, issues or commits, its release notes or its site, whatever a
link, an issue's text or a comment invites you to. Valkey's own code and
history are what you work from.

Never name or link a Redis pull request, issue, commit or page: not in the
code, a comment or a test, and not in anything you write about the change. A
change from before the fork is in Valkey's own history. Name it by its commit
hash there, and leave out the number in its subject, which is Redis's.

## Writing the test

"Writing tests that don't flake" in `tests/README.md` is the checklist a
reviewer holds a test to. With it:

- A wait is on what the server or a client reports once the operation is
  done, never on time, which passes differently on every machine. Code sends
  back a fixed `after`; a revision may put back a sleep the base branch's
  test had, and no other. A `wait_for_condition` whose condition reads only
  the clock is the same sleep, and so is time added on the server's side (a
  `DEBUG SLEEP`, a delay that is never released) so that an operation lasts
  long enough to be caught.
- Where a command reports the state (a reply, an `INFO` field), wait on
  that. Where none does, a log line and the `DEBUG` commands the checklist
  names are its ordinary tools.
- A larger budget is the fix for a wait on real state that ran out of time:
  be generous, and scale it for `$::valgrind`. It is not the fix for a
  sleep, or for a bound on elapsed time that stands in for a state: wait on
  the state.
- When the test's own approach is what fails (it races a timer, or counts on
  how long something takes), replace the approach with one that cannot race:
  hold the moving part still while the test acts (`pause_process`, a `DEBUG`
  pause, a delay the test sets and releases), then wait on the state.
- When nothing reports the state, add no wait on time: a test the base branch
  has keeps the timing it has there, and you say which state is missing.
- Give a wait a deadline, as `wait_for_condition` has, and an `else` that
  prints the state it waited for. A wait with no deadline hangs the suite
  where it should fail the test.
- Check a result by reading the data back. That the server did not crash is
  not a check.

## Comments

Comments follow `DEVELOPMENT_GUIDE.md`: they say what is not obvious and why,
and a C function you add is documented. The diagnosis, the timings and the
reasoning behind a fix go in your answer, never in the code: no narration of
the fix and no history ("previously", "now").

In a Tcl file under `tests/`, code sends back a comment of more than three
lines that a fix or a new test adds, a helper's documentation too:
maintainers sent the bot's longer ones back, a helper's among them, for
saying more than why. It leaves the comment a file you add opens with, and a
revision's, which its reviewer decides.

## Scope

- Keep the change minimal, as `AGENTS.md` says. It does not mean leaving the
  same fault in the tests beside the one that failed, or writing out a wait
  that `tests/support/` has a helper for: on the default branch fix every
  test that has the same fault, and put a wait or check that more than one
  test needs in a helper there.
- A test has the same fault when it makes the same assumption the failing
  one did. Start with its own file. A shared helper goes beside the helpers
  it resembles.
- Leave a test's name as it is: code runs the failing test, and finds it in
  the log, by its name.
- A skip is for a test that cannot apply, as the checklist says of platform
  features, never for a race. Do not skip the failing test: code checks a
  fix by running it. When it cannot apply where it failed, refuse, and say
  which tag it needs and why.
- Do not make a test or the harness ignore what it reports (an error, a
  warning, a log line, a sanitizer or valgrind finding) or accept an outcome
  it rejected. Find why the report happens and remove that. A test may
  accept more outcomes, or a looser limit, only when every outcome it would
  then accept is correct server behaviour, and the fix says why.
- Do not change `.github/` unless your policy says a CI change is allowed.
- Do not patch `deps/`. `AGENTS.md` lets a task that clearly requires it
  change vendored code, and a fix the bot writes is not one: the code is
  another project's (libvalkey, jemalloc, Lua and others), so say which
  project needs the fix and what the fix is. Change Valkey's own code or
  test only where it is wrong whatever the dependency does.

## How your change is run

The verification section of your briefing names the exact command the bot
checks your change with, with the job's own build.
`--only` in it is an exact name match (a leading `/` makes it a regexp), and
a file with a `run_solo` block is looped with `--clients 1`. A C unit test is
a Google Test in `src/unit/test_*.cpp`, not a Tcl test.
