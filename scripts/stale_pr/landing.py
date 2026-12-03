"""Check with git whether a pull request's change is already on the base branch.

Three checks, cheapest first:

* Same change: the patch fingerprint (``git patch-id``) of the PR's whole diff
  is compared with each base-branch commit since the PR branched off, among
  the commits that touch the same files. A match is a squash merge or a
  cherry-pick of the PR.
* Fully present: the PR's diff is undone (``git apply --reverse --check``)
  against the base branch's tree. If that works, every change the PR makes is
  already there, even if it arrived in several commits.
* Partly present: the same check, one hunk at a time.

The checks keep the diff's usual three lines of context. Context that changed
on the base branch makes a hunk look absent when it is present, never the
other way round, so the result can under-count what landed but does not
over-count it.

The PR head is fetched as data only, into a ref under ``refs/valkey-ci-agent/``.
Nothing is checked out, and every git command runs with hooks, credential
helpers and external diff drivers turned off and a scrubbed environment.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager

from scripts.common.proc import NETWORK_ENV, PROCESS_BASICS, filter_env, git_output, run_git
from scripts.stale_pr.models import LandingEvidence

# Hunks past this are not checked one by one; the result says "unknown".
DEFAULT_MAX_HUNKS = 300


def pr_head_ref(number: int) -> str:
    """The private ref a PR's head is fetched into."""
    return f"refs/valkey-ci-agent/stale-pr/{number}/head"


def fetch_pr_head(repo_dir: str, number: int, *, remote: str = "origin") -> str:
    """Fetch PR *number*'s head commit into :func:`pr_head_ref` and return its SHA."""
    ref = pr_head_ref(number)
    run_git(
        repo_dir, "fetch", "--no-tags", "--quiet", remote, f"+refs/pull/{number}/head:{ref}",
        env=filter_env(PROCESS_BASICS + NETWORK_ENV),
    )
    return git_output(repo_dir, "rev-parse", ref).strip()


def drop_pr_head(repo_dir: str, number: int) -> None:
    """Delete the ref :func:`fetch_pr_head` created, if it is there."""
    ref = pr_head_ref(number)
    try:
        git_output(repo_dir, "update-ref", "-d", ref)
    except subprocess.CalledProcessError:
        pass


def landing_evidence(
    repo_dir: str, base_ref: str, head: str, *, max_hunks: int = DEFAULT_MAX_HUNKS,
) -> LandingEvidence:
    """Work out how much of ``merge-base..head`` is already on *base_ref*."""
    base_sha = git_output(repo_dir, "rev-parse", "--verify", f"{base_ref}^{{commit}}").strip()
    head_sha = git_output(repo_dir, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
    merge_base = git_output(repo_dir, "merge-base", base_sha, head_sha).strip()

    diff = git_output(
        repo_dir, "diff", "--no-color", "--no-ext-diff", "--no-renames",
        "--binary", "--full-index", merge_base, head_sha, "--",
    )
    if not diff.strip():
        return LandingEvidence(
            base_sha=base_sha, head_sha=head_sha, merge_base=merge_base,
            same_change_commits=(), fully_present=None, hunks_total=0, hunks_present=0,
        )

    hunks = list(_split_hunks(diff))
    with _base_index(repo_dir, base_sha) as env:
        fully_present = _undo_applies(repo_dir, diff, env)
        if fully_present:
            hunks_present: int | None = len(hunks)
        elif len(hunks) > max_hunks:
            hunks_present = None
        else:
            hunks_present = sum(1 for hunk in hunks if _undo_applies(repo_dir, hunk, env))

    return LandingEvidence(
        base_sha=base_sha,
        head_sha=head_sha,
        merge_base=merge_base,
        same_change_commits=_same_change_commits(repo_dir, merge_base, head_sha, base_sha),
        fully_present=fully_present,
        hunks_total=len(hunks),
        hunks_present=hunks_present,
    )


def _same_change_commits(repo_dir: str, merge_base: str, head_sha: str, base_sha: str) -> tuple[str, ...]:
    """Base commits since *merge_base* whose patch fingerprint equals the PR's whole diff."""
    # No context lines, so a change next to the PR's lines made before the
    # merge does not alter the fingerprint.
    pr_diff = git_output(repo_dir, "diff", "--no-color", "--no-ext-diff", "--unified=0", merge_base, head_sha, "--")
    pr_ids = _patch_ids(repo_dir, pr_diff)
    if not pr_ids:
        return ()
    pr_id = pr_ids[0][0]
    files = [
        path for path in git_output(repo_dir, "diff", "--name-only", "--no-renames", merge_base, head_sha, "--").splitlines()
        if path
    ]
    log = git_output(
        repo_dir, "log", "--no-merges", "--no-color", "--no-ext-diff", "-p", "--unified=0",
        "--format=commit %H", f"{merge_base}..{base_sha}", "--", *files,
    )
    return tuple(sha for patch_id, sha in _patch_ids(repo_dir, log) if patch_id == pr_id)


def _patch_ids(repo_dir: str, patch_text: str) -> list[tuple[str, str]]:
    """(patch id, commit) pairs ``git patch-id --stable`` prints for *patch_text*."""
    if not patch_text.strip():
        return []
    out = run_git(repo_dir, "patch-id", "--stable", input=patch_text).stdout
    pairs = []
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2:
            pairs.append((fields[0], fields[1]))
    return pairs


@contextmanager
def _base_index(repo_dir: str, base_sha: str) -> Iterator[dict[str, str]]:
    """A scratch index holding *base_sha*'s tree, so ``git apply --cached`` can check against it.

    Yields the environment that points git at it; the real index is untouched.
    """
    with tempfile.TemporaryDirectory(prefix="stale-pr-index-") as tmp:
        env = {**filter_env(PROCESS_BASICS), "GIT_INDEX_FILE": os.path.join(tmp, "index")}
        run_git(repo_dir, "read-tree", base_sha, env=env)
        yield env


def _undo_applies(repo_dir: str, patch: str, env: dict[str, str]) -> bool:
    """Whether *patch* can be undone on the scratch index, i.e. its change is already there."""
    try:
        run_git(repo_dir, "apply", "--cached", "--reverse", "--check", "-", env=env, input=patch)
    except subprocess.CalledProcessError:
        return False
    return True


def _split_hunks(diff: str) -> Iterator[str]:
    """Split a ``git diff`` into one patch per hunk, each with its file header.

    A file section with no ``@@`` hunk (a binary change, a mode change, an
    empty new file) counts as one unit.
    """
    for section in _file_sections(diff):
        lines = section.splitlines(keepends=True)
        starts = [i for i, line in enumerate(lines) if line.startswith("@@")]
        if not starts:
            yield section
            continue
        header = "".join(lines[: starts[0]])
        for begin, end in zip(starts, [*starts[1:], len(lines)]):
            yield header + "".join(lines[begin:end])


def _file_sections(diff: str) -> Iterator[str]:
    current: list[str] = []
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git ") and current:
            yield _with_newline("".join(current))
            current = []
        current.append(line)
    if current:
        yield _with_newline("".join(current))


def _with_newline(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"
