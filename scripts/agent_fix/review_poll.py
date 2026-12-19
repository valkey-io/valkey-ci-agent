"""Find the bot's pull requests whose review comments wait for an answer, and start their revision.

Run from the comment poller (:mod:`scripts.agent_fix.comment_poll`), on its
schedule. For each open pull request the bot opened into the default branch,
a thread or a review's summary that is unanswered (:mod:`scripts.agent_fix.review`)
dispatches ``agent-fix-review.yml``, which does the work. The poller is only the trigger.

There is no state of its own. A revision in flight is a queued or running
run of that workflow for the pull request, found by its title. A run that
fails leaves the threads unanswered, so the next pass starts another,
``MAX_FAILED_ATTEMPTS`` times in all for one request: failed runs are
counted from the newest unanswered comment, so a maintainer who replies
again is heard again. A run that ended well answered what it took up, and
counts for nothing against what it left for the next: the threads past the
cap. The runs are every pull request's together, read once a pass from before
the oldest comment that waits, so however many other revisions ran in between,
a pull request's own are seen. Past ``_MAX_RUNS`` of them, a pull request whose
comment is older than the ones read waits, rather than count short and try
again, until a newer comment moves its window past them.
"""

from __future__ import annotations

import itertools
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from scripts.agent_fix import review, upstream
from scripts.agent_fix.ci_job import JOB_MINUTES
from scripts.agent_fix.github_runs import FAILED_RUN_CONCLUSIONS, timestamp
from scripts.agent_fix.models import MAX_FAILED_ATTEMPTS, ReviewThread
from scripts.agent_fix.policy import CHANGE_BRANCH_PREFIX
from scripts.backport.sweep_graphql import GitHubGraphQLClient
from scripts.common.github_client import retry_github_call

logger = logging.getLogger(__name__)

REVIEW_WORKFLOW = "agent-fix-review.yml"
# The most of the workflow's runs read in a pass. They are every pull request's runs, and a pull request's own can
# be behind any number of the others. GitHub lists at most 1,000 runs for a query by date, so one more than this
# must fit in that to show that some were left out.
_MAX_RUNS = 999
# How long before a comment a revision still queued or running may have started: its fix job's limit, and an
# hour for the jobs around it and the queue.
_IN_FLIGHT = timedelta(minutes=JOB_MINUTES + 60)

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
    # The first page of the search is enough here: a review comment updates its pull request, which puts it first.
    numbers = [
        int(pull["number"]) for pull in upstream.bot_pulls(repo, upstream.BOT_LOGIN, str(repo.default_branch))
        if not str(pull["headRefName"]).startswith(CHANGE_BRANCH_PREFIX)
    ]
    # None of these is for a labelled issue, so one check of the team's members serves them all.
    authorized = authorize or review.team_member(gh)
    asking: list[tuple[int, tuple[ReviewThread, ...]]] = []
    for number in numbers:
        try:
            pr = retry_github_call(lambda: repo.get_pull(number), retries=3, description=f"get PR #{number}")
            if review.not_revisable(pr, repo):
                continue
            threads = review.unanswered_threads(gql, target_repo, pr, authorized)
            if threads:
                asking.append((number, threads))
        except Exception as exc:  # noqa: BLE001 - one pull request must not stop the others
            logger.warning("Skipping the review of %s#%d after error: %s", target_repo, number, exc)
    if not asking:
        return 0
    # The runs are every pull request's: read once, from before the oldest of the comments that wait.
    oldest = min((max(thread.asked_at for thread in threads) for _number, threads in asking), key=timestamp)
    runs, read_after = _recent_runs(agent_gh, agent_repo, since=oldest)
    dispatched = 0
    for number, threads in asking:
        try:
            asked = max(thread.asked_at for thread in threads)
            if _window_start(asked) <= read_after:
                # Not an info line like the others: nothing answers the comment until a newer one moves the window.
                logger.warning(
                    "Not starting a revision of %s#%d: the review workflow has more than %d runs since before "
                    "its newest comment (%s), too many to find its own; it waits for a newer comment",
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


def _window_start(asked: str) -> float:
    """From when a pull request's runs must be known, for a newest comment made at ``asked`` (ISO 8601).

    Attempts are counted from that comment, and a run still queued or
    running for the pull request may have started ``_IN_FLIGHT`` before it.
    A time that cannot be read is from the first run.
    """
    made = timestamp(asked)
    return made - _IN_FLIGHT.total_seconds() if made else 0.0


def _recent_runs(agent_gh: Any, agent_repo: str, *, since: str) -> tuple[list[Any], float]:
    """The review workflow's runs from the window of a comment made at ``since``, newest first, and the time
    after which every run is among them.

    The window is a full timestamp, not a date, so a newer comment on the
    same day moves it. With more than ``_MAX_RUNS`` runs in it, the newest
    are read, and that time is when the oldest of them was created.
    """
    workflow = retry_github_call(
        lambda: agent_gh.get_repo(agent_repo).get_workflow(REVIEW_WORKFLOW),
        retries=3,
        description=f"get workflow {REVIEW_WORKFLOW}",
    )
    start = _window_start(since)
    created = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if start else ""
    runs = retry_github_call(
        lambda: list(
            itertools.islice(workflow.get_runs(created=f">={created}") if created else workflow.get_runs(), _MAX_RUNS + 1)
        ),
        retries=3,
        description="list review runs",
    )
    if len(runs) > _MAX_RUNS:
        return runs[:_MAX_RUNS], timestamp(runs[_MAX_RUNS - 1].created_at)
    return runs, start - 1


def _title(run: Any) -> str:
    return str(getattr(run, "display_title", "") or "")
