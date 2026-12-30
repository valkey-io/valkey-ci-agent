"""Download test failure artifacts from a Valkey CI workflow run"""

from __future__ import annotations

import logging
import re
from itertools import islice
from typing import Any, Iterable

from github import Github
from github.WorkflowRun import WorkflowRun

from scripts.common.github_client import retry_github_call
from scripts.common.workflow_artifacts import ArtifactClient

logger = logging.getLogger(__name__)

# Name of the JSON file the Valkey CI workflow uploads inside its artifact zip.
_FAILURES_JSON_NAME = "all-test-failures.json"
_FAILURES_ARTIFACT_NAME = "all-test-failures"
_RUNS_SCANNED = 30

def get_latest_daily_run(
    gh: Github,
    repo_full_name: str,
    workflow_name: str = "Daily",
    branch: str = "unstable",
) -> WorkflowRun | None:
    """Find the most recent completed (non-cancelled) Daily workflow run."""
    repo = retry_github_call(lambda: gh.get_repo(repo_full_name), description=f"get repo {repo_full_name}")

    workflows = retry_github_call(lambda: list(repo.get_workflows()), description="list workflows")

    daily_workflow = None
    for wf in workflows:
        if wf.name == workflow_name:
            daily_workflow = wf
            break

    if daily_workflow is None:
        logger.warning("Workflow %r not found in %s", workflow_name, repo_full_name)
        return None

    # Restrict to scheduled runs. The Valkey Daily workflow also runs on
    # pull_request (and fork PRs sit at action_required with no artifacts),
    # so we'd sometimes silently analyze the wrong run.
    runs = retry_github_call(
        # Listed inside the retry: the runs list is lazy, so only reading it
        # makes the requests. The newest runs are enough to find one.
        lambda: list(islice(daily_workflow.get_runs(
            branch=branch, status="completed", event="schedule",
        ), _RUNS_SCANNED)),
        description=f"list runs for {workflow_name}",
    )

    for run in runs:
        # Skip runs that never actually executed: cancelled/skipped, runs
        # awaiting approval (action_required, e.g. fork PRs) or expired
        # (stale), and runs with no conclusion yet. These produce no test
        # artifacts and would be mistaken for a clean pass.
        if run.conclusion in ("cancelled", "skipped", "action_required", "stale", "startup_failure", None):
            logger.debug(
                "Skipping run #%d (conclusion=%s)", run.run_number, run.conclusion,
            )
            continue
        logger.info(
            "Found daily run #%d (id=%d, conclusion=%s, created=%s)",
            run.run_number, run.id, run.conclusion, run.created_at,
        )
        return run

    logger.warning("No completed non-cancelled run found for %s/%s", workflow_name, branch)
    return None

def download_all_test_failures(
    gh: Github,
    repo_full_name: str,
    run_id: int,
    github_token: str,
    *,
    artifact_client: ArtifactClient | None = None,
    damaged: list[str] | None = None,
    unusable: list[str] | None = None,
) -> bytes | None:
    """Download the 'all-test-failures' artifact from a workflow run.

    Returns the raw JSON content as bytes, or None if the artifact (or the
    JSON file inside it) is not found. Delegates the listing, download, and
    zip extraction to the shared :class:`ArtifactClient`, which handles the
    auth-stripping redirect, transient-failure retries, expired (404)
    artifacts, and a runaway-extraction cap.

    Pass ``damaged`` to collect the zip members that could not be read. The
    failures JSON can survive alongside them, so the caller needs this to know
    the run was only partly analyzed. Pass ``unusable`` to learn why None was
    returned for an artifact that exists but could not be analyzed (expired,
    or missing the failures JSON); it stays empty when the run simply has no
    such artifact.
    """
    client = artifact_client or ArtifactClient(gh, token=github_token)

    artifacts = client.list_run_artifacts(repo_full_name, run_id)
    target = next(
        (a for a in artifacts if a.name == _FAILURES_ARTIFACT_NAME), None
    )
    if target is None:
        logger.info(
            "No %r artifact found in run %d", _FAILURES_ARTIFACT_NAME, run_id
        )
        return None
    if target.expired:
        logger.warning(
            "Artifact %r (id=%d) in run %d has expired",
            target.name, target.artifact_id, run_id,
        )
        if unusable is not None:
            unusable.append(f"artifact {target.name!r} (id={target.artifact_id}) has expired")
        return None

    logger.info("Downloading artifact: %s (id=%d)", target.name, target.artifact_id)
    files = client.download_artifact(
        repo_full_name, target.artifact_id, damaged=damaged,
    )

    content = files.get(_FAILURES_JSON_NAME)
    if content is None:
        logger.warning(
            "Artifact zip for run %d does not contain %s; found: %s",
            run_id, _FAILURES_JSON_NAME, sorted(files),
        )
        if unusable is not None:
            unusable.append(f"artifact does not contain {_FAILURES_JSON_NAME}")
        return None

    logger.info("Extracted %s from artifact zip", _FAILURES_JSON_NAME)
    return content

def job_urls_for_jobs(
    jobs: Iterable[Any],
    *,
    run_id: int,
) -> dict[str, str]:
    """Return exact and normalized URL aliases from one jobs snapshot."""
    # Materialize once: callers may supply a lazy paginated list, and the
    # mapping intentionally uses two passes to preserve exact-name precedence.
    job_list = tuple(jobs)

    # First pass: exact job names. These are authoritative, so they take
    # precedence over any normalized alias.
    job_url_map: dict[str, str] = {job.name: job.html_url for job in job_list}

    # Second pass: normalized variants for fuzzy matching against artifact
    # names. Only add an alias when it does not collide with an exact job name,
    # so a normalized alias of one job can never overwrite another job's exact
    # mapping and attach the wrong CI URL.
    for job in job_list:
        normalized = re.sub(r"\s*\(([^)]+)\)", r"-\1", job.name)
        normalized = re.sub(r"\s+", "-", normalized)
        if normalized != job.name and normalized not in job_url_map:
            job_url_map[normalized] = job.html_url

    logger.info("Found %d job URL mappings for run %d", len(job_url_map), run_id)
    return job_url_map
