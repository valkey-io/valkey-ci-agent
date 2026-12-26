"""Poll release branches and run a backport sweep when no sweep PR is open.

The daily sweep tops a rolling backport PR up with every validated cherry-pick
the board lists, then waits for the next cron tick. When that PR merges, the
next batch of board candidates is not picked up until the following day.

This poller closes that gap without per-branch workflow files or cross-repo
dispatch. For each registered ``{repo, branch}`` it applies one rule:

    If an open sweep PR already exists for the branch, do nothing -- a human is
    reviewing it and we must not pile more cherry-picks on. Otherwise run a
    sweep, which discovers the current board state and opens a fresh PR.

The open-PR check is the entire state model: a merge closes the sweep PR, the
next poll sees the gap and tops the board back up, and the new PR self-locks the
branch again until it too merges. Run it on a short cron for near-merge latency.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from github import Auth, Github

from scripts.backport.registry import load_registry
from scripts.backport.sweep import run_backport_sweep
from scripts.backport.sweep_git import BRANCH_PREFIX
from scripts.backport.sweep_prs import find_existing_pr
from scripts.common.logging_utils import configure_logging, log_outcome
from scripts.common.polling import (
    add_poll_loop_args,
    format_poll_results,
    nonnegative_int,
    run_poll_loop_from_args,
)

if TYPE_CHECKING:
    from scripts.backport.registry import BranchEntry, RepoEntry  # noqa: F401

logger = logging.getLogger(__name__)


def poll_branch(
    *,
    repo_entry: "RepoEntry",
    branch_entry: "BranchEntry",
    github_token: str,
    max_candidates: int = 0,
    dry_run: bool = False,
) -> dict:
    """Run a sweep for one branch unless an open sweep PR already exists.

    When ``dry_run`` is set, the open-PR check still runs but a branch with no
    open PR reports ``would-sweep`` instead of sweeping. This previews the
    poller's decision without any writes.

    Returns a result dict describing the action taken: ``skipped-open-pr`` when
    a sweep PR is already open, ``swept`` (or ``would-sweep`` under dry run) when
    no PR is open, or ``error`` when the open-PR check itself failed. Only the
    open-PR check is guarded here; once a sweep starts, it owns its own error
    handling and records failures on the returned result (matching the daily
    sweep), so a raise from deep inside the sweep still propagates.
    """
    repo_full_name = repo_entry.repo
    push_repo = repo_entry.effective_push_repo
    target_branch = branch_entry.branch
    backport_branch = f"{BRANCH_PREFIX}/{target_branch}"

    gh = Github(auth=Auth.Token(github_token))
    try:
        existing_pr = find_existing_pr(gh, repo_full_name, push_repo, backport_branch)
    except Exception as exc:
        logger.exception("Error checking for open sweep PR on %s", target_branch)
        return {
            "repo": repo_full_name,
            "branch": target_branch,
            "action": "error",
            "error": str(exc),
        }

    if existing_pr is not None:
        logger.info(
            "Branch %s: open sweep PR #%d exists, skipping",
            target_branch,
            existing_pr.number,
        )
        return {
            "repo": repo_full_name,
            "branch": target_branch,
            "action": "skipped-open-pr",
            "pr": existing_pr.html_url,
        }

    if dry_run:
        logger.info("Branch %s: no open sweep PR, would sweep (dry run)", target_branch)
        return {
            "repo": repo_full_name,
            "branch": target_branch,
            "action": "would-sweep",
        }

    logger.info("Branch %s: no open sweep PR, running sweep", target_branch)
    result = run_backport_sweep(
        repo_entry=repo_entry,
        branch_entry=branch_entry,
        github_token=github_token,
        max_candidates=max_candidates,
    )
    errored = [item.source_pr_number for item in result.results
               if item.outcome == "error" and item.source_pr_number]
    error = result.error
    # Same rule as the daily sweep: a pass where every candidate errored is a
    # failure, not a quiet "applied=0".
    if not error and result.results and len(errored) == len(result.results):
        error = f"all {len(errored)} candidate(s) errored"
    return {
        "repo": repo_full_name,
        "branch": target_branch,
        "action": "swept",
        "found": result.candidates_found,
        "applied": result.applied_count,
        "errored_candidates": errored,
        "pr": result.pr_url,
        "error": error,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--registry",
        default="repos.yml",
        help="Path to registry YAML (default: repos.yml)",
    )
    parser.add_argument(
        "--repo",
        required=True,
        help="Repository full name (must exist in registry)",
    )
    parser.add_argument(
        "--branch",
        required=True,
        help="Target branch (must exist in registry for this repo)",
    )
    parser.add_argument(
        "--target-token",
        default="",
        help="GitHub token (defaults to TARGET_TOKEN)",
    )
    parser.add_argument(
        "--max-candidates",
        type=nonnegative_int,
        default=0,
        help="Apply at most this many cherry-picks per branch (0 = every validated candidate)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report the poll decision without running a sweep",
    )
    parser.add_argument("--verbose", action="store_true")
    add_poll_loop_args(parser)
    args = parser.parse_args()
    env_token = os.environ.pop("TARGET_TOKEN", "")
    github_token = args.target_token or env_token
    if not github_token:
        parser.error("--target-token or TARGET_TOKEN is required")

    configure_logging(verbose=args.verbose)

    registry = load_registry(args.registry)
    repo_entry, branch_entry = registry.get_branch(args.repo, args.branch)
    logger.info(
        "Backport poll of %s %s (pushing to %s, up to %s PR(s) per sweep, %s)%s",
        repo_entry.repo, branch_entry.branch, repo_entry.effective_push_repo,
        args.max_candidates or "unlimited",
        f"every {args.poll_interval_seconds}s for {args.poll_duration_seconds}s"
        if args.poll_interval_seconds and args.poll_duration_seconds else "one pass",
        "; dry run" if args.dry_run else "",
    )

    def _poll() -> dict:
        return poll_branch(
            repo_entry=repo_entry,
            branch_entry=branch_entry,
            github_token=github_token,
            max_candidates=args.max_candidates,
            dry_run=args.dry_run,
        )

    results = run_poll_loop_from_args(
        _poll,
        args,
        logger=logger,
    )
    print(json.dumps(format_poll_results(results), indent=2))

    log_outcome(logger, *_poll_outcome(branch_entry.branch, results))
    if any(result.get("error") for result in results):
        sys.exit(1)


_ACTION_WORDS = {
    "skipped-open-pr": "skipped (sweep PR still open)",
    "would-sweep": "would sweep (dry run)",
    "swept": "swept",
    "error": "failed",
}


def _poll_outcome(branch: str, results: list[dict]) -> tuple[int, str]:
    """One sentence for the whole poll run: what each pass did."""
    counts: dict[str, int] = {}
    for result in results:
        counts[result["action"]] = counts.get(result["action"], 0) + 1
    passes = ", ".join(f"{n} {_ACTION_WORDS.get(a, a)}" for a, n in counts.items())
    text = f"Backport poll of {branch}: {len(results)} pass(es): {passes}"
    pr = next((r["pr"] for r in reversed(results) if r.get("pr")), "")
    if pr:
        text += f"; PR {pr}"
    failures = [r for r in results if r.get("error")]
    if failures:
        return logging.ERROR, f"{text}; last error: {failures[-1]['error']}"
    errored = sorted({n for r in results for n in r.get("errored_candidates", [])})
    if errored:
        return logging.WARNING, f"{text}; candidate(s) {', '.join(f'#{n}' for n in errored)} errored"
    return logging.INFO, text


if __name__ == "__main__":
    main()
