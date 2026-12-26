"""Create or update GitHub issues for detected test failures.

Dedup, occurrence counting, and idempotency are owned by
:class:`scripts.common.issue_dedup.IssueDedupPublisher`; the test-failure-
specific title/body/comment rendering lives in
:mod:`scripts.test_failure_detector.issue_renderer`. The running list of
failing environments is carried forward across recurrences via the publisher's
``body_transform`` hook so it can read and edit the previously published body.

A new issue says what else is known about its failure, as notes
(:func:`_add_notes`): the open issues of other tests it may be another
sighting of, and the commits merged since the run that may already fix it.
Nothing is decided on either. A failure always gets the issue of its own
test, which the fix bot reads the run and the test from.

A recurrence is also noted on the bot's own open pull request for the issue,
when there is one (:func:`note_recurrence`): the fix dispatcher skips an issue
an open pull request links, so without the note nothing would show a reviewer
of that pull request that the failure came back.
"""

from __future__ import annotations

import logging
import re
import tempfile
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable

from github import Github

from scripts.agent_fix.issue_state import open_linked_prs
from scripts.agent_fix.models import FailedTest
from scripts.agent_fix.prior_fixes import _NOT_A_FIX_RE, MAX_SHOWN, find_prior_fixes
from scripts.common.git_clone import is_full_sha, shallow_clone_at_sha
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_BOT_LOGIN
from scripts.common.issue_dedup import IssueContent, IssueDedupPublisher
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
    it was on. With them, a new test-failure issue names the commits merged
    since that may fix it.

    Returns a summary dict with counts:
    ``{created, updated, skipped, skipped_closed, errors}``. ``skipped_closed``
    counts failures whose matching issue was recently closed (the failure was
    likely already fixed). ``errors`` counts failures whose issue could not be
    processed; they are logged and skipped so one bad failure cannot abort the
    rest of the batch.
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
    bot_login = APP_BOT_LOGIN

    summary = {"created": 0, "updated": 0, "skipped": 0, "skipped_closed": 0, "errors": 0}
    # What a new issue's notes are worked out from, fetched when the first
    # new issue is about to be opened: most runs only update issues.
    with tempfile.TemporaryDirectory() as scratch:
        known = _Known(gh, repo_full_name, branch, tested_sha, Path(scratch) / "repo")

        def upsert_test(failure: UniqueFailure) -> tuple[str, str]:
            # The render and body_transform hooks are coupled (they share the set
            # of newly failing environments), so they come from one renderer.
            renderer = issue_renderer.renderer_for(failure)

            def render(marker: str, occurrences: int) -> IssueContent:
                # The publisher renders a first occurrence only to open an issue.
                if occurrences == 1:
                    _add_notes(renderer, failure, known)
                return renderer.render(marker, occurrences)

            action, url = publisher.upsert(
                repo_full_name,
                fingerprint=issue_renderer.fingerprint_for(failure),
                render=render,
                idempotency_key=idempotency_key,
                body_transform=renderer.merge_environments,
                # The title is unchanged by the switch to hashed fingerprints, so
                # an exact title match adopts issues from the old raw-fingerprint
                # scheme and re-stamps them instead of creating duplicates.
                title_fallback=issue_renderer.title_for(failure),
            )
            if action == "created":
                # A later failure of this run may be the same fault as this one.
                known.opened(int(url.rstrip("/").rsplit("/", 1)[-1]), failure)
            return action, url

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
                else:
                    raise RuntimeError(f"Unexpected upsert action: {action}")
            except Exception:
                logger.warning(
                    "Failed to process failure %s; skipping it",
                    display_name, exc_info=True,
                )
                summary["errors"] += 1
                continue

    logger.info(
        "Done. Created %d, updated %d, skipped %d, skipped-closed %d, errored %d issue(s).",
        summary["created"], summary["updated"], summary["skipped"],
        summary["skipped_closed"], summary["errors"],
    )
    return summary


class _Known:
    """What the notes of a run's new issues are worked out from, each fetched once and only when first needed.

    ``open_failures`` are the open test-failure issues, each as its number and
    the test file and error it was opened with, and after them the issues this
    run has opened. ``history`` is a clone of the target at the commit the run
    tested, or "" when there is no history to search. Only a run of the default
    branch has one: what that branch has gained since the commit is then what
    was merged after the run, and a fix there is no fix on a release branch
    until it is backported.
    """

    def __init__(self, gh: Any, repo_full_name: str, branch: str, tested_sha: str, dest: Path) -> None:
        self._gh, self._repo_full_name = gh, repo_full_name
        self._branch, self._tested_sha, self._dest = branch, tested_sha, dest
        self._open_failures: list[tuple[int, str, str]] | None = None
        self._history: str | None = None

    @property
    def open_failures(self) -> list[tuple[int, str, str]]:
        if self._open_failures is None:
            repo = retry_github_call(
                lambda: self._gh.get_repo(self._repo_full_name), retries=2, description=f"get {self._repo_full_name}",
            )
            issues = retry_github_call(
                lambda: list(repo.get_issues(state="open", labels=[issue_renderer.LABEL_NAME])),
                retries=2, description="list open test-failure issues",
            )
            self._open_failures = [
                (int(issue.number), *issue_renderer.recorded_failure(str(issue.body or ""))) for issue in issues
            ]
        return self._open_failures

    def opened(self, number: int, failure: UniqueFailure) -> None:
        """Count the issue this run opened for ``failure`` among the open ones, once they have been listed."""
        if self._open_failures is not None:
            self._open_failures.append((number, failure.test_file, failure.error))

    @property
    def history(self) -> str:
        if self._history is None:
            cloned = is_full_sha(self._tested_sha) and shallow_clone_at_sha(
                self._repo_full_name, self._dest, self._tested_sha,
            )
            on_default = cloned and default_branch_ref(str(self._dest)) == f"origin/{self._branch}"
            self._history = str(self._dest) if on_default else ""
        return self._history


def _add_notes(renderer: Any, failure: UniqueFailure, known: _Known) -> None:
    """Give the renderer of a new issue the notes the issue carries.

    A note is a hint and changes nothing about what is filed, so one that
    cannot be worked out is left out: the issue is opened without it.
    """
    try:
        renderer.same_fault = issue_renderer.same_fault_as(failure, known.open_failures)
    except Exception:  # noqa: BLE001 - the issue is what the detector is for; the note is a courtesy
        logger.warning("Could not look for the same fault as %s", failure.display_name, exc_info=True)
    try:
        renderer.possible_fixes = possible_fixes(known.history, failure) if known.history else ()
    except Exception:  # noqa: BLE001 - as above
        logger.warning("Could not look for a fix of %s", failure.display_name, exc_info=True)


# What a commit's subject calls itself when it fixes a failure.
_FIX_WORDS_RE = re.compile(r"\b(?:flak\w*|deflake\w*|fix\w*|race|timing|timeout|unstable test)\b", re.IGNORECASE)


def possible_fixes(repo_dir: str, failure: UniqueFailure) -> tuple[tuple[str, str], ...]:
    """The commits that may fix ``failure``'s test, merged after the commit checked out in ``repo_dir``.

    They are among what the fix bot's search of history
    (:mod:`scripts.agent_fix.prior_fixes`) lists of the commits the default
    branch has gained: one whose message names the test, or that changes its
    file and calls itself a fix. The fix bot's agent reads that whole list;
    a new issue has no reader to choose from it, so only these are named,
    ``MAX_SHOWN`` at most: the ones that name the test, then the newest. Not
    one that names only the first words of the test's name, which the test
    beside it may share. Each is its short id and subject. None is known to
    fix the failure: a commit that names the test may be the revert of its
    fix, and one that changes its file may be for another test.
    """
    test = FailedTest.from_report(failure.test_name, failure.test_file)
    fixes = [
        fix for fix in find_prior_fixes(repo_dir, (test,))
        if not fix.on_target and (fix.named or (fix.changed and _calls_itself_a_fix(fix.subject)))
    ]
    return tuple((fix.sha[:12], fix.subject) for fix in sorted(fixes, key=lambda fix: not fix.named)[:MAX_SHOWN])


def _calls_itself_a_fix(subject: str) -> bool:
    """Whether a commit's subject says it fixes a failure, and not typos."""
    return bool(_FIX_WORDS_RE.search(subject)) and not _NOT_A_FIX_RE.search(subject)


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
