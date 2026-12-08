"""Git workspace operations for scheduled backport sweeps."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import Any, Callable

from github.GithubException import GithubException

from scripts.backport.git_commands import run_git as run_git_default
from scripts.backport.sweep_models import (
    DETAIL_ALREADY_ON_SWEEP_BRANCH,
    CandidateResult,
)
from scripts.backport.utils import pr_numbers_from_commit_messages, pr_numbers_from_commit_subjects
from scripts.common.git_auth import github_https_url
from scripts.common.github_client import retry_github_call
from scripts.common.identity import SIGN_OFF
from scripts.common.proc import GitCommandError, git_output

logger = logging.getLogger(__name__)


RunGit = Callable[..., Any]

BRANCH_PREFIX = "agent/backport/sweep"

# The subject git gives a revert, and a revert of a revert ("Reapply" since git 2.43), optionally squash-merged
# as its own pull request. Only the subject is read, not the diff: a revert of part of a change (``git revert -n``
# with one hunk kept) counts as a revert of all of it, so its pull request leaves Applied and is not picked again
# while the sweep is open.
_REVERT_SUBJECT_RE = re.compile(r'^(Revert|Reapply) "(.*)"(?:\s*\(#\d+\))?\s*$')


def safe_tmp_component(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-") or "branch"


def clone_target_branch(
    repo_full_name: str,
    target_branch: str,
    dest_dir: str,
    git_env: dict[str, str],
) -> None:
    clone_url = github_https_url(repo_full_name)
    cmd = ["git", "clone", "--branch", target_branch, clone_url, dest_dir]
    result = subprocess.run(cmd, capture_output=True, text=True, env=git_env)
    if result.returncode != 0:
        # The error's message carries git's reason (auth, missing branch).
        raise GitCommandError(result.returncode, cmd, result.stdout, result.stderr)


def has_unsigned_commits(repo_dir: str, base: str) -> bool:
    """Whether a commit on HEAD since ``base`` lacks the App's sign-off."""
    return bool(git_output(
        repo_dir, "log", "--fixed-strings", "--invert-grep", f"--grep={SIGN_OFF}", "--format=%H", f"{base}..HEAD",
    ).strip())


def push_backport_branch(
    repo_dir: str,
    branch: str,
    git_env: dict[str, str],
    *,
    push_repo: str,
    prepared_head: str,
    expected_remote_head: str | None,
    branch_prefix: str = BRANCH_PREFIX,
    run_git: RunGit = run_git_default,
) -> None:
    if not branch.startswith(f"{branch_prefix}/"):
        raise RuntimeError(
            f"Refusing to push to non-namespaced branch: {branch!r}. "
            f"Agent push targets must start with {branch_prefix}/."
        )
    destination = f"refs/heads/{branch}"
    args = [
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "credential.helper=",
        "push",
        f"--force-with-lease={destination}:{expected_remote_head or ''}",
        github_https_url(push_repo),
        f"{prepared_head}:{destination}",
    ]
    run_git(repo_dir, *args, env=git_env)


def list_already_applied(repo_dir: str, base_branch: str, backport_branch: str) -> set[str]:
    return {
        str(result.source_pr_number)
        for result in list_applied_prs_on_branch(repo_dir, base_branch, backport_branch)
    }


def list_reverted_on_branch(repo_dir: str, base_branch: str, backport_branch: str) -> set[str]:
    """The source pull requests reverted on the sweep branch and not put back.

    One was taken out on purpose, so the run does not pick it again.
    """
    return {str(number) for number in _branch_history(repo_dir, base_branch, backport_branch)[1]}


def list_applied_prs_on_branch(
    repo_dir: str,
    base_branch: str,
    backport_branch: str,
) -> list[CandidateResult]:
    """The source pull requests whose changes are on the sweep branch, in the order it took them.

    One reverted later on the branch is not among them.
    """
    return _branch_history(repo_dir, base_branch, backport_branch)[0]


def _branch_history(repo_dir: str, base_branch: str, backport_branch: str) -> tuple[list[CandidateResult], set[int]]:
    """The source pull requests on the sweep branch, and those reverted on it."""
    result = subprocess.run(
        [
            "git",
            "log",
            "--reverse",
            f"origin/{base_branch}..{backport_branch}",
            "--format=%B%x00",
        ],
        cwd=repo_dir, capture_output=True, text=True, check=True,
    )
    applied: dict[int, CandidateResult] = {}
    reverted: set[int] = set()
    # A revert names the change by its subject, which may not carry the number: a pull request made with GitHub's
    # revert button, or a backport whose number is only in its trailer. The commits with each title, oldest first,
    # each with every pull request it carries: a revert takes out one commit, the newest of them still on the branch.
    by_title: dict[str, list[set[int]]] = {}
    # The titles of the commits from no pull request, such as one a maintainer made on the branch: a revert of one
    # changes nothing in what is applied, and is not a revert that names nothing.
    without_pr: set[str] = set()
    for message in result.stdout.split("\x00"):
        message = message.strip()
        if not message:
            continue
        subject = message.splitlines()[0]
        numbers = pr_numbers_from_commit_messages([message])
        taken_out, undone = _reverts(subject)
        if numbers:
            by_title.setdefault(_title(subject), []).append(numbers)
        elif not undone:
            without_pr.add(_title(subject))
        for pr_number in sorted(numbers):
            # Picked again by hand after a revert: on the branch, however it was taken out.
            reverted.discard(pr_number)
            if pr_number not in applied:
                applied[pr_number] = _on_branch(pr_number, _title(subject))
        if not undone:
            continue
        undone_numbers = _undone_numbers(undone, by_title, applied, taken_out=taken_out)
        if not undone_numbers and _title(undone) in without_pr:
            logger.info(
                "%r on %s names a commit from no pull request; it changes nothing in what is applied",
                subject, backport_branch,
            )
        elif not undone_numbers:
            logger.warning(
                "%r on %s names no commit on the branch and no pull request; it is counted as nothing",
                subject, backport_branch,
            )
        for pr_number in sorted(undone_numbers):
            if taken_out:
                applied.pop(pr_number, None)
                reverted.add(pr_number)
            elif pr_number not in applied:
                reverted.discard(pr_number)
                applied[pr_number] = _on_branch(pr_number, _title(undone))
    return list(applied.values()), reverted


def _undone_numbers(
    undone: str, by_title: dict[str, list[set[int]]], applied: dict[int, CandidateResult], *, taken_out: bool
) -> set[int]:
    """The pull requests of the commit a revert of ``undone`` takes out (or a reapply puts back).

    The commit on the branch with that title, with every pull request it carried: the one that carries the number
    in the subject, or, when the subject has none, the newest that is still applied (or, for a reapply, is not).
    When no commit on the branch matches, the number in the subject: a revert brought in from upstream of a change
    that was never on the branch.
    """
    named = pr_numbers_from_commit_subjects([undone])
    for numbers in reversed(by_title.get(_title(undone), [])):
        matches = bool(named & numbers) if named else any((pr_number in applied) == taken_out for pr_number in numbers)
        if matches:
            return numbers
    return named


def _title(subject: str) -> str:
    return re.sub(r"\s*\(#\d+\)\s*$", "", subject).strip() or subject.strip()


def _reverts(subject: str) -> tuple[bool, str]:
    """Whether ``subject`` takes a change out or puts it back, and the subject of the change; ``(False, "")`` for
    a commit that is not a revert."""
    times, undone = 0, ""
    while match := _REVERT_SUBJECT_RE.match(subject):
        # A reapply is a revert of a revert.
        times += 1 if match.group(1) == "Revert" else 2
        subject = undone = match.group(2)
    return times % 2 == 1, undone


def _on_branch(pr_number: int, title: str) -> CandidateResult:
    return CandidateResult(
        source_pr_number=pr_number,
        source_pr_title=title,
        outcome="skipped-existing",
        detail=DETAIL_ALREADY_ON_SWEEP_BRANCH,
    )


RunProcess = Callable[..., subprocess.CompletedProcess[Any]]


def changed_paths_in_index_or_worktree(
    repo_dir: str,
    *,
    run_process: RunProcess = subprocess.run,
) -> tuple[str, ...]:
    """Return staged, unstaged, and untracked paths with exact git path names."""
    return collect_git_paths_z(
        repo_dir,
        (
            ("git", "diff", "--name-only", "-z"),
            ("git", "diff", "--cached", "--name-only", "-z"),
            ("git", "ls-files", "--others", "--exclude-standard", "-z"),
        ),
        run_process=run_process,
    )


def untracked_paths(
    repo_dir: str,
    *,
    run_process: RunProcess = subprocess.run,
) -> tuple[str, ...]:
    """Return non-ignored untracked paths with exact Git path names."""
    return collect_git_paths_z(
        repo_dir,
        (("git", "ls-files", "--others", "--exclude-standard", "-z"),),
        run_process=run_process,
    )


def worktree_changed_paths(
    repo_dir: str,
    *,
    run_process: RunProcess = subprocess.run,
) -> tuple[str, ...]:
    return collect_git_paths_z(
        repo_dir,
        (
            ("git", "diff", "--name-only", "-z", "HEAD"),
            ("git", "ls-files", "--others", "--exclude-standard", "-z"),
        ),
        run_process=run_process,
    )


def collect_git_paths_z(
    repo_dir: str,
    commands: tuple[tuple[str, ...], ...],
    *,
    run_process: RunProcess = subprocess.run,
) -> tuple[str, ...]:
    paths: set[str] = set()
    for command in commands:
        result = run_process(
            list(command),
            cwd=repo_dir,
            capture_output=True,
            text=False,
        )
        if result.returncode != 0:
            stderr = os.fsdecode(result.stderr).strip()
            raise RuntimeError(
                f"could not collect changed paths with {' '.join(command)} "
                f"(exit {result.returncode}): "
                + (stderr[:300] or "git command failed")
            )
        stdout = result.stdout
        parts = stdout.split(b"\0") if isinstance(stdout, bytes) else str(stdout).split("\0")
        paths.update(os.fsdecode(path) for path in parts if path)
    return tuple(sorted(paths))


def branch_has_changes(repo_dir: str, target_branch: str) -> bool:
    return _diff_is_nonempty(repo_dir, f"origin/{target_branch}...HEAD")


def has_changes_since(repo_dir: str, base_ref: str) -> bool:
    """Return whether HEAD's tree differs from ``base_ref``'s tree."""
    return _diff_is_nonempty(repo_dir, base_ref, "HEAD")


def _diff_is_nonempty(repo_dir: str, *revs: str) -> bool:
    result = subprocess.run(
        ["git", "diff", "--quiet", *revs],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    raise RuntimeError(
        f"could not compare {' '.join(revs)}: "
        + (result.stderr.strip()[:300] or "git diff failed")
    )


def sync_target_branch_to_source(
    gh: Any, push_repo: str, source_repo: str, target_branch: str,
) -> None:
    source_repo_obj = retry_github_call(
        lambda: gh.get_repo(source_repo),
        retries=2, description=f"get {source_repo}",
    )
    push_repo_obj = retry_github_call(
        lambda: gh.get_repo(push_repo),
        retries=2, description=f"get {push_repo}",
    )
    source_sha = retry_github_call(
        lambda: source_repo_obj.get_branch(target_branch).commit.sha,
        retries=2, description=f"get {source_repo}:{target_branch} head",
    )

    try:
        push_sha = retry_github_call(
            lambda: push_repo_obj.get_branch(target_branch).commit.sha,
            retries=2, description=f"get {push_repo}:{target_branch} head",
        )
    except GithubException as exc:
        if exc.status != 404:
            raise
        logger.info(
            "Creating missing fork branch %s:%s at %s",
            push_repo, target_branch, source_sha[:8],
        )
        retry_github_call(
            lambda: push_repo_obj.create_git_ref(
                ref=f"refs/heads/{target_branch}",
                sha=source_sha,
            ),
            retries=2,
            description=f"create {push_repo}:{target_branch}",
        )
        return

    if push_sha == source_sha:
        logger.info("push_repo %s:%s already in sync with %s", push_repo, target_branch, source_repo)
        return

    compare = retry_github_call(
        lambda: gh.get_repo(source_repo).compare(push_sha, source_sha),
        retries=2, description=f"compare {push_sha[:8]}..{source_sha[:8]}",
    )

    if compare.status in ("identical", "ahead"):
        logger.info(
            "Fast-forwarding %s:%s from %s to %s (behind by %d)",
            push_repo, target_branch, push_sha[:8], source_sha[:8], compare.ahead_by,
        )
        ref = retry_github_call(
            lambda: gh.get_repo(push_repo).get_git_ref(f"heads/{target_branch}"),
            retries=2, description=f"get ref {target_branch}",
        )
        retry_github_call(
            lambda: ref.edit(source_sha, force=False),
            retries=2, description=f"fast-forward {target_branch}",
        )
    elif compare.status in ("diverged", "behind"):
        raise RuntimeError(
            f"{push_repo}:{target_branch} has diverged from "
            f"{source_repo}:{target_branch} (ahead={compare.ahead_by}, "
            f"behind={compare.behind_by}). Cannot safely fast-forward. "
            "Resolve the divergence manually before running the sweep."
        )
