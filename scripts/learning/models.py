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
    monitor's issues. ``filed`` are the points earlier weeks filed, as
    issues or pull requests, open or closed.
    """

    since: str
    collected_at: str
    items: tuple[Item, ...]
    left_out: int = 0
    filed: tuple[FiledPoint, ...] = ()


# How the review answers a point that keeps coming back (docs/learning.md).
ALREADY_DONE = "already done"
NEEDS_CODE = "needs code"
NEEDS_DECISION = "needs decision"
PROPOSE = "propose"
KEEP = "keep"
NOT_ENOUGH_EVIDENCE = "not enough evidence"
ANSWERS = (ALREADY_DONE, NEEDS_CODE, NEEDS_DECISION, PROPOSE, KEEP, NOT_ENOUGH_EVIDENCE)
# The answers that are filed as issues of their own: work for someone, or a decision.
FILED = (NEEDS_CODE, NEEDS_DECISION)
# The answers the bot tries to make the change for, as a pull request, before filing anything.
FIXED = (NEEDS_CODE, PROPOSE)
# Where such a change may go: the bot's code and instructions, its tests and its documentation. Never
# ``.github/``, whose workflows run with this repository's credentials: a person changes those.
CHANGEABLE = ("scripts/", "tests/", "docs/")


def slug(workflow: str) -> str:
    """A workflow's name as it appears in a marker: "CI fixes" is ``ci-fixes``."""
    return workflow.lower().replace(" ", "-")


def point_branch(workflow: str, key: str) -> str:
    """The branch of a point's pull request in this repository: ``agent/learning/ci-fixes/<key>``."""
    return f"agent/learning/{slug(workflow)}/{key}"


@dataclass(frozen=True)
class FiledPoint:
    """A point an earlier week filed as an issue or a pull request, and the feedback it already cites.

    When the point comes back, an open one is added to with the feedback it
    does not cite yet, and only then; a closed one is not filed again: a
    maintainer closed it. ``head`` is an open pull request's head commit,
    which a new commit for the point goes on top of.
    """

    workflow: str
    key: str
    title: str
    url: str
    open: bool
    cited: tuple[str, ...] = ()
    number: int = 0
    pull_request: bool = False
    head: str = ""


@dataclass(frozen=True)
class Point:
    """Something committers keep saying about one workflow, what would have avoided it, and the feedback behind it.

    ``evidence`` and ``against`` are the URLs of feedback in the collection:
    what makes the point, and what a committer said to the contrary.
    """

    workflow: str
    key: str
    title: str
    answer: str
    summary: str
    change: str
    where: str
    evidence: tuple[str, ...]
    against: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reflection:
    """A week's points, and what of the feedback the reflection set aside or did not account for.

    ``no_point`` is feedback it read that asks nothing of the bot, such as
    an approval; ``unaccounted`` is feedback it was given and did not place;
    ``failed`` names the workflows it could not reflect on, and why;
    ``reached`` names those it was done with, failed or not, so that one it
    stopped before is not taken for one without points.
    """

    since: str
    collected_at: str
    points: tuple[Point, ...]
    no_point: tuple[str, ...] = ()
    unaccounted: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    reached: tuple[str, ...] = ()


@dataclass(frozen=True)
class Attempt:
    """The change the bot made for a point, checked and reviewed, or why there is none.

    ``base`` is the commit it was made on: this repository's, or the head of
    the point's open pull request. ``tests`` are the test files it changed,
    which fail without it. ``refused`` says why the session, a check or the
    review turned it down: the point is then filed as it would have been
    without a change. ``failed`` says why the attempt itself stopped, such
    as a session that crashed: the point is tried again the next week.
    """

    workflow: str
    key: str
    base: str
    patch: str = ""
    title: str = ""
    summary: str = ""
    tests: tuple[str, ...] = ()
    review: str = ""
    refused: str = ""
    failed: str = ""


@dataclass(frozen=True)
class Fixes:
    """The week's attempts, one for each point the fix step reached."""

    attempts: tuple[Attempt, ...] = ()
