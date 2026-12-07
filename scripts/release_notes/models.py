"""Typed data model for the release-notes generation pipeline.

    discover -> DiscoveryResult     (git/GitHub: which PRs merged since the last tag)
    classify -> MergedPR.disposition (code: include / candidate / exclude, from the label)
    triage   -> TriageResult        (AI: include/exclude each non-release-notes candidate)
    generate -> GenerationResult    (AI: one categorized bullet per included PR)
    render   -> updated 00-RELEASENOTES text (code: canonical format, authoritative)
    publish  -> PR url              (code: branch + PR on valkey)

AI populates judgment fields (triage include/exclude, category, text); code
populates factual fields (PR number, author, labels, the trailing ``(#N)``, the
``by @handle`` attribution).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class PRDisposition(str, Enum):
    """Label-derived disposition for a discovered PR.

    ``no-release-notes`` hard-excludes (an explicit author opt-out, honoured even
    over ``release-notes``). ``release-notes`` hard-includes. Everything else is a
    CANDIDATE that AI triage judges (see :mod:`scripts.release_notes.triage`), so a
    change whose author forgot the label is caught rather than silently dropped.
    """

    INCLUDE = "include"      # has 'release-notes' (and not 'no-release-notes')
    CANDIDATE = "candidate"  # no gating label -> AI triage decides
    EXCLUDE = "exclude"      # has 'no-release-notes' -> hard-dropped, never noted


@dataclass(frozen=True)
class MergedPR:
    """One PR discovered in the release range (factual fields only).

    For backports resolved to their original, number/title/author/body/labels come
    from the original PR. ``merge_commit_sha`` is the commit whose diff describes
    the change for the AI: the PR's own merge commit when the range commit was
    traced to a PR by number (for a cherry-pick that is the source's merge on
    ``unstable``), otherwise the range commit. ``line_commit_sha`` is always the
    commit the range walk found on THIS release line (a cherry-pick, a sweep
    merge, or the PR's own merge), which is the only commit whose pre-image can
    be blamed against this line's previous release. ``changed_files`` are the
    source PR's own changed paths (from the PR files API), so a sweep-squashed PR
    keeps its exact file set rather than the combined range diff. Empty when the
    lookup failed.
    """

    number: int
    title: str
    author: str
    url: str
    body: str = ""
    labels: tuple[str, ...] = ()
    merge_commit_sha: str = ""
    line_commit_sha: str = ""
    disposition: PRDisposition = PRDisposition.CANDIDATE
    changed_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class CategorizedBullet:
    """One note line: category + description text (no ``(#N)`` or attribution).

    ``uncertain`` flags low-confidence notes for maintainer review in the PR body.
    """

    pr_number: int
    author: str
    category: str
    text: str
    uncertain: bool = False
    uncertain_reason: str = ""


@dataclass(frozen=True)
class UncertainNote:
    """A low-confidence note surfaced in the PR body for maintainer review."""

    pr_number: int
    category: str
    reason: str


@dataclass(frozen=True)
class AlignedNote:
    """A note whose wording was carried verbatim from a sibling release line.

    A backported change is cut once per release line, and each cut's AI run
    invents its own prose. When another line already published a note for the
    same source PR, that published ``text`` is substituted so the lines agree
    word for word (see :mod:`scripts.release_notes.prior_notes`). Reported in the
    release PR body: substituting text is a decision a reviewer must be able to
    see and reject.
    """

    pr_number: int
    release_line: str        # the "M.m" line the wording came from
    release_heading: str     # the dated heading it was published under
    text: str                # the carried wording
    generated_text: str = ""  # what this cut's own AI run had written for the note


@dataclass(frozen=True)
class DeclinedAlignment:
    """A sibling line's published note that was found but deliberately not carried.

    ``reason`` says why in reviewer-facing terms. ``needs_review`` marks the cases
    where the two lines contradict each other about the change — a different
    credit, or a different environment scope — which a human must settle and which
    hold the release PR. The rest are structural and informational: the line
    simply keeps the wording it generated.
    """

    pr_number: int
    release_line: str
    release_heading: str
    reason: str
    needs_review: bool = False


@dataclass(frozen=True)
class GenerationResult:
    """AI output for the whole range: categorized bullets and skipped PRs."""

    bullets: tuple[CategorizedBullet, ...] = ()
    skipped: tuple[int, ...] = ()   # PR numbers the model declined to summarize
    model: str = ""                 # the model that ran the last batch to give notes (claude_code.model_id), or ""


@dataclass(frozen=True)
class TriageDecision:
    """AI verdict on one non-release-notes candidate: keep it or drop it.

    ``included`` True means the change is user-facing and should be noted despite
    the missing ``release-notes`` label; False means it is internal-only. ``reason``
    is a short human-readable justification surfaced in the release PR body so a
    maintainer can audit and override either call. ``uncertain`` flags a
    low-confidence verdict (either direction) for closer review.
    """

    pr_number: int
    included: bool
    reason: str = ""
    uncertain: bool = False
    guardrail: bool = False
    # Excluded because it only modifies code introduced after the baseline tag
    # (see code_age). The release-safety guardrail must not resurrect these:
    # it exists to stop under-reporting fixes to code users are running, which
    # unreleased code by definition is not.
    unreleased_code: bool = False


@dataclass(frozen=True)
class TriageResult:
    """AI triage output for candidates without the ``release-notes`` label.

    ``included`` and ``excluded`` partition every candidate the model returned a
    verdict for; ``undecided`` holds candidates the model gave no verdict for (a
    parse failure or a dropped entry), which are surfaced for human triage rather
    than silently included or dropped.
    """

    included: tuple[TriageDecision, ...] = ()
    excluded: tuple[TriageDecision, ...] = ()
    undecided: tuple[int, ...] = ()


@dataclass(frozen=True)
class TriagedPR:
    """A non-release-notes PR paired with its AI verdict, for the release PR body.

    Joins the factual fields the body table needs (number/title/author/url) with
    the model's ``included`` call, ``reason``, and ``uncertain`` flag, so a
    maintainer can audit (and override) each AI include/exclude decision.
    """

    number: int
    title: str
    author: str
    url: str
    included: bool
    reason: str = ""
    uncertain: bool = False
    guardrail: bool = False
    unreleased_code: bool = False


@dataclass(frozen=True)
class ReleaseImpact:
    """A PR whose text names an impact that warrants release-manager review.

    These are deterministic signals, not severity or security classifications.
    They make potentially serious changes visible when maintainers choose the
    release urgency and decide whether a hand-authored Security Fixes entry is
    required. ``cve`` carries the CVE id named in the PR text ("" when none):
    a named CVE holds the cut at any urgency short of SECURITY.
    """

    number: int
    title: str
    url: str
    reason: str
    cve: str = ""


@dataclass(frozen=True)
class UnresolvedCommit:
    """A range commit that could not be resolved to any PR number.

    Surfaced for maintainer triage so the change is not shipped un-noted.
    """

    sha: str
    subject: str


@dataclass(frozen=True)
class RevertedSourcePR:
    """A sweep-manifest row whose title marks a revert of the named source PR.

    The range ships the *revert*, not the PR's change, so no positive bullet is
    generated. Surfaced for maintainer review: the maintainer decides whether
    the revert itself needs a note (e.g. when the reverted change was in the
    previous release) or whether a later re-land in the range already covers it.
    """

    number: int
    title: str
    sha: str = ""


@dataclass(frozen=True)
class CollidedCommit:
    """A range commit dropped because another commit already claimed its PR number.

    Only subject-tier collisions between non-matching subjects are recorded.
    Carries the dropped sha/subject and the kept_sha for maintainer comparison.
    """

    number: int
    sha: str
    subject: str
    kept_sha: str = ""


@dataclass(frozen=True)
class UnresolvedBackport:
    """A backport PR credited in place of its unreachable original source.

    The note renders normally but credits the backport PR, not the original
    author. Flagged so a maintainer can verify attribution.
    """

    number: int
    title: str
    url: str = ""


@dataclass(frozen=True)
class UnresolvedPR:
    """A range commit whose resolved PR number could not be fetched from the API.

    Unlike UnresolvedCommit, a number was found but the PR itself is gone
    (deleted, moved, or from a different repo). Surfaced for maintainer triage.
    """

    number: int
    sha: str


@dataclass(frozen=True)
class UnresolvedCherryPick:
    """A note credited past an unresolvable cherry-pick -x trailer.

    The source SHAs did not resolve to a PR, so credit was assigned from a
    lower-confidence signal. Flagged so a maintainer can verify attribution.
    """

    number: int
    sha: str
    source_shas: tuple[str, ...] = ()
    subject: str = ""


@dataclass(frozen=True)
class DiscoveryResult:
    """Factual summary of the release range, from discover.py.

    ``prs`` is deduplicated to one entry per originating PR number. The various
    unresolved/collided tuples carry triage items for maintainer review.
    """

    base_tag: str
    head_ref: str
    prs: tuple[MergedPR, ...] = field(default_factory=tuple)
    unresolved: tuple[UnresolvedCommit, ...] = field(default_factory=tuple)
    unresolved_backports: tuple[UnresolvedBackport, ...] = field(default_factory=tuple)
    unresolved_prs: tuple[UnresolvedPR, ...] = field(default_factory=tuple)
    unresolved_cherry_picks: tuple[UnresolvedCherryPick, ...] = field(default_factory=tuple)
    collided: tuple[CollidedCommit, ...] = field(default_factory=tuple)
    reverted: tuple[RevertedSourcePR, ...] = field(default_factory=tuple)
