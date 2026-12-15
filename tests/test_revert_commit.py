from __future__ import annotations

import subprocess

import pytest

from scripts.backport import revert_commit as rc
from scripts.backport import sweep_git
from scripts.common.identity import COMMIT_EMAIL, COMMIT_NAME


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def fork(tmp_path, monkeypatch):
    """A bare remote with a release branch and an agent branch on top of it.

    Layout: base commit on `8.0`; the agent branch `agent/backport/sweep/8.0`
    adds one more commit. github_https_url is redirected to the bare repo so
    revert_commit operates against local git.
    """
    subprocess.run(["git", "config", "--global", "user.email", "t@t.com"], check=True)
    subprocess.run(["git", "config", "--global", "user.name", "t"], check=True)

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)

    _git(work, "checkout", "-q", "-b", "8.0")
    (work / "base.txt").write_text("base\n")
    _git(work, "add", "base.txt")
    _git(work, "commit", "-q", "-m", "base commit")
    base_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", "8.0")

    _git(work, "checkout", "-q", "-b", "agent/backport/sweep/8.0")
    (work / "feature.txt").write_text("feature\n")
    _git(work, "add", "feature.txt")
    _git(work, "commit", "-q", "-m", "backported feature")
    agent_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", "agent/backport/sweep/8.0")

    monkeypatch.setattr("scripts.backport.sweep_git.github_https_url", lambda _r: str(bare))
    monkeypatch.setattr(rc, "_note_pr", lambda *a, **k: None)
    return sweep_git, work, base_sha, agent_sha


def _agent_head(work):
    _git(work, "fetch", "-q", "origin")
    return _git(work, "rev-parse", "origin/agent/backport/sweep/8.0")


def test_reverts_agent_commit(fork):
    _, work, _base, agent_sha = fork
    rc.revert_commit("o/r", "agent/backport/sweep/8.0", agent_sha, token="", base_branch="8.0")

    _git(work, "fetch", "-q", "origin")
    subjects = _git(work, "log", "--format=%s", "origin/agent/backport/sweep/8.0").splitlines()
    assert subjects[0] == 'Revert "backported feature"'
    assert "backported feature" in subjects
    # The revert is the App's commit. Git wrote it: it is not signed off, and names no model.
    head = "origin/agent/backport/sweep/8.0"
    assert _git(work, "log", "-1", "--format=%an <%ae>", head) == f"{COMMIT_NAME} <{COMMIT_EMAIL}>"
    message = _git(work, "log", "-1", "--format=%B", head)
    assert "Signed-off-by" not in message and "Assisted-by" not in message


def test_refuses_base_branch_commit(fork):
    _, work, base_sha, _agent = fork
    before = _agent_head(work)

    with pytest.raises(RuntimeError, match="not unique"):
        rc.revert_commit("o/r", "agent/backport/sweep/8.0", base_sha, token="", base_branch="8.0")

    assert _agent_head(work) == before


def test_rejects_non_agent_branch():
    with pytest.raises(ValueError, match="non-namespaced branch"):
        rc.revert_commit("o/r", "8.0", "abc1234", token="")


def test_unknown_sha_is_reported_as_missing_not_as_a_base_commit(fork):
    _, work, _base, _agent = fork
    before = _agent_head(work)

    with pytest.raises(RuntimeError, match="does not exist"):
        rc.revert_commit("o/r", "agent/backport/sweep/8.0", "f" * 40, token="", base_branch="8.0")

    assert _agent_head(work) == before


def test_conflicting_revert_names_the_conflicting_path(fork):
    _, work, _base, agent_sha = fork
    (work / "feature.txt").write_text("feature, edited later\n")
    _git(work, "commit", "-q", "-am", "later edit")
    _git(work, "push", "-q", "origin", "agent/backport/sweep/8.0")
    before = _agent_head(work)

    with pytest.raises(RuntimeError, match="overlaps it. Conflicts: feature.txt"):
        rc.revert_commit("o/r", "agent/backport/sweep/8.0", agent_sha, token="", base_branch="8.0")

    assert _agent_head(work) == before


def test_successful_revert_logs_the_new_commit(fork, caplog):
    caplog.set_level("INFO", logger="scripts.backport.revert_commit")
    _, work, _base, agent_sha = fork
    rc.revert_commit("o/r", "agent/backport/sweep/8.0", agent_sha, token="", base_branch="8.0")

    head = _agent_head(work)
    assert any(f"/commit/{head}" in r.getMessage() for r in caplog.records)


def test_failed_revert_keeps_gits_reason_when_there_is_nothing_to_abort(fork):
    """Reverting the same commit twice is empty; git's reason must survive."""
    _, work, _base, agent_sha = fork
    rc.revert_commit("o/r", "agent/backport/sweep/8.0", agent_sha, token="", base_branch="8.0")
    before = _agent_head(work)

    with pytest.raises(RuntimeError, match="git revert exited"):
        rc.revert_commit("o/r", "agent/backport/sweep/8.0", agent_sha, token="", base_branch="8.0")

    assert _agent_head(work) == before
