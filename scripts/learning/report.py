"""Write the week's report of what committers keep saying, and propose or file what needs someone.

The report (docs/learning.md) goes to the run's summary, and nowhere else:
what it says of each point, the review's pull request or the point's issue
says too. With ``--publish``, the changes the fix step made
(:mod:`scripts.learning.fix`) go to the review's one draft pull request, a
commit for each point: on top of the open one, or on a new one from the
commit the changes were made on once a maintainer merged or closed the
last. Its body lists every point in it, one section each; a point that needs
code and got no change, or that needs a decision, gets an issue of its own,
at most five new ones a run unless the ``AGENT_FIX_MAX_PER_DAY`` repository
variable says otherwise. A
point is found again by the key in its marker
(:data:`scripts.learning.collect.POINT_MARKER_NAMESPACE`), on its issue or
its section. When it comes back, its open issue gets a comment with the
feedback it does not cite yet, the open pull request one comment for the
week's points, and none when there is nothing new; a point whose issue or
pull request was closed is not filed again, since a maintainer closed it.

The report notifies nobody: people are named without an ``@``, and what the
sessions wrote is kept from mentioning anyone, linking anywhere, or linking a
number to this repository's issues.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import tempfile
import textwrap
from collections import Counter
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from github import Auth, Github

from scripts.agent_fix.policy import MAX_PER_DAY, MAX_PER_DAY_ENV, number_from_env
from scripts.agent_fix.push import fit_subject
from scripts.agent_fix.state import load
from scripts.ai.claude_code import assisted_by
from scripts.common.git_auth import GitAuth, github_https_url
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN, SIGN_BEFORE_MERGE
from scripts.common.issue_dedup import IssueContent, IssueDedupPublisher
from scripts.common.logging_utils import configure_logging
from scripts.common.proc import git_output, git_paths, run_git
from scripts.common.text_utils import defused
from scripts.learning.collect import POINT_MARKER_NAMESPACE, PULL_MARKER, filed_points
from scripts.learning.models import (
    FILED,
    FIXED,
    LEARNING_BRANCH,
    NEEDS_CODE,
    NEEDS_DECISION,
    PROPOSE,
    WORKFLOWS,
    Attempt,
    Collection,
    FiledPoint,
    Fixes,
    Item,
    LearningPull,
    Point,
    Reflection,
    misplaced,
    slug,
)

logger = logging.getLogger(__name__)

_DOC = "https://github.com/valkey-io/valkey-ci-agent/blob/main/docs/learning.md"
# The review's pull request: its title, what its body opens with, and the trailer that names a commit's point.
PULL_TITLE = "Learning from review: the changes committers' feedback asks for"
POINT_TRAILER = "Learning-Point"
_PULL_INTRO = (
    f"The changes the weekly review of committers' feedback proposes ([how]({_DOC})), one commit for each point "
    "below, each checked by a test that fails without it and reviewed by a second Claude session. Merge what "
    "holds and close the rest: next week's changes come on top while this is open, and go to a new pull request "
    "once it is merged or closed. The changes were not tried on the cases the feedback comes from."
    f"\n\n{SIGN_BEFORE_MERGE}"
)
_WHAT_IT_NEEDS = {
    NEEDS_CODE: "This needs a change to the bot's code: no line in its instructions would make it hold every time.",
    NEEDS_DECISION: "This needs a decision from the maintainers: it is a matter of project policy, or committers "
                    "have asked for opposite things.",
}
# GitHub refuses an issue body or comment over 65,536 characters.
_MAX_BODY_CHARS = 60_000
# A #number or GH-number, which would link to this repository's issue.
_ISSUE_REF_RE = re.compile(r"(?<![\w/&])(#|GH-)(?=\d)", re.IGNORECASE)
# A zero-width word joiner: it keeps the text as it reads and stops GitHub from linking it.
_JOINER = "⁠"
# A session that set aside more than this share of the feedback it was shown as asking nothing of the bot is
# flagged: that is what one that read none of it would answer.
_MOSTLY_NOTHING = 0.8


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

    def created(self, url: str) -> str:
        return self._by_url[url][1].created_at


def ranked(points: Sequence[Point], collection: Collection) -> list[Point]:
    """``points``, the best supported first: by the items behind them, then by the feedback."""
    feedback = _Feedback(collection)
    return sorted(points, key=lambda point: (-feedback.items(point.evidence), -len(point.evidence), point.key))


def new_feedback(point: Point, filed: FiledPoint, collection: Collection) -> list[str]:
    """The feedback behind ``point``, for it or against it, that its issue or pull request does not cite yet.

    Only feedback from after the point was filed: the reflection groups the
    week's feedback anew each week, so a point can come back with older
    feedback the week it was filed had placed elsewhere, which is not news.
    """
    feedback = _Feedback(collection)
    return [url for url in point.evidence + point.against
            if url not in filed.cited and feedback.created(url) > filed.filed_at]


def fingerprint(point: Point | FiledPoint | Attempt) -> str:
    """What names a point in its marker, from one week to the next: its workflow and its key."""
    return f"{slug(point.workflow)}:{point.key}"


def render_report(
    collection: Collection, reflection: Reflection, *, week: str, filed: dict[str, tuple[str, str]] | None = None,
    fixes: Fixes | None = None, fix_result: str = "",
) -> str:
    """The week's report: what came back in each workflow, what would avoid it, and what could not be read.

    Before the points, it counts how the bot's pull requests ended
    (:func:`_outcomes`).

    ``filed`` says, by :func:`fingerprint`, what publishing did with a point
    and where; ``fixes``, what the fix step made of it, and ``fix_result``
    how its job ended, as Actions names it: anything but "success" says why
    points that asked for a change may have no attempt.
    """
    feedback = _Feedback(collection)
    attempts = {fingerprint(attempt): attempt for attempt in (fixes or Fixes()).attempts}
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
    lines += _outcomes(collection)
    for workflow in WORKFLOWS:
        points = sorted(
            (point for point in reflection.points if point.workflow == workflow),
            key=lambda point: (point.answer not in FILED, -len(point.evidence), point.key),
        )
        if not points:
            continue
        lines += ["", f"## {workflow[0].upper()}{workflow[1:]}"]
        for point in points:
            name = fingerprint(point)
            lines += ["", f"### {_quiet(point.title)}", "",
                      _standing(point, feedback, (filed or {}).get(name), attempts.get(name))]
            if point.summary:
                lines += ["", _quiet(point.summary)]
            if point.change:
                lines += ["", _avoid(point)]
            lines += ["", "<details><summary>The feedback behind it</summary>", ""]
            lines += [f"- {feedback.link(url)}" for url in point.evidence]
            lines += [f"- against: {feedback.link(url)}" for url in point.against]
            lines += ["", "</details>"]
    lines += _unread(collection, reflection, fix_result)
    return "\n".join(lines) + "\n"


def _outcomes(collection: Collection) -> list[str]:
    """How the pull requests the bot opened ended: a table for each workflow, a row for each week they were opened in.

    One merged as submitted had no commit, review comment or request for
    changes from a committer; where not all of what committers did could be
    read, that is not known, and it is counted apart. Only those opened in
    the collection's window are counted: of the older ones the collection
    holds only those that changed since, so their weeks would come up short.
    """
    lines: list[str] = []
    for workflow in WORKFLOWS:
        pulls = [
            item for item in collection.items
            if item.workflow == workflow and item.is_pull_request and item.opened_by_bot
            and item.created_at >= collection.since
        ]
        if not pulls:
            continue
        weeks: dict[str, Counter[str]] = {}
        total: Counter[str] = Counter()
        for item in pulls:
            opened = date.fromisoformat(item.created_at[:10])
            monday = (opened - timedelta(days=opened.weekday())).isoformat()
            ended = item.outcome
            if ended == "merged":
                changed = any(
                    feedback.kind in ("commit", "review comment") or feedback.state == "CHANGES_REQUESTED"
                    for feedback in item.feedback
                )
                ended = (
                    "merged after changes" if changed else "merged, not all read" if item.unread
                    else "merged as submitted"
                )
            for counts in (weeks.setdefault(monday, Counter()), total):
                counts["opened"] += 1
                counts["unfinished"] += bool(item.unfinished)
                counts[ended] += 1
                counts["review comments"] += sum(feedback.kind == "review comment" for feedback in item.feedback)
        lines += [
            "", f"### {workflow[0].upper()}{workflow[1:]}", "",
            "| Week of | Opened | Of those, as an unfinished draft | Merged as submitted | Merged after changes | "
            "Merged, not all read | Closed unmerged | Still open | Review comments |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        lines += [
            f"| {week} | {counts['opened']} | {counts['unfinished']} | {counts['merged as submitted']} | "
            f"{counts['merged after changes']} | "
            f"{counts['merged, not all read']} | {counts['closed']} | {counts['open']} | {counts['review comments']} |"
            for week, counts in [*sorted(weeks.items(), reverse=True), ("Total", total)]
        ]
    if not lines:
        return lines
    return [
        "", "## How the bot's pull requests ended", "",
        f"The pull requests the bot opened since {collection.since} and the review comments committers left on them, "
        "by the week each was opened in, a week named by its Monday: merged as submitted means merged with no commit, "
        "review comment or request for changes from a committer, merged, not all read means one of those may be in "
        "what could not be read (under Not read), and a pull request still open may yet merge. An unfinished draft "
        "is one whose fix passed its tests and not its last round: its description says first that it is not proven, "
        "or not approved by the bot's reviewer.",
    ] + lines


def _standing(point: Point, feedback: _Feedback, filed: tuple[str, str] | None, tried: Attempt | None) -> str:
    """How a point stands: its answer, what is behind it, what the fix step made of it, and what publishing did."""
    # The items are counted over the feedback for and against, as the reflection counts them to let a point through.
    behind = f"{len(point.evidence)} piece(s) of feedback"
    if point.against:
        behind += f" and {len(point.against)} against"
    behind += f" on {feedback.items(point.evidence + point.against)} item(s)"
    if point.rule:
        behind += f", stated as a rule in {feedback.link(point.rule)}"
    standing = f"**{point.answer}**, from {behind}"
    action, url = filed or ("", "")
    if tried is not None and tried.patch:
        standing += "; a change for it passed its checks and review"
    elif tried is not None and tried.refused:
        # The first paragraph says what was wrong; a check's output follows it.
        why = _quiet(" ".join(tried.refused.split("\n\n", 1)[0].split()))[:300]
        if action == "already in":
            standing += (f"; already in the open pull request's commit {url}; tried again on its head for the new "
                         f"feedback, {why}")
        else:
            standing += f"; no change was made for it: {why}"
    elif tried is not None:
        standing += "; the attempt at a change for it failed, and is made again next week"
    if filed:
        made_on = f", made on {tried.base}," if tried is not None and tried.base else ""
        standing += {
            "opened": f"; proposed in {url}",
            "pushed": f"; added to {url} as a new commit",
            "not pushed": "; the change could not be pushed (the run's log says why), and is made again next week",
            "not pushed: conflicts": f"; the change{made_on} no longer applies to {url or 'the branch'}, and is made "
                                     "again next week on its new head",
            "created": f"; filed as {url}",
            "updated": f"; new feedback added to {url}",
            "already in": "; the new feedback is said on it",
            "unchanged": f"; already in {url}, with nothing new",
            "skipped-duplicate": f"; already in {url}",
            "closed": f"; closed earlier in {url}, and not filed again",
            "waiting": "; waits for the fix step to try it, next week",
            "later": "; waits for a later week: this week's new issues are filed",
        }.get(action, f"; {action}")
    return standing + "."


def _unread(collection: Collection, reflection: Reflection, fix_result: str = "") -> list[str]:
    """What the week could not read, place or try, so that its silence is not taken for none."""
    lines: list[str] = []
    unread = [item for item in collection.items if item.unread]
    fix_step = fix_result and fix_result != "success"
    # A workflow with feedback the reflection stopped before, out of time.
    stopped = [
        workflow for workflow in WORKFLOWS
        if workflow not in reflection.reached
        and any(item.feedback for item in collection.items if item.workflow == workflow)
    ]
    # A workflow whose session made nothing, or nearly nothing, of what it was shown.
    workflow_of = {feedback.url: item.workflow for item in collection.items for feedback in item.feedback}
    nothing = Counter(workflow_of.get(url, "") for url in reflection.no_point)
    set_aside = [
        (workflow, shown, nothing[workflow]) for workflow, shown in reflection.shown.items()
        if shown and nothing[workflow] > _MOSTLY_NOTHING * shown
    ]
    if reflection.failed or reflection.unaccounted or unread or stopped or fix_step or set_aside:
        lines += ["", "## Not read", ""]
        if fix_step:
            lines.append(f"- The fix step ended in {fix_result}: a point it did not reach waits for next week.")
        lines += [f"- The reflection stopped before the {workflow}." for workflow in stopped]
        lines += [f"- The reflection failed for {failure}." for failure in reflection.failed]
        if reflection.unaccounted:
            lines.append(f"- {len(reflection.unaccounted)} piece(s) of feedback were not placed in a point.")
        lines += [f"- {item.url}: {item.unread}" for item in unread]
        lines += [
            f"- The reflection set aside {nothing} of the {shown} piece(s) of feedback on the {workflow} as asking "
            "nothing of the bot: read its answer before taking its word for it."
            for workflow, shown, nothing in set_aside
        ]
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
    earlier: Sequence[FiledPoint], pull: LearningPull | None = None, fixes: Fixes | None = None, token: str = "",
    filed: dict[str, tuple[str, str]] | None = None, max_new: int = MAX_PER_DAY,
) -> dict[str, tuple[str, str]]:
    """Propose the week's changes, and file the points that need code or a decision.

    ``earlier`` are the points filed before, as they stand now, and ``pull``
    the review's pull request, when one was ever opened. The changes the fix
    step made are pushed with ``token`` to the pull request while it is
    open, else to a new one, one commit each. A point with no change to
    propose is filed as an issue when it needs code or a decision, at most
    ``max_new`` new ones, the best supported first; a point filed before is
    not counted, and the rest wait for a later week. What was
    done with each point, by :func:`fingerprint`, goes into ``filed`` as it
    is done, so a failure part way leaves it saying what was filed; it is
    returned.
    """
    # Only an issue the bot opened is one of its points, as ``collect.filed_points`` reads them.
    publisher = IssueDedupPublisher(gh, marker_namespace=POINT_MARKER_NAMESPACE, creator=f"{APP_LOGIN}[bot]")
    feedback = _Feedback(collection)
    previous = {fingerprint(point): point for point in earlier}
    attempts = {fingerprint(attempt): attempt for attempt in (fixes or Fixes()).attempts}
    filed = {} if filed is None else filed
    ready: dict[str, tuple[Point, Attempt]] = {}
    news: dict[str, tuple[Point, list[str]]] = {}
    created = 0
    for point in ranked([point for point in reflection.points if point.answer in FILED + FIXED], collection):
        name = fingerprint(point)
        before, tried = previous.get(name), attempts.get(name)
        if before is not None and not before.open:
            filed[name] = ("closed", before.url)
            continue
        # Nothing is published for a point whose attempt broke: it is tried again next week, as it stands.
        if tried is not None and tried.failed:
            continue
        # A point the fix step would have tried and did not, because it failed before it or never ran, waits:
        # filed as an issue now, it would never be tried.
        if tried is None and point.answer in FIXED and (
                before is None or (before.head and new_feedback(point, before, collection))):
            filed[name] = ("waiting", "")
            continue
        if tried is not None and tried.patch:
            ready[name] = (point, tried)
            if before is not None:
                news[name] = (point, new_feedback(point, before, collection))
            continue
        if before is not None:
            fresh = new_feedback(point, before, collection)
            if not fresh:
                filed[name] = ("unchanged", before.url)
            elif before.pull_request:
                # Said on the pull request with the week's changes, below. One the fix step tried again, on the
                # pull request's head that has the commit for it, and left as it was is no failure: the commit
                # stands, and the report names it.
                news[name] = (point, fresh)
                if tried is not None and tried.refused and before.commit:
                    filed[name] = ("already in", f"{before.url}/commits/{before.commit}")
                else:
                    filed[name] = ("updated", before.url)
            else:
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
        if point.answer not in FILED:
            continue
        if created >= max_new:
            filed[name] = ("later", "")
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
    if ready or news:
        # The changes go on the branch in the order they were made: each was made on top of the ones before it.
        changes = [ready[name] for name in attempts if name in ready]
        filed.update(_propose(gh, agent_repo, pull, changes, news, feedback, token=token, week=week))
    return filed


def _propose(
    gh: Any, agent_repo: str, pull: LearningPull | None, changes: Sequence[tuple[Point, Attempt]],
    news: dict[str, tuple[Point, list[str]]], feedback: _Feedback, *, token: str, week: str,
) -> dict[str, tuple[str, str]]:
    """Push the week's ``changes`` to the review's pull request, or open it, and say on it what the week brought.

    An open pull request gets a commit for each change on top of its head, a
    section for each point not in its body yet, and one comment for the week:
    the points added, those changed again, and those that came back with
    feedback it does not cite yet (``news``, by :func:`fingerprint`). When
    none is open, the changes go on a new branch from the commit they were
    made on and a new draft pull request is opened from it, against the
    default branch.
    """
    filed: dict[str, tuple[str, str]] = {}
    repo = retry_github_call(lambda: gh.get_repo(agent_repo), retries=2, description=f"get {agent_repo}")
    is_open = pull is not None and pull.open
    committed: dict[str, str] = {}
    head = ""
    if changes:
        try:
            committed, head = _push(agent_repo, [tried for _, tried in changes], token, onto=is_open)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("Could not push the week's changes to %s: %s", LEARNING_BRANCH, exc)
            filed = {fingerprint(point): ("not pushed", "") for point, _ in changes}
    for point, _ in changes:
        if fingerprint(point) not in committed and fingerprint(point) not in filed:
            # It no longer applies on ``head``: someone changed what it changes since it was made, or a change
            # before it this week was left out. It is made again next week, on the new head. The report names
            # both commits, so that a change left out is not taken for one never made.
            where = f"{pull.url} at {head}" if is_open and pull else f"{LEARNING_BRANCH} at {head}"
            filed[fingerprint(point)] = ("not pushed: conflicts", where)
    added = [(point, tried, committed[fingerprint(point)]) for point, tried in changes if fingerprint(point) in committed]
    if not is_open or pull is None:
        if not added:
            return filed
        body = _pull_body("", [_section(point, tried, commit, feedback, week) for point, tried, commit in added])
        opened = retry_github_call(
            lambda: repo.create_pull(
                title=PULL_TITLE, body=body, head=LEARNING_BRANCH, base=repo.default_branch, draft=True,
            ),
            retries=2, description=f"open a pull request from {LEARNING_BRANCH}",
        )
        filed.update({fingerprint(point): ("opened", str(opened.html_url)) for point, _, _ in added})
        return filed
    issue = retry_github_call(lambda: repo.get_issue(pull.number), retries=2, description=f"get #{pull.number}")
    body = str(issue.body or "")
    new_sections, lines = [], [f"The week of {week}:"]
    for point, tried, commit in added:
        name = fingerprint(point)
        if f"<!-- {POINT_MARKER_NAMESPACE}:{name} -->" in body:
            filed[name] = ("pushed", pull.url)
            lines += ["", _heading(point), ""]
            if name in news and news[name][1]:
                lines += [_again(point, news[name][1], feedback, week), ""]
            lines.append(f"A new commit, {commit}, changes it for that: {_quiet(tried.summary)}")
        else:
            filed[name] = ("opened", pull.url)
            new_sections.append(_section(point, tried, commit, feedback, week))
            lines += ["", _heading(point), "", f"Added by commit {commit}: {_quiet(tried.summary)}", ""]
            lines += _cited(point, feedback)
    for name, (point, fresh) in news.items():
        if fresh and name not in committed:
            lines += ["", _heading(point), "", _again(point, fresh, feedback, week)]
    if new_sections:
        retry_github_call(lambda: issue.edit(body=_pull_body(body, new_sections)), retries=2,
                          description=f"edit the body of #{pull.number}")
    if len(lines) > 1:
        retry_github_call(lambda: issue.create_comment(_capped("\n".join(lines), "")), retries=2,
                          description=f"comment on #{pull.number}")
    return filed


def _push(agent_repo: str, changes: Sequence[Attempt], token: str, *, onto: bool) -> tuple[dict[str, str], str]:
    """Commit each of ``changes`` on :data:`LEARNING_BRANCH` of ``agent_repo``, in order, and push.

    The commits by point, and the commit the changes were applied to. With
    ``onto``, the commits go on top of the branch as it is, and the push is
    plain: when someone pushed to it meanwhile, the branch is fetched again
    and the changes made again on its new head, once. Without, the branch is
    made anew from the commit the changes were made on, replacing what it
    held: no pull request is open from it, so that is an earlier run's,
    merged or closed. A change that no longer applies is left out, and so is
    one that holds anything :func:`~scripts.learning.models.misplaced` names,
    whatever the fix step let through.
    """
    with tempfile.TemporaryDirectory(prefix="learning-push-") as work, GitAuth(token) as auth:
        env = auth.env()
        repo_dir = str(Path(work) / "repo")
        run_git(None, "clone", "--quiet", "--no-checkout", github_https_url(agent_repo), repo_dir, env=env)
        retried = False
        while True:
            lease = ""
            if onto:
                run_git(repo_dir, "fetch", "--quiet", "origin", f"refs/heads/{LEARNING_BRANCH}", env=env)
                run_git(repo_dir, "checkout", "--quiet", "--detach", "FETCH_HEAD")
            else:
                found = run_git(repo_dir, "ls-remote", "origin", f"refs/heads/{LEARNING_BRANCH}", env=env).stdout
                lease = found.split()[0] if found.strip() else ""
                # The commit the changes were made and checked on, not the default branch's head by now: the pull
                # request then carries what the checks ran on, and no change is lost to a commit since.
                run_git(repo_dir, "fetch", "--quiet", "origin", changes[0].base, env=env)
                run_git(repo_dir, "checkout", "--quiet", "--detach", "FETCH_HEAD")
            head = git_output(repo_dir, "rev-parse", "HEAD").strip()
            committed: dict[str, str] = {}
            for tried in changes:
                try:
                    run_git(repo_dir, "apply", "--index", "--whitespace=nowarn", "-", input=tried.patch)
                except subprocess.CalledProcessError as exc:
                    logger.warning("The change for %s no longer applies: %s", fingerprint(tried), exc)
                    continue
                staged = git_paths(repo_dir, "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD")
                deleted = git_paths(repo_dir, "diff", "--cached", "--no-renames", "--diff-filter=D", "--name-only",
                                    "-z", "HEAD")
                wrong_place = misplaced(staged, deleted)
                if wrong_place:
                    logger.warning("The change for %s is not pushed: %s", fingerprint(tried), wrong_place)
                    run_git(repo_dir, "reset", "--quiet", "--hard", "HEAD")
                    continue
                run_git(repo_dir, "commit", "--quiet", "-m", _commit_message(tried), "--trailer", assisted_by())
                committed[fingerprint(tried)] = git_output(repo_dir, "rev-parse", "HEAD").strip()
            if not committed:
                return committed, head
            force = [] if onto else [f"--force-with-lease=refs/heads/{LEARNING_BRANCH}:{lease}"]
            try:
                run_git(repo_dir, "push", "--quiet", *force, "origin", f"HEAD:refs/heads/{LEARNING_BRANCH}", env=env)
                return committed, head
            except subprocess.CalledProcessError:
                if retried:
                    raise
                retried = True
                logger.info("The push to %s was refused, someone pushed meanwhile: once more on its new head",
                            LEARNING_BRANCH)


def _commit_message(tried: Attempt) -> str:
    """The commit's subject and body, with the trailer that names its point."""
    subject = fit_subject(_quiet(tried.title))
    body = textwrap.fill(_quiet(tried.summary), width=72, break_long_words=False, break_on_hyphens=False)
    return "\n\n".join(part for part in (subject, body, f"{POINT_TRAILER}: {fingerprint(tried)}") if part) + "\n"


def _comment(gh: Any, agent_repo: str, filed: FiledPoint, body: str) -> None:
    repo = retry_github_call(lambda: gh.get_repo(agent_repo), retries=2, description=f"get {agent_repo}")
    issue = retry_github_call(lambda: repo.get_issue(filed.number), retries=2, description=f"get #{filed.number}")
    retry_github_call(lambda: issue.create_comment(_capped(body, "")), retries=2,
                      description=f"comment on #{filed.number}")


def _point_body(point: Point, feedback: _Feedback, marker: str) -> str:
    lines = [_quiet(point.summary or point.title), ""]
    if point.change:
        lines += [_avoid(point), ""]
    lines += [_WHAT_IT_NEEDS[point.answer], "", f"The feedback behind it, from the {point.workflow}:", ""]
    lines += _cited(point, feedback)
    lines += ["", f"Filed by the weekly review of committers' feedback ([how]({_DOC}))."]
    return _capped("\n".join(lines), marker)


def _pull_body(body: str, sections: Sequence[str]) -> str:
    """The pull request's ``body``, or a new one, with ``sections`` added before the marker that ends it."""
    head = body.split(PULL_MARKER, 1)[0].rstrip() if body else _PULL_INTRO
    return _capped("\n\n".join([head, *sections]), PULL_MARKER)


def _section(point: Point, tried: Attempt, commit: str, feedback: _Feedback, week: str) -> str:
    """A point's section of the pull request's body: headed by its title, marked, and saying the week it was added."""
    tests = ", ".join(f"`{path}`" for path in tried.tests)
    lines = [
        _heading(point),
        f"<!-- {POINT_MARKER_NAMESPACE}:{fingerprint(point)} -->",
        f"Added in the week of {week} by commit {commit}, for the {point.workflow}: {_quiet(tried.summary)}", "",
        f"Committers keep making this point: {_quiet(point.summary or point.title)}", "",
        (f"{tests} fail without the change to `scripts/` and pass with it, " if tests else "")
        + f"ruff and mypy pass, and a second Claude session reviewed the change: {_quiet(tried.review)}", "",
        "The feedback behind it:", "",
        *_cited(point, feedback),
    ]
    return "\n".join(lines)


def _heading(point: Point) -> str:
    return f"### {' '.join(_quiet(point.title).split())}"


def _cited(point: Point, feedback: _Feedback) -> list[str]:
    lines = [f"- {feedback.link(url)}" for url in point.evidence]
    if point.against:
        lines += ["", "Against it:", ""] + [f"- {feedback.link(url)}" for url in point.against]
    return lines


def _again(point: Point, fresh: list[str], feedback: _Feedback, week: str) -> str:
    lines = [f"This came up again in the week of {week}:", ""]
    lines += [f"- {feedback.link(url)}" for url in fresh if url in point.evidence]
    lines += [f"- against: {feedback.link(url)}" for url in fresh if url in point.against]
    return _capped("\n".join(lines), "")


def _avoid(point: Point) -> str:
    return f"What would avoid it: {_quiet(point.change)}" + (f" (`{_quiet(point.where)}`)" if point.where else "")


def _quiet(text: str) -> str:
    """What a session wrote, kept from mentioning anyone, linking anywhere, or linking a number to an issue here."""
    return _ISSUE_REF_RE.sub(rf"\1{_JOINER}", defused(text))


def _capped(text: str, marker: str) -> str:
    """``text`` with ``marker`` after it, cut to what GitHub takes in an issue body or comment."""
    if len(text) > _MAX_BODY_CHARS:
        text = text[:_MAX_BODY_CHARS].rsplit("\n", 1)[0] + "\n\nThe rest is in the run's summary."
    return f"{text}\n\n{marker}" if marker else text


def _ref(item: Item) -> str:
    """An item as people write it in this organization: ``valkey#4717``, ``valkey-search#1190``."""
    return f"{item.repo.split('/', 1)[1]}#{item.number}"


def unreflected(collection: Collection) -> Reflection:
    """The reflection of a week whose reflect step saved nothing: no points, and every workflow failed."""
    return Reflection(
        since=collection.since, collected_at=collection.collected_at, points=(),
        failed=("every workflow: the reflection saved no answer",),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", type=Path, required=True)
    parser.add_argument("--reflection", type=Path, required=True, help="the week's reflection, as JSON; a missing "
                        "file is a reflection that saved nothing")
    parser.add_argument("--fixes", type=Path, help="the fix step's changes, as JSON; none when the file is missing")
    parser.add_argument("--fix-result", default="", help="how the fix step's job ended, as Actions names it")
    parser.add_argument("--publish", action="store_true", help="propose the changes and file the points")
    parser.add_argument("--out", type=Path, required=True, help="where to write what was filed, as JSON")
    args = parser.parse_args(argv)
    configure_logging()
    collection = load(args.collection, Collection)
    reflection = load(args.reflection, Reflection) if args.reflection.exists() else unreflected(collection)
    fixes = load(args.fixes, Fixes) if args.fixes and args.fixes.exists() else Fixes()
    week = collection.collected_at[:10]
    filed: dict[str, tuple[str, str]] = {}
    try:
        if args.publish:
            token, agent_repo = os.environ["AGENT_TOKEN"], os.environ["GITHUB_REPOSITORY"]
            gh = Github(auth=Auth.Token(token))
            # Read again now: a run started again must not propose or file what its first run did.
            earlier, pull = filed_points(gh, agent_repo)
            publish(
                gh, agent_repo, collection, reflection, week=week, run_id=os.environ.get("GITHUB_RUN_ID", ""),
                earlier=earlier, pull=pull, fixes=fixes, token=token, filed=filed,
                max_new=number_from_env(MAX_PER_DAY_ENV, MAX_PER_DAY),
            )
    finally:
        # The report is kept in the run whatever filing it did, or failed to do.
        report = render_report(collection, reflection, week=week, filed=filed, fixes=fixes, fix_result=args.fix_result)
        summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(report)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps({key: list(value) for key, value in filed.items()}, indent=2) + "\n",
            encoding="utf-8",
        )
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
