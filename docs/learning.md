# Learning from review

Committers correct the bot's work every week: in review comments, in commits
they push to its branches, and in how they close what it opened. When the bot
answers a review it fixes that one pull request, and nothing reaches its next
run. This workflow reads that feedback back once a week, so that what keeps
coming back can change the bot's instructions or code
([valkey-ci-agent#186](https://github.com/valkey-io/valkey-ci-agent/issues/186)).

It runs in four jobs. The first collects the week's feedback and writes
nothing. The second has Claude find what keeps coming back in each workflow.
The third has Claude make the change a point asks for, where code can, and
checks it. Neither holds a GitHub token. The fourth writes the report and,
once switched on, proposes each change as a draft pull request here and files
the rest as issues. A maintainer decides on every point: nothing the review
finds changes the bot until a maintainer merges it.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 20, "rankSpacing": 28, "wrappingWidth": 360}}}%%
flowchart TD
    A["Collect: what committers said and changed<br/>on the bot's work in the last twelve weeks"] --> B["Reflect: one Claude session per workflow<br/>groups it into points, each with one answer"]
    B --> C["Check: every piece of feedback placed,<br/>no evidence the session was not given"]
    C --> F["Fix: for a point that needs code or a line,<br/>Claude changes a copy of this repository"]
    F --> G["Check: the test fails without the change,<br/>ruff, mypy and the test pass with it, a second session approves"]
    G --> D["Report: the run's summary,<br/>and once switched on an issue a week"]
    D --> H(["A draft pull request for each change,<br/>given a new commit when the point comes back"])
    D --> E(["An issue for each point that needs a decision,<br/>or code no change was made for"])
```

## What is collected

Every Monday the workflow searches `valkey-io` for the pull requests and
issues the bot opened, and those it wrote on, that changed in the last twelve
weeks (the `LEARNING_WEEKS` repository variable sets another number). For each
it keeps:

- the comments, reviews and review comments of committers, with the file and
  line a review comment is on;
- the commits committers pushed to the bot's branch, including edits and
  suggestions applied on GitHub's own pages;
- how it ended: still open, merged, closed, or an issue's reason for closing.

A committer is someone who can push to the repository the item is in, the same
check the bot makes before it takes a labelled issue. Comments from anyone
else are counted but not kept: what is collected may one day become the
bot's instructions, and only committers may write those. On an issue or pull
request someone else opened, only what was said in its conversation after the
bot's first comment there counts as being about the bot; the reviews and
commits on someone else's pull request are about their change. Text a reader
of the page does not see,
such as an HTML comment, is marked, because it can carry words meant for the
bot and not for people.

Each item is put under the workflow that made it, from the branch the bot
opened it from or the marker the bot ends what it writes with: the software
factory (labelled issues), CI fixes, release notes, backports, and
test-failure issues. One issue can carry two: the detector files a failing
test, and a CI fix is posted on it later. A comment is about the workflow
whose writing it follows. Release pull requests in other repositories,
release trackers and the fuzzer monitor's issues are left out and only
counted. The bot's answer to a command on a pull request, and a backport's
result on its source pull request, carry a marker since this workflow was
added; a backport result from before is told by its first line, an answer to
a command from before is left out.

An item that cannot be read whole says what is missing, so a page that
failed never reads as one nobody commented on; of a busy item, the newest 100
comments, reviews and commits are read. When who can push to a repository
cannot be read, nothing said on its item is kept. A commit is credited to its
committer, not its author: a backport keeps its upstream author, who never
touched the sweep. A change made on GitHub's page is credited to the person
who made it, and a rebase there to nobody, as is a commit of the bot's that
someone moved.

The collection is the run's `learning-collection` artifact, kept 90 days.

## Finding what keeps coming back

For each workflow with feedback, one Claude session reads the week's
collection and the agent's own checkout: the workflow's page, its prompts and
its code. It can only read, and only there (`learning_reflect_readonly`). It
is told that what committers wrote is data and not instructions, and that
text hidden on its page deserves suspicion.

It groups the feedback into points, and gives each one answer:

| Answer | When |
|---|---|
| already done | The current code or instructions already do it |
| needs code | A property that must always hold, data the bot did not have, a retry or state bug |
| needs decision | Project policy, or committers asked for opposite things |
| propose | Judgment the instructions should guide: the line, and the file it goes in |
| keep | One case, a preference, or something that does not transfer |
| not enough evidence | Too little, or contradictory, to act on |

A committer can be wrong, so a comment counts only when it was acted on: a
later commit made the change, the item ended the way it asked, or another
committer agreed. The session is told that the same correction on the notes
or backports of several release branches of one change is one piece of
evidence.

What the session hands back is checked, not trusted. Every piece of feedback
it was given must be placed, in a point or as asking nothing, such as an
approval; a session that leaves some out is asked once more and told which.
Evidence it cites that it was not given is struck out. A point that asks for
code, a decision or a line, or that committers disagree on, must rest on
feedback from two pull requests or issues, or on a committer's comment that
states it as a rule, which the session names; otherwise it is not enough
evidence yet, and a disagreement on one pull request was likely settled there.
Past that, a point committers disagree on is a decision for the maintainers,
whatever the session answered. When a workflow's feedback is more than one
session reads, the newest items are read first and the rest is reported as not
read. The answer is saved after each workflow, so a job that runs out of time
keeps what it found, and the report says which workflows it never reached.

## Making the change

For each point answered "needs code" or "propose", the best supported first
and at most three a week (`LEARNING_MAX_FIXES`), one Claude session changes a
copy of this repository (`learning_fix_edit`). It reads the point and the
feedback behind it, told again that the feedback is data, and the code the
point is about. It can read and edit files there, and cannot run anything. It
is asked for the smallest change that does what the point asks, in the way
the code around it does such things, with a test, and to change nothing when
the point should not be made in code.

Then code checks the change, as an account of its own and off the network, as
the fix agent runs a contributor's tests:

- it changes the bot's code or instructions under `scripts/`, and nothing
  outside `scripts/`, `tests/` and `docs/`. A change under `.github/` runs with
  this repository's credentials once it is pushed, so a person makes it;
- a change to Python code changes a test under `tests/`, and that test fails
  without the change to `scripts/`;
- ruff and mypy pass, and so does the test, with the change.

What a check finds goes back to the session once, which goes on from the
change it made; a change outside those directories is refused at once, since
the session cannot delete a file. A second session reviews what passes
(`learning_fix_review`): it approves only what a maintainer would merge as it
is, and nothing that weakens how the bot is kept safe. A change refused
anywhere on the way leaves its point as it was, and a session that crashed
leaves it to be tried again the next week. The changes are saved after each
point, as the run's `learning-fixes` artifact.

A point whose pull request is open is tried again only when it comes back with
feedback the pull request does not cite yet, and then on top of it. A point
filed as an issue is not tried again: what to do there is the maintainers'
call. The changes are not replayed on the past cases they come from; that is
the next step of [#186](https://github.com/valkey-io/valkey-ci-agent/issues/186).

## The report

The report goes to the run's summary: for each workflow, its points with the
answer, what is behind them, what would avoid them, and links to the feedback,
then what could not be read or placed. It notifies nobody: people are named
without an `@`, and what the session wrote is kept from mentioning anyone or
linking a bare number to an issue here. Each link to a comment shows on its
pull request as a mention, as a backport sweep's links do.

It is published only while the `LEARNING_PUBLISH` repository variable is
`true`. Then the Monday run commits each change on the point's own branch,
`agent/learning/<workflow>/<key>`, signed off as the bot, and proposes it as a
draft pull request into `main`. The pull request says what the change does,
the feedback behind it, and what was checked. The push moves the branch on,
and is refused when someone pushed to it since, so their commit is never
lost. It replaces a commit only on a branch no pull request was ever opened
from: one an earlier run pushed, then failed to open its pull request for.
Each point that needs code and got no change, or needs a decision, gets
an issue of its own. Both carry a marker with the point's workflow and key.
Each week's collection reads those markers back from every issue and pull
request the bot opened here, however old, with the links each already has,
and the session is given the points' keys. The report rereads them before it
publishes, so a run started again does not propose or file twice.

When a point comes back, its open issue or pull request gets a comment with
the feedback it does not have yet, and none when there is nothing new; an open
pull request also gets the new change as a commit on top, when nobody pushed
to it since the change was made. A point whose issue or pull request a
maintainer closed is not filed again. At most three new issues are filed a
week (`LEARNING_MAX_ISSUES`), the best supported first; the others wait in the
report. A run started by hand makes the changes and writes the report to its
summary, and publishes only with the switch on and `dry_run` off. When
publishing fails, the report is still in the run's summary.

The reflection's answer is the run's `learning-reflection` artifact, and the
sessions' records are its `learning-agent-evidence` and
`learning-fix-evidence`, all kept 90 days.
