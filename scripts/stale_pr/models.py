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
class CommentActivity:
    """One comment or review, with what is needed to tell whose activity it is."""

    login: str
    # GitHub's user type, "Bot" for bots.
    user_type: str
    # GitHub's author_association: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...
    association: str
    at: datetime


@dataclass(frozen=True)
class CandidatePolicy:
    """Per-repository settings for picking candidates."""

    days_without_code: int = 365
    days_without_comments: int = 180
    # Labels that tell the job to leave a PR alone, compared case-insensitively.
    skip_labels: frozenset[str] = frozenset({"do-not-close", "to-be-merged"})
    # The label the job adds to a PR it reviewed and kept open so same PRs won't be picked again.
    kept_label: str = "ai-triage:still-relevant"
    # The label the job adds while it waits for the author to answer its comment.
    waiting_label: str = "to-be-closed"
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


@dataclass(frozen=True)
class Comment:
    """One comment or review on the PR, written by a person."""

    url: str
    author: str
    # GitHub's author_association: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...
    association: str
    created_at: datetime
    kind: str  # "comment", "review" or "review-comment"
    body: str
    # For reviews: APPROVED, CHANGES_REQUESTED, COMMENTED or DISMISSED.
    review_state: str = ""


@dataclass(frozen=True)
class LinkedIssue:
    """An issue the PR says it closes, and other open PRs that also point at it."""

    number: int
    title: str
    state: str
    other_open_prs: tuple[int, ...]


@dataclass(frozen=True)
class CrossReference:
    """Another issue or PR that mentions this PR."""

    number: int
    title: str
    is_pr: bool
    state: str
    merged: bool


@dataclass(frozen=True)
class PRFacts:
    """Everything the job reads about one PR from GitHub."""

    number: int
    url: str
    title: str
    body: str
    author: str
    draft: bool
    labels: tuple[str, ...]
    created_at: datetime
    base_ref: str
    head_sha: str
    activity: PRActivity
    # Logins whose comments GitHub marks as OWNER, MEMBER or COLLABORATOR.
    maintainers: tuple[str, ...]
    comments: tuple[Comment, ...]
    # Reviewers whose latest review still requests changes.
    changes_requested_by: tuple[str, ...]
    linked_issues: tuple[LinkedIssue, ...]
    cross_references: tuple[CrossReference, ...]
    # The job already posted its comment on this PR.
    job_comment_url: str | None
