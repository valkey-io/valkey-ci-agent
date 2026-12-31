"""Publish a prepared agent-fix candidate.

A candidate is published in one of these ways:

* push to a bot-owned PR branch, or, for a backport sweep PR, to the CI-sweep
  PR into it, which it opens when there is none;
* for a sweep PR's failure that a merged upstream commit fixes, name the
  upstream PR the sweep should backport;
* for a sweep PR's failure in a test the default branch shares, open it
  as a pull request into the default branch (:mod:`scripts.agent_fix.upstream`);
* suggest a patch on a contributor PR;
* post a patch on a detector issue; or
* open a fix PR for a detector issue.

The PR's own CI decides; this module never merges.
"""

from __future__ import annotations

import logging
import re
from dataclasses import fields, is_dataclass, replace
from typing import Any, Callable, Iterable, Iterator

from github.GithubException import GithubException

from scripts.agent_fix import upstream
from scripts.agent_fix.comment import (
    DETAILS,
    VERDICT_RE,
    candidate_context,
    candidate_criteria,
    folded,
    opening,
    prose,
    verdict,
)
from scripts.agent_fix.issue_state import (
    LINKED_PR,
    linked_rejection,
    parse_detector_occurrence,
    request_rejection,
    taken_rejection,
)
from scripts.agent_fix.models import (
    CandidateAction,
    Failure,
    FixCandidate,
    FixResult,
    FixTask,
    IssueRequest,
    OpenFix,
    ResultKind,
    Revision,
    TargetKind,
)
from scripts.agent_fix.policy import (
    allows_ci_changes,
    can_update_branch,
    is_bot_author,
    is_own_repo,
    target_capabilities,
)
from scripts.agent_fix.push import (
    PushFailed,
    PushRefused,
    PushStale,
    commit_message,
    fit_subject,
    push_candidate,
)
from scripts.ai.claude_code import assisted_by
from scripts.backport import ci_sweep
from scripts.backport.pr_creator import create_pull_from_push_repo
from scripts.backport.sweep_prs import delete_stale_backport_branch, find_existing_pr
from scripts.common.git_clone import is_full_sha
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN, SIGN_BEFORE_MERGE
from scripts.common.text_utils import redis_source_added_by

logger = logging.getLogger(__name__)

# What a credential looks like. The fix job holds no GitHub token, and its AWS
# session credentials are not in the environment of the account that runs
# the agent's tests: this is the last check before what the agent wrote leaves.
_SECRETS = (
    ("an AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("a GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)


class TargetRevalidationFailed(Exception):
    """The target could not be revalidated because GitHub was unavailable."""


def leaked_secret(candidate: FixCandidate) -> str:
    """What looks like a credential in what ``candidate`` would publish, or "".

    Every text it holds, and what it holds of the fix made for the default
    branch: what an agent wrote, its answers to review threads, the
    reviewer's words in the checks. Read from the candidate as a whole, so
    that a field added later is read too. Of a patch, only the lines it
    adds: its context lines are the repository's own.
    """
    return secret_in("\n".join(_texts(candidate)))


# The fields that hold a patch, of a candidate and of the fix made for the default branch.
_PATCHES = frozenset({"patch", "test_patch"})


def _texts(value: Any) -> Iterator[str]:
    """Every string in ``value``, a candidate or any part of one; of a patch, the lines it adds."""
    if isinstance(value, str):
        yield value
    elif is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            part = getattr(value, field.name)
            if field.name in _PATCHES and isinstance(part, str):
                yield from (line for line in part.splitlines() if line.startswith("+"))
            else:
                yield from _texts(part)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _texts(item)


def _patches(value: Any) -> Iterator[str]:
    """Every patch in ``value``, a candidate or any part of one."""
    if is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            part = getattr(value, field.name)
            if field.name in _PATCHES and isinstance(part, str):
                yield part
            else:
                yield from _patches(part)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _patches(item)


def redis_source_in_code(candidate: FixCandidate) -> str:
    """The pointer to Redis's sources in a line ``candidate`` would newly add to the code, or "".

    What the bot writes about a change has such a pointer taken out as it
    is published (``text_utils.defused``). A line of the change itself
    cannot be rewritten here, so the change is not published. The few lines
    of that kind the repository's own code holds are not the change's when
    it moves or edits them (``text_utils.redis_source_added_by``).
    """
    return next(filter(None, map(redis_source_added_by, _patches(candidate))), "")


def secret_in(text: str) -> str:
    """What looks like a credential in ``text``, or ""."""
    return next((kind for kind, shape in _SECRETS if shape.search(text)), "")


def publish_candidate(
    gh: Any,
    task: FixTask,
    candidate: FixCandidate,
    *,
    git_env: dict[str, str],
    pre_push_check: Callable[[], str] | None = None,
) -> FixResult:
    """Publish ``candidate`` according to ``task.target``.

    An issue's fix, a detector's or a labelled one's, is a pull request, opened
    ready for review; one the bot could not run here is posted on the issue
    instead, unpushed.
    ``pre_push_check`` is the front door's own reason not to push an update
    to a pull request, or to post a patch on it, asked right before the push
    with the target's own recheck; "" lets it through.
    """
    secret = leaked_secret(candidate)
    if secret:
        # Without the candidate: its text is what holds the credential.
        return _refused(task, None, f"What was prepared holds what looks like {secret}, so nothing was published.")
    if redis_source_in_code(candidate):
        # Without the candidate here too: a refusal can post the patch, and with it the line.
        return _refused(task, None, "A line the change adds points to Redis's sources, so nothing was published.")
    if candidate.action is CandidateAction.REFUSE:
        if task.target.fix_branch and candidate.open_fix:
            return upstream.open_fix_result(task, candidate)
        if task.target.fix_branch and candidate.backport_commit:
            # No fix could be made here, and the default branch has one merged: that one is named.
            return _suggest_backport(gh, task, candidate)
        if candidate.open_fix and task.request is None:
            # One pull request for one defect: the open one is named, and no second is opened.
            return FixResult(
                kind=ResultKind.REFUSED, task=task, candidate=candidate, pr_number=candidate.open_fix,
                summary=(
                    f"#{candidate.open_fix}, open on {upstream.fix_base(task)}, fixes it. "
                    f"{candidate.reasoning or candidate.summary}"
                ).strip(),
            )
        revision_result = _describe_unpushed(gh, task, candidate, pre_push_check)
        if revision_result is not None:
            return revision_result
        # What the fix needs where it can be made is part of why there is none here.
        needs = f"It needs a change to the product source: {candidate.needs_upstream}" if candidate.needs_upstream else ""
        return FixResult(
            kind=ResultKind.REFUSED,
            summary=" ".join(filter(None, (candidate.summary or candidate.reasoning or "No safe fix was found.", needs))),
            task=task,
            candidate=candidate,
        )

    target = task.target
    if not target_capabilities(target.kind).allows(candidate.action):
        return _refused(
            task,
            candidate,
            f"The {candidate.action.value} action is not supported for "
            f"a {target.kind.value} target.",
        )
    if task.request is not None and task.request.replay:
        return FixResult(
            kind=ResultKind.SUGGESTED, summary="Replay: the change was prepared, and nothing was published.",
            task=task, candidate=candidate,
        )

    if target.fix_branch and (candidate.action is CandidateAction.PORT or candidate.adapts or candidate.backport_commit):
        # A sweep backports an upstream fix by its pull request, adapted or
        # not, or held for: the pull request is the fix to name.
        return _suggest_backport(gh, task, candidate)
    if target.fix_branch and (candidate.upstream is not None or candidate.upstream_refusal):
        # The fix is the default branch's too: it is made there, and backported.
        return upstream.publish(gh, task, candidate, git_env=git_env)
    if target.kind is TargetKind.SUGGEST:
        return _publish_suggestion(gh, task, candidate, pre_push_check=pre_push_check)
    if candidate.not_run and candidate.action is CandidateAction.PATCH:
        # A patch the bot wrote and could not run is never pushed: it is
        # posted, for a person to apply. A port ran where it was merged.
        if target.kind is TargetKind.DRAFT_PR:
            return _publish_issue_comment(gh, task, candidate)
        limit = target_capabilities(TargetKind.SUGGEST).patch_limit
        if len(candidate.patch) > limit:
            return _refused(
                task,
                candidate,
                f"The fix could not be run here, so it was not pushed, and its {len(candidate.patch):,}-character "
                f"patch is more than a comment holds ({limit:,}).",
            )
        return _publish_suggestion(gh, task, candidate, pre_push_check=pre_push_check)
    if candidate.draft_why and target.kind is TargetKind.UPDATE_PR:
        # Nothing that did not pass its last round is pushed onto a pull request that is in review,
        # a CI-sweep's or a contributor's: it is posted there with why, for a person to apply.
        limit = target_capabilities(TargetKind.SUGGEST).patch_limit
        if len(candidate.patch) > limit:
            return _refused(
                task, candidate,
                f"{candidate.draft_why} So the fix was not pushed, and its {len(candidate.patch):,}-character "
                f"patch is more than a comment holds ({limit:,}).",
            )
        return _publish_suggestion(gh, task, candidate, pre_push_check=pre_push_check)
    if target.kind is TargetKind.UPDATE_PR:
        return _publish_update(gh, task, candidate, git_env=git_env, pre_push_check=pre_push_check)
    return _publish_draft(gh, task, candidate, git_env=git_env)


def _publish_issue_comment(gh: Any, task: FixTask, candidate: FixCandidate) -> FixResult:
    """A fix that was not run, as a patch for the issue's comment: nothing pushed, the issue rechecked first."""
    try:
        rejection = _validate_issue_target(gh, task)
    except TargetRevalidationFailed as exc:
        return _failed(task, candidate, str(exc))
    if rejection:
        # A labelled issue that was taken, edited or called off gets the reason and nothing the run found.
        return _refused(task, None if task.request is not None else candidate, f"Not posting the patch: {rejection}")
    limit = target_capabilities(TargetKind.SUGGEST).patch_limit
    if len(candidate.patch) > limit:
        # The candidate was prepared under the PR's limit; a comment
        # holds less. Said plainly, rather than a comment without its patch.
        # A patch that was not run is never pushed, so a PR is no help.
        return _refused(
            task,
            candidate,
            f"The fix is a {len(candidate.patch):,}-character patch, more than a comment holds "
            f"({limit:,}); it was not posted.",
        )
    return FixResult(
        kind=ResultKind.SUGGESTED,
        summary="Prepared a patch, to post on the issue.",
        task=task,
        candidate=candidate,
    )


def _publish_suggestion(
    gh: Any, task: FixTask, candidate: FixCandidate, *, pre_push_check: Callable[[], str] | None = None,
) -> FixResult:
    try:
        rejection = _validate_pr_target(gh, task, require_bot=False)
    except TargetRevalidationFailed as exc:
        return _failed(task, candidate, str(exc))
    if rejection:
        return _refused(task, candidate, f"Not posting the suggestion: {rejection}.")
    # The front door's own recheck, as before a push: a patch posted on a pull request a committer took over
    # mid-run is as unasked for as an update to it.
    reason = pre_push_check() if pre_push_check else ""
    if reason:
        return _refused(task, candidate, f"Not posting the suggestion: {reason}")
    return FixResult(
        kind=ResultKind.SUGGESTED,
        summary=(
            "Prepared a patch that could not be run here, so it was not pushed."
            if candidate.not_run else
            f"Prepared a patch that was not pushed. {candidate.draft_why}" if candidate.draft_why
            else "Prepared a patch for the PR author."
        ),
        task=task,
        candidate=candidate,
    )


def _publish_update(
    gh: Any,
    task: FixTask,
    candidate: FixCandidate,
    *,
    git_env: dict[str, str],
    pre_push_check: Callable[[], str] | None = None,
) -> FixResult:
    if task.target.fix_branch:
        return _publish_ci_sweep(gh, task, candidate, git_env=git_env)

    def check() -> str:
        # The target's own recheck first; then the front door's, right before the push like it.
        return _validate_pr_target(gh, task, require_bot=True) or (pre_push_check() if pre_push_check else "")

    merge = f"Merge branch '{task.failure.base_branch}'" if task.target.conflicting_head else ""
    try:
        commit_sha = push_candidate(
            replace(candidate, title=merge) if merge else candidate,
            task.target,
            git_env=git_env,
            pre_push_check=check,
            allow_ci_changes=allows_ci_changes(task),
        )
    except PushRefused as exc:
        return _refused(task, candidate, str(exc))
    except PushFailed as exc:
        return _failed(task, candidate, str(exc))
    described, complete = _describe_again(gh, task, candidate)
    if described:
        candidate = candidate.with_pr_edit_result(described, complete=complete)
    return FixResult(
        kind=ResultKind.PUSHED,
        summary=(
            f"Ported an upstream fix for {candidate.failing_check or task.failure.job_name}."
            if candidate.action is CandidateAction.PORT
            else f"Merged {task.failure.base_branch} and resolved the conflict." if merge
            else f"Pushed a fix for {candidate.failing_check or task.failure.job_name}."
        ),
        task=task,
        candidate=candidate,
        commit_sha=commit_sha,
        described=described,
    )


# Who edited a pull request's description, and who renamed it: GitHub keeps both.
_WRITERS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      lastEditedAt
      userContentEdits(first: 100) { pageInfo { hasNextPage } nodes { editor { __typename login } } }
      timelineItems(itemTypes: [RENAMED_TITLE_EVENT], first: 100) {
        pageInfo { hasNextPage }
        nodes { ... on RenamedTitleEvent { actor { __typename login } } }
      }
    }
  }
}
"""
# The workflow run a description gives for the failure it fixes.
_RUN_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/actions/runs/\d+(?:/attempts/\d+)?")
_PARTS = {"title": "title", "body": "description"}


def _describe_unpushed(
    gh: Any, task: FixTask, candidate: FixCandidate, pre_push_check: Callable[[], str] | None,
) -> FixResult | None:
    """Publish a metadata-only revision against the head the reviewer saw."""
    revision = task.revision
    if revision is None or not candidate.agent_refused or candidate.withdrawn:
        return None
    if not candidate.opening and not _retitled(candidate, revision):
        return None
    try:
        reason = _validate_pr_target(gh, task, require_bot=True) or (pre_push_check() if pre_push_check else "")
        if reason:
            return _failed(task, candidate, reason)
        described, complete = _describe_again(gh, task, candidate, pushed=False)
    except Exception as exc:  # noqa: BLE001 - keep the review pending for retry
        return _failed(task, candidate, f"The pull request's title or description could not be rewritten: {exc}")
    summary = described or "The pull request already has the requested text."
    candidate = candidate.with_pr_edit_result(summary, complete=complete)
    return FixResult(kind=ResultKind.REFUSED, task=task, summary=summary, described=summary, candidate=candidate)


def _retitled(candidate: FixCandidate, revision: Revision) -> bool:
    """Ignore zero-width breaks inserted by ``unlinked_candidate`` when comparing titles."""
    return bool(candidate.title) and candidate.title.replace("\u200b", "") != revision.title.replace("\u200b", "")


def _describe_again(gh: Any, task: FixTask, candidate: FixCandidate, *, pushed: bool = True) -> tuple[str, bool]:
    """Update bot-owned PR text. Return the report and whether every requested field is current."""
    revision, number = task.revision, task.failure.pr_number
    if revision is None:
        return "", True
    wanted: dict[str, str] = {}
    if _retitled(candidate, revision):
        wanted["title"] = fit_subject(prose(candidate.title, 120))
    if candidate.opening:
        wanted["body"] = candidate.opening
    if not wanted:
        return "", True
    try:
        repo = gh.get_repo(task.failure.repo_full_name)
        pull = retry_github_call(lambda: repo.get_pull(number), description=f"get PR #{number}")
        if "body" in wanted:
            wanted["body"] = _opened_again(str(pull.body or ""), candidate, pushed=pushed)
        wanted = {part: value for part, value in wanted.items() if value != (getattr(pull, part) or "")}
        if not wanted:
            return "", True
        own = dict(zip(_PARTS, _own_words(repo, number)))
        written = {part: text for part, text in wanted.items() if own[part]}
        if written:
            retry_github_call(lambda: pull.edit(**written), description=f"describe PR #{number} again")
    except Exception as exc:  # noqa: BLE001 - a metadata failure cannot undo a successful push
        if not pushed:
            raise
        logger.warning("Could not bring the description of PR #%s up to date: %s", number, exc)
        return f"Could not confirm the update to the pull request's {_listed(wanted)}.", False
    said = []
    if written:
        said.append(f"Updated the pull request's {_listed(written)}.")
    left = wanted.keys() - written.keys()
    if left:
        said.append(f"Kept the pull request's {_listed(left)} to preserve possible human edits.")
    return " ".join(said), not left


def _listed(parts: Iterable[str]) -> str:
    return " and ".join(_PARTS[part] for part in _PARTS if part in parts)


def _own_words(repo: Any, number: int) -> tuple[bool, bool]:
    """Whether the bot alone wrote the pull request's title, and its description.

    Nobody else renamed it, and the description was never edited, or by the
    bot alone. More of either than one page of them is not read as the bot's.
    """
    owner, name = str(repo.full_name).split("/", 1)
    _headers, answer = retry_github_call(
        lambda: repo.requester.graphql_query(_WRITERS_QUERY, {"owner": owner, "name": name, "number": number}),
        description=f"read who edited PR #{number}",
    )
    # Read as it is: an answer without them must not pass for a pull request nobody edited.
    pull = answer["data"]["repository"]["pullRequest"]

    def own(found: dict[str, Any], who: str) -> bool:
        return not found["pageInfo"]["hasNextPage"] and all(
            node[who] is not None and node[who]["__typename"] == "Bot" and node[who]["login"] == APP_LOGIN
            for node in found["nodes"]
        )

    return own(pull["timelineItems"], "actor"), pull["lastEditedAt"] is None or own(pull["userContentEdits"], "editor")


def _opened_again(body: str, candidate: FixCandidate, *, pushed: bool = True) -> str:
    """``body``, a description the bot wrote, written again as ``candidate.opening``.

    The new text stands in for the old one whole. Kept under a new
    opening, the old text still made the claim its reviewer wanted gone, or
    described the change as it was before the revision. What stays is true
    whatever the text says: the line that closes the issue, the run the
    failure was seen in, and the footer. What the checks showed stays too
    when nothing was pushed: it was said of this same head.
    """
    paragraphs = opening(replace(candidate, summary=candidate.opening))
    closes = re.findall(r"^Fixes #\d+$", body, re.MULTILINE)
    shown = None if pushed else VERDICT_RE.search(body)
    run = _RUN_URL_RE.search(body)
    rule = body.rfind("\n---\n")
    details = [
        *([shown.group().strip(), ""] if shown else []),
        *([f"[See the run]({run.group()}).", ""] if run else []),
    ]
    return "\n".join([
        *paragraphs, *(line for close in closes for line in (close, "")),
        *([DETAILS, "", *details] if details else []),
        *([body[rule + 1:]] if rule >= 0 else []),
    ]).rstrip("\n")


def _suggest_backport(gh: Any, task: FixTask, candidate: FixCandidate) -> FixResult:
    """A merged upstream fix for a sweep's failure, as the pull request to backport.

    The sweep backports pull requests, and knows which it has by their
    number: a cherry-pick of the commit here would be one it does not know,
    and could backport again.
    """
    commit = (candidate.backport_commit or candidate.port_commit or candidate.adapts).strip()
    try:
        number = _upstream_pr(gh, task.failure.repo_full_name, commit)
    except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
        return _failed(task, candidate, f"The pull request of upstream commit {commit[:12]} could not be found: {exc}")
    if candidate.backport_commit:
        # Read on the default branch as why it does not fail, and not run: said as that (``comment.read_not_run``).
        if not number:
            return _refused(task, candidate, candidate.upstream_refusal)
        summary = (
            f"#{number} is why {task.target.upstream_branch} does not have the failure, by the agent's reading of "
            f"its code; it is suggested for backport to {task.failure.base_branch}."
        )
        return FixResult(kind=ResultKind.SUGGESTED, summary=summary, task=task, candidate=candidate, pr_number=number)
    if not number:
        return _refused(task, candidate, f"Upstream commit {commit[:12]} fixes it, but no merged pull request has it.")
    return FixResult(
        kind=ResultKind.SUGGESTED,
        summary=f"#{number} fixes it upstream; it is to be backported to {task.failure.base_branch}.",
        task=task,
        candidate=candidate,
        pr_number=number,
    )


def _upstream_pr(gh: Any, repo_full_name: str, commit: str) -> int:
    """The merged pull request that brought ``commit`` to the default branch, or 0."""
    pulls = retry_github_call(
        lambda: list(gh.get_repo(repo_full_name).get_commit(commit).get_pulls()),
        description=f"find the pull request of {commit[:12]}",
    )
    merged = [pull for pull in pulls if getattr(pull, "merged_at", None)]
    return int(merged[0].number) if merged else 0


def _publish_ci_sweep(
    gh: Any,
    task: FixTask,
    candidate: FixCandidate,
    *,
    git_env: dict[str, str],
) -> FixResult:
    """Add the fix to the sweep PR's CI-sweep PR, opening it when there is none.

    The fix was run on the sweep PR's head, which is checked again before the
    push, as for any update. The CI-sweep branch is that head with its fixes
    on top (:mod:`scripts.backport.ci_sweep`), so its pull request shows only
    the fixes.
    """
    target = task.target
    fixed = candidate.failing_check or task.failure.job_name
    reported: FixCandidate | None = candidate
    try:
        pull, onto = _ci_sweep_pr(gh, task)
        left, fixes = _left_fix(gh, task, onto) if pull is None and onto else ("", [])
    except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
        return _failed(task, candidate, f"The CI-sweep branch {target.fix_branch} could not be checked: {exc}")
    if pull is not None:
        named = f"PR #{int(pull.number)} from {target.fix_branch}"
        if not is_bot_author(str(getattr(getattr(pull, "user", None), "login", "") or "")):
            return _refused(task, candidate, f"{named} is not owned by the CI agent.")
        if str(getattr(getattr(pull, "base", None), "ref", "") or "") != target.branch:
            return _refused(task, candidate, f"{named} is not into {target.branch}.")

    def check() -> str:
        return _validate_pr_target(gh, task, require_bot=True)

    if left:
        # The branch has the fix an earlier attempt made for this failure, and only its pull request is missing.
        # Nothing more is pushed, so what this attempt prepared is not what is reported.
        try:
            rejection = check()
        except TargetRevalidationFailed as exc:
            return _failed(task, candidate, str(exc))
        if rejection:
            return _refused(task, candidate, f"Not opening the pull request of {target.fix_branch}: {rejection}.")
        commit_sha, reported, fixed = left, None, f"{task.failure.job_name} that an earlier attempt pushed"
        text = ci_sweep.body(task.failure.base_branch, task.failure.pr_number, fixes)
    else:
        try:
            commit_sha = push_candidate(
                candidate,
                target,
                git_env=git_env,
                pre_push_check=check,
                allow_ci_changes=allows_ci_changes(task),
                onto=onto,
                trailers=ci_sweep.trailers(task.failure.job_name, task.failure.run_url),
            )
        except PushRefused as exc:
            return _refused(task, candidate, str(exc))
        except PushFailed as exc:
            return _failed(task, candidate, str(exc))
        text = _ci_sweep_body(gh, task, candidate, commit_sha)
    if pull is None:
        try:
            pull = retry_github_call(
                lambda: create_pull_from_push_repo(
                    gh.get_repo(task.failure.repo_full_name),
                    base_repo=task.failure.repo_full_name,
                    push_repo=target.repo_full_name,
                    title=f"[CI] CI fix sweep for {task.failure.base_branch}",
                    body=text,
                    head_branch=target.fix_branch,
                    base_branch=target.branch,
                    draft=False,
                ),
                description=f"open the CI-sweep PR from {target.fix_branch}",
            )
        except Exception as exc:  # noqa: BLE001 - the next attempt opens it from the pushed branch
            return _failed(
                task, reported,
                f"The fix is on {target.fix_branch} ({commit_sha[:12]}), but its PR could not be opened: {exc}",
                commit_sha=commit_sha,
            )
        kind, summary = ResultKind.OPENED, f"Opened the CI-sweep PR #{int(pull.number)} with a fix for {fixed}."
        _point_sweep_at(gh, task, int(pull.number))
    else:
        try:
            retry_github_call(lambda: pull.edit(body=text), description=f"describe #{int(pull.number)}")
        except Exception as exc:  # noqa: BLE001 - the fix is on the branch and in a comment
            logger.warning("Could not update #%s's table: %s", pull.number, exc)
        kind, summary = ResultKind.PUSHED, f"Pushed a fix for {fixed} to the CI-sweep PR #{int(pull.number)}."
    return FixResult(
        kind=kind, summary=summary, task=task, candidate=reported, commit_sha=commit_sha,
        pr_number=int(pull.number), pr_url=str(getattr(pull, "html_url", "") or ""),
    )


def _ci_sweep_pr(gh: Any, task: FixTask) -> tuple[Any | None, str]:
    """The open CI-sweep PR and its head, or no PR and the head of a branch left without one.

    A branch whose pull request was merged or closed is deleted, as the sweep
    deletes its own stale branch: its fixes are on the sweep branch or were
    turned down. One that never had a pull request is a fix pushed before
    opening one failed, and is continued.
    """
    target = task.target
    pull = find_existing_pr(gh, task.failure.repo_full_name, target.repo_full_name, target.fix_branch)
    if pull is not None:
        return pull, str(pull.head.sha)
    repo = retry_github_call(lambda: gh.get_repo(target.repo_full_name), description=f"get {target.repo_full_name}")
    try:
        branch = retry_github_call(
            lambda: repo.get_branch(target.fix_branch), description=f"get {target.repo_full_name}:{target.fix_branch}",
        )
    except GithubException as exc:
        if exc.status == 404:
            return None, ""
        raise
    owner = target.repo_full_name.split("/", 1)[0]
    closed = retry_github_call(
        lambda: list(repo.get_pulls(state="closed", head=f"{owner}:{target.fix_branch}")),
        description=f"list closed PRs from {target.fix_branch}",
    )
    head = str(branch.commit.sha)
    if any(str(getattr(getattr(pull, "head", None), "sha", "") or "") == head for pull in closed):
        delete_stale_backport_branch(gh, target.repo_full_name, target.fix_branch)
        return None, ""
    return None, head


# How a committer gets the bot's change for an issue when it was not opened beside another's
# (``labelled.asked_beside_open``).
ASK_AGAIN = "A committer who wants the bot's change as well applies the label again."


def _left_fix(gh: Any, task: FixTask, head: str) -> tuple[str, list[ci_sweep.Fix]]:
    """The commit that fixes ``task``'s failure on a CI-sweep branch at ``head`` that has no pull request, with
    every fix the branch has; or "" and none.

    An earlier attempt at the same job of the same run pushed it and could
    not open the pull request. The fix made again does not apply on its own
    earlier copy: pushed, it would be refused, the job counted as handled,
    and the fix left on a branch nobody is shown. None when the branch is
    not the sweep's head with the bot's fixes alone on top: the push
    rebuilds such a branch, or refuses it.
    """
    compared = retry_github_call(
        lambda: gh.get_repo(task.target.repo_full_name).compare(task.target.expected_sha, head),
        description=f"compare {task.target.fix_branch} with its sweep",
    )
    commits = list(compared.commits)
    fixes = ci_sweep.commit_fixes(commits)
    failure = (task.failure.job_name, task.failure.run_url)
    left = next((fix.sha for fix in reversed(fixes) if (fix.job, fix.run_url) == failure), "")
    if not left or int(compared.behind_by) or len(fixes) != len(commits):
        return "", []
    return left, fixes


def _ci_sweep_body(gh: Any, task: FixTask, candidate: FixCandidate, commit_sha: str) -> str:
    """The CI-sweep PR's description, its table read from the commits the push put on the sweep's head.

    Not from the pull request's own list of commits, which can lag behind a
    push. When they cannot be read, the table has this fix alone.
    """
    try:
        compared = retry_github_call(
            lambda: gh.get_repo(task.target.repo_full_name).compare(task.target.expected_sha, commit_sha),
            description=f"compare {task.target.fix_branch} with its sweep",
        )
        fixes = ci_sweep.commit_fixes(compared.commits)
    except Exception as exc:  # noqa: BLE001 - the fix is pushed either way
        logger.warning("Could not read the fixes on %s: %s", task.target.fix_branch, exc)
        fixes = []
    # GitHub can answer for a moment from before the push: this fix is there either way.
    if commit_sha not in {fix.sha for fix in fixes}:
        fixes.append(ci_sweep.Fix(
            commit_sha, commit_message(candidate).splitlines()[0],
            task.failure.job_name, task.failure.run_url,
        ))
    return ci_sweep.body(task.failure.base_branch, task.failure.pr_number, fixes)


def _point_sweep_at(gh: Any, task: FixTask, number: int) -> None:
    """Say at the top of the sweep PR that its CI fixes are in ``number``; the sweep says it again as it rebuilds."""
    try:
        sweep = retry_github_call(
            lambda: gh.get_repo(task.failure.repo_full_name).get_pull(task.failure.pr_number),
            description=f"get #{task.failure.pr_number}",
        )
        text = ci_sweep.with_sweep_line(str(getattr(sweep, "body", "") or ""), number)
        retry_github_call(lambda: sweep.edit(body=text), description=f"point #{sweep.number} at #{number}")
    except Exception as exc:  # noqa: BLE001 - the CI-sweep PR names the sweep PR either way
        logger.warning("Could not point the sweep PR at #%s: %s", number, exc)


def _publish_draft(
    gh: Any,
    task: FixTask,
    candidate: FixCandidate,
    *,
    git_env: dict[str, str],
) -> FixResult:
    # A deterministic occurrence branch may be left behind when a prior push
    # succeeded but PR creation failed. Its code is from that earlier attempt,
    # so recover it with generic metadata rather than describing it with this
    # run's newly generated candidate.
    reconciled = reconcile_draft_pr(gh, task)
    if reconciled is not None:
        return reconciled
    try:
        rejection = _validate_issue_target(gh, task)
    except TargetRevalidationFailed as exc:
        return _failed(task, candidate, str(exc))
    if rejection:
        return _refused(task, None if task.request is not None else candidate, rejection)
    if task.request is not None:
        # Named in the pull request's description (``_change_body``). One that rewrites the same lines keeps
        # it from being opened, below; none of the others does.
        task = replace(task, open_fixes=upstream.find_overlapping_changes(gh, task, candidate.patch))
    else:
        # Looked up again: one may have been opened while the fix was made. Named in the description too.
        # When they cannot be listed now, the ones the agent was shown are still what is known.
        tests = candidate.failing_tests or task.failure.failed_tests
        shown = {fix.number for fix in task.open_fixes}
        try:
            found = upstream.open_fixes(gh, task, tests) if tests else task.open_fixes
        except Exception as exc:  # noqa: BLE001 - the description names the ones known
            logger.warning("Could not list the open pull requests again: %s", exc)
            found = task.open_fixes
        task = replace(task, open_fixes=tuple(
            replace(fix, where="" if fix.number in shown else _NOT_SHOWN) for fix in found
        ))
    if task.request is None or not task.request.asked_beside_open:
        # An open one may be this fix under another test's name, or the fix of the fault a labelled issue
        # reports: no second one for the same lines. A label did not ask for one beside it. A committer who
        # is told of the open one and labels the issue again did.
        base = upstream.fix_base(task)
        number, path, others = upstream.open_pull_rewriting(gh, task, base, candidate, head=task.target.branch)
        if number:
            same = upstream.SAME_LINES.format(number=number, branch=base, path=path)
            if task.request is None:
                return _refused(task, candidate, same)
            return replace(_refused(task, None, f"{same} {ASK_AGAIN}"), same_lines=path)
        task = replace(task, beside=others)

    def check_issue() -> str:
        return _validate_issue_target(gh, task)

    try:
        commit_sha = push_candidate(
            candidate,
            task.target,
            git_env=git_env,
            pre_push_check=check_issue,
            # Read back when a later attempt has to open the pull request (``reconcile_draft_pr``).
            trailers=(f"{DRAFT_TRAILER}: {candidate.draft_why.partition(': ')[0]}",) if candidate.draft_why else (),
        )
    except PushStale as exc:
        # A concurrent or ambiguous prior push may have created the
        # deterministic occurrence branch after the first lookup.
        reconciled = reconcile_draft_pr(gh, task)
        if reconciled is not None:
            return reconciled
        return _refused(task, candidate, str(exc))
    except PushRefused as exc:
        return _refused(task, candidate, str(exc))
    except PushFailed as exc:
        return _failed(task, candidate, str(exc))

    reconciled = reconcile_draft_pr(
        gh,
        task,
        candidate=candidate,
        known_commit_sha=commit_sha,
    )
    if reconciled is not None:
        return reconciled
    return _failed(
        task,
        candidate,
        f"The fix was pushed as {commit_sha[:12]}, but its branch could "
        "not be found to open the PR.",
        commit_sha=commit_sha,
    )


def reconcile_draft_pr(
    gh: Any,
    task: FixTask,
    *,
    candidate: FixCandidate | None = None,
    known_commit_sha: str = "",
) -> FixResult | None:
    """Finish or reuse publication for one deterministic detector branch.

    ``None`` means the occurrence branch does not exist yet. An existing PR is
    returned unchanged; an existing branch without a PR is turned into the
    missing PR. This makes a retry complete an attempt whose branch push
    succeeded before PR creation failed.
    """
    target = task.target
    try:
        existing = find_existing_pr(
            gh,
            task.failure.repo_full_name,
            target.repo_full_name,
            target.branch,
        )
    except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
        return _failed(
            task,
            candidate,
            f"The occurrence branch {target.branch} could not be "
            f"revalidated: {exc}",
            commit_sha=known_commit_sha,
        )
    if existing is not None:
        rejection = _validate_existing_draft_pr(
            existing,
            task,
            expected_sha=known_commit_sha,
        )
        if rejection:
            return _refused(task, candidate, rejection)
        return _opened(
            task,
            candidate,
            existing,
            commit_sha=known_commit_sha,
        )

    branch_sha = known_commit_sha
    # Why the branch an earlier attempt left holds a fix for a draft; "" when it does not, or is not that.
    left = ""
    if not branch_sha:
        try:
            push_repo = retry_github_call(
                lambda: gh.get_repo(target.repo_full_name), description=f"get {target.repo_full_name}",
            )
            branch = retry_github_call(
                lambda: push_repo.get_branch(target.branch), description=f"get {target.repo_full_name}:{target.branch}",
            )
        except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
            if isinstance(exc, GithubException) and exc.status == 404:
                return None
            return _failed(
                task,
                candidate,
                f"The occurrence branch {target.branch} could not be checked: {exc}",
            )

        branch_sha = str(getattr(getattr(branch, "commit", None), "sha", "") or "")
        if candidate is None:
            # The earlier attempt's commit says when its fix was one for a draft.
            left = _left_unfinished(branch)
        if not is_full_sha(branch_sha):
            return _failed(
                task,
                candidate,
                f"The occurrence branch {target.branch} has no valid commit SHA.",
            )
    commit_sha = branch_sha

    try:
        rejection = _validate_issue_target(gh, task)
    except TargetRevalidationFailed as exc:
        return _failed(task, candidate, str(exc), commit_sha=commit_sha)
    if rejection:
        # The exact PR may have appeared between the first lookup and the
        # issue-timeline check. One final exact lookup resolves that race.
        if LINKED_PR in rejection:
            reused = _reuse_draft_pr(gh, task, candidate, commit_sha)
            if reused is not None:
                return reused
        # The branch is pushed and stays: say so, so that it is not lost.
        return FixResult(
            kind=ResultKind.REFUSED,
            summary=(
                f"{rejection} The fix is on {target.repo_full_name}:{target.branch} "
                f"({commit_sha[:12]}) without a pull request."
            ),
            task=task,
            candidate=candidate,
            commit_sha=commit_sha,
        )

    try:
        base_repo = retry_github_call(
            lambda: gh.get_repo(task.failure.repo_full_name), description=f"get {task.failure.repo_full_name}",
        )
        existing = retry_github_call(
            lambda: create_pull_from_push_repo(
                base_repo,
                base_repo=task.failure.repo_full_name,
                push_repo=target.repo_full_name,
                title=_draft_title(
                    task,
                    candidate,
                ),
                body=_draft_body(
                    task,
                    candidate,
                    left=left,
                ),
                head_branch=target.branch,
                base_branch=task.failure.base_branch,
                # A fix that passed its tests and not its last round is opened for a look, not for review.
                draft=bool(left or (candidate is not None and candidate.draft_why)),
            ),
            description=f"open CI-fix PR for issue #{task.failure.issue_number}",
        )
    except Exception as exc:
        reused = _reuse_draft_pr(gh, task, candidate, commit_sha)
        if reused is not None:
            return reused
        return _failed(
            task,
            candidate,
            f"The occurrence branch {target.branch} is at {commit_sha[:12]}, but the "
            f"PR could not be opened: {exc}",
            commit_sha=commit_sha,
        )
    return _opened(
        task,
        candidate,
        existing,
        commit_sha=commit_sha,
    )


def _reuse_draft_pr(gh: Any, task: FixTask, candidate: FixCandidate | None, commit_sha: str) -> FixResult | None:
    """The occurrence's PR, opened at ``commit_sha`` by a racing attempt, or None."""
    target = task.target
    try:
        existing = find_existing_pr(gh, task.failure.repo_full_name, target.repo_full_name, target.branch)
    except Exception:  # noqa: BLE001 - the caller reports its own failure
        return None
    if existing is None or _validate_existing_draft_pr(existing, task, expected_sha=commit_sha):
        return None
    return _opened(task, candidate, existing, commit_sha=commit_sha)


def _validate_pr_target(gh: Any, task: FixTask, *, require_bot: bool) -> str:
    target = task.target
    try:
        pr = retry_github_call(
            lambda: gh.get_repo(task.failure.repo_full_name).get_pull(task.failure.pr_number),
            description=f"revalidate PR #{task.failure.pr_number}",
        )
    except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
        raise TargetRevalidationFailed(
            f"PR #{task.failure.pr_number} could not be revalidated ({exc})"
        ) from exc
    if str(getattr(pr, "state", "") or "") != "open":
        return f"PR #{task.failure.pr_number} is no longer open"
    if str(getattr(getattr(pr, "base", None), "ref", "") or "") != task.failure.base_branch:
        return f"PR #{task.failure.pr_number} no longer targets {task.failure.base_branch}"
    head = getattr(pr, "head", None)
    if str(getattr(getattr(head, "repo", None), "full_name", "") or "") != target.repo_full_name:
        return f"PR #{task.failure.pr_number} no longer comes from {target.repo_full_name}"
    if str(getattr(head, "ref", "") or "") != target.branch:
        return f"PR #{task.failure.pr_number} no longer has head branch {target.branch}"
    current_sha = str(getattr(head, "sha", "") or "")
    # A conflicting pull request's change was merged into the base branch's tip, not made on the head.
    expected_sha = target.conflicting_head or target.expected_sha
    if current_sha != expected_sha:
        return (
            f"the PR head moved from {expected_sha[:12]} to "
            f"{current_sha[:12] or '(missing)'}"
        )
    if require_bot:
        author = str(getattr(getattr(pr, "user", None), "login", "") or "")
        if not can_update_branch(
            same_repo=is_own_repo(target.repo_full_name, task.failure.repo_full_name),
            branch=target.branch,
            author=author,
        ):
            return f"PR #{task.failure.pr_number} is not owned by the CI agent"
    return ""


def _validate_issue_target(gh: Any, task: FixTask) -> str:
    """Recheck the issue before its fix is published: why it may not be, or "".

    A detector issue is checked for its occurrence and for a fix somebody
    else linked meanwhile. A labelled issue is checked again as it was when
    the run started (:func:`request_rejection`): its label, an edit, an
    assignee, and an open pull request of somebody's that closes it
    (:func:`linked_rejection`). The base branch may have moved since the
    candidate was prepared: the PR is opened from the commit it was
    prepared on, and its own CI runs against the branch as it is then.

    The window that remains is the round trip from the last of these checks
    to the pull request's creation, plus GitHub's own lag in linking a pull
    request whose body gained a closing keyword moments ago. A human pull
    request landing inside it makes two for one issue; the bot's names
    the issue, so the cost is one duplicate a committer closes.
    """
    issue_number = task.failure.issue_number
    try:
        repo = retry_github_call(
            lambda: gh.get_repo(task.failure.repo_full_name), description=f"get {task.failure.repo_full_name}",
        )
        issue = retry_github_call(lambda: repo.get_issue(issue_number), description=f"revalidate issue #{issue_number}")
    except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
        raise TargetRevalidationFailed(
            f"Issue #{issue_number} could not be revalidated ({exc})."
        ) from exc
    try:
        if task.request is not None:
            return request_rejection(issue, task.request) or linked_rejection(repo, issue, upstream.BOT_LOGIN)
        taken = taken_rejection(issue)
    except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
        raise TargetRevalidationFailed(
            f"Issue #{issue_number} links could not be revalidated ({exc})."
        ) from exc
    if taken:
        return taken
    # A newer occurrence is the same test failing again while its fix was
    # prepared: the fix is for the test, and is still published
    # (scripts/agent_fix/issues.py records it for the newer run too).
    if parse_detector_occurrence(str(getattr(issue, "body", "") or "")) is None:
        return f"Issue #{issue_number} no longer contains a detector occurrence."
    return ""


def _validate_existing_draft_pr(
    pull: Any,
    task: FixTask,
    *,
    expected_sha: str = "",
) -> str:
    """Return why an exact occurrence PR cannot be safely reused."""
    target = task.target
    number = int(getattr(pull, "number", 0) or 0)
    label = f"PR #{number}" if number else "The existing PR"
    if str(getattr(pull, "state", "open") or "") != "open":
        return f"{label} is no longer open."
    if str(getattr(getattr(pull, "base", None), "ref", "") or "") != task.failure.base_branch:
        return f"{label} does not target {task.failure.base_branch}."
    head = getattr(pull, "head", None)
    if str(getattr(getattr(head, "repo", None), "full_name", "") or "") != target.repo_full_name:
        return f"{label} does not come from {target.repo_full_name}."
    if str(getattr(head, "ref", "") or "") != target.branch:
        return f"{label} does not use occurrence branch {target.branch}."
    head_sha = str(getattr(head, "sha", "") or "")
    if not is_full_sha(head_sha):
        return f"{label} has no valid head SHA."
    if expected_sha and head_sha != expected_sha:
        return (
            f"{label} moved from the pushed commit {expected_sha[:12]} to "
            f"{head_sha[:12]}."
        )
    return ""


def _source_label(failure: Failure) -> str:
    return failure.source.label if failure.source else "CI"


def _draft_title(task: FixTask, candidate: FixCandidate | None) -> str:
    # The agent's commit subject, which says what the change does: the job or test that failed says only what broke.
    title = prose(candidate.title, 120) if candidate is not None else ""
    if task.request is not None:
        return fit_subject(title or f"Fix issue #{task.request.number}")
    failing_check = candidate.failing_check if candidate is not None else ""
    fallback = f"{_source_label(task.failure)} failure"
    return fit_subject(title or f"Fix {failing_check or task.failure.job_name or fallback}")


def _assisted(candidate: FixCandidate | None) -> list[str]:
    """The description's last line when a session wrote the change: the description is the squash commit's message."""
    if candidate is None or candidate.action is CandidateAction.PORT:
        return []
    return ["", assisted_by()]


def _change_body(
    request: IssueRequest, candidate: FixCandidate | None, overlapping: tuple[OpenFix, ...] = (), *, left: str = "",
    beside: tuple[int, ...] = (),
) -> str:
    """A labelled issue's PR: a summary fit for the squash commit, then what a reviewer can check it against.

    First of that, the open pull requests that change the same code as
    ``candidate`` (``overlapping``, from :func:`upstream.find_overlapping_changes`):
    a reviewer decides between two changes to one function only when told of both.
    """
    lines = []
    if candidate is not None:
        lines += opening(candidate)
    lines += [f"Fixes #{request.number}", "", DETAILS, ""]
    if candidate is None:
        lines += [*_left_lines(left), "An earlier attempt prepared this branch: review its commit before merging.", ""]
    else:
        if overlapping:
            # By number and place: a pull request's title is anyone's text.
            named = ", ".join(f"#{fix.number} ({prose(fix.where, 300)})" for fix in overlapping)
            lines += [
                f"**Open pull requests that change the same code:** {named}. This change was checked without them.",
                "",
            ]
        lines += upstream.beside(tuple(number for number in beside if number not in {fix.number for fix in overlapping}))
        lines += verdict(candidate)
        lines += folded(candidate_criteria(candidate) + candidate_context(candidate, include_reasoning=True))
    # The bot's own label stands on an issue it published from a private report (``labelled._published_by_bot``).
    labelled = (
        "which it published from a report classed a bug in private" if request.promoted
        else "which a committer labelled for it"
    )
    lines += [
        "---",
        "",
        f"<sub>Written by the CI agent for #{request.number}, {labelled}. The bot never "
        "merges: this PR's CI and a committer's review decide.</sub>",
        "",
        SIGN_BEFORE_MERGE,
        *_assisted(candidate),
    ]
    return "\n".join(lines)


# On an open pull request found when a fix is published that its agent was not shown: opened since, past
# the number shown, or one the first lookup did not find.
_NOT_SHOWN = "not shown"


# On the commit of a fix opened as a draft: the label of what it did not get past (``FixCandidate.draft_why``).
DRAFT_TRAILER = "Agent-Fix-Draft"
_DRAFT_TRAILER_RE = re.compile(rf"^{DRAFT_TRAILER}: (.+)$", re.MULTILINE)
# What a recovered draft says after its label: the earlier attempt's own reason went with that attempt. Each
# opens as the draft's own line does, so that the upkeep run leaves it for a person (``comment.UNFINISHED_RE``).
_LEFT_UNFINISHED = {
    "Not proven": "no test here fails every run without the fix's change to the server and passes with it.",
    "Not approved by the bot's reviewer": "its reasons went with the attempt that made this branch.",
}


def _left_unfinished(branch: Any) -> str:
    """The label ``branch``'s head commit carries of a fix that did not get past its last round, or ""."""
    message = str(getattr(getattr(getattr(branch, "commit", None), "commit", None), "message", "") or "")
    said = _DRAFT_TRAILER_RE.search(message)
    return said.group(1).strip() if said and said.group(1).strip() in _LEFT_UNFINISHED else ""


def _left_lines(left: str) -> list[str]:
    """The line a recovered draft's details open with, for the label ``left``; none without one."""
    return [f"**{left}:** {_LEFT_UNFINISHED[left]}", ""] if left else []


def _draft_body(task: FixTask, candidate: FixCandidate | None, *, left: str = "") -> str:
    if task.request is not None:
        return _change_body(task.request, candidate, task.open_fixes, left=left, beside=task.beside)
    failure = task.failure
    # A patch's own two paragraphs first (agent._OPENING). An upstream commit has its own message.
    opens = opening(candidate) if candidate is not None and candidate.action is CandidateAction.PATCH else []
    lines = [*opens]
    if failure.issue_number:
        lines += [f"Fixes #{failure.issue_number}", ""]
    if opens:
        lines += [DETAILS, ""]
    description = prose(failure.description, 2_000) if failure.description else (
        f"`{failure.job_name}` failed in a {_source_label(failure)} run."
    )
    lines += [f"{description} [See the run]({failure.run_url}).", ""]
    if candidate is not None:
        lines += verdict(candidate)
        lines += upstream.beside(task.beside)
    lines += _left_lines(left)
    if candidate is not None and task.open_fixes:
        # By number: a pull request's title is anyone's text.
        shown = ", ".join(f"#{fix.number}" for fix in task.open_fixes if fix.where != _NOT_SHOWN)
        unseen = ", ".join(f"#{fix.number}" for fix in task.open_fixes if fix.where == _NOT_SHOWN)
        lines += [
            "**Open pull requests for the same test:** "
            + ", ".join(f"#{fix.number}" for fix in task.open_fixes) + "."
            + (f" The agent was shown {shown} and did not find this failure's fix there." if shown else "")
            + (f" It was not shown {unseen}." if unseen else ""),
            "",
        ]
    if candidate and candidate.also_touches:
        # In code, unlinked: an open PR GitHub links to an issue keeps it
        # from a fix of its own, and this one has not shown it fixes them.
        touched = ", ".join(f"`#{number}`" for number in candidate.also_touches)
        one = len(candidate.also_touches) == 1
        lines += [
            f"It also changes the {'test of issue' if one else 'tests of issues'} {touched}, "
            f"without showing that it fixes {'it' if one else 'them'}.",
            "",
        ]
    if candidate is not None and candidate.action is CandidateAction.PORT:
        lines += [f"**Upstream fix:** `{candidate.port_commit}`", ""]
    if candidate is not None:
        lines += folded(candidate_context(candidate, include_reasoning=True))
    note = ""
    if candidate is None:
        note = " An earlier attempt prepared this branch: review its commit before merging."
    elif candidate.action is CandidateAction.PORT:
        note = " The cherry-pick keeps the upstream commit's author and message."
    lines += [
        "---",
        "",
        f"<sub>Prepared by the CI agent, which never merges. This PR's CI and a maintainer's "
        f"review decide.{note}</sub>",
        "",
        SIGN_BEFORE_MERGE,
        *_assisted(candidate),
    ]
    return "\n".join(lines)


def _opened(
    task: FixTask,
    candidate: FixCandidate | None,
    pull: Any,
    *,
    commit_sha: str = "",
) -> FixResult:
    head_sha = str(
        getattr(getattr(pull, "head", None), "sha", "") or ""
    )
    return FixResult(
        kind=ResultKind.OPENED,
        summary=f"Opened PR #{int(pull.number)} for review and normal CI.",
        task=task,
        candidate=candidate,
        commit_sha=commit_sha or head_sha,
        pr_number=int(pull.number),
        pr_url=str(getattr(pull, "html_url", "") or ""),
    )


def _refused(
    task: FixTask,
    candidate: FixCandidate | None,
    summary: str,
) -> FixResult:
    return FixResult(
        kind=ResultKind.REFUSED,
        summary=summary,
        task=task,
        candidate=replace(candidate, summary=summary) if candidate is not None else None,
    )


def _failed(
    task: FixTask,
    candidate: FixCandidate | None,
    summary: str,
    *,
    commit_sha: str = "",
) -> FixResult:
    return FixResult(
        kind=ResultKind.FAILED,
        summary=summary,
        task=task,
        candidate=candidate,
        commit_sha=commit_sha,
    )
