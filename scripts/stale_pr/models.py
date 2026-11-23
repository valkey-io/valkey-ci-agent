"""Data shapes shared by the stale pull request triage steps."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class PRActivity:
    """When a pull request last saw real work, by kind.

    These dates count only the events that mean someone worked on the PR.
     ``None`` means the PR has no event of that kind.
    """

    last_code_at: datetime | None
    last_author_at: datetime | None
    last_maintainer_at: datetime | None


@dataclass(frozen=True)
class CandidatePolicy:
    """Per-repository settings for picking candidates."""

    days_without_code: int = 365
    days_without_comments: int = 180
    # Labels that tell the job to leave a PR alone, compared case-insensitively.
    skip_labels: frozenset[str] = frozenset({"do-not-close", "to-be-merged"})
    max_per_run: int = 10


@dataclass(frozen=True)
class CandidateDecision:
    """Whether one PR is due for review, and why."""

    number: int
    due: bool
    reason: str
    # The newer of the PR's last code and last comment; candidates are reviewed oldest first.
    last_activity_at: datetime


@dataclass(frozen=True)
class LandingEvidence:
    """How much of a PR's change is already on the base branch.

    All of it is worked out with git alone, comparing text; the PR's code is
    never built or run.
    """

    base_sha: str
    head_sha: str
    # Where the PR branched off the base branch.
    merge_base: str
    # Base-branch commits that make exactly the same change as the whole PR,
    # for example a squash merge or a cherry-pick of it.
    same_change_commits: tuple[str, ...]
    # Whether the PR's whole diff can be undone on the base branch, meaning
    # every change it makes is already there. None if the PR changes nothing.
    fully_present: bool | None
    # Each hunk checked on its own, so a partly landed PR shows up. None when
    # the PR has more hunks than the check is allowed to try.
    hunks_total: int
    hunks_present: int | None


@dataclass(frozen=True)
class ConflictFile:
    """One file that does not merge cleanly into the base branch."""

    path: str
    # Conflict regions in the merged file and the lines inside them. Both are
    # None when the file has no conflict markers, such as a file one side
    # deleted and the other changed.
    regions: int | None
    lines: int | None


@dataclass(frozen=True)
class ConflictEvidence:
    """What a rebase of the PR onto the base branch would run into."""

    clean: bool
    files: tuple[ConflictFile, ...]


@dataclass(frozen=True)
class NameUse:
    """Where a name the PR introduces appears on the base branch."""

    name: str
    occurrences: int
    # Up to a few of the files it appears in.
    files: tuple[str, ...]
    # Every occurrence is in a header: the name may only be declared, not used.
    headers_only: bool


@dataclass(frozen=True)
class RelatedChange:
    """A base-branch change since the PR branched off that may cover the same ground."""

    sha: str
    subject: str
    pr_number: int | None
    # The PR's files this change also touched.
    files: tuple[str, ...]
    # The commit message mentions this PR by number.
    mentions_pr: bool


@dataclass(frozen=True)
class CodeEvidence:
    """What the base branch already has of the names and files the PR adds."""

    # Names the PR's added lines introduce that did not exist where it branched off,
    # and how they appear on the base branch today. Absent names are not listed.
    names_on_base: tuple[NameUse, ...]
    names_checked: int
    names_missing: tuple[str, ...]
    # Files the PR creates that the base branch now has.
    added_files_on_base: tuple[str, ...]
    related_changes: tuple[RelatedChange, ...]
