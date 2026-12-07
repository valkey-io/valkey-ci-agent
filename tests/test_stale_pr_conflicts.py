"""Tests for measuring how hard a stale PR would be to bring up to date."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.common.proc import GitCommandError
from scripts.stale_pr.conflicts import conflict_evidence, count_conflict_markers

ORIGINAL = "".join(f"line {i}\n" for i in range(1, 21))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str | None], subject: str) -> str:
    for path, text in files.items():
        if text is None:
            _git(repo, "rm", "-q", path)
            continue
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
        _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", subject)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "unstable")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _commit(tmp_path, {"a.c": ORIGINAL, "b.c": ORIGINAL}, "base")
    return tmp_path


def _branch(repo: Path, name: str, files: dict[str, str | None]) -> str:
    _git(repo, "checkout", "-q", "-b", name, "unstable")
    sha = _commit(repo, files, name)
    _git(repo, "checkout", "-q", "unstable")
    return sha


def test_clean_merge(repo: Path) -> None:
    pr = _branch(repo, "pr", {"a.c": ORIGINAL.replace("line 2\n", "pr\n")})
    base = _commit(repo, {"b.c": ORIGINAL.replace("line 2\n", "base\n")}, "other file")
    evidence = conflict_evidence(str(repo), base, pr)
    assert evidence.clean
    assert evidence.files == ()


def test_conflict_is_counted_per_file(repo: Path) -> None:
    pr = _branch(repo, "pr", {
        "a.c": ORIGINAL.replace("line 2\n", "pr 2\n").replace("line 18\n", "pr 18\n"),
        "b.c": ORIGINAL.replace("line 5\n", "pr 5\n"),
    })
    base = _commit(repo, {
        "a.c": ORIGINAL.replace("line 2\n", "base 2\n").replace("line 18\n", "base 18\n"),
        "b.c": ORIGINAL.replace("line 5\n", "base 5\n"),
    }, "conflicting base")
    evidence = conflict_evidence(str(repo), base, pr)
    assert not evidence.clean
    by_path = {f.path: f for f in evidence.files}
    assert set(by_path) == {"a.c", "b.c"}
    assert (by_path["a.c"].regions, by_path["a.c"].lines) == (2, 4)
    assert (by_path["b.c"].regions, by_path["b.c"].lines) == (1, 2)


def test_modify_delete_conflict_has_no_size(repo: Path) -> None:
    pr = _branch(repo, "pr", {"a.c": ORIGINAL.replace("line 2\n", "pr\n")})
    base = _commit(repo, {"a.c": None}, "delete a.c")
    evidence = conflict_evidence(str(repo), base, pr)
    assert not evidence.clean
    assert [(f.path, f.regions, f.lines) for f in evidence.files] == [("a.c", None, None)]


def test_merge_does_not_touch_worktree_or_index(repo: Path) -> None:
    pr = _branch(repo, "pr", {"a.c": ORIGINAL.replace("line 2\n", "pr\n")})
    base = _commit(repo, {"a.c": ORIGINAL.replace("line 2\n", "base\n")}, "conflict")
    conflict_evidence(str(repo), base, pr)
    assert _git(repo, "status", "--porcelain") == ""


def test_bad_revision_raises_with_gits_reason(repo: Path) -> None:
    with pytest.raises(GitCommandError, match="git merge-tree exited 1: merge-tree: no-such-branch - not something we can merge"):
        conflict_evidence(str(repo), "unstable", "no-such-branch")


def test_count_conflict_markers_ignores_separators() -> None:
    text = "a\n<<<<<<< ours\nx\n||||||| base\ny\n=======\nz\n>>>>>>> theirs\nb\n"
    assert count_conflict_markers(text) == (1, 2)
    assert count_conflict_markers("no conflicts\n") == (0, 0)
