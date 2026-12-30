# Fixing a failed CI job

A failed job is not always a product bug. Before the conventions below, which
hold for every change, decide what this failure is.

## First decide what failed

- Test bug: the test assumes a timing, an ordering, or a state the server does
  not guarantee. Fix the test, with the polling helpers the repository's docs
  describe rather than a fixed `after N`.
- Harness bug: the test framework itself races or mishandles a server
  (`tests/support/`, `tests/helpers/`, `tests/test_helper.tcl`). Fix it there.
- Environment: a port clash, an out-of-disk runner, a missing tool. Refuse;
  that is not a code fix.
- Product bug: the server broke something it promises. Fix `src/`. Never make
  a test pass by weakening what it checks.

Decide which it is before choosing where to fix it, and start from neither
answer. Ask what the test is entitled to expect of the server, find where
the server implements that, and look in the log for what tells a server that
broke it from a test that assumed more than the server promises.

A C change is necessary when the log shows the server breaking a promise a
user could see (a crash, a wrong or lost reply, lost data, a state it never
leaves). The server here is every program built from `src/`, a command-line
tool that a test runs as much as the server itself: one that never returns
has not left its state, and a defect of one is fixed there, not left to the
maintainers in a note. Then the test is right: where your policy lets you change `src/`,
fix the server and leave the test as its coverage, and do not rewrite the
test so that it no longer meets the defect. When the failing test meets the
defect only some of the time, bring a test that reaches it on purpose: code
runs it without your change to the server, where it has to fail every time.
A server that is briefly
in a state the test did not expect, and gets out of it on its own, is not
that: fix the test to wait for the state it depends on, and say in
`validation` what the server did, so a maintainer can decide whether it needs
a change of its own.

When a C change is necessary, make the smallest one, the way earlier fixes to
that code were made: look for them in the test's history and the merged
changes you are given. Make it where every caller that meets the fault is fixed, not only
in the path the failing test takes.

A fix in the test or the harness alone leaves the server as it is, so it
treats what the server did as within what it promises. Say in
`server_behaviour` what the server did in the failing run, the function that
does it, and why that is so: a reviewer checks it against the code.

A test that fails once in many runs is still a bug. Find the race in the log
(`--dump-logs` prints each server's log after a failure) before editing. The
log marks a failed test `[err]` and a test client's failure `[exception]`:
search it for those and for the failing test's name, and read the server
output around them.
