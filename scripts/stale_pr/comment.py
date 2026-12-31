"""Write the comment the job would post on a stale pull request.

The comment explains what the job found and asks the author whether they
plan to continue. It carries a hidden marker so later runs can find it.
"""

from __future__ import annotations

import re

from scripts.common.text_utils import defused
from scripts.stale_pr.github_facts import COMMENT_MARKER
from scripts.stale_pr.models import NO_LONGER_NEEDED_STATES, CandidatePolicy, Citation, PRFacts, Verdict

# The label the job adds while it waits for the author.
WAITING_LABEL = CandidatePolicy.waiting_label
# The label for "a maintainer should decide". Not created in valkey-io/valkey yet.
DECISION_LABEL = "stale-needs-decision"
# Asked to decide on a PR that is still needed and waits on a major decision.
CORE_TEAM = "valkey-io/core-team"
DAYS_TO_REPLY = 30
MAX_CITATIONS = 4

# "main/src/eval.c" or "pr/src/eval.c" as Claude saw them in its workspace.
_WORKSPACE_PATH_RE = re.compile(r"(?<![\w/.-])(?:main|pr)/(?=[\w.-]+/)")

_FOUND = {
    "superseded": "It looks like this change has been replaced by later work.",
    "implemented": "It looks like what this pull request does is already on the main branch.",
    "duplicate": "It looks like another open pull request does the same thing.",
    "not-needed": "It looks like the maintainers decided this change is not needed.",
    "partly-implemented": "Part of this change already exists on the main branch.",
    "still-relevant": "",
}


def render_comment(facts: PRFacts, verdict: Verdict) -> str:
    """The comment for an ``ask-author`` verdict, or the maintainer note for ``needs-decision``.

    Only the most useful citations are shown; every one of them stays in the
    run's JSON result. Notes from validation stay there too.
    """
    if verdict.action == "needs-decision":
        return _render_decision(facts, verdict)
    lines = [COMMENT_MARKER, f"Hi @{facts.author}, this pull request has been inactive for a long time."]
    found = _opening(verdict)
    if found:
        lines += ["", found]
    lines += _body(verdict)
    lines += [
        "",
        "Do you still plan to work on it? Please reply here. If there is no reply in "
        f"{DAYS_TO_REPLY} days, this pull request will be closed. You can reopen it at any time.",
    ]
    return "\n".join(lines) + "\n"


def waits_on_major_decision(facts: PRFacts, verdict: Verdict) -> bool:
    """The PR is still needed and waits on a major decision, so the core team is asked to decide."""
    label = CandidatePolicy.decision_pending_label.casefold()
    return verdict.state not in NO_LONGER_NEEDED_STATES and any(name.casefold() == label for name in facts.labels)


def _render_decision(facts: PRFacts, verdict: Verdict) -> str:
    if waits_on_major_decision(facts, verdict):
        lines = [COMMENT_MARKER, "This inactive pull request is still waiting on a major decision."]
        lines += _body(verdict)
        lines += ["", f"@{CORE_TEAM}, could you decide whether it should go ahead?"]
        return "\n".join(lines) + "\n"
    lines = [COMMENT_MARKER, "This inactive pull request needs a maintainer to decide whether to keep it open."]
    lines += ["", _decision_reason(verdict)]
    lines += _body(verdict)
    return "\n".join(lines) + "\n"


def _opening(verdict: Verdict) -> str:
    if verdict.state in {"superseded", "implemented"} and verdict.implemented_today != "yes":
        return {
            "superseded": "It looks like later work has replaced at least part of this change.",
            "implemented": "It looks like most of what this pull request does is already on the main branch.",
        }[verdict.state]
    return _FOUND.get(verdict.state, "")


def _decision_reason(verdict: Verdict) -> str:
    if verdict.state == "waiting-on-maintainers":
        return "The author's latest reply has not been answered by a maintainer."
    return "The job could not decide on its own with enough confidence."


def _body(verdict: Verdict) -> list[str]:
    lines: list[str] = []
    if verdict.summary:
        lines += ["", _readable(verdict.summary)]
    shown = _top_citations(verdict.evidence)
    if shown:
        lines += ["", "What this is based on:"]
        lines += [f"- {_cite(c.kind, c.ref)}" + (f": {_readable(c.note)}" if c.note else "") for c in shown]
    return lines


def _top_citations(evidence: tuple[Citation, ...]) -> list[Citation]:
    """At most ``MAX_CITATIONS``: replacements first, then main-branch code, comments, and the PR's own code."""
    order = {"pr": 0, "commit": 0, "code": 1, "comment": 2, "pr-code": 3}
    ranked = sorted(enumerate(evidence), key=lambda item: (order.get(item[1].kind, 4), item[0]))
    return [citation for _, citation in ranked[:MAX_CITATIONS]]


def _readable(text: str) -> str:
    """Claude's text without workspace folders ("main/src/a.c" is "src/a.c"), mentions or live links."""
    return defused(_WORKSPACE_PATH_RE.sub("", text))


def _cite(kind: str, ref: str) -> str:
    if kind == "pr":
        return f"pull request #{ref.lstrip('#').rsplit('/', 1)[-1]}"
    if kind == "commit":
        return f"commit {ref[:12]}"
    if kind == "code":
        return f"`{ref}` on the main branch"
    if kind == "pr-code":
        return f"`{ref}` in this pull request"
    return ref
