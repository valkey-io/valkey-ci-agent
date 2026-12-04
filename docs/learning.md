# Learning from review

Committers correct the bot's work every week: in review comments, in commits
they push to its branches, and in how they close what it opened. When the bot
answers a review it fixes that one pull request, and nothing reaches its next
run. This workflow reads that feedback back once a week, so that what keeps
coming back can change the bot's instructions or code
([valkey-ci-agent#186](https://github.com/valkey-io/valkey-ci-agent/issues/186)).

This page describes the first part: the weekly collection. It writes nothing
to GitHub.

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
