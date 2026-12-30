# Backports

Valkey maintains several release lines at once, and most bug fixes that land
on `unstable` need to reach some of them too. Doing that by hand means
cherry-picking, fixing conflicts, rebuilding and retesting, once per branch
for every fix. The backport workflows do that work, and leave maintainers with
the parts that need judgement: deciding what should be backported where the
agent is not sure, and reviewing the result.

These workflows cover every repository listed in [`repos.yml`](registry.md):
Valkey itself, its modules, and anything else that tracks backports on a
GitHub Project board per release branch.

## How a fix gets backported

It starts on a board. Each release branch has a GitHub Project board. When a
merged PR should be backported, a maintainer adds it to that branch's board
with the status "To be backported", and so does the agent for a fix it is
confident a branch needs (see [Queueing backports](#queueing-backports)).
That status is the only thing the sweep acts on.

Every day at 09:00 UTC the sweep goes through each repository and release
branch in `repos.yml`. For each branch it reads the board and cherry-picks the
waiting PRs, one at a time, onto a branch named `agent/backport/sweep/<branch>`.
PRs that were squash-merged or merged with a merge commit are both handled;
PRs that were rebase-merged are not, because there is no single commit to
pick. When a cherry-pick conflicts, Claude reads both sides of the conflict
and resolves it in place. A pick that conflicts in more files than the
repository allows (100 by default) is skipped.

After each cherry-pick, the agent builds and tests the branch with the
commands configured for that repository. A backport that breaks the build or
a test is taken off the branch again, so one bad backport never holds up the
ones behind it. Every waiting backport that passes goes onto the branch, so a
day's board is cleared in one pull request; a hand run of the workflow can set
`max_candidates` to stop after that many.

The agent then pushes the branch and opens a pull request into the release
branch, or updates the one that is already open. The PR description lists
what was applied and has a "Needs attention" section explaining anything that
was skipped or failed. When Claude resolved a conflict, the PR gets the
`ai-resolved-conflicts` label so reviewers know to look closely.

Every commit the agent makes, here and in its other pull requests, is
committed by `valkeyrie-ops[bot]`, the GitHub App it runs as, and none is
signed off: a committer signs the pull request's commits before merging it
([Who signs the bot's commits](#who-signs-the-bots-commits)).

Once a maintainer merges the PR, the work is done. Within the hour, another
job notices that the commits are now on the release branch and moves their
cards on the project board from "To be backported" to "Done". It checks the
whole board every time, so it also catches backports that someone
cherry-picked by hand.

## Who signs the bot's commits

The bot never signs the DCO. Valkey's maintainers asked for this: only a
person can certify a change. A commit whose content a Claude session wrote (a
CI fix, a labelled issue's change, a backport whose conflict Claude resolved
or whose tests it adapted, a validation repair, release notes) ends with
`Assisted-by: valkeyrie-ops:<model-id>`. The id is the model the bot's
sessions are set to run, such as `claude-fable-5-2`. A commit no session
wrote (a clean cherry-pick, a rebase, a revert) has no such line, and a
backport keeps its upstream author, its message and any sign-off it had.
The description of a fix's pull request ends with the same line: Valkey
squash-merges with the description as the commit's message.

Before one of the bot's pull requests merges, a committer signs its commits,
as every pull request the bot opens says:

```sh
gh pr checkout <number>
git rebase --signoff origin/<base branch>
git push --force-with-lease
```

The DCO check takes that sign-off because the rebase makes the person each
commit's committer. On a pull request the bot keeps writing to (a backport
sweep, a CI-sweep, a single backport, a release cut), sign right before
merging: a commit the bot writes or rewrites afterwards has the bot as its
committer again. On a pull request for an issue, the bot stops once a person
is a committer
([Looking after the pull request](labelled-issues.md#looking-after-the-pull-request)).
Pull requests the bot opened before this keep the commits they have.

## Keeping the next pull request coming

The sweep runs once a day, so a branch sits idle from the moment its backport
PR merges until the next morning's sweep. To open the next one sooner, start
the Backport Sweep workflow by hand with `dry_run=false`. It is a dry run
unless you say so, and a dry run opens nothing.

That open PR is the only state the system keeps. The sweep and the CI
follow-up described below share one lock per branch, so they never work on
the same branch at once.

## What gets checked before a backport is kept

Each repository decides how its backports are validated, in `repos.yml`. The
checks run in this order: one-time setup commands, the build, any commands
tied to the paths the backport changed, a validation profile, and generated
files.

For Valkey, the `valkey-core` profile does most of the work. It looks at
exactly what the backport changed and runs the checks that apply to it:
whitespace, `clang-format` using the release branch's own rules, the Tcl tests
that changed (in TLS mode too, where those tests require it), the C and C++
unit tests, the cluster, sentinel and module suites when those areas changed,
and reply-schema validation for changed tests. It also makes sure that a new
unit test file is actually picked up by that branch's test runner, because
older branches discover unit tests differently and a test that silently
doesn't run would look like a pass.

Some files in Valkey are generated, such as the unit test header. When a
backport touches what they are generated from, the agent runs the generator,
checks that running it a second time gives the same result, and folds the
output into the backport commit. If a generator changes any file it isn't
declared to change, the backport is stopped.

## When a backport does not apply as it was merged

A cherry-pick that applies cleanly is built, tested and kept, and nothing
more is asked of it. One that needed a conflict resolved, its tests adapted
or a repair is asked two more things, because that is where a release branch
is given a fix it did not need, or a test rewritten for it.

First, does the branch have the fault? When the backport adds tests, the
agent takes the rest of the change out again and runs those tests once more.
Files beside the tests stay, such as a list of them or a generated header,
since they may decide whether a test runs. If the run shows every test the
backport adds running and passing without the fix, the backport's line in
the PR description says so and asks the reviewer to check that the branch
needs it. The backport stays in the sweep either way: one passing run is a
hint, not proof, because a test can pass most of the time without its fix,
or fail only on another platform. Dropping it is the reviewer's decision.

The agent says this only when it saw the tests run. Commands that pass prove
nothing by themselves: a test that a build list outside its directory
enables is not run once that list has gone back with the rest of the change.
So the agent looks in the run's output for the result line of each added
test, as Valkey's Tcl and unit test runners print them. Where no such line
can name the backport's tests, as in a repository whose runner prints
results another way, or where no validation command is the tests' own,
nothing is run and nothing is said.

Second, what would have let it apply? The agent reads that from history,
without Claude, and adds it to the backport's line in the PR description:

- a file the backport changes that the branch lacks, and the pull request
  that added it upstream;
- the names its tests use that upstream had before it and the branch has
  nowhere, such as a test helper, and the pull request that brought each.
  That is the change to backport first to take the tests as they are;
- a test file it adds that upstream changed again later, when that later
  change is not waiting on the board.

A backport that could not be applied gets the first and the last of these in
its "Needs attention" line. The sweep never picks what it names: a backport
is known by its pull request and its card, so a maintainer adds the named one
to the board if it belongs on the branch.

A backport can also change a test file the branch does not have. Claude then
ports the tests it changes into a test file the branch has, and never writes
a new one: a build file whose wildcard matches the new file shows that
something reads that directory, not that the branch's test run would execute
the file. The backport's line names the upstream file the tests came from,
and the first item above names the pull request that added it, so a reviewer
can decide to bring that file over.

## When a backport fails its checks

A repository can opt in to two kinds of help with
`repair_validation_failures`.

The first is a repair. Claude gets one attempt to fix a backport that failed
validation. It may only edit the files the backport touched, and it is not
allowed to delete tests to make the failure go away. Claude has no shell
there, so it is given the validation log and a file with the commits the
backport brought and their diff.

The second is for tests that can't run on an older branch at all. Sometimes a
fix comes with a new test written for a test harness that the release branch
doesn't have. Rather than quietly dropping the test, Claude ports what the
test checks into an existing test that the branch does support, and the whole
backport is validated again. A long upstream test is given to Claude whole,
as a file. If that can't be done, the backport fails
instead of going in without its test.

## When a backport PR's own CI fails

Validation catches most problems, but the PR's CI runs more jobs on more
platforms. For repositories with `automatic_ci_followup` turned on, which
today is Valkey itself, the agent watches its own open PRs into each release
branch. That means the sweep PR, and also any PR the CI fix bot opened or
pushed a fix to.

Every hour it waits until all the CI runs on a PR's latest commit have
finished, then picks one failed job it hasn't tried yet and hands it to the
[CI fix bot](ci-fix.md). On any PR but a sweep PR, the fix is pushed as a new
commit on top, and the PR's CI runs again. The bot never rewrites that
branch. Its commit is not signed off: a committer signs it before merging
([Who signs the bot's commits](#who-signs-the-bots-commits)).

A sweep PR carries only backports, and its failures are fixed on unstable
first when they can be. When a PR into unstable already fixes the failure, the
bot says on the sweep PR which one to backport: a merged one, or an open one
once it merges. The agent is shown the open PRs into unstable that name the
failing test, close its detector issue or change the test itself. Otherwise
the agent writes a fix on
the sweep PR's latest commit. When unstable has the failing test, the fix is
made there too, in a second fix job: unstable's own CI job of the same name,
with its setup and build, or the bot's runner when that job cannot host a fix
(one that builds inside `docker run`). The agent writes that fix for unstable's
code, with the release branch's as evidence and not as the change to make: the
release branch's was held to tests and to its own helpers. The agent is shown
the same open PRs there, and when it finds that one of them is the fix, the
bot names that one on the sweep PR and opens none of its own. The fix is
checked and reviewed like any other fix. It has to pass at least 10
loops of the failing test on unstable (under valgrind, all 4 that are planned),
and is opened as a PR into unstable from `agent/fix/upstream/<test>`. A
committer signs its commit before it merges. The sweep PR is told to backport it once
it merges, and the job is left alone until then. When no round of that fix is
accepted and one passed its tests there, it is opened as a draft that says
what stopped it, with the release branch's fix folded in it: the sweep PR is
told of the draft, and the job waits for it as for any open fix. When the agent shows from
unstable's code that it needs no fix, the fix is the release branch's own
and goes to the CI-sweep PR, which says why. A refusal that leaves open
whether unstable has the fault is not that. When no fix for
unstable can be made, or the bot's own review rejected the diagnosis and the
agent then made none, nothing is published, and the sweep PR says why: no
cause found on unstable is not a finding that unstable needs no fix.

There is one such PR per failing test, whichever release branches fail it: a
test that fails again finds its open PR instead of getting a second one. The
bot looks for it once the release branch's fix is written and before the
second fix job, so that job is not run for a test that has its PR: an open
one is the fix to backport, and one that was closed without merging turned
the fix down. Only the bot's own PR for the test settles this. Somebody
else's PR, whatever it says it closes, is shown to the agent and decides
nothing. There is no cap on how many of them are open at once.

A fix for a test unstable doesn't have is the release branch's own. It is
prepared and tested on the sweep PR's latest commit like any other, then goes
to its CI-sweep PR: the branch
`agent/backport/ci-sweep/<release>`, opened as a PR into the sweep branch the
first time there is a fix. It reads like the sweep PR: titled `[CI] CI Fix
Sweep for <release>`, with a table of the fixes, one row each, and each fix
explained in a short comment on it. The sweep PR says at the top, above its
table, which PR holds its CI fixes.

The branch is always the sweep's head with the fixes on top, one commit each,
so the PR shows only the fixes. Each fix's commit names the job it fixes
(`CI-Fix-Job:`), and a job with a fix there is not fixed again. When the sweep
takes new backports, which rebases its branch, the sweep rebuilds the CI-sweep
branch on its new head and force-pushes it with a lease:

- A fix whose change the sweep now has is dropped.
- A fix that conflicts with the sweep is dropped, and its job is fixed again if
  it still fails.
- A fix whose files a new backport changed is reviewed by the agent, and
  dropped if the backport made it unneeded.

Each drop is said in one line on the CI-sweep PR. The rebuild is planned while
the sweep is prepared, with no write token, and carried out with git when it
is published. A CI-sweep branch with commits the bot didn't make is no longer
rebuilt, and the bot says so once.

Merging the CI-sweep PR puts the fixes on the sweep branch, and the sweep PR's
CI then shows whether they hold: the CI-sweep PR's own CI is shorter, because
Daily CI runs only on pull requests into a release branch. If the sweep PR is
merged first, the CI-sweep PR is closed, and failures that remain are fixed
again for the next sweep. Once it is merged or closed, the next fix starts a
new one.

When the fix is a pull request already merged upstream, the bot doesn't
cherry-pick it: the sweep knows a backport by its pull request, and would take
it again. It says on the sweep PR, in one line, which pull request to
backport. A second failure the same pull request fixes is added to that
comment rather than said again, and the failures it names are left alone
after that.

Valkey also tests every release branch once a week (`weekly.yml`). When a
sweep PR's own CI has nothing left to fix, the agent takes that branch's
failures from the newest weekly run, one an hour, and fixes them for the
sweep PR under the same rules. The fix is prepared and tested on the sweep PR's
latest commit, not on the commit the weekly run tested, and the comment says
which run it came from. A weekly failure is handled once, however often the
PR's head moves. Without an open sweep PR for the branch there is nothing to
fix them on, and nothing is done.

A few rules keep this from going in circles. The agent makes at most seven
attempts on any one commit. A run that fails before the agent starts, because
the runner could not install or build what the job needs, is not one of them
and does not count against the job: it is tried again the next hour, up to
seven times. A job it tried and failed to fix gets one more
try; a job it declined to fix is left for a human, and one it declined twice
is left alone on later commits too. Jobs that only report on
other jobs, such as Daily CI's result aggregators and the coverage upload, are
listed in `ci_followup_ignored_jobs` and never touched. Checks that come from
other GitHub Apps, like DCO and Codecov, aren't workflow jobs and are never
considered.

A backport often fails because it depends on an earlier change the release
branch doesn't have, so on a backport branch the fixer first looks for a
change that is already merged on `unstable`: it ports the commit, or adapts
it when it doesn't apply as it is. Where no upstream commit fixes the
failure, such as a test that is flaky on `unstable` too, it writes the fix on
the backport branch, and its comment says that `unstable` does not have it.
Such a fix may change tests and the test harness only: server code changes on
a backport branch only by a commit merged on `unstable`. A fix the bot could
not run is posted as a patch in a comment, never pushed, and so is one that
passed its tests and not its last round: nothing the bot's own checks did not
pass goes onto the CI-sweep PR.

## Queueing backports

It is easy to miss a fix that should be backported. Every day at 00:30 UTC
the agent looks at the PRs merged to `unstable` over the last seven days and
adds the ones it is confident about to the board of each release branch they
should go to, with the status "To be backported". The sweep then picks them
up like any other, and its pull request is reviewed before it merges. Nothing
is written on the PR itself. A maintainer who disagrees gives the item
another status: it is their decision then, and the agent leaves it as it is.
An item taken off the board instead stays off as long as the agent can
read the result of the run that queued it. It can come back, while its PR is
within the seven days, when that result can't be read any more or was left by
an older version that judged PRs differently, and at any time when somebody
names the PR in a run by hand that is told to queue.

To stop the queueing altogether, disable the Backport Eligibility workflow in
this repository's Actions tab: no variable turns it off. Its first run after
it is enabled again covers the seven days before that run, and nothing older.

The seven-day window means days that fail, or that GitHub skips, are covered
by a later run. Each PR is judged only once: a run reads the results earlier
runs saved and reuses their decision when the PR's merge commit and the
registered release branches are unchanged. A PR it has queued is not judged
again when a release branch is added either. A PR a maintainer already put on
the board of a released branch is left to them: they decided where it goes.

To find the branches, the agent first works out which release branches
contain the code the PR changes. It runs `git blame` on the lines the PR
modifies or deletes, and on the lines next to anything it only adds, to find
the commits that wrote them. A release branch is a candidate only if it has
those commits, either directly or because they were backported there. A fix
to a feature that arrived after a release line was cut is never queued for
that line, and a PR that only adds new files is never queued at all. Every
registered release branch is considered, including a branch that currently
has only release-candidate tags and has not reached GA.

Claude then reads the diff and the list of candidate branches and decides
whether the change is worth backporting, and to which of those branches. It
can narrow the list but never add to it. The agent queues a PR only when
Claude is highly confident, and only when the branches it names do not skip
one. Release branches are cut one after another, so a defect an older branch
has is on the newer ones too: an answer for 8.0 and 9.0 that leaves out 8.1 is
not acted on. A branch whose board already holds the PR, or that has the
change, is not counted as left out. Claude also reads what committers wrote
on the PR: one that a committer says should not be backported, or not as it
is, is left to the maintainers. PRs that change only docs are never
queued. PRs that change only tests or CI are judged too, since a release
branch may need a test or CI fix to keep its own CI working, but they are
never queued either. All of these appear in the job summary with the branches
Claude picked, for a maintainer to queue by hand.

Every board a PR is to go on is read before the first is written to, so a
board that cannot take it leaves it on none. GitHub's "Item added to project"
and "Pull request merged" workflows, where a board has them switched on, each
set the status of a merged PR a moment after it is added. The agent waits for
the first before it sets its own, and for some seconds more sets it again if
the other has replaced it. If the agent can't reach a decision about a PR, or can't
queue it, it marks the run as failed, and the next day's run judges that PR
again. A PR that is on some of its boards when one fails stays on them, and
the next run goes on with the rest, whatever a maintainer has done with those
items since. It writes to an item the agent added only while that has no
status, or the one the board's workflow gave it and nobody has changed. The
agent never takes an item off a board, and never writes to one that a
maintainer added.

Each PR it queues, and each PR that needs a maintainer to look by hand, also
appears as an annotation on the workflow run. The run's job summary lists
every PR with its outcome.

## Running things by hand

All of these run against `valkey-io/valkey-ci-agent`.

To run the sweep for one board without changing anything, leave `dry_run` on.
Set it to `false` when you want it to cherry-pick, push and update the PR.

```bash
gh workflow run backport-sweep.yml --repo valkey-io/valkey-ci-agent \
  --field repo=valkey-io/valkey --field project_number=14 --field dry_run=true
```

To backport a single PR to a single branch:

```bash
gh workflow run manual-backport.yml --repo valkey-io/valkey-ci-agent \
  --field pr_url=https://github.com/valkey-io/valkey/pull/3601 --field target_branch=9.0
```

To revert one commit on a sweep branch, for example a backport you don't want
in the PR:

```bash
gh workflow run manual-revert-commit.yml --repo valkey-io/valkey-ci-agent \
  --field repo=valkey-io/valkey --field branch=agent/backport/sweep/9.0 --field commit_sha=<sha>
```

The sweep's description then leaves the reverted pull request out of its
Applied list, lists it under Skipped as reverted, and later runs do not pick it
again while the sweep is open. A revert that is itself a backport candidate
(upstream reverted the change, and the revert is marked for the same branch)
does the same the run that applies it. The workflow commits the revert as the
App; a revert made by hand on the sweep branch, with `git revert -s`, carries
only your sign-off, and the next sweep rebases the whole branch with
`--signoff` to add the App's, rewriting every commit on it. The project board
still lists the reverted pull request. When the sweep
is squash-merged, its commit's Applied table is what the board reconcile and
the next sweep read, so the reverted pull request stays open on the board and
the next sweep picks it again unless it is taken off the board. When the sweep
is merged with a merge commit, the reverted backport commit stays in the
release branch's history and still names the pull request, so the reconcile
marks it done and no sweep picks it again, although its change is not on the
release branch.

To update the project boards now rather than waiting for the hourly run (this
always changes the live boards):

```bash
gh workflow run backport-mark-done-poll.yml --repo valkey-io/valkey-ci-agent \
  --field repo=valkey-io/valkey
```

To run the CI follow-up now:

```bash
gh workflow run backport-ci-followup.yml --repo valkey-io/valkey-ci-agent \
  --field repo=valkey-io/valkey --field project_number=14
```

To see what would be queued for an earlier window, give the last day and
how many days to cover. A manual run is a dry run unless you set
`dry_run=false`: the verdicts go to the job summary and nothing is queued.
PRs named with `prs` are always judged afresh:

```bash
gh workflow run backport-eligibility.yml --repo valkey-io/valkey-ci-agent \
  --field date=2026-09-16 --field days=7 --field dry_run=true
```

The sweep and single-PR workflows upload their results and Claude's evidence
as workflow artifacts.

### On your own machine

These are useful when you are changing the backport code. See
[DEVELOPMENT.md](../DEVELOPMENT.md) for setup.

See which branches the sweep would cover:

```bash
python -m scripts.backport.matrix --registry repos.yml --repo valkey-io/valkey
```

See what the sweep would pick up for a branch, without cherry-picking or
pushing anything:

```bash
python -m scripts.backport.sweep --registry repos.yml --repo valkey-io/valkey \
  --branch 9.0 --target-token "$GITHUB_TOKEN" --discover-only --verbose
```

Preview which board cards would move to "Done". Drop `--dry-run` to move
them, or `--target-branch` to cover every branch:

```bash
python -m scripts.backport.mark_done --registry repos.yml --repo valkey-io/valkey \
  --target-branch 9.0 --target-token "$GITHUB_TOKEN" --dry-run --verbose
```

See what would be queued for one day. This calls Claude, so it needs
Bedrock credentials:

```bash
TARGET_TOKEN=$(gh auth token) python -m scripts.backport.eligibility \
  --repo valkey-io/valkey --date 2026-09-16 --days 1 --dry-run
```

The single-PR backport will push and open a PR if it gets that far, so only
point it at a repository and token you intend to write to:

```bash
BACKPORT_GITHUB_TOKEN="$GITHUB_TOKEN" python -m scripts.backport.main \
  --registry repos.yml --repo valkey-io/valkey --pr-number 3601 --target-branch 9.0 --verbose
```

## Configuration

Everything that differs between repositories, from build commands to the
release branches and their boards, lives in [`repos.yml`](registry.md). The
secrets and permissions the workflows need are in [setup.md](setup.md).

## Where the code lives

The sweep starts in `scripts/backport/sweep.py`, which reads the registry and
works through each branch. For each PR, `source_plan.py` works out which
commits to pick, `candidate_apply.py` applies them and calls Claude on
conflicts, the `sweep_validation.py` module runs the checks along with the
repair and test-adaptation passes and the run without the fix, and
`pr_creator.py` opens or updates the pull request. The remaining `sweep_*.py`
modules handle git, the GitHub API and the PR description. What a backport
leans on upstream is read in `eligibility_evidence.py`.

The other workflows each have their own entry point: `mark_done.py` for the
boards, `ci_followup.py` for the CI
follow-up, `eligibility.py` and `eligibility_evidence.py` for queueing,
`main.py` for a single-PR backport, and `revert_commit.py` for reverts.
`registry.py` loads and validates `repos.yml`, and `matrix.py` turns it into
the workflow's job matrix. `onboarding.py` adds a new release line to the
registry after its first GA release, and is called from
[release automation](release-automation.md).
