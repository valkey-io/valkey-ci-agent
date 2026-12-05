"""Write the week's report of what committers keep saying, and propose or file what needs someone.

The report (docs/learning.md) always goes to the run's summary. With
``--publish`` it also becomes an issue in this repository, one a week. A
change the fix step made for a point (:mod:`scripts.learning.fix`) is pushed
to the point's own branch and proposed as a draft pull request; a point that
needs code and got no change, or that needs a decision, gets an issue of its
own. A point is found again by the key in its marker
(:data:`scripts.learning.collect.POINT_MARKER_NAMESPACE`). When it comes
back, an open issue or pull request gets a comment with the feedback it does
not cite yet, and none when there is none, and an open pull request gets the
new change as a commit on top; a closed one is not filed again, since a
maintainer closed it. At most ``max_new`` new issues are filed a week, the
best supported first; the rest wait in the report for the weeks after.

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
from pathlib import Path
from typing import Any

from github import Auth, Github, GithubException

from scripts.agent_fix.policy import number_from_env
from scripts.agent_fix.push import fit_subject
from scripts.agent_fix.state import load
from scripts.common.git_auth import GitAuth, github_https_url
from scripts.common.github_client import retry_github_call
from scripts.common.issue_dedup import IssueContent, IssueDedupPublisher
from scripts.common.logging_utils import configure_logging
from scripts.common.proc import git_output, git_paths, run_git
from scripts.common.text_utils import defused
from scripts.learning.collect import POINT_MARKER_NAMESPACE, filed_points
from scripts.learning.models import (
    CHANGEABLE,
    FILED,
    FIXED,
    NEEDS_CODE,
    NEEDS_DECISION,
    PROPOSE,
    WORKFLOWS,
    Attempt,
    Collection,
    FiledPoint,
    Fixes,
    Item,
    Point,
    Reflection,
    point_branch,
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
# A #number or GH-number, which would link to this repository's issue.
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


def ranked(points: Sequence[Point], collection: Collection) -> list[Point]:
    """``points``, the best supported first: by the items behind them, then by the feedback."""
    feedback = _Feedback(collection)
    return sorted(points, key=lambda point: (-feedback.items(point.evidence), -len(point.evidence), point.key))


def new_feedback(point: Point, filed: FiledPoint) -> list[str]:
    """The feedback behind ``point``, for it or against it, that its issue or pull request does not cite yet."""
    return [url for url in point.evidence + point.against if url not in filed.cited]


def fingerprint(point: Point | FiledPoint | Attempt) -> str:
    """What names a point in its marker, from one week to the next: its workflow and its key."""
    return f"{slug(point.workflow)}:{point.key}"


def render_report(
    collection: Collection, reflection: Reflection, *, week: str, filed: dict[str, tuple[str, str]] | None = None,
    fixes: Fixes | None = None,
) -> str:
    """The week's report: what came back in each workflow, what would avoid it, and what could not be read.

    ``filed`` says, by :func:`fingerprint`, what publishing did with a point
    and where; ``fixes``, what the fix step made of it.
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
    lines += _unread(collection, reflection)
    return "\n".join(lines) + "\n"


def _standing(point: Point, feedback: _Feedback, filed: tuple[str, str] | None, tried: Attempt | None) -> str:
    """How a point stands: its answer, what is behind it, what the fix step made of it, and what publishing did."""
    behind = f"{len(point.evidence)} piece(s) of feedback on {feedback.items(point.evidence)} item(s)"
    if point.against:
        behind += f", {len(point.against)} against"
    standing = f"**{point.answer}**, from {behind}"
    if tried is not None and tried.patch:
        standing += "; a change for it passed its checks and review"
    elif tried is not None and tried.refused:
        # The first paragraph says what was wrong; a check's output follows it.
        why = " ".join(tried.refused.split("\n\n", 1)[0].split())
        standing += f"; no change was made for it: {_quiet(why)[:300]}"
    elif tried is not None:
        standing += "; the attempt at a change for it failed, and is made again next week"
    if filed:
        action, url = filed
        standing += {
            "opened": f"; proposed in {url}",
            "pushed": f"; added to {url} as a new commit",
            "not pushed": "; the change could not be pushed (the run's log says why), and is made again next week",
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
    max_new: int, earlier: Sequence[FiledPoint], fixes: Fixes | None = None, token: str = "",
    filed: dict[str, tuple[str, str]] | None = None,
) -> dict[str, tuple[str, str]]:
    """Propose the week's changes, file the points that need code or a decision, and file the report.

    ``earlier`` are the points filed before, as they stand now. A change the
    fix step made is pushed with ``token`` and proposed as a draft pull
    request, or added to the point's open one as a commit. A point with no
    change to propose is filed as an issue when it needs code or a decision,
    at most ``max_new`` new ones. A point filed before is not counted against
    the limit: that it came back is what the limit is there to let through.
    What was done with each point, by :func:`fingerprint`, and with the
    report under "", goes into ``filed`` as it is done, so a failure part
    way leaves it saying what was filed; it is returned.
    """
    publisher = IssueDedupPublisher(gh, marker_namespace=POINT_MARKER_NAMESPACE)
    feedback = _Feedback(collection)
    previous = {fingerprint(point): point for point in earlier}
    attempts = {fingerprint(attempt): attempt for attempt in (fixes or Fixes()).attempts}
    filed = {} if filed is None else filed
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
        # A change made on what the point's pull request no longer is, or for one filed as an issue, is not proposed.
        if tried is not None and tried.patch and (before is None or before.head == tried.base):
            filed[name] = _propose(gh, agent_repo, point, tried, before, feedback, token=token, week=week)
            continue
        if before is not None:
            fresh = new_feedback(point, before)
            if not fresh:
                filed[name] = ("unchanged", before.url)
            elif before.pull_request:
                _comment(gh, agent_repo, before, _again(point, fresh, feedback, week))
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
    report = render_report(collection, reflection, week=week, filed=filed, fixes=fixes)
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


def _propose(
    gh: Any, agent_repo: str, point: Point, tried: Attempt, before: FiledPoint | None, feedback: _Feedback,
    *, token: str, week: str,
) -> tuple[str, str]:
    """Push ``tried``'s change to the point's branch, then open its draft pull request, or say on the open one what is new."""
    branch = point_branch(point.workflow, point.key)
    repo = retry_github_call(lambda: gh.get_repo(agent_repo), retries=2, description=f"get {agent_repo}")
    try:
        commit = _push(agent_repo, branch, tried, token, replaces="" if before else _unproposed(repo, branch))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        logger.warning("Could not push the change for %s to %s: %s", fingerprint(point), branch, exc)
        return "not pushed", ""
    if before is not None:
        fresh = new_feedback(point, before)
        lines = [_again(point, fresh, feedback, week), ""] if fresh else []
        lines.append(f"A new commit, {commit}, changes it for that: {_quiet(tried.summary)}")
        _comment(gh, agent_repo, before, "\n".join(lines))
        return "pushed", before.url
    marker = f"<!-- {POINT_MARKER_NAMESPACE}:{fingerprint(point)} -->"
    pull = retry_github_call(
        lambda: repo.create_pull(
            title=fit_subject(_quiet(tried.title)), body=_change_body(point, tried, feedback, marker),
            head=branch, base=repo.default_branch, draft=True,
        ),
        retries=2, description=f"open a pull request from {branch}",
    )
    return "opened", str(pull.html_url)


def _unproposed(repo: Any, branch: str) -> str:
    """The head of ``branch`` when it is there and no pull request was ever opened from it; "" otherwise.

    Such a branch is an earlier run's, which pushed it and failed to open
    its pull request: it holds nothing anyone reviewed, and the new change
    replaces it, so that the point is not stuck behind it.
    """
    try:
        head = retry_github_call(lambda: repo.get_branch(branch), retries=2, description=f"get branch {branch}")
    except GithubException as exc:
        if exc.status == 404:
            return ""
        raise
    pulls = retry_github_call(
        lambda: list(repo.get_pulls(state="all", head=f"{repo.owner.login}:{branch}")),
        retries=2, description=f"list pull requests from {branch}",
    )
    return "" if pulls else str(head.commit.sha)


def _push(agent_repo: str, branch: str, tried: Attempt, token: str, *, replaces: str = "") -> str:
    """Commit ``tried``'s change on its base and push it to ``branch``; return the commit.

    The push makes the branch, or moves it on from the base, and is refused
    when someone has moved the branch since. With ``replaces``, it replaces
    that commit, and only while the branch is still at it. Nothing outside
    :data:`~scripts.learning.models.CHANGEABLE` is pushed, whatever the
    patch holds.
    """
    with tempfile.TemporaryDirectory(prefix="learning-push-") as work, GitAuth(token) as auth:
        env = auth.env()
        repo_dir = str(Path(work) / "repo")
        run_git(None, "clone", "--quiet", "--no-checkout", github_https_url(agent_repo), repo_dir, env=env)
        run_git(repo_dir, "checkout", "--quiet", "--detach", tried.base)
        run_git(repo_dir, "apply", "--index", "--whitespace=nowarn", "-", input=tried.patch)
        staged = git_paths(repo_dir, "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD")
        outside = [path for path in staged if not path.startswith(CHANGEABLE)]
        if outside:
            raise ValueError(f"the change touches {', '.join(outside)}, outside {', '.join(CHANGEABLE)}")
        run_git(repo_dir, "commit", "--quiet", "-s", "-m", _commit_message(tried))
        lease = [f"--force-with-lease=refs/heads/{branch}:{replaces}"] if replaces else []
        run_git(repo_dir, "push", "--quiet", *lease, "origin", f"HEAD:refs/heads/{branch}", env=env)
        return git_output(repo_dir, "rev-parse", "HEAD").strip()


def _commit_message(tried: Attempt) -> str:
    subject = fit_subject(_quiet(tried.title))
    body = textwrap.fill(_quiet(tried.summary), width=72, break_long_words=False, break_on_hyphens=False)
    return f"{subject}\n\n{body}\n" if body else subject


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


def _change_body(point: Point, tried: Attempt, feedback: _Feedback, marker: str) -> str:
    tests = ", ".join(f"`{path}`" for path in tried.tests)
    lines = [
        _quiet(tried.summary), "",
        f"Committers keep making this point about the {point.workflow}: {_quiet(point.summary or point.title)}", "",
        "The feedback behind it:", "",
        *_cited(point, feedback), "",
        (f"{tests} fail without the change to `scripts/` and pass with it, " if tests else "")
        + f"ruff and mypy pass, and a second Claude session reviewed the change: {_quiet(tried.review)}", "",
        f"Proposed by the weekly review of committers' feedback ([how]({_DOC})). The change was not tried on the "
        "cases the feedback comes from.",
    ]
    return _capped("\n".join(lines), marker)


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", type=Path, required=True)
    parser.add_argument("--reflection", type=Path, required=True)
    parser.add_argument("--fixes", type=Path, help="the fix step's changes, as JSON; none when the file is missing")
    parser.add_argument("--publish", action="store_true", help="propose the changes and file the report and points")
    parser.add_argument("--out", type=Path, required=True, help="where to write what was filed, as JSON")
    args = parser.parse_args(argv)
    configure_logging()
    collection = load(args.collection, Collection)
    reflection = load(args.reflection, Reflection)
    fixes = load(args.fixes, Fixes) if args.fixes and args.fixes.exists() else Fixes()
    week = collection.collected_at[:10]
    filed: dict[str, tuple[str, str]] = {}
    try:
        if args.publish:
            token, agent_repo = os.environ["AGENT_TOKEN"], os.environ["GITHUB_REPOSITORY"]
            gh = Github(auth=Auth.Token(token))
            publish(
                gh, agent_repo, collection, reflection, week=week, run_id=os.environ.get("GITHUB_RUN_ID", ""),
                max_new=number_from_env(MAX_NEW_ISSUES_ENV, MAX_NEW_ISSUES), earlier=filed_points(gh, agent_repo),
                fixes=fixes, token=token, filed=filed,
            )
    finally:
        # The report is kept in the run whatever filing it did, or failed to do.
        report = render_report(collection, reflection, week=week, filed=filed, fixes=fixes)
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
