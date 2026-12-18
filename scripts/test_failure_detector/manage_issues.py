"""Create or update GitHub issues for detected test failures.

Dedup, occurrence counting, and idempotency are owned by
:class:`scripts.common.issue_dedup.IssueDedupPublisher`; the test-failure-
specific title/body/comment rendering lives in
:mod:`scripts.test_failure_detector.issue_renderer`. The running list of
failing environments is carried forward across recurrences via the publisher's
``body_transform`` hook so it can read and edit the previously published body.

A failure that would open an issue is first looked up in the target's
history (:func:`fixed_since`): the run tested one commit, and the branch may
have gained the fix by the time the run is read. A commit that names the test
holds the issue; one that may be the fix is named in it.

A recurrence is also noted on the bot's own open pull request for the issue,
when there is one (:func:`note_recurrence`): the fix dispatcher skips an issue
an open pull request links, so without the note nothing would show a reviewer
of that pull request that the failure came back.
"""

from __future__ import annotations

import logging
import tempfile
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable

from github import Github

from scripts.agent_fix.issue_state import open_linked_prs
from scripts.agent_fix.models import FailedTest
from scripts.agent_fix.prior_fixes import find_prior_fixes
from scripts.common.git_clone import is_full_sha, shallow_clone_at_sha
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN
from scripts.common.issue_dedup import IssueDedupPublisher
from scripts.common.proc import default_branch_ref
from scripts.test_failure_detector import issue_renderer
from scripts.test_failure_detector.job_failures import JobFailure
from scripts.test_failure_detector.parse_failures import UniqueFailure

logger = logging.getLogger(__name__)

# The detector runs ~23 hours after the Daily CI it analyzes, so a failure can
# be fixed (and its issue closed) in between. One day covers that gap; a longer
# window would suppress genuine recurrences.
CLOSED_ISSUE_LOOKBACK = timedelta(days=1)

# Ends the note a recurrence leaves on the bot's open pull request for the
# issue: one note per pull request, however many runs see the failure again.
SEEN_AGAIN_MARKER = f"<!-- {issue_renderer.MARKER_NAMESPACE}:seen-again -->"


def process_failures(
    gh: Github,
    repo_full_name: str,
    failures: list[UniqueFailure],
    *,
    run_id: int | None = None,
    job_failures: list[JobFailure] | None = None,
    tested_sha: str = "",
    branch: str = "",
) -> dict[str, int]:
    """Create or update GitHub issues for each unique failure.

    ``run_id``, when supplied, is used as the dedup idempotency key so a
    re-triggered cron analyzing the same CI run does not inflate the
    occurrence counter or post a duplicate comment.

    ``tested_sha`` and ``branch`` are the commit the run tested and the branch
    it was on. With them, a test failure that would open an issue is not filed
    when the branch has since gained a fix that names its test, and its issue
    names the commits that may fix it otherwise (:func:`fixed_since`).

    Returns a summary dict with counts:
    ``{created, updated, skipped, skipped_closed, skipped_fixed, errors}``.
    ``skipped_closed`` counts failures whose matching issue was recently
    closed (the failure was likely already fixed), ``skipped_fixed`` those a
    commit fixed after the run. ``errors`` counts failures whose issue could
    not be processed; they are logged and skipped so one bad failure cannot
    abort the rest of the batch.
    """
    publisher = IssueDedupPublisher(
        gh,
        marker_namespace=issue_renderer.MARKER_NAMESPACE,
        # Opt in to recently-closed suppression: the detector lags the Daily CI,
        # so an already-fixed failure must not be re-filed.
        closed_lookback=CLOSED_ISSUE_LOOKBACK,
        filter_label=issue_renderer.LABEL_NAME,
    )
    idempotency_key = str(run_id) if run_id is not None else None
    bot_login = f"{APP_LOGIN}[bot]"

    summary = {"created": 0, "updated": 0, "skipped": 0, "skipped_closed": 0, "skipped_fixed": 0, "errors": 0}
    # The target's history, cloned when the first new issue is about to be
    # opened: most runs only update issues, and need none.
    scratch = tempfile.TemporaryDirectory()
    history: list[str] = []

    def fixed_by(failure: UniqueFailure, renderer: Any) -> str:
        if not history:
            history.append(_history(repo_full_name, branch, tested_sha, Path(scratch.name) / "repo"))
        if not history[0]:
            return ""
        # What may be a fix is for the issue to say: it is opened next.
        fix, renderer.possible_fixes = fixed_since(history[0], failure)
        return fix

    def upsert_test(failure: UniqueFailure) -> tuple[str, str]:
        # The render and body_transform hooks are coupled (they share the set
        # of newly failing environments), so they come from one renderer.
        renderer = issue_renderer.renderer_for(failure)
        return publisher.upsert(
            repo_full_name,
            fingerprint=issue_renderer.fingerprint_for(failure),
            render=renderer.render,
            idempotency_key=idempotency_key,
            body_transform=renderer.merge_environments,
            # A test without an issue of its own joins the open issue of
            # another test of its file that failed with the same error.
            same_as=renderer.same_cause,
            already_fixed=partial(fixed_by, failure, renderer),
            # The title is unchanged by the switch to hashed fingerprints, so
            # an exact title match adopts issues from the old raw-fingerprint
            # scheme and re-stamps them instead of creating duplicates.
            title_fallback=issue_renderer.title_for(failure),
        )

    def upsert_job(failure: JobFailure) -> tuple[str, str]:
        # No title fallback: job issues have no legacy scheme to adopt, and a
        # title match would adopt any user's issue that copies the title.
        return publisher.upsert(
            repo_full_name,
            fingerprint=issue_renderer.job_fingerprint_for(failure),
            render=partial(issue_renderer.render_job_issue, failure),
            idempotency_key=idempotency_key,
        )

    work: list[tuple[str, Callable[[], tuple[str, str]]]] = [
        *((failure.display_name, partial(upsert_test, failure)) for failure in failures),
        *((f"job {failure.job}", partial(upsert_job, failure)) for failure in job_failures or ()),
    ]
    for display_name, upsert in work:
        # Isolate each failure: a raised exception (e.g. a GitHub API error that
        # outlasts retries, or an unexpected upsert action) must not abort the
        # loop and silently drop every remaining failure. Log it, count it, and
        # move on so the rest of the batch is still processed.
        try:
            action, url = upsert()
            if action == "created":
                logger.info("Created issue for %s: %s", display_name, url)
                summary["created"] += 1
            elif action == "updated":
                logger.info("Updated issue for %s: %s", display_name, url)
                summary["updated"] += 1
                if run_id is not None:
                    note_recurrence(gh, repo_full_name, int(url.rstrip("/").rsplit("/", 1)[-1]), run_id, bot_login)
            elif action == "skipped-duplicate":
                logger.info("Skipped duplicate for %s: %s", display_name, url)
                summary["skipped"] += 1
            elif action == "skipped-recently-closed":
                logger.info(
                    "Skipped %s (issue recently closed): %s",
                    display_name, url,
                )
                summary["skipped_closed"] += 1
            elif action == "skipped-already-fixed":
                logger.info("Skipped %s (fixed since the run by %s)", display_name, url)
                summary["skipped_fixed"] += 1
            else:
                raise RuntimeError(f"Unexpected upsert action: {action}")
        except Exception:
            logger.warning(
                "Failed to process failure %s; skipping it",
                display_name, exc_info=True,
            )
            summary["errors"] += 1
            continue
    scratch.cleanup()

    logger.info(
        "Done. Created %d, updated %d, skipped %d, skipped-closed %d, skipped-fixed %d, errored %d issue(s).",
        summary["created"], summary["updated"], summary["skipped"],
        summary["skipped_closed"], summary["skipped_fixed"], summary["errors"],
    )
    return summary


def _history(repo_full_name: str, branch: str, tested_sha: str, dest: Path) -> str:
    """A clone of the target at the commit the run tested, or "" when there is no history to search.

    Only a run of the default branch has one: what that branch has gained
    since the commit is then what was merged after the run. A fix there is
    no fix on a release branch until it is backported.
    """
    if not is_full_sha(tested_sha) or not shallow_clone_at_sha(repo_full_name, dest, tested_sha):
        return ""
    return str(dest) if default_branch_ref(str(dest)) == f"origin/{branch}" else ""


def fixed_since(repo_dir: str, failure: UniqueFailure) -> tuple[str, tuple[tuple[str, str], ...]]:
    """What fixed ``failure``'s test after the commit checked out in ``repo_dir``, and what may have.

    Both are among what the fix bot's search for an existing fix
    (:mod:`scripts.agent_fix.prior_fixes`) finds in the commits the default
    branch has gained. The first is a commit that names the test, or "": its
    issue is not filed. The second are the other commits found, each as its
    short id and subject: one that changes the test's file and calls itself a
    fix may be for another test of the file, so it holds nothing, and the
    issue names it for a reader to judge. They are empty when the first is
    found.
    """
    test = FailedTest.from_report(failure.test_name, failure.test_file)
    fixes = [fix for fix in find_prior_fixes(repo_dir, (test,)) or () if not fix.on_target]
    for fix in fixes:
        if any(reason.startswith("names the test ") for reason in fix.reasons):
            return f"{fix.sha[:12]} {fix.subject}", ()
    return "", tuple((fix.sha[:12], fix.subject) for fix in fixes)


def note_recurrence(gh: Any, repo_full_name: str, issue_number: int, run_id: int, bot_login: str) -> None:
    """Say on the bot's open pull request for issue ``issue_number`` that its failure was seen again in ``run_id``.

    The issue itself got its "failed again" comment, and gets one for every
    later run. The pull request gets one note, whose marker ends it: a
    comment of the bot's ending in it means the pull request was told, and
    nothing more is posted there. A note that cannot be posted is logged and
    no more: the issue is updated, which is what the detector is for.
    """
    try:
        repo = retry_github_call(lambda: gh.get_repo(repo_full_name), retries=2, description=f"get {repo_full_name}")
        issue = retry_github_call(
            lambda: repo.get_issue(issue_number), retries=2, description=f"get issue #{issue_number}",
        )
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for number in open_linked_prs(issue, by=bot_login):
            # A pull request's comments are an issue's, to the API.
            pull = retry_github_call(lambda: repo.get_issue(number), retries=2, description=f"get #{number}")
            comments = retry_github_call(
                lambda: list(pull.get_comments()), retries=2, description=f"read #{number}'s comments",
            )
            if any(
                str(getattr(getattr(comment, "user", None), "login", "") or "") == bot_login
                and str(getattr(comment, "body", "") or "").rstrip().endswith(SEEN_AGAIN_MARKER)
                for comment in comments
            ):
                continue
            body = (
                f"The failure #{issue_number} records was seen again on {today}, in "
                f"[run {run_id}](https://github.com/{repo_full_name}/actions/runs/{run_id}). "
                "This pull request is still the open fix for it.\n\n" + SEEN_AGAIN_MARKER
            )
            retry_github_call(lambda: pull.create_comment(body), retries=2, description=f"note the recurrence on #{number}")
            logger.info("Noted run %d on #%d, the open fix for issue #%d", run_id, number, issue_number)
    except Exception:  # noqa: BLE001 - the issue is updated; the note on the pull request is a courtesy
        logger.warning("Could not note run %d on the open fix for issue #%d", run_id, issue_number, exc_info=True)
