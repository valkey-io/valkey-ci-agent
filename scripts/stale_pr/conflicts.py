"""Measure how hard it would be to bring a pull request up to date.

``git merge-tree --write-tree`` merges the PR into the base branch in git's
object store only: no working tree, no index, nothing checked out. It lists
the files that conflict, and the merged tree it writes keeps the conflict
markers, so each file's conflict regions and lines can be counted. A one-line
conflict and nine conflicting files are very different situations.

Like the other checks, this only compares text; the PR's code is never run.
"""

from __future__ import annotations

import subprocess

from scripts.common.proc import LOCKED_GIT_CONFIG, PROCESS_BASICS, GitCommandError, filter_env, git_output
from scripts.stale_pr.models import ConflictEvidence, ConflictFile

_TIMEOUT_S = 5 * 60


def conflict_evidence(repo_dir: str, base_sha: str, head_sha: str) -> ConflictEvidence:
    """Report which files conflict when *head_sha* is merged into *base_sha*, and how much."""
    result = subprocess.run(
        ["git", *LOCKED_GIT_CONFIG, "merge-tree", "--write-tree", "--name-only", "--no-messages",
         base_sha, head_sha],
        cwd=repo_dir, capture_output=True, text=True, timeout=_TIMEOUT_S,
        env=filter_env(PROCESS_BASICS),
    )
    lines = [line for line in result.stdout.splitlines() if line]
    # Exit 0 is a clean merge and 1 a merge with conflicts. Git also exits 1
    # for a revision it cannot merge, but then it prints no tree.
    if result.returncode not in (0, 1) or not lines:
        raise GitCommandError(result.returncode, result.args, result.stdout, result.stderr)
    if result.returncode == 0 or len(lines) < 2:
        return ConflictEvidence(clean=result.returncode == 0, files=())
    tree, paths = lines[0], list(dict.fromkeys(lines[1:]))
    return ConflictEvidence(clean=False, files=tuple(_measure(repo_dir, tree, path) for path in paths))


def _measure(repo_dir: str, tree: str, path: str) -> ConflictFile:
    try:
        merged = git_output(repo_dir, "cat-file", "blob", f"{tree}:{path}")
    except subprocess.CalledProcessError:
        return ConflictFile(path=path, regions=None, lines=None)
    regions, lines = count_conflict_markers(merged)
    if regions == 0:
        return ConflictFile(path=path, regions=None, lines=None)
    return ConflictFile(path=path, regions=regions, lines=lines)


def count_conflict_markers(text: str) -> tuple[int, int]:
    """(regions, conflicting lines) for the ``<<<<<<<`` ... ``>>>>>>>`` blocks in *text*.

    Lines count from both sides. The common-ancestor section that the diff3
    and zdiff3 styles add (after ``|||||||``) is skipped, so the count does
    not depend on the user's ``merge.conflictStyle``.
    """
    regions = lines = 0
    inside = in_base = False
    for line in text.splitlines():
        if not inside:
            if line.startswith("<<<<<<<"):
                inside = True
                regions += 1
        elif line.startswith(">>>>>>>"):
            inside = in_base = False
        elif line.startswith("|||||||"):
            in_base = True
        elif line.startswith("======="):
            in_base = False
        elif not in_base:
            lines += 1
    return regions, lines
