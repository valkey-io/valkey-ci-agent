# Backports

Valkey maintains several release lines at once, and most bug fixes that land
on `unstable` need to reach some of them too. Doing that by hand means
cherry-picking, fixing conflicts, rebuilding and retesting, once per branch
for every fix. The backport workflows do that work, and leave maintainers with
the parts that need judgement: deciding what should be backported, and
reviewing the result.

These workflows cover every repository listed in [`repos.yml`](registry.md):
Valkey itself, its modules, and anything else that tracks backports on a
GitHub Project board per release branch.

## How a fix gets backported

It starts with a maintainer. Each release branch has a GitHub Project board.
When a merged PR should be backported, a maintainer adds it to that branch's
board with the status "To be backported". That status is the only thing the
agent acts on.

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
ones behind it. The sweep keeps at most two new backports per run, which keeps
each pull request small enough to review properly.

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

The bot never signs the DCO. Valkey's maintainers asked for this: a person,
not the bot, certifies a change and takes ownership of it. The trailer the
bot writes instead is the one the Linux kernel's guidance for coding
assistants defines
([`coding-assistants.rst` at v7.0](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/plain/Documentation/process/coding-assistants.rst?h=v7.0)),
which says the same of sign-offs: an AI agent adds no `Signed-off-by`, and
only a person can certify the DCO.

- A commit whose content a Claude session wrote (a CI fix, a labelled issue's
  change, a backport whose conflict Claude resolved or whose tests it adapted,
  a validation repair, release notes) carries the trailer
  `Assisted-by: valkeyrie-ops:<model-id>`. The id is the model that ran, as
  the Claude CLI names it, such as `claude-fable-5-2`.
- A commit no session wrote (a clean cherry-pick, a rebase, a revert, a
  release cut with no notes) has no such line. A backport keeps its upstream
  author, its message and any sign-off its author gave it.

Before one of the bot's pull requests merges, a committer takes ownership of
it by signing its commits. Every pull request the bot opens ends with the
same command, which runs from a checkout at the pull request's head
(`gh pr checkout <number>`). If the branch has a merge commit, such as one
from GitHub's "Update branch", rebase it onto its base branch and force-push
it first: the command stops on one, because it would sign the base branch's
commits along.

```sh
first=$(gh pr view --json commits,headRefOid --jq "select(.headRefOid == \"$(git rev-parse HEAD)\") | .commits[0].oid") &&
if [ -n "$(git rev-list --merges "$first~.." 2>/dev/null)" ]; then echo "stopped: this branch has a merge commit" >&2; false; fi &&
git rebase --exec 'git commit --amend --no-edit --allow-empty -s $(git log -1 --format=%ae | grep -qxF -e "284117741+valkeyrie-ops[bot]@users.noreply.github.com" -e "3692572+valkeyrie-bot[bot]@users.noreply.github.com" -e "41898282+github-actions[bot]@users.noreply.github.com" && echo --reset-author)' "$first~" &&
git -c push.default=upstream push --force-with-lease --force-if-includes
```

It signs every commit from the pull request's first one on, then pushes the
branch the checkout tracks. The committer becomes the author of each commit
the bot authored, under any address it commits as. Every other commit keeps
the author it has: a person's (a backport, or an upstream fix the bot ported
onto its own pull request) and another App's (a dependency update the bot
backported). The committer's `Signed-off-by` is the last trailer of each,
below the `Assisted-by`. When
GitHub squash-merges such a pull request, both lines stay in the merge
commit's message, but GitHub puts the `Signed-off-by` after a blank line, or
after a `---------` rule when the pull request has several commits, so
`Assisted-by` is no longer in the trailer block git reads on that commit.

The command signs and pushes nothing when the pull request cannot be looked
up, when the branch has a merge commit, or when the checkout is not at the
pull request's head: behind it, ahead of it, or rebased. In the last case it
stops with `invalid upstream`. When it stops part way, run
`git rebase --abort` and start again, so no commit is left unsigned.

What the bot does after a person has signed depends on the pull request:

| Pull request | After a person signs it |
|---|---|
| For a labelled issue (`agent/fix/issue-…`) | The bot stops: it sees a committer other than itself ([Looking after the pull request](labelled-issues.md#looking-after-the-pull-request)). |
| For a Test Failure Detector issue (`agent/fix/ci-issue-…`) | The bot stops, the same way. |
| A fix opened into unstable for a sweep (`agent/fix/upstream/…`), registry onboarding | The bot does not push to it again. |
| Backport sweep | The bot keeps writing: the next sweep rebases the branch and adds backports. |
| CI-sweep | The bot keeps writing: it rebuilds the branch on the sweep's new head and adds fixes. |
| Single backport, and any other pull request of the bot's into a release branch | The bot keeps writing: a failed CI job gets a fix commit on top. |
| Release cut | The bot keeps writing: cutting the release again replaces the branch. |

On the last four, sign right before merging: a commit the bot writes or
rewrites afterwards has the bot as its committer again and needs the
commands once more. Pull requests the bot opened before this keep the
commits they have.

## Keeping the next pull request coming

If the sweep only ran once a day, a branch would sit idle from the moment its
backport PR merged until the next morning. To avoid that, a poller runs every
hour, and again half an hour later, and asks a simple question for each
branch: is there an open sweep PR? If there is, a human is still reviewing it
and the poller leaves the branch alone. If there isn't, it runs the sweep
straight away and opens a new one.

That open PR is the only state the system keeps. The sweep, the poller and
the CI follow-up described below all share one lock per branch, so they never
work on the same branch at once.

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
failing test or close its detector issue. Otherwise the agent writes a fix on
the sweep PR's latest commit. When unstable has the failing test, the fix is
made there too, in a second fix job: unstable's own CI job of the same name,
with its setup and build, or the bot's runner when that job cannot host a fix
(one that builds inside `docker run`). The fix is the same patch when it
applies and passes, or else the agent's own version of it for unstable's code,
which is checked and reviewed like any other fix. It has to pass at least 10
loops of the failing test on unstable (under valgrind, all 4 that are planned),
and is opened as a PR into unstable from `agent/fix/upstream/<test>`. A
committer signs its commit before it merges. The sweep PR is told to backport it once
it merges, and the job is left alone until then. When the agent finds that
unstable needs no fix, because its code differs, the fix is the release
branch's own and goes to the CI-sweep PR, which says why. When no fix for
unstable can be made, nothing is published, and the sweep PR says why.

There is one such PR per failing test, whichever release branches fail it,
and the bot has at most three of these PRs into unstable open at once, or the
number in the `AGENT_FIX_UPSTREAM_MAX_OPEN_PRS` repository variable. While it
has that many, the sweep PRs' failures wait. Its pull requests for labelled
issues are not counted.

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
not run is posted as a patch in a comment, never pushed.

## Suggesting backports

Deciding what to backport is still a maintainer's call, but it is easy to miss
a fix. Every day at 00:30 UTC the agent looks at the PRs merged to `unstable`
over the last seven days and comments on the ones that look like backport
candidates. The seven-day window means days that fail, or that GitHub skips,
are covered by a later run. Each PR is judged only once: a run reads the
results earlier runs saved and reuses their decision when the PR's merge
commit and the registered release branches are unchanged. A PR that already
has a comment is skipped, and so is one whose comment a maintainer deleted.

To make the suggestion, the agent first works out which release branches
contain the code the PR changes. It runs `git blame` on the lines the PR
modifies or deletes, and on the lines next to anything it only adds, to find
the commits that wrote them. A release branch is a candidate only if it has
those commits, either directly or because they were backported there. A fix
to a feature that arrived after a release line was cut is never suggested for
that line, and a PR that only adds new files is never suggested at all. Every
registered release branch is considered, including a branch that currently
has only release-candidate tags and has not reached GA.

Claude then reads the diff and the list of candidate branches and decides
whether the change is worth backporting, and to which of those branches. It
can narrow the list but never add to it. The agent posts one comment per PR
naming the branches and their boards, and only when Claude is highly
confident. PRs that change only docs are never suggested. PRs that change
only tests or CI are judged too, since a release branch may need a test or CI
fix to keep its own CI working, but they are never commented on: they appear
in the job summary with the branches Claude picked. If it
can't reach a decision about a PR, it posts nothing for that PR and marks the
run as failed, so the next day's run tries again.

Each comment it posts, and each PR that needs a maintainer to look by hand,
also appears as an annotation on the workflow run. The run's job summary
lists every PR with its outcome, including the lower-confidence suggestions
that were not commented.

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

To look at backport suggestions for an earlier window, give the last day and
how many days to cover. A manual run is a dry run unless you set
`dry_run=false`: the verdicts go to the job summary and no comments are
posted. PRs named with `prs` are always judged afresh:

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

Ask for backport suggestions for one day. This calls Claude, so it needs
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
repair and test-adaptation passes, and `pr_creator.py` opens or updates the
pull request. The remaining `sweep_*.py` modules handle git, the GitHub API
and the PR description.

The other workflows each have their own entry point: `poller.py` for the
hourly poll, `mark_done.py` for the boards, `ci_followup.py` for the CI
follow-up, `eligibility.py` and `eligibility_evidence.py` for suggestions,
`main.py` for a single-PR backport, and `revert_commit.py` for reverts.
`registry.py` loads and validates `repos.yml`, and `matrix.py` turns it into
the workflow's job matrix. `onboarding.py` adds a new release line to the
registry after its first GA release, and is called from
[release automation](release-automation.md).
