"""Find the bot's pull requests whose review comments wait for an answer, and start their revision.

Run from the comment poller (:mod:`scripts.agent_fix.comment_poll`), on its
schedule. For each open pull request the bot opened into the default branch,
a thread that is unanswered (:mod:`scripts.agent_fix.review`) dispatches
``agent-fix-review.yml``, which does the work. The poller is only the trigger.

There is no state of its own. A revision in flight is a queued or running
run of that workflow for the pull request, found by its title. A run that
ends without answering leaves the threads unanswered, so the next pass
starts another, ``MAX_FAILED_ATTEMPTS`` times in all for one request: runs
are counted from the newest unanswered comment, so a maintainer who replies
again is heard again.
"""

from __future__ import annotations

import itertools
import logging
from typing import Any, Callable

from scripts.agent_fix import review, upstream
from scripts.agent_fix.github_runs import timestamp
from scripts.agent_fix.models import MAX_FAILED_ATTEMPTS, ReviewThread
from scripts.agent_fix.policy import CHANGE_BRANCH_PREFIX
from scripts.backport.sweep_graphql import GitHubGraphQLClient
from scripts.common.github_client import retry_github_call

logger = logging.getLogger(__name__)

REVIEW_WORKFLOW = "agent-fix-review.yml"
# How far back the workflow's runs are read: a few a day at most.
_MAX_RUNS = 100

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
    runs: list[Any] | None = None
    dispatched = 0
    for number in numbers:
        try:
            pr = retry_github_call(lambda: repo.get_pull(number), retries=3, description=f"get PR #{number}")
            if review.not_revisable(pr, repo):
                continue
            threads = review.unanswered_threads(gql, target_repo, number, authorized)
            if not threads:
                continue
            if runs is None:
                runs = _recent_runs(agent_gh, agent_repo)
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
    # A run that finished after the request and left it unanswered failed it.
    attempts = sum(1 for run in runs if timestamp(getattr(run, "created_at", None)) > asked)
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


def _recent_runs(agent_gh: Any, agent_repo: str) -> list[Any]:
    workflow = retry_github_call(
        lambda: agent_gh.get_repo(agent_repo).get_workflow(REVIEW_WORKFLOW),
        retries=3,
        description=f"get workflow {REVIEW_WORKFLOW}",
    )
    return retry_github_call(
        lambda: list(itertools.islice(workflow.get_runs(), _MAX_RUNS)),
        retries=3,
        description="list review runs",
    )


def _title(run: Any) -> str:
    return str(getattr(run, "display_title", "") or "")
