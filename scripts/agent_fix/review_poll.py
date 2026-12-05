"""Find the bot's pull requests whose review comments wait for an answer, and start their revision.

Run from the comment poller (:mod:`scripts.agent_fix.comment_poll`), on its
schedule. For each open pull request the bot opened into the default branch,
a thread that is unanswered (:mod:`scripts.agent_fix.review`) dispatches
``agent-fix-review.yml``, which does the work. The poller is only the trigger.

There is no state of its own. A revision in flight is a queued or running
run of that workflow for the pull request, found by its title. A run that
fails leaves the threads unanswered, so the next pass starts another,
``MAX_FAILED_ATTEMPTS`` times in all for one request: failed runs are
counted from the newest unanswered comment, so a maintainer who replies
again is heard again. A run that ended well answered what it took up, and
counts for nothing against what it left for the next: the threads past the
cap. The pull request's runs are read from the hour before that comment, every
pull request's together, so however many other revisions ran in between, its
own are seen. Past ``_MAX_RUNS`` of them it waits, rather than count short and
try again, until a newer comment moves the window past them.
"""

from __future__ import annotations

import itertools
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from scripts.agent_fix import review, upstream
from scripts.agent_fix.github_runs import FAILED_RUN_CONCLUSIONS, timestamp
from scripts.agent_fix.models import MAX_FAILED_ATTEMPTS, ReviewThread
from scripts.agent_fix.policy import CHANGE_BRANCH_PREFIX
from scripts.backport.sweep_graphql import GitHubGraphQLClient
from scripts.common.github_client import retry_github_call

logger = logging.getLogger(__name__)

REVIEW_WORKFLOW = "agent-fix-review.yml"
# The most of the workflow's runs read for one pull request, from the hour before its newest comment. They are
# every pull request's runs, and the pull request's own can be behind any number of the others. GitHub lists at most
# 1,000 runs for a query by date, so one more than this must fit in that to show that some were left out.
_MAX_RUNS = 999

DispatchFn = Callable[[str, int], None]
"""(repo_full_name, pr_number) -> None."""


def run_title(repo_full_name: str, pr_number: int) -> str:
    """The review workflow's run-name for one pull request; the workflow must render the same."""
    return f"Address review comments on {repo_full_name}#{pr_number}"


def poll_once(
    gh: Any,
    gql: GitHubGraphQLClient,
    agent_gh: Any,
    *,
    target_repo: str,
    agent_repo: str,
    dispatch: DispatchFn,
    authorize: Callable[[str], bool] | None = None,
) -> int:
    """Start a revision for each of the bot's pull requests that waits for one; return how many.

    ``gh`` and ``gql`` read the target repository; ``agent_gh`` reads the
    review workflow's runs in the agent repository.
    """
    repo = retry_github_call(lambda: gh.get_repo(target_repo), retries=3, description=f"get {target_repo}")
    # Not its pull requests for labelled issues: those are revised when a committer asks (``@valkeyrie-ops address``).
    numbers = [
        int(pull["number"]) for pull in upstream.bot_pulls(repo, upstream.BOT_LOGIN, str(repo.default_branch), "open")
        if not str(pull["headRefName"]).startswith(CHANGE_BRANCH_PREFIX)
    ]
    # None of these is for a labelled issue, so one check of the team's members serves them all.
    authorized = authorize or review.team_member(gh)
    dispatched = 0
    for number in numbers:
        try:
            pr = retry_github_call(lambda: repo.get_pull(number), retries=3, description=f"get PR #{number}")
            if review.not_revisable(pr, repo):
                continue
            threads = review.unanswered_threads(gql, target_repo, number, authorized)
            if not threads:
                continue
            asked = max(thread.asked_at for thread in threads)
            runs = _recent_runs(agent_gh, agent_repo, since=asked)
            if runs is None:
                # Not an info line like the others: nothing answers the comment until a newer one moves the window.
                logger.warning(
                    "Not starting a revision of %s#%d: the review workflow has more than %d runs since the hour "
                    "before its newest comment (%s), too many to find its own; it waits for a newer comment",
                    target_repo, number, _MAX_RUNS, asked,
                )
                continue
            waiting = why_not_started(threads, [run for run in runs if _title(run) == run_title(target_repo, number)])
            if waiting:
                logger.info("Not starting a revision of %s#%d: %s", target_repo, number, waiting)
                continue
            dispatch(target_repo, number)
            logger.info("Started a revision of %s#%d for %d review thread(s)", target_repo, number, len(threads))
            dispatched += 1
        except Exception as exc:  # noqa: BLE001 - one pull request must not stop the others
            logger.warning("Skipping the review of %s#%d after error: %s", target_repo, number, exc)
    return dispatched


def why_not_started(threads: tuple[ReviewThread, ...], runs: list[Any]) -> str:
    """Why no revision is started for ``threads`` given the pull request's own ``runs``; "" when one is."""
    if any(str(getattr(run, "status", "") or "") != "completed" for run in runs):
        return "one is queued or running"
    asked = max(timestamp(thread.asked_at) for thread in threads)
    # A run that failed after the request left it unanswered. One that ended well answered what it took up, and
    # what it left (the threads past the cap) is the next run's.
    attempts = sum(
        1 for run in runs
        if timestamp(getattr(run, "created_at", None)) > asked
        and str(getattr(run, "conclusion", "") or "") in FAILED_RUN_CONCLUSIONS
    )
    if attempts >= MAX_FAILED_ATTEMPTS:
        return f"{attempts} attempts since the last comment ended without an answer"
    return ""


def dispatch_review(agent_gh: Any, *, agent_repo: str, ref: str) -> DispatchFn:
    """Build a dispatcher that starts the review workflow in the agent repository."""

    def _dispatch(repo_full_name: str, pr_number: int) -> None:
        workflow = agent_gh.get_repo(agent_repo).get_workflow(REVIEW_WORKFLOW)
        dispatched = retry_github_call(
            lambda: workflow.create_dispatch(ref, {"repo": repo_full_name, "pr": str(pr_number)}),
            retries=2,
            description=f"dispatch {REVIEW_WORKFLOW} for {repo_full_name}#{pr_number}",
        )
        if not dispatched:
            raise RuntimeError(f"{agent_repo}/{REVIEW_WORKFLOW}@{ref} rejected the dispatch")

    return _dispatch


def _recent_runs(agent_gh: Any, agent_repo: str, *, since: str) -> list[Any] | None:
    """The review workflow's runs created from the hour before ``since`` (ISO 8601), newest first.

    Attempts are counted from that comment, and a run in flight for it may
    have started a little before it: the hour before covers one (the
    workflow's jobs time out within it). The window is a full timestamp, not
    a date, so a newer comment on the same day moves it. None when there are
    more than ``_MAX_RUNS``: some of them were not read.
    """
    workflow = retry_github_call(
        lambda: agent_gh.get_repo(agent_repo).get_workflow(REVIEW_WORKFLOW),
        retries=3,
        description=f"get workflow {REVIEW_WORKFLOW}",
    )
    asked = timestamp(since)
    created = (datetime.fromtimestamp(asked, timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ") if asked else ""
    runs = retry_github_call(
        lambda: list(
            itertools.islice(workflow.get_runs(created=f">={created}") if created else workflow.get_runs(), _MAX_RUNS + 1)
        ),
        retries=3,
        description="list review runs",
    )
    return None if len(runs) > _MAX_RUNS else runs


def _title(run: Any) -> str:
    return str(getattr(run, "display_title", "") or "")
