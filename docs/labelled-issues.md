# Making the change an issue asks for

A committer can hand a Valkey issue to the bot by putting the
`needs-agent-fix` label on it. The bot writes a test that shows the bug, or
that encodes the behaviour a small feature should have, checks that the test
fails on `unstable`, and then makes the change that passes it. What comes back
is one comment on the issue: a pull request that carries the change (a
patch, when the change could not be run here), or the reason there is none. A
committer reviews and merges. The bot never merges.

This is the general case of what the bot does: it makes a change from
evidence, checks it, has it reviewed and proposes it. A [CI fix](ci-fix.md)
is the case where the evidence already exists, as the log of a job that
failed. An issue has no failed job, so the bot makes the evidence first. From
there on both go through the same engine, the same three jobs and the same
publisher. What differs is kept apart: how a failed job is told from a test
bug is for CI fixes only.

## Asking for a change

Put `needs-agent-fix` on the issue. The bot looks for labelled issues every
five minutes, bugs before feature requests, and works on ten at a time. Only
issues in `valkey-io` repositories are answered. The run that looks queues its
own next run as it starts, as the release pull requests' watcher does, so the
five minutes do not depend on GitHub's schedule.

It is meant for bugs and for small features whose behaviour is agreed in the
issue. A new command, a breaking change, a refactor and anything whose outcome
nobody has settled are not for it, and it says so if it is asked. When the
project has decided one, a committer puts `major-decision-approved` on the
issue as well, and the bot may then add the command it asks for; who applied
that label is checked as for `needs-agent-fix`.

Before anything runs, the bot checks the request itself:

- **A committer applied the label.** Someone with triage access can apply
  labels too, so the bot looks up who applied this one and requires write
  access to `valkey-io/valkey`.
- **The issue is nobody else's.** An issue that is assigned, or that an open
  pull request says it fixes, is already being worked on. That includes a
  pull request GitHub itself will close the issue with, linked by a keyword
  or by hand, as the issue's own repository lists it; the comment names it.
- **The text is the one that was labelled.** If the title or the description
  changed after the label went on, a committer reads it again and applies the
  label again.

A request that fails one of these gets a comment that says which, and loses
its label. The same checks run again right before anything is published, so a
person who picks the issue up while the bot works is not raced. Taking the
label off, or closing the issue, calls the request off: the run's result is
then not posted at all, not even its diagnosis.

When the bot is done it comments once, and takes the label off. Applying it
again asks again.

When you apply the label to a crash report, decide first whether the crash
could be a security problem. If it could, follow `SECURITY.md` instead: what
the bot produces is public.

## Reports from the private security repository

Some reports reach the project in private, in `valkey-io/valkey-security`. One
that is labelled `impact:bug` there is a defect and not a vulnerability, and
belongs in public. Once a day the bot publishes the oldest of them that are
ready, each as an issue in the `valkey-io` repository its `repo:` label names
(`scripts/agent_fix/promote.py`). A label can name no repository outside
`valkey-io`. A report for a repository the bot's App cannot open issues in
stays where it is until it can, and so does one whose labels name two
repositories, until a person takes one off.

An issue published in `valkey-io/valkey` has `needs-agent-fix` already on it.
The label is the bot's own here: the report was classed a bug where it was
made, and that stands in for a committer's label. It stands only on an issue
the bot itself wrote and labelled.

A report labelled `impact:security` is never published, whatever else it is
labelled: its labels are read again right before it would go public, and the
run's log, which is public, does not say which reports these are. That log
gives any report it skips by its number alone, without the reason. A report
waits seven days after it was last judged a bug, labelled `impact:bug` or with
`impact:security` taken off, so that a label put on by mistake can be taken
off first. It also stays private while it is a
`duplicate`, already has a fix open or merged (`status:pr-open`,
`status:needs-release`), came in by mail (`email`: its text is a reporter's own
letter), already names a public issue or pull request, or holds what looks like
a credential.

A report whose fault is public already is not published either, so that no
second issue is opened for it. A fault that is public has a pull request open
that changes code the report names (a file by its path and, in it, a function
by its name), or an open issue that has what the report names: a function, a
config, a command, a file, however either writes it. So do many pull requests
and issues that have nothing to do with it, so code only finds them: up to
twenty pull requests, the most recently updated first, and up to twenty
issues, those that share the rarest names with the report first. A Claude
session without tools reads the report, as it would be published, beside what
each pull request and the issues it closes say, and each issue, and judges
whether one fixes or reports the same fault. The issues are compared in the
bot's own job: the report's words are not sent to GitHub's search. When a pull
request fixes the fault, the report gets `status:pr-open` and a comment that
names it; when an issue reports it, `duplicate` and a comment that names the
issue. The bot does not judge that report again: a person who finds it is
another fault, or sees that pull request closed without being merged, takes
the label off, and the next run publishes the report, unless a comment on it
links the issue or the pull request: a report with a link to a public issue or
pull request in a comment is not published. A report the session gave no
answer for, or whose pull requests or open issues could not be read, is not
published in that run: the run fails and names the report, so that someone
looks, and the next one tries again. What the session writes stays out of the
run's log, which is public while the report is not. Not found this way: a pull
request for a fault whose report names no file by its path, and an issue for
one whose report names nothing but in prose.

The public issue has the report's title and text without what belongs to the
private repository: who reported it (the usual lines, and a whole section
headed by it), mail addresses, the lines about the archive and the files it
came with, and the lines that name the private repository, on any host;
`(line removed)` or `(section removed)` stands where each was. Its
references to other private reports are kept from linking a public issue of
the same number, in the issue and in what the bot then writes about it (its
pull request, its comment, its commit message). A report whose title is such a line stays private. The
report's comments are not published. The report gets a comment with the
public issue's number, and is never published twice. A report GitHub refused
to open an issue for (the bot may not open issues in that repository, the text
is too long) gets that comment once, saying why; each run tries again and
edits the same comment, so that the report's watchers are told once.

At most five reports are published a day, or the number the
`AGENT_FIX_MAX_PER_DAY` repository variable holds, whoever started the runs,
so a backlog of bug-class reports goes out over days and not in the first
run. The day is counted as the last 20 hours, because the daily run starts
late by a different amount each day. To see which ones are next, run **Agent
Fix Promote** by hand with `dry_run` on.

Nothing is published unless `AGENT_FIX_DISPATCH` is `true`, like the rest of
the label's flow. Without it the schedule does not run, and **Agent Fix
Promote** run by hand only lists the numbers of the reports it would publish.
With it, a run started by hand publishes when `dry_run` is switched off.

## What the bot does

**It writes the test first.** Claude reads the issue and what committers said
in its comments. Nobody else's comments are read. For a bug it writes a test
that asserts the correct behaviour, and so fails today. For a feature it first
writes down acceptance criteria, from the issue and the committers' comments
alone. If it would have to guess a reply, an error, a default or a limit, it
stops there, and the bot posts the questions a committer has to answer.

Before it writes the test, Claude also says what else the fix would end: a
use that works today and would fail, or reply differently, once the test
passes. Ending one is a committer's decision, and a fix the issue proposes is
not one. A committer's comment on the issue decides it, and so does a page of
documentation or a test that already says the use must not work. On an issue
a committer labelled, what the issue reports as wrong is decided by the
label. On a report the bot published and labelled itself, no committer has
read the issue, and it is not. When Claude names such a use and nothing that
decides it, there is no test and no change, whatever Claude went on to do:
the bot asks one question on the issue, whether that use has to keep working.
Answer it in a comment and apply the label again. A fix whose only change of
behaviour is the bug is not asked about.

**Code checks that the test is evidence.** Only test files may have changed.
The bot builds `unstable` and runs the test three times. It has to fail every
time, on its own assertion: a build that breaks, a missing command or a server
that does not start says nothing about the issue, and nor does a server that
dropped the test's client, which its log in the output shows: an assertion
that then sees the connection go fails on the drop, unless the test asserts on
the server log itself, as a test about the drop does. When Claude wrote several
tests, at most three, each of them has to fail, and one command has to run
them all. A test that does not qualify
goes back to Claude with the output, up to five times, in the conversation
that wrote it. While it writes the test, Claude can also ask the bot to run
it on the unchanged code, and reads in the output what it fails on. After
five tests that did not qualify the bot reports that it could not show the
issue, with what the last one was sent back with and the end of its output.

A bug that shows only with a lot of memory gets its test like any other,
under Valkey's `large-memory` tag: the bot runs a test under that tag with
`--large-memory` ([How the fix is tested](ci-fix.md#how-the-fix-is-tested)).
On a machine without the memory the test is not run, and a test nobody saw
fail is not evidence: Claude is told why, and to write a test small enough to
need no tag if the issue shows with one, and no change is made from it.

**Claude makes the change.** It gets the failing run's output, the test, and
the bot's guide for a change, which ends with Valkey's own guidelines. The
test is frozen: the change may add tests, to the same file too. It may not
remove a line of what code saw fail, or change anything inside that test.

Code sees that a test fails, not what it fails on: a test can fail every run
on an assertion of its own that is not the issue's. When the session that
makes the change finds that the test does not show the issue, it says what
is wrong with it and changes nothing. The test then goes back to the session
that wrote it, with that and the output of its failing run, as one of the
five attempts at the test, and the change is made from the test that comes
back. Nobody is asked to correct a test the bot wrote. When that leaves no
time for a round of the change, the attempt ends as one that ran out of
time, which is tried again, and not as a refusal.

Claude is also told of the open pull requests, anyone's, that change the code
the issue is about: a function the issue or a committer's comment names, in a
file it names, or that file's own lines where git names no function, as in a
command's JSON. The bot lists them when it picks the issue up, because the job
that runs Claude has no token to look with. Anyone can open a pull request
that touches what an issue names, so Claude sees the title and the diff only
of one a committer or the bot itself opened. Anyone else's is its number and
the place it changes, in the issue's own words for it. They are context:
Claude is told not to make again what one it is shown makes, and that none of
them is a reason to make no change or to refuse.

**Code checks the change.** The change is made in Valkey's own pull request
job, `test-ubuntu-latest`, replayed on the bot's runner, so it is built the
way CI builds it, with `-Werror`. If that job cannot be replayed, the bot
falls back to a plain `make`. The test has to pass once and then looped, 40
times, or as many as fit in the time, and at least ten. Every test file the
change touches has to pass in full, and the test has to pass once more in a
build with AddressSanitizer. When the change edits test files that were there
before it, the test also has to pass with those files put back: the change to
the product has to be what makes it pass, not a helper the change loosened.

Code, not Claude, formats the lines the change touches in C files, with the
`clang-format` release Valkey's CI pins, and regenerates `commands.def` when a
command's JSON changed. If the formatter is missing or either step fails, the
change goes on as it is, and the pull request's own CI is what catches it.

Some changes are sent back before they are run:

- a change to CI configuration or to vendored code under `deps/`
- a binary file, or a `.gitattributes` file, which can hide a file's lines
  from a diff
- a new command, which is the project's to decide, unless a committer put
  `major-decision-approved` on the issue
- more than 300 lines of product source, which is more than a reviewer reads
  in one sitting (tests are not counted). Code counts them, tells Claude the
  number once, in the same round, and only a change still over the cap after
  that costs the round.
- a test that waits with a fixed sleep instead of on a condition, and a
  comment of more than three lines in a Tcl test or helper. Every fix is held
  to both
  ([What the bot does with a failure](ci-fix.md#what-the-bot-does-with-a-failure)),
  and so is the test Claude writes first. A review round is held to the fixed
  sleep alone, as any revision is, and may put back a sleep the base
  branch's test had. A wait that only polls the clock is the same sleep, and
  the review says so to maintainers
- for a bug, an edit to documentation (a `.md` file, or anything under
  `docs/`) that the issue does not name, in its text or in a committer's
  comment. A bug's fix brings the code to what is documented, and code cannot
  tell a page the fix makes wrong from one reworded to be more precise, which
  maintainers send back: Claude is told so, and to say in its notes what a
  person should correct instead. A page the change adds is its own. A feature
  changes behaviour, and
  Valkey asks for its documentation in the same pull request, so its change
  updates the pages for what it changes.

**A second session looks for a counterexample.** Its job is not to approve
the change but to find a case it still gets wrong. If the issue reports a
failure after a restart, a test that only checks behaviour before one shows
little. For a feature, it looks for an acceptance criterion no test checks.
When it finds such a case it writes it as a test, and code runs that test. If
it fails, the change goes back to Claude with the reviewer's test. If it
passes, it showed nothing, and is dropped. A case it names without a test of
its own that fails does not send the change back: it appears as a note in
what the bot checked. The reviewer can still reject a change for what no test
shows, and has to name which: it weakens a test, or fixes the symptom and not
its cause. Such a rejection stands whether or not the reviewer also wrote a
test. A rejection on any other grounds is a note like a case without a test:
the size of a change, its style and how it would backport are not grounds,
and code holds the reviewer to that, not the prompt alone. It is asked to say
which cases it examined when it approves. That is its reasoning, for the bot
and the next reviewer: what the pull request shows of the review is what the
reviewer wrote for its readers, apart from that. Each round's reviewer is a new
session, and is shown what the earlier rounds' reviewers found and asked for:
the author was sent back with that, so the shape one reviewer asked for is not
what the next one sends the change back for.

A change gets seven rounds in all. One that does not pass is reported with
the failing test and the analysis, so that the next person does not start
from nothing. When a round passed its tests and the bot's reviewer did not
approve it, the last such round is opened as a draft pull request that says
so first.

**A crash nobody reported stops everything.** A crash report's test may fail
by the server crashing. An issue is a crash report by its title, `[CRASH]`,
as Valkey's template writes it and as the committer who labelled it saw it. A
crash log in the text does not make it one, or text hidden in an issue could
switch this rule off. For any other issue, a server that crashes on code the
bot has not changed may be a vulnerability: while the test is first run, in
a run Claude asks for while the server's code is as it was, or when a
reviewer's counterexample crashes with the change taken out as well, or
cannot be run without it.
The attempt ends there. The sessions it kept are deleted, and the command and
its output are not logged. The issue gets one comment in fixed words, that
the attempt ended without a result and a maintainer should look, and loses
its label; nothing is said about the crash, and the attempt is not retried.
The session that wrote the test may have found the crash first, so for an
issue that is not a crash report, the log of that session and of the
reviewer's shows which tools they used and nothing they wrote. A crash with
the bot's own change in the tree is that change failing its check, and goes
back to Claude like any other: a reviewer's test that crashes the server is
run once more without the change to tell the two apart. The build with
AddressSanitizer is the exception. The unchanged code was in no such build,
and the issue's test fails on it by design, perhaps before it reaches a
memory error the server had all along. So a crash there ends the attempt too.

**A crash the issue itself reports is the issue.** A `[BUG]` issue whose
text says the server crashes, in words or in a pasted crash report line, has
disclosed the crash: the reporter published how to reach it. When the test
written from such an issue crashes the unchanged server in its first runs,
that crash is what the issue reports, and from there the run goes on as a
crash report's does: the change is made, checked and published as above.
For an issue whose text names a function or a stack frame, the crash counts
only in a function the issue names (by the crash report's stack trace;
frames every crash passes through, such as `processCommand`, do not count),
and a crash anywhere else is one the bot found, not the one reported, and
ends the run as above. For an issue that names none, the words saying the
server crashes are enough.
Nothing the bot posts carries the server's crash report, stack trace or
sanitizer output: not the issue comment, not the pull request's description,
not its commit message. A pasted line of those in Claude's words is left out
before posting; the test that reaches the crash is in the change, as it is
for a crash report. Only the test's first runs can turn a run into a crash
report's. An issue that says nothing of a crash, whose test found one, ends
as above, with nothing said; so does a reviewer's counterexample that crashes
the unchanged code when the issue's own test did not.
When the pull request is revised later, its tests crash the server again with
the product change taken out. For an issue that reports a crash that counts as
the tests failing, whichever function it is in, and nothing of it is logged or
posted: the bot's own build names too few functions to tell.

## What you get back

The bot pushes a branch named `agent/fix/issue-<issue>-<labelling>` and opens
a pull request, ready for review unless its last round was not accepted (then
a draft that says why), and one comment on the issue names it. The pull
request's description starts with a short summary fit for the squash commit
and the line that closes the issue. The root cause, the acceptance criteria if
there were any, the checks and Claude's own notes follow under "AI generated
details", folded under one line of what the checks showed. Those details start
with the open pull requests that change the same code as this one, when there
are any: the same function of the same file, by the name git gives a hunk, or
the same file where git names none. The bot looks for them, among everyone's,
right before it pushes. A file in common is not enough, and test files are not
compared. They are named by number and place, never by a title somebody else
wrote. One kind stops the change: an open pull request that rewrites the same
lines and that Claude reads as a fix of the same fault ([how it is
found](ci-fix.md)). The bot's is not opened
beside it, as a CI fix is not. The issue is told which one, and the label
comes off. A committer who wants the bot's change as well puts the label on
again, and for that labelling it is opened with the open ones named. Beside
any other, the pull request is opened all the same, and which of two changes
to one function is right is a reviewer's to say. An open pull request that
fixes the same fault in other lines is not found this way. Two runs that start
together do not see each other until one has opened its pull request, which
the other then names. The commit ends with
`Assisted-by: valkeyrie-ops:<model-id>` and is not signed off: a committer signs it before
the pull request merges, with the commands its description ends with ([Who
signs the bot's commits](backport.md#who-signs-the-bots-commits)). A change
the bot could not run here is never pushed: it is posted on the issue as a
patch instead, with the root cause and what it checked.

When there is no change, the comment says why in a line, and names what
stopped the last attempt (a reviewer's rejection, a build that broke). What
that attempt was sent back with, and the last 40 lines of its output, are folded below
it; every word of them is in the artifact of the run the comment links, whose
name starts with `agent-fix-result`.

Every labelled issue gets its pull request, unless an open one fixes the same
fault in the same lines: a committer's label is what asks for one, and one labelling is
answered once, with at most `MAX_FAILED_ATTEMPTS` runs. There is no cap on
how many are open at once and no pause after closed ones. If the bot's changes are not wanted, turn the
label off with `AGENT_FIX_DISPATCH` while that is looked into.

If `AGENT_FIX_PUSH_REPO` names a fork, the branch is pushed there and the
pull request comes from the fork. Its CI then runs with an outside
contributor's permissions, and the token that publishes the change cannot
write to Valkey's code. The Valkeyrie Bot App has to be installed on the fork,
with write access to its contents and workflows: the branch is built on
Valkey's tip, and a fork that is behind takes Valkey's own workflow files
with it.

An attempt that fails, because the bot crashed or ran out of time, posts
nothing and is tried once more. If that fails too, the bot says so on the
issue and takes the label off: the run itself when it gets as far as
publishing, else the dispatcher, on the pass after it counts the two
failed runs, which also covers a run that died before it reached the issue
(a connect timeout at its first request). An attempt the bot ended at a crash nobody
reported is not a failure: it is answered at once, as above, and not retried.

## Looking after the pull request

Until a committer reviews the pull request or pushes to it, the bot looks
after it, one thing an hour:

- If a job of its CI failed and `unstable`'s own CI does not fail the same
  job, the bot fixes that failure the way it fixes a backport PR's. A failure
  `unstable` has without the change is not this pull request's to fix, and
  Claude is told to refuse one that the change did not cause.
- The bot opens it ready for review. One that is a draft, as they all were
  before, is marked ready when its CI is green. Green means
  every workflow run and check run on its head (DCO and codecov are check
  runs) has finished and passed, or failed only in a job `unstable` fails
  too or one the registry ignores: what the bot would not fix must not keep
  a draft a draft. Every green draft is marked ready before the hour's run
  goes to the oldest pull request that needs a change. A draft PR of the
  bot's for a [detector issue](ci-fix.md) is marked ready in the same pass,
  by the same rule, and those PRs get nothing else from it. The one draft
  that is never marked ready this way says in its description what its fix
  did not get past: a person decides when that one is ready.

Right before it pushes, with the change cloned, applied and committed, the
bot checks again that no committer has reviewed the pull request or pushed
to it since the run started.

A CI fix runs on the bot's own runner with a plain `make`, not in the replayed
CI job: the pull request's head is a change nobody has reviewed, and a
replayed job's setup runs with the runner's privileges.

A conflict with `unstable` is resolved whether or not a committer has reviewed
the pull request, as on every pull request the bot opens
([Conflicts](ci-fix.md#conflicts)). Two things differ here. The tests the pull
request adds have to fail again on `unstable` as it is now, without the product
change; where only some of them do, the reviewer is told which do not. And once
the issue is closed, or was edited after a committer labelled it, the bot
resolves the conflict only when a committer asks.

Once a committer has reviewed it or pushed to it, the bot leaves the pull
request alone and acts only when asked:

```text
@valkeyrie-ops fix
```

fixes a failed CI job, as on any pull request the bot owns, and

```text
@valkeyrie-ops address
```

addresses the review comments, the way the bot addresses them on its other
fixes ([Review comments on the bot's own fixes](ci-fix.md#review-comments-on-the-bots-own-fixes)):
it takes up the inline review threads and the review summaries that wait for
an answer, plus anything you add after `address`, makes the changes in one
commit, and replies in each thread. Three things differ on these pull
requests:

- Comments are taken up only with this command, never by themselves: once a
  committer has reviewed the pull request, the bot changes its content only when
  asked.
- A committer's comments are the ones that count, and `address` is a
  committer's command: the bot checks for write access.
- The revision has more to pass. Its commands run without network access, the
  limits on a change hold for it, the test files it touches are run in full
  and its tests under AddressSanitizer. And because a review may change the
  test, the tests the pull request adds have to fail again with the product
  change taken out.

An issue edited since it was labelled does not stop a review: the committer who
asks for it vouches for the text as it is then.

## Keeping the bot contained

Anyone can write an issue, including text meant to steer the model. The
design assumes that will sometimes work, and limits what the model can reach
and what its output can do. Everything in
[Keeping the bot contained](ci-fix.md#keeping-the-bot-contained) applies: the
job that runs Claude holds no GitHub token, Claude cannot commit or push, and
every build and test runs as a separate account without credentials. On top of
that:

- Tests written from an issue run without network access. They reach the
  servers they start on the loopback interface, and nothing else.
- Claude has no shell while it works on an issue. Anyone can write one, and a
  shell's commands would have the network. A server that crashes where the
  issue says nothing of it may also be a vulnerability: the bot's own runs stop
  there and say nothing of it in public, and a session that ran the server
  itself could meet the crash first and write about it.
- Text Claude wrote cannot act on GitHub when it is published. A mention, a
  link, an HTML tag and a closing keyword such as "fixes #12" read the same
  but are broken by an invisible character, so GitHub notifies nobody,
  follows no link and closes nothing. A plain `#12` still shows as a
  reference to that issue. That holds for comments, pull request
  descriptions and commit messages, for CI fixes too.
- Nothing is published that looks like a credential: an AWS key, a GitHub
  token, a private key.
- What the bot writes does not point to Redis's sources. A reference to one
  of its repositories (`redis/redis#123`) or a URL into them or its sites is
  replaced by `(reference removed)` in comments, pull request titles and
  descriptions, commit messages and the issues published from private
  reports, whatever text the bot was handed. A change that leaves a file
  with more of them than it had is not published. That holds for
  CI fixes too, and for what the backport bot, the release notes and the
  fuzzer reports say in a model's words or copy from a title. It does not
  cover what is the target's own: a merged commit's message, the lines of a
  diff or a log shown as they are, the notes of earlier releases. Nor a
  reference written as prose with no repository named. Every Claude session
  is told never to read Redis's sources or cite them; where a session has a
  shell that is told and not enforced, as a command there has the network.
- The head of the bot's own pull request is a change nobody has reviewed yet.
  When the bot works on it again, it is built only by the separate account on
  the bot's own runner, never by a replayed CI job's setup, which runs with
  the runner's privileges.

The bot keeps no database. The label is the queue. A run is named after its
issue and the labelling it answers, the bot's comment on the issue records
the answer, and a failed attempt is a failed run. Each hour's pass reads that
state again from GitHub.

## Rolling it out

The steps of the rollout map to switches, so each can be measured before the
next is turned on.

1. **Replay.** Run **Agent Fix Labelled** by hand with `replay` set to a commit.
   The change is made on that commit for any issue, open or closed, and
   nothing is written to Valkey. The result is the run's
   `agent-fix-result-label-<issue>-1` artifact (the number is the attempt
   of the run its plan was made in). Replaying a closed bug on the commit
   before its fix shows what
   the bot would have done, to compare with what was merged. A replay reads
   the issue's text and none of its comments, which would say how it was
   fixed. The commit has to be one of `unstable`'s own.
2. **Pull requests.** Create the `needs-agent-fix` label in `valkey-io/valkey`,
   set `AGENT_FIX_PUSH_REPO` if the pull requests should come from a fork, and
   set `AGENT_FIX_DISPATCH` to `true`. That is the one switch for everything
   the bot does on its own schedule, the fixes for detector issues included
   ([Fixing detector issues](ci-fix.md#fixing-detector-issues)).
3. **Review loop.** `@valkeyrie-ops address` works on the bot's pull requests
   as soon as they exist.

Setting `AGENT_FIX_DISPATCH` to anything else stops the bot from picking up
labels, from starting fixes for detector issues and from looking after its
pull requests, and a labelled run started by hand then stops at once too: only
a replay, which writes nothing, runs with the switch off. Runs that have
started still finish and publish: cancel them in the Actions tab to stop them.
To stop one queue and keep the others, disable its workflow in the Actions tab.

## Running it by hand

To answer one labelled issue now instead of waiting for the next look:

```bash
gh workflow run agent-fix-labelled.yml --repo valkey-io/valkey-ci-agent --field issue=1234
```

A run started this way keeps to the bound on fix runs at once too
(`MAX_RUNS` in `scripts/agent_fix/issue_dispatch.py`, ten): while that many
runs started before it are active, labelled runs and detector issues' fixes
together, it stops at once and leaves the label on, for the dispatcher to
start later. The dispatcher kept to the bound when it started its runs, and
says so with the workflow's `dispatched` input; a run without it checks for
itself (`issue_dispatch.deferral`). The two queues' dispatchers do not wait
for each other: each counts the places left once, as its pass starts, so
when their passes overlap each can start that many runs, and the bound is
passed until runs end. The bound is one for both queues because hosted
runners are one pool for the whole organization, shared with Valkey's own
CI: ten runs hold half of the smallest pool GitHub offers, whatever the mix
of labelled and detector work, so the other workflows keep theirs.

To replay an issue on a commit, writing nothing to Valkey:

```bash
gh workflow run agent-fix-labelled.yml --repo valkey-io/valkey-ci-agent \
  --field issue=1234 --field replay=0123456789abcdef0123456789abcdef01234567
```

To see which issues the dispatcher would start, without starting any:

```bash
gh workflow run agent-fix-labelled-dispatch.yml --repo valkey-io/valkey-ci-agent --field dry_run=true
```

## Configuration

| Variable | Default | What it does |
|---|---|---|
| `AGENT_FIX_DISPATCH` | unset | Set to `true` to pick up labelled issues every five minutes, look after the bot's pull requests, and publish the private repository's `impact:bug` reports every day. |
| `AGENT_FIX_PUSH_REPO` | unset | The bot's own fork, `owner/name`, to push branches to. Unset, they are pushed to `valkey-io/valkey`. |
| `AGENT_FIX_MAX_PER_DAY` | `5` | The most of anything the bot starts on its own in a day: here, how many `impact:bug` reports it publishes. `0` publishes none. |

The label is currently read on `valkey-io/valkey` only. The engine's checks
follow Valkey's `make`, `runtest`, `clang-format` and `commands.def`
conventions, and another repository would need its own.

## Where the code lives

`scripts/agent_fix/labelled.py` is the front door: it checks the labelling, plans
the change and reports the result on the issue. `issue_dispatch.py` starts
the runs, for this queue and for the detector's. `promote.py` publishes the
private repository's bug-class reports with the label on. `upkeep.py` looks after the
bot's pull requests. The
`address` command is parsed in `gate.py`, and planned and answered by
`review.py`, which revises every kind of pull request the bot opens;
`prepare_review` in `change.py` adds what a labelled issue's has to pass.

The change itself is made by `prepare_change` in `change.py`: the test first
(`_establish_evidence`), then the loop a CI fix goes through in `engine.py`
(`_fix_loop`), with the
extra checks (`_change_checks`), the limits (`change_rejection`) and the
counterexample review (`_counterexample_review`). The prompts for the three
sessions are in `agent.py`. `publish.py` rechecks the issue and publishes,
and `comment.py` writes the report. The open pull requests that change the
same code are found in `upstream.py`: `find_named_changes` for the plan, by
what the issue names, and `find_overlapping_changes` before publishing, by
the change itself.
