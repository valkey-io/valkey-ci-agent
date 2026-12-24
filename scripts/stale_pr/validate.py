"""Check every citation in the AI's verdict against the repository before anything uses it.

The PR's text and comments are untrusted, and a model can make up a PR
number or a file path that sounds right. So a claim only counts when what it
cites exists:

* ``commit``: the commit exists and is on the base branch.
* ``pr``: the PR exists. A replacement for a superseded or implemented PR
  must be merged; a duplicate must be open.
* ``code``: the file and line exist on the base branch. ``pr-code``: the
  same, in the PR itself.
* ``comment``: one of this PR's comments. For "not needed", the cited comment
  must be by a maintainer and be the latest comment in the thread.

A citation that fails is dropped. If a "no longer needed" claim loses what it
needs, the claim is withdrawn and the PR is treated as still relevant. A
verdict the AI is not confident about goes to a maintainer instead of the
author.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import replace

from scripts.common.proc import git_output, is_ancestor
from scripts.stale_pr.analyze import drop_claim
from scripts.stale_pr.github_facts import MAINTAINER_ASSOCIATIONS
from scripts.stale_pr.models import Citation, PRFacts, Verdict

MIN_CONFIDENCE = 0.6
# "src/a.c:12" or "src/a.c:12-20"; the line part is optional.
_LOCATION_RE = re.compile(r"^(?P<path>[^:\s]+?)(?::(?P<line>\d+)(?:-\d+)?)?$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)

# The state of a PR by number: "merged", "open", "closed", or None if there is none.
PRState = Callable[[int], str | None]


def validate(
    verdict: Verdict, *, repo_dir: str, base_sha: str, head_sha: str, facts: PRFacts, pr_state: PRState,
) -> Verdict:
    """Return *verdict* with only the citations that check out, downgraded if it lost its support."""
    kept: list[Citation] = []
    failed: list[str] = []
    for citation in verdict.evidence:
        if _holds(citation, verdict.state, repo_dir=repo_dir, base_sha=base_sha, head_sha=head_sha,
                  facts=facts, pr_state=pr_state):
            kept.append(citation)
        else:
            failed.append(f"{citation.kind} {citation.ref}")
    notes = (*verdict.notes, *(f"citation did not check out: {item}" for item in failed))
    checked = replace(verdict, evidence=tuple(kept), notes=notes)

    missing = _missing_support(checked, facts)
    if missing:
        checked = drop_claim(checked, f"'{verdict.state}' withdrawn: {missing}")
    if checked.action == "ask-author" and checked.confidence < MIN_CONFIDENCE:
        checked = replace(
            checked, action="needs-decision",
            notes=(*checked.notes, f"confidence {checked.confidence:.2f} is below {MIN_CONFIDENCE}"),
        )
    return checked


def _holds(
    citation: Citation, state: str, *, repo_dir: str, base_sha: str, head_sha: str, facts: PRFacts, pr_state: PRState,
) -> bool:
    if citation.kind == "commit":
        if not _SHA_RE.fullmatch(citation.ref):
            return False
        return is_ancestor(repo_dir, citation.ref, base_sha) is True
    if citation.kind == "pr":
        number = _pr_number(citation.ref, facts.url)
        if number is None or number == facts.number:
            return False
        found = pr_state(number)
        if state in {"superseded", "implemented"}:
            return found == "merged"
        if state == "duplicate":
            return found == "open"
        return found is not None
    if citation.kind in {"code", "pr-code"}:
        folder = "main/" if citation.kind == "code" else "pr/"
        rev = base_sha if citation.kind == "code" else head_sha
        return _location_exists(repo_dir, rev, _repo_path(citation.ref, folder))
    if citation.kind == "comment":
        return any(c.url and c.url == citation.ref for c in facts.comments)
    return False


def _missing_support(verdict: Verdict, facts: PRFacts) -> str:
    """Why a "no longer needed" verdict lacks the citations it needs, or "" if it has them."""
    kinds = {c.kind for c in verdict.evidence}
    if verdict.state in {"superseded", "implemented"}:
        if not kinds & {"commit", "pr"}:
            return "no merged commit or PR that checks out"
        if "code" not in kinds:
            return "no code location on the base branch that checks out"
    if verdict.state == "duplicate" and "pr" not in kinds:
        return "no open duplicate PR that checks out"
    if verdict.state == "not-needed":
        latest = facts.comments[-1] if facts.comments else None
        cited = {c.ref for c in verdict.evidence if c.kind == "comment"}
        if latest is None or latest.url not in cited:
            return "the cited comment is not the latest word in the thread"
        if latest.association not in MAINTAINER_ASSOCIATIONS or latest.author.casefold() == facts.author.casefold():
            return "the cited comment is not by a maintainer"
    return ""


def _pr_number(ref: str, pr_url: str) -> int | None:
    """The number in "#12", "12" or a link to a PR in the same repository as *pr_url*."""
    text = ref.strip().rstrip("/")
    in_repo = pr_url.rsplit("/", 1)[0] + "/"
    if text.startswith(in_repo):
        text = text[len(in_repo):]
    text = text.lstrip("#")
    return int(text) if text.isdigit() else None


def _repo_path(ref: str, folder: str) -> str:
    """*ref* as a repository path.

    Claude sees the base branch under ``main/`` and the PR under ``pr/``, so it
    may cite ``main/src/a.c:12``; that is ``src/a.c:12`` in the repository.
    """
    ref = ref.strip()
    if ref.startswith("./"):
        ref = ref[2:]
    return ref[len(folder):] if ref.startswith(folder) else ref


def _location_exists(repo_dir: str, rev: str, ref: str) -> bool:
    match = _LOCATION_RE.match(ref.strip())
    if match is None:
        return False
    path, line = match.group("path"), match.group("line")
    try:
        content = git_output(repo_dir, "cat-file", "blob", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return False
    if line is None:
        return True
    return 1 <= int(line) <= content.count("\n") + (0 if content.endswith("\n") else 1)
