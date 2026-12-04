"""What the weekly review collects: the bot's work, and what committers said and changed on it."""

from __future__ import annotations

from dataclasses import dataclass

# The workflows whose work is reviewed, named as the report names them.
SOFTWARE_FACTORY = "software factory"
CI_FIXES = "CI fixes"
RELEASE_NOTES = "release notes"
BACKPORTS = "backports"
TEST_FAILURES = "test-failure issues"
WORKFLOWS = (SOFTWARE_FACTORY, CI_FIXES, RELEASE_NOTES, BACKPORTS, TEST_FAILURES)


@dataclass(frozen=True)
class Feedback:
    """One thing a committer said or did on the bot's work.

    ``kind`` is "comment", "review comment", "review" (``state`` says which),
    or "commit": one they pushed to the bot's branch, whose ``text`` is its
    subject. ``hidden`` marks text a reader of the page does not see, an HTML
    comment: it can carry words meant for the bot and not for people.
    """

    kind: str
    url: str
    author: str
    created_at: str
    text: str
    state: str = ""
    path: str = ""
    line: int | None = None
    hidden: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class Item:
    """A pull request or issue the bot opened or wrote on, with what committers said and changed on it.

    ``outcome`` is how it stands: "open", "merged", "closed", or an issue's
    reason for closing ("completed", "not planned", "duplicate"). A merge says
    the change went in, not that every comment on it was answered: the
    commits committers pushed say what they changed themselves. ``others``
    counts the comments of people who are not committers, which are not kept.
    ``unread`` says what could not be read, so that an item missing its
    comments never reads as an item nobody commented on.
    """

    repo: str
    number: int
    url: str
    title: str
    is_pull_request: bool
    workflow: str
    opened_by_bot: bool
    created_at: str
    outcome: str
    closed_at: str
    feedback: tuple[Feedback, ...]
    others: int = 0
    unread: str = ""


@dataclass(frozen=True)
class Collection:
    """A week's collection: every item in its window, and what was left out.

    ``left_out`` counts the items of workflows the review does not cover:
    release pull requests in other repositories, release trackers, the fuzzer
    monitor's issues.
    """

    since: str
    collected_at: str
    items: tuple[Item, ...]
    left_out: int = 0
