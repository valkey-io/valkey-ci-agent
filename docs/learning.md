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
once switched on, adds each change as a commit to the review's one draft pull
request here and files the rest as issues. A maintainer decides on every
point: nothing the review finds changes the bot until a maintainer merges it.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 20, "rankSpacing": 28, "wrappingWidth": 360}}}%%
flowchart TD
    A["Collect: what committers said and changed<br/>on the bot's work in the last twelve weeks"] --> B["Reflect: one Claude session per workflow<br/>groups it into points, each with one answer"]
    B --> C["Check: every piece of feedback placed,<br/>no evidence the session was not given"]
    C --> F["Fix: for a point that needs code or a line,<br/>Claude changes a copy of this repository"]
    F --> G["Check: the test fails without the change,<br/>ruff, mypy and the test pass with it, a second session approves"]
    G --> D["Report: the run's summary"]
    D --> H(["One draft pull request, a commit for each change,<br/>added to each week until it is merged or closed"])
    D --> E(["An issue for each point that needs a decision,<br/>or code no change was made for"])
```

## What is collected

Every Monday the workflow searches `valkey-io` for the pull requests and
issues the bot opened, and those it wrote on, that changed in the last twelve
weeks. For each it keeps:

- the comments, reviews and review comments of committers, with the file and
  line a review comment is on; a review with no text is kept only as the
  verdict over its comments, so a plain approval is not feedback;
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
text hidden on its page deserves suspicion. That telling is not what keeps
the bot safe from a comment written to steer it: only committers' text
reaches a session at all, no session holds a GitHub token, the fix step's
checks refuse in code what no change may touch, and whatever a session is
talked into ends as a draft pull request or an issue that a maintainer reads.

It groups the feedback into points, and gives each one answer:

| Answer | When |
|---|---|
| already done | The current code or instructions already do it |
| needs code | A property that must always hold, data the bot did not have, a retry or state bug, or anything code can check in what the bot hands back |
| needs decision | Project policy, or committers asked for opposite things |
| propose | Judgment the instructions should guide and no check can make: the line, and the file it goes in |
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
So is one that makes no point at all and sets everything aside: that is what
a session that read nothing would answer. If it stands by it, it is believed,
and the report flags a workflow whose feedback was set aside by more than
four in five.
Evidence it cites that it was not given is struck out. A point that asks for
code, a decision or a line, or that committers disagree on, must rest on
feedback from two pull requests or issues, or on a committer's comment that
states it as a rule, which the session names; otherwise it is not enough
evidence yet, and a disagreement on one pull request was likely settled there.
Past that, a point committers disagree on is a decision for the maintainers,
whatever the session answered. When a workflow's feedback is more than one
session reads, the newest items are read first and the rest is reported as not
read. The answer is saved after each workflow, so a job that runs out of time
keeps what it found, and the report says which workflows it never reached. A
reflection that saved nothing at all leaves the fix step nothing to do and the
report saying so.

## Making the change

For each point answered "needs code" or "propose", those never tried first
and the best supported first, and at most five a run, one Claude session
changes a copy of this
repository (`learning_fix_edit`). It reads the point and the
feedback behind it, told again that the feedback is data, and the code the
point is about. It can read and edit files there, and cannot run anything. It
is asked for the smallest change that does what the point asks, in the way
the code around it does such things, with a test, and to change nothing when
the point should not be made in code.

Then code checks the change, as an account of its own and off the network, as
the fix agent runs a contributor's tests:

- it changes the bot's code or instructions under `scripts/`, and nothing
  outside `scripts/`, `tests/` and `docs/`. A change under `.github/` runs with
  this repository's credentials once it is pushed, so a person makes it; so
  does a change to this review's own code (`scripts/learning/`), to how
  sessions are run and confined (`scripts/ai/`, `scripts/common/isolation.py`),
  to who may command the bot and how much it may start
  (`scripts/agent_fix/gate.py`, `scripts/agent_fix/policy.py`), to what the
  bot does with a token, a commit, a push and the text it publishes
  (`scripts/agent_fix/push.py`, and `git_auth.py`, `proc.py` and
  `text_utils.py` in `scripts/common/`), or one that deletes a test;
- a change to Python code changes a test under `tests/`, and that test fails
  without the change to `scripts/`, as a test and not in an import or a
  fixture; a test of a function, class or module the change adds may error
  in importing it, since that is how such a test fails;
- ruff and mypy pass, and so does the test, with the change.

What a check finds goes back to the session once, which goes on from the
change it made; a change outside those directories is refused at once, since
the session cannot delete a file. A second session reviews what passes
(`learning_fix_review`): it approves only what a maintainer would merge as it
is, and nothing that weakens how the bot is kept safe. A change refused
anywhere on the way leaves its point as it was, and a session that crashed
leaves it to be tried again the next week. The changes are saved after each
point, as the run's `learning-fixes` artifact.

Every change is made on the head of the review's open pull request, when
there is one, and each on top of the week's changes before it, as they will
be committed. A point in the open pull request is tried again only when it
comes back with feedback the pull request does not cite yet, after every
point not tried yet: should the step fail part way, what it got to is what
was never tried. A point filed as an issue is not tried again: what to do
there is the maintainers' call. The changes are not replayed on the past
cases they come from; that is the next step of
[#186](https://github.com/valkey-io/valkey-ci-agent/issues/186).

## The report

The report goes to the run's summary. Before the points, it counts how the
pull requests the bot opened ended, so that a reader can tell whether they
are getting better or worse: a table for each workflow, with a row for each
week any were opened in, named by its Monday, and a total. Each row counts
those opened, how many of those were opened as an unfinished draft (a fix that
passed its tests and not its last round), merged as submitted, merged after
changes, closed unmerged and still open, and the review comments committers
left on them. One merged as
submitted had no commit, review comment or request for changes from a
committer; one still open may yet merge. Issues are not counted, nor is a
pull request opened before the twelve weeks: of those, only the ones that
changed since are collected.

Then come, for each workflow, its points with the
answer, what is behind them, what would avoid them, and links to the feedback,
then what could not be read or placed. It goes nowhere else: what it says of
a point, the review's pull request or the point's issue says too, and an
issue of the report would stay open with nobody to close it. It notifies nobody: people
are named without an `@`, and what the session wrote is kept from mentioning
anyone or linking a bare number to an issue here. Each link to a comment
shows on its pull request as a mention, as a backport sweep's links do.

The run publishes only while the `AGENT_FIX_DISPATCH` repository variable is
`true`: the learning run follows the one switch the other agent-fix workflows
follow, and adds no variable of its own. How much one run starts follows
`AGENT_FIX_MAX_PER_DAY`, the one number for everything the bot starts on its
own: at most that many changes are tried and that many new issues filed, five
of each when it is unset, the best supported first. The rest wait for a later
week, and the report says so. Then the Monday run commits the
week's changes, one commit for each point, naming the point in a
`Learning-Point` trailer and the model in an `Assisted-by` one, on the
review's one branch, `agent/learning/weekly`. The commits are not signed
off: a committer signs them before the pull request merges
([Who signs the bot's commits](backport.md#who-signs-the-bots-commits)).
While the
review's draft pull request from it is open, the commits go on top of its
head, its body gets a section for each point new to it, and it gets one
comment for the week: the points added, with the feedback behind them, those
changed again, and those that came back with feedback it does not cite yet.
The push is plain; when someone pushed to the branch meanwhile, it is
fetched again and the changes are made again on its new head, once. A change
that no longer applies there is left out and made again next week, and the
report names the commit it was made on and the one it was applied to. A point
in the pull request that came back with new feedback, and that the fix step
tried again on the pull request's head and left as it was, is reported as
already in the pull request's commit, not as a change that failed. Once a
maintainer merged or closed the pull request, the next changes start the
branch anew from the commit they were made on, so that the pull request
carries what the checks ran on, and open a new draft pull request against
`main`, with the same shape: the body is the index of every point in it, one
section each, headed by the point's title, marked with the point's workflow
and key, and saying the week it was added in. Each point that needs a decision, and each that
needs code and whose change was refused by a check or the review, gets an
issue of its own, with the same marker. A point the fix step did not reach,
because the step failed before it, is not filed: an issue is never tried
again, so it waits for next week's fix step, and the report says so.
Each week's collection reads those markers back from every issue and pull
request the bot opened here, however old, with the links each already has,
and the session is given the points' keys. The report rereads them before it
publishes, so a run started again does not propose or file twice.

A key names a point only once it is filed. The session reuses the key of a
filed point it finds again, and that is what links the point's weeks
together; a point not filed yet is drawn anew each week, and the session may
name the same point differently from one week to the next. So a point that
waits for the fix step has no standing that can be
followed from one week's report to the next: its history starts with its
issue or pull request.

When a point comes back, its open issue gets a comment with the feedback it
does not have yet, and the open pull request names it in the week's comment,
and neither when there is nothing new. New feedback is feedback written after
the point was filed: the reflection groups each week's feedback anew, so a
point can come back with older feedback the week it was filed had placed
elsewhere, and that is not news. A point in the open pull request also gets
its new change as a commit on top. A point whose issue or pull request a
maintainer closed is not filed again. A run started by hand makes the changes
and writes the report to its summary, and publishes only with the switch on
and `dry_run` off. When publishing fails, the report is still in the run's
summary.

The reflection's answer is the run's `learning-reflection` artifact, and the
sessions' records are its `learning-agent-evidence` and
`learning-fix-evidence`, all kept 90 days.
