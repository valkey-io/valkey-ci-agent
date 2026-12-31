# Fixing CI failures

The CI fix bot takes one failed CI job, works out why it failed, and proposes
a fix. It treats its own fixes with suspicion. Before anyone sees a fix, the
bot reruns the failing test with the fix applied and asks a second,
independent Claude session to review it. Even then the fix is only a
proposal: it arrives as a commit on a pull request, where CI runs as usual, or
as a patch in a comment, and a maintainer decides what happens next. The bot
never merges.

## Asking for a fix

On any `valkey-io/valkey` pull request, members of `valkey-io/contributors`
can ask for a fix by starting a comment with:

```text
@valkeyrie-ops fix
```

You can point it at a particular run or job, and add a hint in your own
words:

```text
@valkeyrie-ops fix https://github.com/valkey-io/valkey/actions/runs/123/job/456 the timeout looks too tight on slow runners
```

Without a link, the bot picks the failure on the PR's latest commit that it is
most likely to be able to fix. It prefers ordinary test jobs, then lint and
build jobs, whose fix often belongs in the CI configuration, which the bot
changes only on its own backport branches, and leaves sanitizer and valgrind
jobs for last. `@valkeyrie-bot fix` works as well.

The bot looks for new requests every half hour. When it picks yours up, it
reacts to your comment. When it is done, it replies on the PR with the fix or
the reason there is none. An attempt that fails, because the bot crashed or
ran out of time, posts nothing: your comment gets a thumbs-down reaction.

What you get back depends on whose PR it is. On a contributor's PR, or a PR
from a fork, the bot never pushes anything. It posts the fix as a patch in a
comment, and the author can apply it or not. On the bot's own PRs, meaning
backport PRs and the PRs it opened to fix something, it pushes the fix as a
new commit. A sweep PR carries only backports, so its fix goes to unstable
first when unstable has the failing test, or else to its CI-sweep PR
([Backports](backport.md#when-a-backport-prs-own-ci-fails)).

Every commit the bot writes is committed by `valkeyrie-ops[bot]`, the GitHub
App it runs as, and ends with `Assisted-by: valkeyrie-ops:<model-id>`. The
bot does not sign it off: a committer signs the PR's commits before it merges,
with the commands its description ends with
([Who signs the bot's commits](backport.md#who-signs-the-bots-commits)).

## Other ways a fix starts

The bot also starts without being asked in three situations, and a committer
can start it from an issue.

When a maintainer leaves review comments on a fix the bot opened into
`unstable`, the bot revises the fix. See
[Review comments on the bot's own fixes](#review-comments-on-the-bots-own-fixes).

When one of the bot's own backport PRs fails CI, the backport workflow's
hourly CI follow-up hands one failed job at a time to this bot. That is
described in [Backports](backport.md#when-a-backport-prs-own-ci-fails).

When the [Test Failure Detector](test-failure-detector.md) files an issue for
a test that failed in Daily CI, the bot can try to fix that too. A maintainer
can start this for one issue by hand, and an hourly dispatcher starts it for
every eligible issue unless it is switched off. See
[Fixing detector issues](#fixing-detector-issues).

When a committer labels an issue `needs-agent-fix`, there is no failed job at
all. The bot first writes a test that fails because of what the issue
reports, and then makes the change with that failing run as its evidence. See
[Making the change an issue asks for](labelled-issues.md).

## What the bot does with a failure

**It pins down exactly what failed.** The bot records the run, the attempt,
the job and the commit that failed. For a PR, the failure has to be on the
PR's latest commit, because a fix for an older commit would be fixing code
that is no longer there.

**It recreates the job where it can.** The fix is prepared inside a copy of
the job that failed: the same runner or container, the same setup steps, the
same build flags and the same test command. Many failures only happen on one
platform or with one build configuration, so this matters. When the job can't
be recreated faithfully, for example because it runs in a VM or one of its
steps depends on a secret, the bot works on a plain Ubuntu runner with a
default build instead. It does the same when the copy of the job stops before
the fix starts.
[How the failed job is recreated](#how-the-failed-job-is-recreated) has the
details.

**It looks for a fix that already exists.** Before writing anything, the bot
searches the git history for merged commits that mention the failing test,
change its file or a source file the error points at, or reference its issue.
On a release branch, the answer is often a fix that already landed on
`unstable` and was never backported, and porting it is better than writing a
new one. On `unstable`, a matching commit newer than the failure suggests the
problem may already be fixed. Claude gets what the search finds as a plain
list, newest first, with why each commit is on it and the diffs of at most
five that the branch lacks: first those whose message names the test or the
issue, then those that name only the start of the test's name. Code does not
rank the list or say that any commit on it is the fix, and the bot's report
says nothing of the search: which commit fixes a failure is Claude's to say,
and the reviewer's to check.

**It looks up the failure's record in CI.** One job's log does not say since
when a test has failed, or in which other jobs it fails, and that is the first
thing a maintainer checks. The plan job reads the failed run and the runs of
the same workflow before it, up to fourteen in all: when each ran, its commit,
how the failed job ended in it, and which failed jobs' logs show the same test
failing. It reads at most forty logs, the failed job's own in every run first,
stops after three minutes with what it has, and names the failed jobs whose
log it did not read. The fix job then lists, for each failing test, the
commits between the last run in which it did not fail and the first in which
it did, each with whether it changes `src/` or `tests/`. A run whose job
failed counts as one the test did not fail in only when the job's log shows
the test passing. Claude and the reviewer get this as a record: code does not
say what it means. A job that Valkey's weekly run calls for a release branch
is followed among that branch's jobs only, with no commits, since the run's
own commit is `unstable`'s. A failure whose record cannot be looked up is
fixed without one.

**It works out how the fix will be checked.** The job's log is the evidence
of what fails. The bot works out the command that will verify a fix (the
job's own build and test command, for the failing test only) and tells
Claude what it is. Some failures have no command the bot can run: a sanitizer
or valgrind report that names no test, a sentinel or legacy-cluster test, a
lint. For those the bot checks that the change builds: a change already
merged upstream comes first, and where none fixes the failure Claude writes a
patch. When there is nothing upstream to port, as on `unstable` itself, the
patch is reviewed but not run.

Claude reads the whole log, and often can tell which test a report or a test
client's exception came from where the bot's parser cannot. It names that
test, and the bot runs it with the change the way the job runs it, under
valgrind or a sanitizer when the job uses one. The bot checks only that the
test is in the checkout; the reviewer is told the test was named by Claude
and checks it against the log. A job that runs only the module API tests,
like Daily's valgrind "misc" jobs, is replayed in its own environment too.

The bot never pushes a patch it wrote and could not run. It posts the patch
in a comment, says that it was not run, and leaves it for a person to apply.
A port of a commit merged upstream is still pushed when it only builds here:
it ran where it was merged, and the PR's own CI runs the check.

**Claude diagnoses and edits.** Claude gets the job's whole log, whatever the
history search found, the verification command, and Valkey's testing
conventions: the bot's own guide in `scripts/agent_fix/guides/` (how to tell
what a failed job is in `valkey-io__valkey.failed-job.md`, then what every
change follows in `valkey-io__valkey.md`),
which ends with Valkey's own guidelines (`AGENTS.md`, `DEVELOPMENT_GUIDE.md`,
`tests/README.md`, `src/unit/README.md` and what `.github/instructions/` tells
Valkey's automated review to hold a pull request to). Those are taken from the
default branch, so an older release branch gets the current ones and a pull
request cannot change the rules its fix is judged by. They decide style and
conventions: the bot's guide holds only what the bot adds, and says why where
it is stricter. The reviewer reads the same file. Claude then does one of three things: ports an existing fix (preferred
when one fits), writes a small patch, or declines. It is told to aim for the
fix a maintainer would write. Where the evidence leaves a few possible causes
and one change is right under each of them, it makes that change and says what
is not established. It declines only when it can justify no change. Claude
works in a scratch copy of the code. It can edit files there but cannot commit
or push.

On a backport branch a change that is merged upstream comes first. Claude
ports the commit, or adapts it and names it. The bot gives it every commit
the branch lacks with the files each changes,
the diffs of the newest ones to the files the failure names, and the diff of
a port that did not apply. A patch is reported as adapting a commit only when
the bot finds that it does: the named commit is merged, is not on the branch
yet, and the patch is that commit's change. At least half of the lines it
adds are the commit's, or at least half of the lines it removes are lines the
commit removes. An adaptation often writes something else in their place,
such as another encoding to assert or a wider tolerance. Naming a commit that
only touches the same file is not enough, and the reviewer reads the named
commit's diff next to the patch.

One failure often shows up on several release branches, so Claude is also
given what the bot's pull requests into the other release branches changed in
the files the failure names, with diffs. When one of those commits fixes the
same failure, it makes the same change here, so the branches do not each
carry a different fix. A commit that was reverted is left out.

Where no upstream commit fixes the failure, such as a test that is flaky on
`unstable` too, Claude writes the fix on the backport branch, in the test or
the test harness only. It is verified and reviewed like any other patch, and
the report says that the default branch does not have it, so a maintainer can
decide whether it needs the same fix. Product source (anything outside the
tests) changes on a backport branch only by a port or an adaptation of a
merged upstream commit: a patch that changes it without being one is sent
back, and if the fix has to be there Claude declines and says what the
default branch needs. One case is repaired by hand: a backport pull request
whose own run fails in its build. The repair goes beside the backport that
broke it and is reviewed with it. The branch's scheduled run is of what is
already merged, so a build that fails there follows the rule like any other
failure of the branch, whatever broke it.

On every branch Claude first decides which is wrong, the server or the test,
where the server is every program built from `src/`, its command-line tools too,
from what the test is entitled to expect of the server and where the server
implements it; it is not told to start from either. On `unstable`, when the
server itself is wrong it fixes the server and keeps the test as its coverage,
and it fixes other tests that have the same fault in the same change. A patch
that changes tests alone has to say what the server did in the failing run and
why that is correct, and the reviewer checks that against the code: without
it the patch is sent back.

**Code checks what Claude handed back.** The bot rejects anything that doesn't
add up: a commit Claude made itself, a fix with no root cause or reasoning, a
port that isn't a real merged
commit or is already on the branch, or a suggested patch that is too large.
A patch Claude wrote is also sent back when it adds a comment longer than
three lines to a Tcl file under `tests/`, a helper's documentation too and
all but the one a new file opens with, or a fixed `after N` sleep: what
reviewers sent back most often is checked in code, not left to Claude's
instructions. So is a link in the paragraphs that open a
pull request's description, which become the commit message, and the name of
a field of Claude's own answer (`adapts_commit`, say) in the summary, the
cause, the reasoning or the notes, which are published for people who never
saw that answer. A revision is held to the fixed sleep, the link and the
field's name only, and may put back a sleep the base branch's test had: for
the rest, a reviewer's own words decide it. A `wait_for_condition` that only
polls the clock is the same sleep written another way, and no pattern looks
for it: the review of a fix and of a revision is told to reject it. Nor does
one look for a guess given as the cause: the root cause and the summary are
published as what the log and the code show, and the review rejects a patch
that states as fact what they do not.

What reviewers asked for most often is the same fix in the tests beside the
one that failed, which were copied from it. So a fix for the default branch
is sent back once more: when a line it replaces in a test file still stands
somewhere else in the tests, next to the same line it stood next to where it
was replaced. Claude gets each place, with its file, line and test, and
either makes the fix there too or says in its notes why that test is
different. What it leaves after that is named in the checks, and the
reviewer judges it against those notes. Only lines a patch takes out are
looked for: a fix that only adds lines, a wait after a command, say, is left
to the reviewer.

## How the fix is tested

A fix for a bot PR or a detector issue has to pass a feedback loop before it
is published. The loop runs at most seven rounds within the fix's time
budget. One Claude session gets at most two hours of it, and 75 minutes are
kept back for verification and review.

Claude has a shell in the checkout, where it builds and runs tests, and reads
the commits' messages with git (see [Keeping the bot
contained](#keeping-the-bot-contained)). While it writes a fix that the bot
has a command to check, it can also ask for a check: the bot runs that command
once on the tree as Claude has left it, from source as the final verification
will, then each test the change adds, and the same session carries on with the
output, of a run that passed as of one that did not, and the time it has left.
The session and its checks share the session's time, and one check gets at
most half of what is left, so that a test that hangs still leaves time to
answer. Whatever the run wrote to the tree is taken out again. Claude's
process has ended before the command runs, so a check runs with no process
beside it that holds the model's credentials, and the conversation is kept
where the account the tests run as cannot reach it. A labelled issue's change
is written the same way, but without the shell, and so is a revision for a
review of one. A revision's check runs the tests its pull request has with the
patch on, as its round does.

The rounds of a fix share one conversation. A session
whose answer is sent back, by one of the bot's rules or by the review, is
taken up where it ended and told why: a new session read the log, the guide
and the code again from the start. A diagnosis the review turns down starts
a conversation of its own, on a clean tree.

In each round, a port is first cherry-picked into the code. If it conflicts,
Claude can adapt it into a patch instead. The fix is then built, and a build
that breaks goes straight back to Claude. A fix under `deps/` makes the build
start clean, because Valkey's makefile otherwise keeps the libraries it built
before.

Then the failing test is run with the fix applied, once. When it cannot pass
alone (with `--only`, runtest skips the other tests but still runs the code
between them, which may need what a skipped test set up), it is run in its
own top-level block, then its whole file once. Whichever passed is then run
in a loop: 40 times, or 4 under valgrind, or as many as fit in 45 minutes
when one loop is slow. The test has to run and pass every loop. When the time
for them is up first, the ones it finished count, and the report says how many
they were. The fix goes back to Claude instead when the server crashed in
one, or when they had more than three times the time that those and one more
should take: that is a loop that hangs.
When the review leaves no time to loop a fix it approved, the report says that
instead. A whole-file run is not looped.

Valkey tags a test that needs more than 100MB `large-memory`, and runtest
skips it unless it is given `--large-memory`; a C unit test skips itself
unless `large_memory` is set. Where the job's own command does not pass the
option, the bot passes it for such a test, and runs one copy at a time:
several would not fit in the memory one of them is sized for. It does so on a
machine with at least 15 GiB of memory, which is what the 16 GB runners of
that job report: on less, a run the kernel ends for want of memory would be
read as the test failing, so the bot has no command for the test there.

For a fix to a failed CI job the loops come after the review, described
below, and not at all for a fix it turned down. Most fixes that do not get
through are turned down by the review, for what it reads in the patch and
the log, and their loops had shown it nothing. So each test is first run
once, the review reads the fix, and the loops follow. A fix that then fails
a loop goes back to Claude like any other, and so does one whose test now
fails the way it passed before the review: no wider run stands in for it.

A test that fails once in hundreds of runs passes 40 loops with no fix at
all, so the loops the fix passed are then run without it. The fix is taken
out of the code, and the same command builds and runs once more, this time to
the end of its loops and not only to the first that fails, so that each
failing loop is counted. Then the fix is put back. The report gives both
figures: "Without the fix, the test failed 3 of 40 loops; with it, 0 of 40."
A valgrind or sanitizer report belongs to no one loop, so there the report
says only that the loops did not pass without the fix.

When no loop fails without the fix either, the report says so, and that
passing them does not show that the fix works. That never holds a fix back.
The failed job is still the evidence that the test fails, and a flaky test
rarely fails on demand. It tells the reader how much the loops prove.

The run without the fix takes the loop count the fix passed: 40, or 4 under
valgrind, or the fewer that fit when one loop is slow, as under a sanitizer.
It may take the same 45 minutes, of what the review has left. When that leaves time for fewer
loops, fewer run, and the report gives the number that ran. When it leaves
no time for one loop, or the run does not finish, the report says that and
gives no figure. The run is made once for a fix, and a later round that
passes the same loops uses its result. A fix whose check is the job's build
has no loops to compare. A
[revision](#review-comments-on-the-bots-own-fixes) is not compared either,
because its patch is a change to the fix and not the fix, nor is a
[labelled issue](labelled-issues.md)'s change, whose test the bot sees fail
before it makes the change.

A fix that changes product source has one more check, because looping a
flaky test cannot show that a change to the server is the fix. The tests the
patch adds or changes, and the failing test, are run once with the whole
patch, where they have to pass, and then three times with only its product
change taken out. One of them has to fail all three of those runs, on its own
assertion. A run counts only when the command failed and its output puts the
failure on that test. A run that passed counts for nothing, whatever its output
holds, and a run that crashes before any test gives a result does not count,
since without the change the code may simply not start: the next command is
tried, as for one that cannot reach the test. A failing test that
fails every run without the change is that test already. When none does, the patch goes back to Claude, which is told to
add a test that reaches the defect on purpose, since the failing test only
meets it by chance, or to fix the test if the fault is there. The report says
which test it was, the failing test or one the patch adds or changes, for
example "A test the patch adds, `<test>`, fails without the change to
`src/cluster_legacy.c` (3 of 3 runs) and passes with it." Claude is told this
rule before it starts. It is not asked of a port or an adaptation of a merged
upstream commit, which was reviewed where it merged, of a revision, of a
labelled issue's change, or of a fix whose check is the job's build.

A second Claude session, which can read the code but not change it,
reviews the fix with the same conventions and the test results in front of
it, and has to approve. It reads a fix to a failed CI job once each of its
tests has run once, before they are looped, and the reviewer of a fix
written here is told so. The loops' 45 minutes are kept back for them out of
what is left, as long as that leaves the review 30. A revision and a
labelled issue's change are reviewed last, after
their loops. It is told to check Claude's diagnosis against the
log rather than take it as given, and to reject time where the test could
wait on a state (a sleep, more retries, a wider bound on elapsed time), though
not a larger budget for a wait on state, and any change made only so that the
bot's own command can run a test. A port is reviewed differently: its commit
is already merged
upstream, where maintainers reviewed it, so the reviewer only checks that it
addresses this failure and brings nothing else. A reviewer that rejects a fix
says what change it would approve. Its reasoning is for the bot and for
Claude, and names both: what a pull request shows of a review that approved
is what the reviewer wrote for its readers, apart from that, such as a limit
of the change or a case it leaves open. If the tests fail or the reviewer objects,
the output or the reviewer's reasoning goes back to Claude, along with what
its last session concluded, and it makes the fix that points to in the next
round. If the build or the
tests change any tracked file while the fix is being tested, the fix that was
tested is no longer the fix in the tree, so that also goes back for another
round.

A reviewer that rejects a fix also says what it rejects: the patch, or the
diagnosis under it. A fault in the patch goes back as above, and Claude
revises the patch, which is still in its working copy. A wrong diagnosis is
different. The log shows another cause, a change that is already merged fixes
the failure without this patch, or the cause Claude named was never
established. No revision of that patch is the fix, so the bot resets the
working copy, and the next round reads the log again, told what the review
found. That round may end without a patch. "An existing change already fixes
this" and "the log does not establish the cause" are results: the bot reports
them as what Claude found, with what the review said, and not as a fix that
failed.

A fix that doesn't pass within seven rounds is declined, unless one of them
passed its own tests. The last round that did is then opened as a draft pull
request, whose details say first what it did not get past: **Not approved by
the bot's reviewer**, with the reviewer's objection, or **Not proven**, for a
change to the server with no test that fails without it. That last case is
still reviewed on its last round. A draft the reviewer turned down carries
one run of each of its tests and no loops. One draft is unreviewed: a fix whose tests
passed and whose review then used all the time that was left. Its details say
that nobody has read the change, and no round follows it. No draft is kept
once the review has turned a diagnosis down. Where the fix would go onto a
pull request that is already in review, a CI-sweep's or a contributor's, it
is posted there as a patch with the same line and not pushed. When the last
round ended on a rejected diagnosis, the report says that the cause was not
established, not that no fix passed. A Claude session
that ends on a model API error judged nothing, so it is run once more, on the
tree it was given. When the bot runs out of time and an earlier round left a draft,
the draft is what it opens. If it runs out with none,
or crashes, that isn't treated as declining: the CI follow-up and
detector issues get one more attempt at the same failure, and nothing is
posted about the failed attempt.

Patches suggested on contributor PRs are reviewed but not run.

## Fixing detector issues

When the Test Failure Detector files an issue, the bot can attempt a fix. You
can start it for one issue with the **Agent Fix CI Issues** workflow. An hourly
dispatcher also starts it for every open detector issue that is eligible,
while the repository variable `AGENT_FIX_DISPATCH` is `true`: the one switch
for everything the bot does on its own schedule, labelled issues and detector
issues alike. To stop this queue alone, disable the **Agent Fix CI Issue
Dispatch** workflow in the Actions tab.

An issue is eligible when it is open, unassigned and no open PR says it
closes or addresses it (`Fixes #1234`, also as one of a list; a PR that only
mentions the issue doesn't count),
and when the bot hasn't already posted a fix, declined, or failed twice for
the failure it currently records. A newer failure makes the issue
eligible again, until two of the bot's sessions have answered it, with a fix
or a refusal to make one: a test that fails again is the same defect, so
after that the bot waits for a comment from a person on the issue. A refusal
code gives before any session runs, for a run whose logs have expired say,
does not count. At most ten fix runs are active at once, these and the ones
for [labelled issues](labelled-issues.md) together, since both hold runners
from the one pool (`MAX_RUNS` in `scripts/agent_fix/issue_dispatch.py`; the
workflow's `max_runs` input sets another number for one run). Right before
starting, the bot checks
again that it hasn't already reported on that failure, so a dispatch that is
retried can never post a second patch.

The fix is prepared on the current tip of the branch that Daily CI tested,
normally `unstable`, using the original log and commit as evidence. Only the
issue's own test is checked. Other tests that failed in the
same job have issues of their own.

A test the bot already has an open pull request for, opened for a release
branch that failed it too, gets no second one: the bot names that pull
request on the issue and starts no fix job. That note counts as one of the
two answers an issue gets before a person has to comment.

Before Claude starts, the bot looks up the open pull requests into that
branch that name the failing test or close its issue, and shows Claude each
with its diff. A fix for a test does not always name it, so the bot also
reads the open pull requests that change the test's file, the ones that
change the fewest files first and no more than five pull requests in all,
and shows Claude each one that changes the failing test itself, with that
part of its diff. When Claude finds that one of them fixes the failure, the
bot names it on the issue and opens no second pull request. Otherwise Claude
says of each why it does not, and the reviewer of its fix reads them too.
The bot looks them up again when it publishes a fix, and the description
names them, saying which Claude was shown.

A failing test's name does not always say which fix is which: two tests that
fail on one check of a helper they share each get a fix to that check. So
before the bot opens a pull request for a fix, it reads the open pull
requests into the same branch, whoever wrote them, for one that rewrites a
line this fix rewrites. A line is known by its text and the lines around it,
so two changes made on different commits are still seen to share one. A line
may be rewritten for something else too, a feature or another defect, so
Claude, with no tools, reads the fix beside each such pull request and says
whether one of them fixes the same fault. If one does, the bot opens none: it
names that one where it reports the fix, and a sweep leaves the failure to it
for as long as the sweep is open. If none
does, the fix is opened, and its description names them, since whichever
merges second may have to be rebased. Without an answer from Claude the
earliest one counts as the fix. A person's pull request that cannot merge as
it is, a draft or one with conflicts, is not waited for; the bot's own always
counts.

The bot pushes a branch named `agent/fix/ci-issue-<issue>-<run>` and opens a
PR, titled by what the change does. Its description opens with two short
paragraphs, what is wrong and what the change does, then says
`Fixes #<issue>`. Under "AI generated details" come the failed job and one
line of what the checks showed: **Verified** when the test failed without the
fix and passes with it, **Not proven** when it passed either way, **Not
compared** when the run without the fix gave nothing to compare or there was
no time for one, and **Not run** when nothing here could run the check. The
root cause and the checks are folded below that line.
The issue isn't tried again until the test fails again. If the test fails
again while a fix is being prepared, the fix is still published, and it covers
that newer failure too. A patch the bot could not run here is never pushed: it
is posted on the issue instead, for a maintainer to apply or ignore.

One test file often has several open issues, so if the patch
touches the test of another open detector issue, the bot runs that test as
well and mentions the issue in the PR, without closing it. The PR opens ready
for review. One that is a draft, as they all were before, is marked ready by
the hourly upkeep of the bot's pull requests once its CI is green (see
[labelled issues](labelled-issues.md#looking-after-the-pull-request)); it
runs while `AGENT_FIX_DISPATCH` is `true`.

## Review comments on the bot's own fixes

When the bot opens a pull request into `unstable` to fix something, review it
the way you would review any other: leave inline comments on the change, and
say in the review's summary what is not about one line. You don't need a
command. Every half hour, together with the check for fix requests, the bot
looks at its open fix PRs into `unstable` for review threads and review
summaries that wait for an answer, and starts a revision for a PR that has
one.

A thread waits for an answer while it is unresolved and its last comment is
from a member of `valkey-io/contributors`. A member's review summary waits
until the bot's comment on the PR has answered it, whatever commit the
review was of: one you submit while a revision is being made is taken up by
the next. For a summary left on an earlier commit Claude is shown the
commits pushed since, and when one of them already did what it asks, the
answer names it and nothing changes. An approval's summary asks for
nothing, and neither does a dismissed review's. Approving takes back what
your earlier summaries asked for and the bot has not answered; a later
summary does not, and both are answered. A summary that is also the text of
one of the review's inline comments is that thread's request, not a second
one. When the bot picks the comments up it says so on the PR ("Addressing 2
review comments."), and that comment becomes the result when it is done.

The revision is made like any other fix. Claude gets the PR's description,
its whole change and the threads, and works on the PR's head, which already
holds the fix. It is told to make what each comment asks for when that is
right for the fix, and nothing that no comment asks for. The revised change
has to build and pass the tests the PR changes, looped the way a fix's test
is, and a second Claude session checks that every change is one a thread
asked for and that the fix still holds. Then the bot pushes it as a new
commit.

The PR's title and the paragraphs that open its description become the
squash commit's message, and they were written for the first version. So
Claude also says what the whole PR does once it is revised, and writes the
opening paragraphs again when they no longer hold. After the push the bot
puts both on the PR, and leaves everything below the opening as it was. It
never overwrites what someone else wrote: GitHub records who renamed a PR
and who edited its description, and the bot rewrites the title only while
nobody else has renamed the PR, and the opening only while nobody else has
edited the description. Otherwise, or when it cannot read that record, it
changes nothing and its comment says that the title or the description may
be out of date.

A review can also show that the PR should not merge at all: a change already
on `unstable` fixes the failure, or the diagnosis behind the fix is wrong.
Claude checks that against the code, and when it holds it gives the PR up
instead of patching it or keeping it. Nothing is pushed. The thread gets its
answer, and the bot's comment on the PR says why and what should happen
instead, such as which merged change to backport to which release branch.
The bot does not close the PR. It recommends, and a maintainer closes it, or
replies in the thread to disagree. A question or a doubt is not enough for
this: it gets an answer.

The bot replies in every thread it picked up, with what changed and the
commit, or with why nothing did. When a maintainer who asked for something
in this revision writes in one of its threads again while it runs, that
thread gets no reply from it: the bot's comment on the PR says that the
thread waits, and the next revision reads what was added. After a reply of a
revision that pushed nothing, the bot says what it did to the PR itself:
which of the title and the description it changed, or that nothing was
changed. Claude writes a reply before anything is done, and nothing else
reads one when no file changes. A review's summary has no thread, so it is
answered in the bot's comment on the PR. A question gets an answer and no
change.
When no revision could be made at all, for example because none passed its
tests and review, each thread points to the bot's comment on the PR, which
says why. The bot does not resolve threads: whoever asked decides whether the
reply settles it. To ask again, reply in the thread.

There are a few limits:

- Review threads and review summaries are read. A plain PR comment and a
  suggested PR description are not, nor is the summary of an approval. To say
  something another way, comment `@valkeyrie-ops address` followed by it:
  that starts a revision now, and what you added is answered in the bot's
  comment.
- The title and the description are rewritten only with a revision that is
  pushed. A comment that asks for a new description and no change to the
  code gets an answer, and the description stays.
- The revision runs on the bot's own runner with plain `make` and `runtest`,
  not in a recreated CI job, and only the Tcl tests whose own blocks the PR
  changes, and the C unit tests it adds, are run. A changed test whose name is
  built at run time is run with its whole file. A PR that changes none the
  bot can run, because its fix is in the server or in the test harness, is
  checked with the test it was made for: a detector issue's test, or the
  test a fix made on `unstable` for a release branch was written for. That
  one the bot finds from the PR's branch, whose name is a digest of the
  test, by matching it against the tests in the checkout. It finds none
  when the test was renamed since or its name is built at run time, and
  then the PR is not changed: the bot never pushes a change it could not
  run. Claude still answers each thread, and says what it would change.
- One revision takes up at most 20 threads, oldest first; a review's summary,
  and what was added to an `address` command, each take one of those places.
  The threads left over are taken up by the next run.
- Every comment of a thread is shown to Claude, but only a member's is a
  request: anyone can open a thread or reply in one, and a member's "+1"
  under a stranger's comment does not make that comment the request. A
  comment longer than 12,000 characters is taken up cut to that.
- An attempt that fails, because the bot crashed or ran out of time, answers
  nothing and is tried once more. After two failed attempts the bot waits for
  a new comment. A run that ended well counts for nothing against the
  threads it left for the next; one that could not post a reply posts its
  report, then fails, so that it counts.
- Backport PRs are not covered, because their content is their source PRs'.
  Release PRs have a flow of their own
  ([Release notes](release-notes.md#applying-review-comments)).

## Conflicts

When one of the bot's pull requests into `unstable` conflicts with it, the bot
resolves the conflict by itself, whether or not anyone has reviewed the PR. The
half-hourly check that finds review comments finds conflicts too. To have it
done now, or tried again after the bot gave up, comment on the PR:

```text
@valkeyrie-ops address
```

Anything you add after `address` is taken as a request, so you can say how the
conflict should be resolved. Review comments that wait on the PR are addressed
in the same run.

The work starts from the tip of `unstable` with the PR's change merged in.
Claude resolves what git could not merge, the PR's own tests run on the result,
and a second Claude session compares the change with the one the PR had. The bot
then pushes a merge commit onto the PR's branch, so no commit that was pushed
or reviewed before is rewritten.

A conflict the bot could not resolve gets one comment that says why, and is not
tried again until the PR's branch moves or someone asks. An attempt that failed
because the bot crashed or ran out of time is tried once more.

The backport and CI-fix sweep PRs do not need this: each sweep rebuilds them on
their branch.

`git rebase --signoff`, which the bot's PRs ask for before merging, leaves the
merge commit out and meets the conflict again. On such a PR, sign one commit
that holds the whole change instead:

```bash
git merge origin/unstable
git reset --soft origin/unstable
git commit --signoff
```

## How the failed job is recreated

To run the fix in the environment that failed, the bot reads the workflow
file that ran the failed job. That is `daily.yml` for a nightly failure, or
the PR's own workflow otherwise, read at the commit the fix will be made on.
It finds the job whose name matches the one that failed, including the
specific matrix entry, and evaluates the `${{ }}` expressions it needs the way
GitHub would have for that run.

The fix job then checks out the code and the job's one other repository
(`libbacktrace`), and replays the job's setup steps exactly as GitHub ran
them. Where the job would have run its tests, the bot prepares the fix
instead, rebuilding with the job's own `make` command and testing with its own
`runtest` line.

This works for jobs on Ubuntu or macOS runners, and for jobs in a container
on an Ubuntu runner. It needs a job with one `make` step, one `runtest`
command, and setup steps that are scripts or checkouts. If the job has
anything the bot can't follow exactly, such as a secret, a step that uses
another step's output, an action other than a checkout, or a setup script
between its test steps, the fix runs on the bot's own Ubuntu runner instead.

The bot's runner also takes over a copy of the job that stops before the fix
starts: its runner is lost, the bot's own tools do not install there, or its
setup fails in a step other than the one the job failed in. That job is shown
as failed, and the run is not. A fix made this way is built with plain `make`
and tested with plain `runtest`, and its report says so. A failure that is
the job's own build cannot be checked there: the bot ports a change already
merged upstream, or posts its own patch as a suggestion that was not run.

## Keeping the bot contained

The job that runs Claude has no GitHub token at all. It can read the code and
reach the model, and that is it. Separate jobs before and after it hold
short-lived tokens for reading the failure and for publishing the result.

Claude, and every build and test command the bot runs, run as a separate
system account, which `scripts/agent_fix/job.sh` creates with a random name for
each fix job. That account cannot read the workflow's environment. Claude is
started with only the AWS credentials it needs for the model, and build and
test commands get no credentials at all. Valkey's build and test dependencies
are installed before any credentials exist.

Claude also has a shell of its own. The model's credentials are in Claude
Code's own environment, so a command it runs is kept from them: Claude Code
takes them out of the command's environment, and runs the command where it
sees no process but its own, with bubblewrap, so it cannot read them from
Claude Code's either. A command has the network, as the bot's own build and
test commands do, and nothing to send over it. Where a command cannot be given
a process namespace of its own, as in a job's container, where there is no
separate account to run it as, or where the credentials are in a file that
account can read, Claude gets no shell and works from the code and the bot's
checks alone. A patch suggested on a contributor PR is written with no shell
either, and so is the work on a labelled issue
([Keeping the bot contained](labelled-issues.md#keeping-the-bot-contained)).
Where Claude can ask for a check, its briefing says which it has.

That account owns the code while it works, so the bot is careful when it takes
the code back. It stops if `.git` was replaced, because a planted git
configuration could otherwise run commands as the workflow user. Before
testing a fix, it deletes ignored files that the job's own setup didn't
create, so a prebuilt binary can't stand in for the real build.

The bot pushes a change under `.github/` only to a backport branch it owns,
where a release branch often needs an upstream CI fix; only that push gets a
token with `workflows: write`. Anywhere else it refuses, and its tokens
couldn't push one anyway. The PR's own CI and a maintainer's review always
have the final say. The bot's comment lists everything it checked, including
the verification.

Each Claude session's full event stream is saved in an artifact of the fix
run, whose name starts with `agent-fix-result` (`agent-fix-upstream-result`
for the default branch's fix), next to the outcome (whose `cost_usd` is what
the fix job's sessions cost, as Claude Code reported it; the run's page and
the publish job's result record show it too), so what the agent read and
concluded can be looked at after the job's log is gone.

## Running it by hand

To ask for a fix on a PR, dispatch **Agent Fix Bot**. You are checked the same
way a commenter would be, so you need to be a member of
`valkey-io/contributors`, and `repo` must be `valkey-io/valkey`. Leave
`run_url` empty to let the bot choose the failure.

```bash
gh workflow run agent-fix.yml --repo valkey-io/valkey-ci-agent \
  --field repo=valkey-io/valkey --field pr=1234 \
  --field run_url=https://github.com/valkey-io/valkey/actions/runs/123456789/job/987654321
```

To pick up fix comments now instead of waiting for the next check:

```bash
gh workflow run agent-fix-comment-poll.yml --repo valkey-io/valkey-ci-agent \
  --field lookback_minutes=180
```

To address the review comments on one of the bot's fix PRs, or resolve its
conflict, now:

```bash
gh workflow run agent-fix-review.yml --repo valkey-io/valkey-ci-agent \
  --field repo=valkey-io/valkey --field pr=1234
```

To try to fix one detector issue:

```bash
gh workflow run agent-fix-ci-issues.yml --repo valkey-io/valkey-ci-agent --field issue=1234
```

To see which issues the dispatcher would start fixes for, without starting
any:

```bash
gh workflow run agent-fix-ci-issue-dispatch.yml --repo valkey-io/valkey-ci-agent --field dry_run=true
```

To try a change to the prompts, the guide or the checks on a patch before it
merges, replay past failures with it. Each case in
`scripts/agent_fix/replay_cases.json` is a failure whose fix a committer
reviewed, with what the review asked for: a change to the server, an existing
helper, no change at all. One Claude session a case writes the fix on a clone
at the case's commit, as a fix job's first attempt does, and code holds what
it hands back to the case. Nothing is built, run or published.

```bash
TARGET_TOKEN="$(gh auth token)" python -m scripts.agent_fix.replay logs --logs /tmp/replay-logs
python -m scripts.agent_fix.replay run --logs /tmp/replay-logs --out /tmp/replay.json --case 6003
```

It is run by hand for now: a workflow for it needs the fix job's isolated
account, which it does not set up. A case marked open is one no instructions
have met yet. One session says little about a change that helps only some of
the time, so a case that turns is a reason to look. GitHub keeps a job's log
for 90 days, after which its case expires and wants replacing.

The checks themselves are held to past reviews in the tests: the patches in
`tests/fixtures/agent_fix/reviewed/` are the bot's own as it opened them, and
each check has to keep sending back the ones its reviewer sent back, and keep
passing the ones that were approved as they were.

## Configuration

The bot uses the shared secrets described in [setup.md](setup.md). Its
behaviour can be adjusted with these repository variables:

| Variable | Default | What it does |
|---|---|---|
| `AGENT_FIX_DISPATCH` | unset | Set to `true` for the hourly dispatcher to start fixes for detector issues: the same switch as for [labelled issues](labelled-issues.md#configuration). |
| `CI_AGENT_CLAUDE_MODEL` | unset | Use a different model, for example `opus`. |

Fix branches were under `agent/ci-fix/` before the bot's code was renamed from
`ci_fix` to `agent_fix`. A pull request opened from one is still the bot's to
update, and one for a test still answers for that test.

`AGENT_FIX_USER` names the separate account; `scripts/agent_fix/job.sh`
creates the account and sets it. Which jobs the bot ignores, and whether it
follows up on backport PRs, is set per repository in [`repos.yml`](registry.md).

Comment requests are currently limited to `valkey-io/valkey`. Most of the
engine doesn't care which repository it works on, but recreating a job and
verifying a fix follow Valkey's `make` and `runtest` conventions, and
another repository would need its own tokens and triggers.

## Where the code lives

Every fix runs as the same three jobs in `agent-fix-run.yml`, driven by
`scripts/agent_fix/run.py`: a plan job that pins down the failure and works out
how to recreate the job, a fix job, and a publish job. The fix job comes from
`agent-fix-job.yml`, and is called `fix-in-job` when it recreates the failed job,
`fix-in-container` when that job ran in a container, and `fix-local` when it
falls back to the bot's own runner. A sweep PR's fix for a test unstable has
too gets two more jobs before publish: `plan-upstream` finds unstable's own
job of the same name, and `fix-upstream` makes the fix for unstable in it, or
on the bot's runner when that job cannot host it. The jobs pass their state to
each other as JSON (`state.py`).

Each way of starting a fix has a small front door that checks the request and
turns it into the same `FixTask`: `main.py` for PR requests,
`comment_poll.py` for picking up comments, `issues.py` and
`issue_dispatch.py` for detector issues, `scripts/backport/ci_followup.py`
for backport PRs, `labelled.py` and `upkeep.py` for
[labelled issues](labelled-issues.md) and the PRs opened for them, and
`review.py` and `review_poll.py` for review comments and conflicts on the bot's
own PRs. `gate.py`
parses commands and checks that the requester is allowed. `github_runs.py` and `issue_state.py` read the state of runs and
issues.

`ci_job.py` reads the workflow file and writes the script that replays a
job's setup, and `job.sh` runs the fix inside that job. `engine.py` runs the
fix itself, `prepare_fix`, from a failed job's log; `change.py` makes a
labelled issue's change in the same loop, from a test written first. The
engine calls `prior_fixes.py` to
search the history, `ci_history.py` for the failure's record in CI, `verification.py` to plan the command that verifies a fix, and `agent.py` for the Claude
sessions that fix and review. `publish.py` and `push.py` check the destination again and publish.
`comment.py` writes the bot's reply. `replay.py` tries a change on past
failures. `policy.py` lists what each kind of
target allows, and `models.py` has the shared data types.
