"""Tests for checking with git whether a PR's change is already on the base branch."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.stale_pr.landing import (
    _split_hunks,
    drop_pr_head,
    fetch_pr_head,
    landing_evidence,
    pr_head_ref,
)

# Twenty lines, so a change near the top and one near the bottom are separate hunks.
ORIGINAL = "".join(f"line {i}\n" for i in range(1, 21))
TOP = ORIGINAL.replace("line 2\n", "line 2 changed\n")
BOTH = TOP.replace("line 18\n", "line 18 changed\n")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str], subject: str) -> str:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
        _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", subject)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """``unstable`` with one file, and a ``pr`` branch that changes two places in it."""
    _git(tmp_path, "init", "-q", "-b", "unstable")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _commit(tmp_path, {"src/a.c": ORIGINAL}, "base")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    _commit(tmp_path, {"src/a.c": BOTH}, "pr change")
    _git(tmp_path, "checkout", "-q", "unstable")
    return tmp_path


def test_change_not_on_base(repo: Path) -> None:
    _commit(repo, {"src/other.c": "unrelated\n"}, "unrelated work")
    evidence = landing_evidence(str(repo), "unstable", "pr")
    assert evidence.same_change_commits == ()
    assert evidence.fully_present is False
    assert (evidence.hunks_present, evidence.hunks_total) == (0, 2)
    assert evidence.merge_base == _git(repo, "rev-parse", "unstable~1")


def test_squash_merged_change_is_found(repo: Path) -> None:
    squash = _commit(repo, {"src/a.c": BOTH}, "Same change, squashed (#7)")
    evidence = landing_evidence(str(repo), "unstable", "pr")
    assert evidence.same_change_commits == (squash,)
    assert evidence.fully_present is True
    assert (evidence.hunks_present, evidence.hunks_total) == (2, 2)


def test_change_landed_in_two_commits_is_fully_present(repo: Path) -> None:
    _commit(repo, {"src/a.c": TOP}, "first half")
    _commit(repo, {"src/a.c": BOTH}, "second half")
    evidence = landing_evidence(str(repo), "unstable", "pr")
    assert evidence.same_change_commits == ()
    assert evidence.fully_present is True
    assert evidence.hunks_present == 2


def test_partly_landed_change_counts_hunks(repo: Path) -> None:
    _commit(repo, {"src/a.c": TOP}, "only the top part")
    evidence = landing_evidence(str(repo), "unstable", "pr")
    assert evidence.fully_present is False
    assert (evidence.hunks_present, evidence.hunks_total) == (1, 2)


def test_squash_found_even_after_unrelated_change_in_same_file(repo: Path) -> None:
    moved = "header\n" + ORIGINAL
    _commit(repo, {"src/a.c": moved}, "add a header line")
    squash = _commit(
        repo,
        {"src/a.c": moved.replace("line 2\n", "line 2 changed\n").replace("line 18\n", "line 18 changed\n")},
        "Same change after the header",
    )
    evidence = landing_evidence(str(repo), "unstable", "pr")
    assert evidence.same_change_commits == (squash,)


def test_new_file_already_on_base(repo: Path) -> None:
    _git(repo, "checkout", "-q", "pr")
    _commit(repo, {"src/new.c": "new code\n"}, "pr adds a file")
    _git(repo, "checkout", "-q", "unstable")
    _commit(repo, {"src/a.c": BOTH, "src/new.c": "new code\n"}, "landed elsewhere")
    evidence = landing_evidence(str(repo), "unstable", "pr")
    assert evidence.fully_present is True
    assert (evidence.hunks_present, evidence.hunks_total) == (3, 3)


def test_pr_with_no_change(repo: Path) -> None:
    _git(repo, "branch", "-f", "empty", "unstable")
    evidence = landing_evidence(str(repo), "unstable", "empty")
    assert evidence.fully_present is None
    assert (evidence.hunks_present, evidence.hunks_total) == (0, 0)


def test_too_many_hunks_is_unknown(repo: Path) -> None:
    evidence = landing_evidence(str(repo), "unstable", "pr", max_hunks=1)
    assert evidence.fully_present is False
    assert evidence.hunks_present is None
    assert evidence.hunks_total == 2


def test_check_does_not_touch_the_index_or_worktree(repo: Path) -> None:
    landing_evidence(str(repo), "unstable", "pr")
    assert _git(repo, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "unstable"


def test_fetch_and_drop_pr_head(repo: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    pr_sha = _git(repo, "rev-parse", "pr")
    _git(repo, "update-ref", "refs/pull/7/head", pr_sha)
    clone = tmp_path_factory.mktemp("clone")
    _git(clone, "clone", "-q", "--branch", "unstable", str(repo), ".")

    assert fetch_pr_head(str(clone), 7) == pr_sha
    assert _git(clone, "rev-parse", pr_head_ref(7)) == pr_sha
    evidence = landing_evidence(str(clone), "origin/unstable", pr_head_ref(7))
    assert evidence.hunks_total == 2

    drop_pr_head(str(clone), 7)
    assert _git(clone, "for-each-ref", "refs/valkey-ci-agent/") == ""
    drop_pr_head(str(clone), 7)  # already gone: no error


def test_split_hunks_keeps_file_header_on_each_hunk() -> None:
    diff = (
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n"
        "@@ -1 +1 @@\n-a\n+b\n"
        "@@ -9 +9 @@\n-c\n+d\n"
        "diff --git a/img b/img\nBinary files a/img and b/img differ\n"
    )
    hunks = list(_split_hunks(diff))
    assert len(hunks) == 3
    assert hunks[0].startswith("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@")
    assert hunks[1].startswith("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -9 +9 @@")
    assert hunks[2].startswith("diff --git a/img b/img\n")
