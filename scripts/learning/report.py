"""Write the week's report of what committers keep saying, and file the points that need someone.

The report (docs/learning.md) always goes to the run's summary. With
``--publish`` it also becomes an issue in this repository, one a week, and
each point that needs code or a decision gets an issue of its own. A point is
found again by the key in its issue's marker
(:data:`scripts.learning.collect.POINT_MARKER_NAMESPACE`). When it comes
back, an open issue gets a comment with the feedback it does not cite yet,
and none when there is none; a closed one is not filed again, since a
maintainer closed it. At most ``max_new`` new issues are filed a week, the
best supported first; the rest wait in the report for the weeks after.

The report notifies nobody: people are named without an ``@``, and what the
session wrote is kept from mentioning anyone or linking a number to this
repository's issues.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

from github import Auth, Github

from scripts.agent_fix.policy import number_from_env
from scripts.agent_fix.state import load
from scripts.common.issue_dedup import IssueContent, IssueDedupPublisher
from scripts.common.logging_utils import configure_logging
from scripts.learning.collect import POINT_MARKER_NAMESPACE
from scripts.learning.models import (
    FILED,
    NEEDS_CODE,
    NEEDS_DECISION,
    PROPOSE,
    WORKFLOWS,
    Collection,
    FiledPoint,
    Item,
    Point,
    Reflection,
    slug,
)

logger = logging.getLogger(__name__)

# How many new issues a week files, unless the LEARNING_MAX_ISSUES repository variable says otherwise.
MAX_NEW_ISSUES = 3
MAX_NEW_ISSUES_ENV = "LEARNING_MAX_ISSUES"
_DOC = "https://github.com/valkey-io/valkey-ci-agent/blob/main/docs/learning.md"
_WHAT_IT_NEEDS = {
    NEEDS_CODE: "This needs a change to the bot's code: no line in its instructions would make it hold every time.",
    NEEDS_DECISION: "This needs a decision from the maintainers: it is a matter of project policy, or committers "
                    "have asked for opposite things.",
}
# GitHub refuses an issue body or comment over 65,536 characters.
_MAX_BODY_CHARS = 60_000
# An @ that would mention someone, and a #number or GH-number that would link to this repository's issue.
_MENTION_RE = re.compile(r"@(?=[A-Za-z0-9])")
_ISSUE_REF_RE = re.compile(r"(?<![\w/&])(#|GH-)(?=\d)", re.IGNORECASE)
# A zero-width word joiner: it keeps the text as it reads and stops GitHub from linking it.
_JOINER = "⁠"


class _Feedback:
    """Each piece of feedback in a collection by its URL, with the item it is on."""

    def __init__(self, collection: Collection) -> None:
        self._by_url = {feedback.url: (item, feedback) for item in collection.items for feedback in item.feedback}

    def link(self, url: str) -> str:
        item, feedback = self._by_url[url]
        state = f" ({feedback.state.lower().replace('_', ' ')})" if feedback.state else ""
        return f"[{_ref(item)}]({url}): {feedback.kind}{state} by {feedback.author}, {feedback.created_at[:10]}"

    def items(self, urls: tuple[str, ...]) -> int:
        return len({self._by_url[url][0].url for url in urls})


def render_report(
    collection: Collection, reflection: Reflection, *, week: str, filed: dict[str, tuple[str, str]] | None = None,
) -> str:
    """The week's report: what came back in each workflow, what would avoid it, and what could not be read.

    ``filed`` says, by :func:`fingerprint`, what publishing did with a point and where.
    """
    feedback = _Feedback(collection)
    total = sum(len(item.feedback) for item in collection.items)
    lines = [
        f"What committers said and did about the bot's work from {collection.since} to {week}: {total} comments, "
        f"reviews and commits on {len(collection.items)} pull requests and issues, read back for what keeps coming "
        f"back ([how]({_DOC})).",
        "",
        "| Workflow | Items | Feedback | Points | Needs code | Needs decision | Lines proposed |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for workflow in WORKFLOWS:
        items = [item for item in collection.items if item.workflow == workflow]
        answers = Counter(point.answer for point in reflection.points if point.workflow == workflow)
        lines.append(
            f"| {workflow} | {len(items)} | {sum(len(item.feedback) for item in items)} | "
            f"{sum(answers.values())} | {answers[NEEDS_CODE]} | {answers[NEEDS_DECISION]} | {answers[PROPOSE]} |"
        )
    for workflow in WORKFLOWS:
        points = sorted(
            (point for point in reflection.points if point.workflow == workflow),
            key=lambda point: (point.answer not in FILED, -len(point.evidence), point.key),
        )
        if not points:
            continue
        lines += ["", f"## {workflow[0].upper()}{workflow[1:]}"]
        for point in points:
            lines += ["", f"### {_quiet(point.title)}", "",
                      _standing(point, feedback, (filed or {}).get(fingerprint(point)))]
            if point.summary:
                lines += ["", _quiet(point.summary)]
            if point.change:
                lines += ["", _avoid(point)]
            lines += ["", "<details><summary>The feedback behind it</summary>", ""]
            lines += [f"- {feedback.link(url)}" for url in point.evidence]
            lines += [f"- against: {feedback.link(url)}" for url in point.against]
            lines += ["", "</details>"]
    lines += _unread(collection, reflection)
    return "\n".join(lines) + "\n"


def _standing(point: Point, feedback: _Feedback, filed: tuple[str, str] | None) -> str:
    """How a point stands: its answer, what is behind it, and what publishing did with it."""
    behind = f"{len(point.evidence)} piece(s) of feedback on {feedback.items(point.evidence)} item(s)"
    if point.against:
        behind += f", {len(point.against)} against"
    standing = f"**{point.answer}**, from {behind}"
    if filed:
        action, url = filed
        standing += {
            "created": f"; filed as {url}",
            "updated": f"; new feedback added to {url}",
            "unchanged": f"; already in {url}, with nothing new",
            "skipped-duplicate": f"; already in {url}",
            "closed": f"; closed earlier in {url}, and not filed again",
            "waiting": "; waits for a later week: this week's new issues are filed",
        }.get(action, f"; {action}")
    return standing + "."


def _unread(collection: Collection, reflection: Reflection) -> list[str]:
    """What the week could not read or place, so that its silence is not taken for none."""
    lines: list[str] = []
    unread = [item for item in collection.items if item.unread]
    # A workflow with feedback the reflection stopped before, out of time.
    stopped = [
        workflow for workflow in WORKFLOWS
        if workflow not in reflection.reached
        and any(item.feedback for item in collection.items if item.workflow == workflow)
    ]
    if reflection.failed or reflection.unaccounted or unread or stopped:
        lines += ["", "## Not read", ""]
        lines += [f"- The reflection stopped before the {workflow}." for workflow in stopped]
        lines += [f"- The reflection failed for {failure}." for failure in reflection.failed]
        if reflection.unaccounted:
            lines.append(f"- {len(reflection.unaccounted)} piece(s) of feedback were not placed in a point.")
        lines += [f"- {item.url}: {item.unread}" for item in unread]
    others = sum(item.others for item in collection.items)
    lines += [
        "",
        f"{len(reflection.no_point)} piece(s) of feedback asked nothing of the bot, such as approvals. "
        f"{others} comment(s) from people who are not committers were counted and not read. "
        f"{collection.left_out} item(s) of workflows this does not cover were left out.",
    ]
    return lines


def publish(
    gh: Any, agent_repo: str, collection: Collection, reflection: Reflection, *, week: str, run_id: str,
    max_new: int, filed: dict[str, tuple[str, str]] | None = None,
) -> dict[str, tuple[str, str]]:
    """File the week's report, and the points that need code or a decision, at most ``max_new`` of them new.

    A point filed before is not counted against the limit: that it came
    back is what the limit is there to let through. What was done with each
    point, by :func:`fingerprint`, and with the report under "", goes into
    ``filed`` as it is done, so a failure part way leaves it saying what was
    filed; it is returned.
    """
    publisher = IssueDedupPublisher(gh, marker_namespace=POINT_MARKER_NAMESPACE)
    feedback = _Feedback(collection)
    earlier: dict[str, FiledPoint] = {f"{slug(point.workflow)}:{point.key}": point for point in collection.filed}
    filed = {} if filed is None else filed
    created = 0
    for point in sorted(
        (point for point in reflection.points if point.answer in FILED),
        key=lambda point: (-feedback.items(point.evidence), -len(point.evidence), point.key),
    ):
        name = fingerprint(point)
        before = earlier.get(name)
        if before is not None and not before.open:
            filed[name] = ("closed", before.url)
            continue
        if before is not None:
            fresh = [url for url in point.evidence + point.against if url not in before.cited]
            if not fresh:
                filed[name] = ("unchanged", before.url)
                continue
            filed[name] = publisher.upsert(
                agent_repo,
                fingerprint=name,
                # The body is for an issue closed since the week was collected: then the point is filed anew.
                render=lambda marker, _count: IssueContent(
                    title=before.title, body=_point_body(point, feedback, marker),
                    comment=_again(point, fresh, feedback, week),
                ),
                idempotency_key=run_id,
            )
            continue
        if created >= max_new:
            filed[name] = ("waiting", "")
            continue
        filed[name] = publisher.upsert(
            agent_repo,
            fingerprint=name,
            render=lambda marker, _count: IssueContent(
                # The comment is for an issue filed since the week was collected: then the point is added to it.
                title=_quiet(point.title), body=_point_body(point, feedback, marker),
                comment=_again(point, list(point.evidence + point.against), feedback, week),
            ),
            idempotency_key=run_id,
        )
        # Counted whether this attempt filed it or an earlier attempt of the same run did.
        created += 1
    report = render_report(collection, reflection, week=week, filed=filed)
    filed[""] = publisher.upsert(
        agent_repo,
        fingerprint=f"report:{week}",
        render=lambda marker, _count: IssueContent(
            title=f"Learning from review: the week of {week}",
            body=_capped(report, marker), comment=_capped(report, ""),
        ),
        idempotency_key=run_id,
    )
    return filed


def fingerprint(point: Point) -> str:
    """What names a point in its issue's marker, from one week to the next: its workflow and its key."""
    return f"{slug(point.workflow)}:{point.key}"


def _point_body(point: Point, feedback: _Feedback, marker: str) -> str:
    lines = [_quiet(point.summary or point.title), ""]
    if point.change:
        lines += [_avoid(point), ""]
    lines += [_WHAT_IT_NEEDS[point.answer], "", f"The feedback behind it, from the {point.workflow}:", ""]
    lines += [f"- {feedback.link(url)}" for url in point.evidence]
    if point.against:
        lines += ["", "Against it:", ""] + [f"- {feedback.link(url)}" for url in point.against]
    lines += ["", f"Filed by the weekly review of committers' feedback ([how]({_DOC}))."]
    return _capped("\n".join(lines), marker)


def _again(point: Point, fresh: list[str], feedback: _Feedback, week: str) -> str:
    lines = [f"This came up again in the week of {week}:", ""]
    lines += [f"- {feedback.link(url)}" for url in fresh if url in point.evidence]
    lines += [f"- against: {feedback.link(url)}" for url in fresh if url in point.against]
    return _capped("\n".join(lines), "")


def _avoid(point: Point) -> str:
    return f"What would avoid it: {_quiet(point.change)}" + (f" (`{_quiet(point.where)}`)" if point.where else "")


def _quiet(text: str) -> str:
    """The session's ``text``, kept from mentioning anyone or linking a number to an issue here."""
    return _ISSUE_REF_RE.sub(rf"\1{_JOINER}", _MENTION_RE.sub(f"@{_JOINER}", text))


def _capped(text: str, marker: str) -> str:
    """``text`` with ``marker`` after it, cut to what GitHub takes in an issue body or comment."""
    if len(text) > _MAX_BODY_CHARS:
        text = text[:_MAX_BODY_CHARS].rsplit("\n", 1)[0] + "\n\nThe rest is in the run's summary."
    return f"{text}\n\n{marker}" if marker else text


def _ref(item: Item) -> str:
    """An item as people write it in this organization: ``valkey#4717``, ``valkey-search#1190``."""
    return f"{item.repo.split('/', 1)[1]}#{item.number}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", type=Path, required=True)
    parser.add_argument("--reflection", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="file the report and the points as issues")
    parser.add_argument("--out", type=Path, required=True, help="where to write what was filed, as JSON")
    args = parser.parse_args(argv)
    configure_logging()
    collection = load(args.collection, Collection)
    reflection = load(args.reflection, Reflection)
    week = collection.collected_at[:10]
    filed: dict[str, tuple[str, str]] = {}
    try:
        if args.publish:
            publish(
                Github(auth=Auth.Token(os.environ["AGENT_TOKEN"])), os.environ["GITHUB_REPOSITORY"], collection,
                reflection, week=week, run_id=os.environ.get("GITHUB_RUN_ID", ""),
                max_new=number_from_env(MAX_NEW_ISSUES_ENV, MAX_NEW_ISSUES), filed=filed,
            )
    finally:
        # The report is kept in the run whatever filing it did, or failed to do.
        report = render_report(collection, reflection, week=week, filed=filed)
        summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(report)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps({key or "report": list(value) for key, value in filed.items()}, indent=2) + "\n",
            encoding="utf-8",
        )
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
