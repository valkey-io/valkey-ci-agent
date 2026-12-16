"""Shared Git commands for backport worktrees."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Mapping
from typing import Callable

from scripts.common.proc import GitCommandError, commit_env, git_subcommand

logger = logging.getLogger(__name__)

RunProcess = Callable[..., subprocess.CompletedProcess[str]]


def head_sha(
    repo_dir: str,
    *,
    run_process: RunProcess = subprocess.run,
) -> str:
    """Return the commit currently checked out in *repo_dir*."""
    result = run_process(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "could not resolve candidate start: "
            + ((result.stderr or "").strip()[:300] or "git rev-parse failed")
        )
    return result.stdout.strip()


def run_git(
    repo_dir: str,
    *args: str,
    env: Mapping[str, str] | None = None,
) -> None:
    """Run Git in *repo_dir*, raising with bounded diagnostics on failure."""

    cmd = ["git", *args]
    logger.debug("Running: %s (cwd=%s)", " ".join(cmd), repo_dir)
    result = subprocess.run(
        cmd,
        cwd=repo_dir,
        capture_output=True,
        text=True,
        env=env if env is not None else commit_env(),
    )
    if result.returncode == 0:
        return
    detail = " ".join((result.stderr or result.stdout or "").split())[-500:]
    logger.error("git %s failed with exit code %d: %s", git_subcommand(cmd),
                 result.returncode, detail or "no output")
    # The error's message carries git's reason, so an outcome line built
    # from str(exc) still says why.
    raise GitCommandError(result.returncode, cmd, result.stdout, result.stderr)


def has_staged_changes(
    repo_dir: str,
    *,
    run_process: RunProcess = subprocess.run,
) -> bool:
    result = run_process(
        ["git", "diff", "--cached", "--quiet"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    raise RuntimeError(
        "could not inspect staged changes: "
        + ((result.stderr or "").strip()[:300] or "git diff failed")
    )


def index_stage_exists(
    repo_dir: str,
    path: str,
    stage: int,
    *,
    run_process: RunProcess = subprocess.run,
) -> bool:
    result = run_process(
        ["git", "cat-file", "-e", f":{stage}:{path}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True
    error = (result.stderr or "").strip().lower()
    if result.returncode == 1 or any(
        marker in error
        for marker in (
            "but not at stage",
            "does not exist",
        )
    ):
        return False
    raise RuntimeError(
        f"could not inspect index stage {stage} of {path}: "
        + (error[:300] or "git cat-file failed")
    )


def read_index_stage(
    repo_dir: str,
    path: str,
    stage: int,
    *,
    run_process: RunProcess = subprocess.run,
) -> str:
    result = run_process(
        ["git", "show", f":{stage}:{path}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if result.returncode == 0:
        return result.stdout
    if not index_stage_exists(
        repo_dir,
        path,
        stage,
        run_process=run_process,
    ):
        return ""
    raise RuntimeError(
        f"could not read index stage {stage} of {path}: "
        + ((result.stderr or "").strip()[:300] or "git show failed")
    )
