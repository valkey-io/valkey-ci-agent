from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.agent_fix import push as push_mod
from scripts.agent_fix.models import (
    CandidateAction,
    FixCandidate,
    FixTarget,
    TargetKind,
)
from scripts.agent_fix.push import PushFailed, PushRefused, PushStale, commit_message, fit_subject, push_candidate
from scripts.ai.claude_code import assisted_by
from scripts.backport import ci_sweep
from scripts.common.identity import COMMIT_EMAIL, COMMIT_NAME


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _remote(tmp_path: Path, branch: str = "agent/backport/sweep/9.0") -> tuple[Path, str, str]:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "unstable")
    _git(work, "config", "user.name", "Base")
    _git(work, "config", "user.email", "base@example.com")
    (work / "seed.txt").write_text("seed\n")
    _git(work, "add", "seed.txt")
    _git(work, "commit", "-qm", "seed")
    head_sha = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "branch", branch, head_sha)

    (work / "upstream.txt").write_text("fixed upstream\n")
    _git(work, "add", "upstream.txt")
    _git(
        work,
        "-c",
        "user.name=Real Author",
        "-c",
        "user.email=author@example.com",
        "commit",
        "-qm",
        "upstream fix\n\nSigned-off-by: Real Author <author@example.com>",
    )
    port_sha = _git(work, "rev-parse", "HEAD").strip()

    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/unstable")
    return bare, head_sha, port_sha


def _diverged_port_remote(
    tmp_path: Path,
    *,
    base_text: str | None,
    upstream_text: str,
    target_text: str,
) -> tuple[Path, str, str]:
    work = tmp_path / "diverged-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "unstable")
    _git(work, "config", "user.name", "Base")
    _git(work, "config", "user.email", "base@example.com")
    seed = work / "seed.txt"
    seed.write_text("seed\n")
    _git(work, "add", "seed.txt")
    if base_text is not None:
        (work / "collision.txt").write_text(base_text)
        _git(work, "add", "collision.txt")
    _git(work, "commit", "-qm", "seed")
    base_sha = _git(work, "rev-parse", "HEAD").strip()
    branch = "agent/backport/sweep/9.0"
    _git(work, "branch", branch, base_sha)

    (work / "collision.txt").write_text(upstream_text)
    _git(work, "add", "collision.txt")
    _git(work, "commit", "-qm", "upstream fix")
    port_sha = _git(work, "rev-parse", "HEAD").strip()

    _git(work, "checkout", "-q", branch)
    (work / "collision.txt").write_text(target_text)
    _git(work, "add", "collision.txt")
    _git(work, "commit", "-qm", "target change")
    head_sha = _git(work, "rev-parse", "HEAD").strip()

    bare = tmp_path / "diverged-remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/unstable")
    return bare, head_sha, port_sha


def _merge_port_remote(tmp_path: Path) -> tuple[Path, str, str]:
    work = tmp_path / "merge-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "unstable")
    _git(work, "config", "user.name", "Base")
    _git(work, "config", "user.email", "base@example.com")
    (work / "seed.txt").write_text("seed\n")
    _git(work, "add", "seed.txt")
    _git(work, "commit", "-qm", "seed")
    head_sha = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "branch", "agent/backport/sweep/9.0", head_sha)
    _git(work, "checkout", "-qb", "fix")
    (work / "fix.txt").write_text("fix\n")
    _git(work, "add", "fix.txt")
    _git(work, "commit", "-qm", "fix")
    _git(work, "checkout", "-q", "unstable")
    (work / "main.txt").write_text("main\n")
    _git(work, "add", "main.txt")
    _git(work, "commit", "-qm", "main")
    _git(work, "merge", "-q", "--no-ff", "-m", "merge fix", "fix")
    port_sha = _git(work, "rev-parse", "HEAD").strip()

    bare = tmp_path / "merge-remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/unstable")
    return bare, head_sha, port_sha


def _patch_for(tmp_path: Path, head_sha: str, remote: Path, path: str = "fix.txt") -> str:
    checkout = tmp_path / f"patch-{path.replace('/', '-')}"
    _git(tmp_path, "clone", "-q", str(remote), str(checkout))
    _git(checkout, "checkout", "-q", head_sha)
    destination = checkout / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("the fix\n")
    _git(checkout, "add", "--intent-to-add", path)
    return _git(checkout, "diff", "--binary", "HEAD")


def _target(
    head_sha: str,
    *,
    kind: TargetKind = TargetKind.UPDATE_PR,
    branch: str = "agent/backport/sweep/9.0",
) -> FixTarget:
    return FixTarget(
        kind=kind,
        repo_full_name="valkey-io/valkey",
        branch=branch,
        expected_sha=head_sha,
    )


def _candidate(patch: str, path: str = "fix.txt") -> FixCandidate:
    return FixCandidate(
        action=CandidateAction.PATCH,
        failing_check="unit test",
        root_cause="The fixture is stale.",
        reasoning="Refresh the fixture.",
        patch=patch,
        changed_paths=(path,),
    )


def test_patch_is_committed_to_the_existing_branch_with_an_exact_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    pushed = push_candidate(_candidate(patch), _target(head_sha), git_env={})

    assert _git(remote, "rev-parse", "agent/backport/sweep/9.0").strip() == pushed
    assert _git(remote, "rev-parse", f"{pushed}^").strip() == head_sha
    assert _git(remote, "show", f"{pushed}:fix.txt") == "the fix\n"
    # The App is the author of the bot's fix. It names the model, last, and nobody has signed it off.
    assert _git(remote, "log", "-1", "--format=%an <%ae>", pushed).strip() == f"{COMMIT_NAME} <{COMMIT_EMAIL}>"
    message = _git(remote, "log", "-1", "--format=%B", pushed).rstrip()
    assert message.endswith("\n\n" + assisted_by())
    assert message.count("Assisted-by:") == 1
    assert "Signed-off-by" not in message


def test_a_suggestion_target_is_never_pushed() -> None:
    """A suggestion's branch is the contributor's, even when its name looks like the bot's."""
    target = _target("b" * 40, kind=TargetKind.SUGGEST)

    with pytest.raises(PushRefused, match="suggestion target"):
        push_candidate(_candidate("diff"), target, git_env={})


@pytest.mark.parametrize("path", [".github/workflows/fix.yml", ".github/actions/setup/action.yml"])
def test_a_ci_definition_change_is_never_pushed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """A pushed workflow runs with the repository's privileges; a person applies it."""
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote, path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    with pytest.raises(PushRefused, match=f"changes {path}"):
        push_candidate(_candidate(patch, path), _target(head_sha), git_env={})
    assert _git(remote, "rev-parse", "agent/backport/sweep/9.0").strip() == head_sha


@pytest.mark.parametrize("path", [".github/workflows/fix.yml", ".github/actions/setup/action.yml"])
def test_a_ci_definition_change_is_pushed_when_the_policy_allows_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """A bot-owned backport branch may take a CI change (policy.allows_ci_changes)."""
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote, path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    commit = push_candidate(_candidate(patch, path), _target(head_sha), git_env={}, allow_ci_changes=True)

    assert _git(remote, "rev-parse", "agent/backport/sweep/9.0").strip() == commit != head_sha
    assert _git(remote, "diff", "--name-only", head_sha, commit).split() == [path]


def test_new_draft_target_requires_the_branch_not_to_exist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    target = _target(
        head_sha,
        kind=TargetKind.DRAFT_PR,
        branch="agent/fix/ci-issue-9-100-500",
    )

    pushed = push_candidate(_candidate(patch), target, git_env={})
    assert _git(remote, "rev-parse", target.branch).strip() == pushed
    with pytest.raises(PushRefused, match="target branch changed"):
        push_candidate(_candidate(patch), target, git_env={})


def test_moved_or_deleted_existing_branch_is_not_recreated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    def delete_at_last_check() -> str:
        _git(remote, "update-ref", "-d", "refs/heads/agent/backport/sweep/9.0")
        return ""

    with pytest.raises(PushRefused):
        push_candidate(
            _candidate(patch),
            _target(head_sha),
            git_env={},
            pre_push_check=delete_at_last_check,
        )
    assert "agent/backport/sweep/9.0" not in _git(remote, "branch", "--list")


def test_patch_apply_failure_is_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    with pytest.raises(PushFailed, match="Git operation failed"):
        push_candidate(
            _candidate("this is not a patch"),
            _target(head_sha),
            git_env={},
        )


def test_non_lease_push_failure_is_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    real_run_git = push_mod.run_git

    def run_git(repo_dir, *args, **kwargs):
        if args[:1] == ("push",):
            raise subprocess.CalledProcessError(
                128,
                ["git", "push"],
                stderr="fatal: unable to access remote",
            )
        return real_run_git(repo_dir, *args, **kwargs)

    monkeypatch.setattr(push_mod, "run_git", run_git)

    with pytest.raises(PushFailed, match="push failed"):
        push_candidate(_candidate(patch), _target(head_sha), git_env={})


def test_revalidation_api_failure_is_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    def unavailable() -> str:
        raise RuntimeError("GitHub unavailable")

    with pytest.raises(PushFailed, match="could not be revalidated"):
        push_candidate(
            _candidate(patch),
            _target(head_sha),
            git_env={},
            pre_push_check=unavailable,
        )


def test_port_preserves_the_merged_commit_author(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    candidate = FixCandidate(
        action=CandidateAction.PORT,
        failing_check="build",
        port_commit=port_sha,
    )

    pushed = push_candidate(candidate, _target(head_sha), git_env={})

    assert _git(remote, "log", "-1", "--format=%an <%ae>", pushed).strip() == (
        "Real Author <author@example.com>"
    )
    body = _git(remote, "log", "-1", "--format=%B", pushed)
    assert "Signed-off-by: Real Author" in body
    assert "cherry picked from commit" in body
    # The App commits the cherry-pick and adds nothing of its own: no sign-off, and no model, which wrote none of it.
    assert _git(remote, "log", "-1", "--format=%cn <%ce>", pushed).strip() == f"{COMMIT_NAME} <{COMMIT_EMAIL}>"
    assert body.count("Signed-off-by:") == 1
    assert "Assisted-by" not in body


def test_port_must_be_merged_on_the_default_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    work = tmp_path / "rogue"
    _git(tmp_path, "clone", "-q", str(remote), str(work))
    _git(work, "checkout", "-qb", "rogue", head_sha)
    _git(work, "config", "user.name", "Rogue")
    _git(work, "config", "user.email", "rogue@example.com")
    (work / "rogue.txt").write_text("rogue\n")
    _git(work, "add", "rogue.txt")
    _git(work, "commit", "-qm", "rogue")
    rogue_sha = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "push", "-q", str(remote), "rogue")
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    with pytest.raises(PushRefused, match="not merged"):
        push_candidate(
            FixCandidate(action=CandidateAction.PORT, port_commit=rogue_sha),
            _target(head_sha),
            git_env={},
        )


def test_conflicting_port_is_permanently_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, port_sha = _diverged_port_remote(
        tmp_path,
        base_text="base\n",
        upstream_text="upstream\n",
        target_text="target\n",
    )
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    with pytest.raises(PushRefused, match="cherry-pick conflicts"):
        push_candidate(
            FixCandidate(action=CandidateAction.PORT, port_commit=port_sha),
            _target(head_sha),
            git_env={},
        )


def test_equivalent_port_is_permanently_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, port_sha = _diverged_port_remote(
        tmp_path,
        base_text=None,
        upstream_text="same fix\n",
        target_text="same fix\n",
    )
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    with pytest.raises(PushRefused, match="empty or already equivalent"):
        push_candidate(
            FixCandidate(action=CandidateAction.PORT, port_commit=port_sha),
            _target(head_sha),
            git_env={},
        )


def test_merge_commit_port_is_permanently_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, port_sha = _merge_port_remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    with pytest.raises(PushRefused, match="merge commits require"):
        push_candidate(
            FixCandidate(action=CandidateAction.PORT, port_commit=port_sha),
            _target(head_sha),
            git_env={},
        )


def test_operational_cherry_pick_failure_is_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    real_run_git = push_mod.run_git

    def run_git(repo_dir, *args, **kwargs):
        if args[:1] == ("cherry-pick",):
            raise subprocess.CalledProcessError(
                128,
                ["git", "cherry-pick"],
                stderr="fatal: could not write new index file",
            )
        return real_run_git(repo_dir, *args, **kwargs)

    monkeypatch.setattr(push_mod, "run_git", run_git)

    with pytest.raises(PushFailed, match="Git operation failed"):
        push_candidate(
            FixCandidate(action=CandidateAction.PORT, port_commit=port_sha),
            _target(head_sha),
            git_env={},
        )


@pytest.mark.parametrize(
    "branch",
    ["unstable", "9.0", "feature/x", "agent/release-cut/9.0.1"],
)
def test_only_agent_fix_and_backport_namespaces_are_writable(branch: str) -> None:
    with pytest.raises(PushRefused, match="only writes under"):
        push_candidate(
            FixCandidate(action=CandidateAction.PORT, port_commit="b" * 40),
            _target("a" * 40, branch=branch),
            git_env={},
        )


def test_the_agents_title_is_the_commit_subject() -> None:
    """Not "Fix test-valgrind-test (integration-type): integration/replication,", from the job and its tests."""
    titled = FixCandidate(
        action=CandidateAction.PATCH, title="Wait for the forkless save cancel in replication tests",
        failing_check="test-valgrind-test (integration-type): integration/replication, five forkless full sync tests",
    )
    untitled = replace(titled, title="")

    assert commit_message(titled).splitlines()[0] == "Wait for the forkless save cancel in replication tests"
    # Without one, the subject still never ends on a comma.
    assert not commit_message(untitled).splitlines()[0].endswith(",")


def test_a_clipped_subject_does_not_end_on_a_dangling_word() -> None:
    """A fix pushed to 7.2 was titled "Fix diskless all replicas drop during rdb pipe in"."""
    candidate = FixCandidate(
        action=CandidateAction.PATCH,
        failing_check="diskless all replicas drop during rdb pipe in tests/integration/replication.tcl "
                      "(job test-alpine-libc-malloc)",
    )

    subject = commit_message(candidate).splitlines()[0]

    assert subject == "Fix diskless all replicas drop during rdb pipe"


def test_a_subject_cut_between_words_keeps_its_last_word() -> None:
    whole = "Fix " + "x" * 63 + " word"  # 72 characters, then the cut falls on a space
    assert fit_subject(whole + " more") == whole
    # Cut mid-word, the partial word goes.
    assert fit_subject(whole + "y more") == "Fix " + "x" * 63


def test_commit_message_is_concise_and_wraps_the_explanation() -> None:
    candidate = FixCandidate(
        action=CandidateAction.PATCH,
        failing_check="a very long failing check name " * 5,
        root_cause="A sufficiently long root cause explanation " * 8,
        reasoning="Use the existing helper instead.",
    )
    message = commit_message(candidate)

    assert len(message.splitlines()[0]) <= 72
    assert all(len(line) <= 72 for line in message.splitlines())


def test_commit_message_carries_no_line_of_the_servers_crash_report() -> None:
    candidate = FixCandidate(
        action=CandidateAction.PATCH, title="Recompute the trim cursor after the listpack shrinks",
        root_cause="streamTrim restores a byte offset taken before lpReplaceInteger shrank the listpack.\n"
        "=== ASSERTION FAILED ===\n==> t_stream.c:282 'ret != 0' is not true",
        reasoning="    #0 0x7f3a1 in lpGetIntegerIfValid src/listpack.c:120\nThe cursor is recomputed from the entry.",
    )

    message = commit_message(candidate)

    assert "ASSERTION FAILED" not in message and "t_stream.c:282" not in message and "0x7f3a1" not in message
    assert "shrank\nthe listpack." in message and "The cursor is recomputed from the entry." in message


def test_a_ported_upstream_commit_that_changes_ci_definitions_is_not_pushed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "w"
    work.mkdir()
    _git(work, "init", "-q", "-b", "unstable")
    _git(work, "config", "user.name", "Base")
    _git(work, "config", "user.email", "base@example.com")
    (work / "seed.txt").write_text("seed\n")
    _git(work, "add", "seed.txt")
    _git(work, "commit", "-qm", "seed")
    head_sha = _git(work, "rev-parse", "HEAD").strip()
    _git(work, "branch", "agent/backport/sweep/9.0", head_sha)
    (work / ".github" / "workflows").mkdir(parents=True)
    (work / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    _git(work, "add", ".github")
    _git(work, "commit", "-qm", "upstream workflow fix")
    port_sha = _git(work, "rev-parse", "HEAD").strip()
    bare = tmp_path / "r.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/unstable")
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(bare))

    with pytest.raises(PushRefused, match="changes .github/workflows/ci.yml"):
        push_candidate(FixCandidate(action=CandidateAction.PORT, port_commit=port_sha),
                       _target(head_sha), git_env={})


def _sweep_target(head_sha: str) -> FixTarget:
    return replace(_target(head_sha), fix_branch="agent/backport/ci-sweep/9.0")


def _advance(tmp_path: Path, remote: Path, branch: str, path: str, text: str) -> str:
    """Commit ``path`` onto ``branch`` of ``remote``, as a new backport would."""
    work = tmp_path / f"advance-{path}"
    _git(tmp_path, "clone", "-q", "-b", branch, str(remote), str(work))
    (work / path).write_text(text)
    _git(work, "add", path)
    _git(work, "-c", "user.name=B", "-c", "user.email=b@example.com", "commit", "-qm", f"add {path}")
    _git(work, "push", "-q", "origin", branch)
    return _git(work, "rev-parse", "HEAD").strip()


def test_a_sweep_fix_starts_the_ci_sweep_branch_and_leaves_the_sweep_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    patch = _patch_for(tmp_path, head_sha, remote)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))

    pushed = push_candidate(_candidate(patch), _sweep_target(head_sha), git_env={})

    assert _git(remote, "rev-parse", "agent/backport/sweep/9.0").strip() == head_sha
    assert _git(remote, "rev-parse", "agent/backport/ci-sweep/9.0").strip() == pushed
    assert _git(remote, "rev-parse", f"{pushed}^").strip() == head_sha
    with pytest.raises(PushRefused, match="target branch changed"):
        push_candidate(_candidate(patch), _sweep_target(head_sha), git_env={})


_TRAILERS = ("CI-Fix-Job: test-ubuntu", "CI-Fix-Run: https://x/runs/1")


def test_a_later_fix_goes_on_top_of_the_ci_sweep_fixes_rebuilt_on_the_sweeps_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    first = push_candidate(
        _candidate(_patch_for(tmp_path, head_sha, remote)), _sweep_target(head_sha), git_env={}, trailers=_TRAILERS,
    )
    # The fix's trailers, then the model: the rebuild still reads the fix from them.
    message = _git(remote, "log", "-1", "--format=%B", first).rstrip()
    assert message.endswith("\n\n" + "\n".join((*_TRAILERS, assisted_by())))
    assert ci_sweep.as_fix(first, message) == ci_sweep.Fix(
        first, message.splitlines()[0], "test-ubuntu", "https://x/runs/1",
    )
    newer = _advance(tmp_path, remote, "agent/backport/sweep/9.0", "backport.txt", "a backport\n")
    patch = _patch_for(tmp_path, newer, remote, path="other.txt")

    pushed = push_candidate(
        _candidate(patch, path="other.txt"), _sweep_target(newer), git_env={}, onto=first,
        trailers=("CI-Fix-Job: test-alpine",),
    )

    assert _git(remote, "rev-parse", "agent/backport/sweep/9.0").strip() == newer
    assert _git(remote, "rev-parse", "agent/backport/ci-sweep/9.0").strip() == pushed
    # The sweep's head, then the earlier fix, then this one: no merge, like the sweep's own history.
    assert _git(remote, "rev-list", "--parents", "-n", "1", pushed).split()[1:] == [
        _git(remote, "rev-parse", f"{pushed}^").strip(),
    ]
    assert _git(remote, "rev-parse", f"{pushed}~2").strip() == newer
    assert "CI-Fix-Job: test-ubuntu" in _git(remote, "log", "-1", "--format=%B", f"{pushed}^")
    # Against the sweep, the branch shows only the fixes.
    assert _git(remote, "diff", "--name-only", newer, pushed).split() == ["fix.txt", "other.txt"]


def test_a_fix_on_the_same_sweep_head_leaves_the_earlier_fixes_commits_as_they_are(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Their comments and table rows name them by commit."""
    remote, head_sha, _port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    first = push_candidate(
        _candidate(_patch_for(tmp_path, head_sha, remote)), _sweep_target(head_sha), git_env={}, trailers=_TRAILERS,
    )
    patch = _patch_for(tmp_path, head_sha, remote, path="other.txt")

    pushed = push_candidate(
        _candidate(patch, path="other.txt"), _sweep_target(head_sha), git_env={}, onto=first, trailers=_TRAILERS,
    )

    assert _git(remote, "rev-parse", f"{pushed}^").strip() == first


def test_a_fix_that_does_not_apply_on_top_of_the_ci_sweep_fixes_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    first = push_candidate(
        _candidate(_patch_for(tmp_path, head_sha, remote)), _sweep_target(head_sha), git_env={}, trailers=_TRAILERS,
    )
    checkout = tmp_path / "conflicting"
    _git(tmp_path, "clone", "-q", str(remote), str(checkout))
    _git(checkout, "checkout", "-q", head_sha)
    (checkout / "fix.txt").write_text("another fix\n")
    _git(checkout, "add", "--intent-to-add", "fix.txt")
    patch = _git(checkout, "diff", "--binary", "HEAD")

    with pytest.raises(PushRefused, match="does not apply on top of agent/backport/ci-sweep/9.0"):
        push_candidate(_candidate(patch), _sweep_target(head_sha), git_env={}, onto=first, trailers=_TRAILERS)
    assert _git(remote, "rev-parse", "agent/backport/ci-sweep/9.0").strip() == first


def test_a_ci_sweep_branch_with_someone_elses_commit_is_not_rebuilt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    push_candidate(
        _candidate(_patch_for(tmp_path, head_sha, remote)), _sweep_target(head_sha), git_env={}, trailers=_TRAILERS,
    )
    theirs = _advance(tmp_path, remote, "agent/backport/ci-sweep/9.0", "manual.txt", "a maintainer's change\n")
    patch = _patch_for(tmp_path, head_sha, remote, path="other.txt")

    with pytest.raises(PushRefused, match="commits the bot did not make"):
        push_candidate(_candidate(patch, path="other.txt"), _sweep_target(head_sha), git_env={}, onto=theirs)
    assert _git(remote, "rev-parse", "agent/backport/ci-sweep/9.0").strip() == theirs


def test_a_ci_sweep_branch_that_moved_is_not_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, head_sha, _port_sha = _remote(tmp_path)
    monkeypatch.setattr(push_mod, "github_https_url", lambda _repo: str(remote))
    first = push_candidate(_candidate(_patch_for(tmp_path, head_sha, remote)), _sweep_target(head_sha), git_env={})
    moved = _advance(tmp_path, remote, "agent/backport/ci-sweep/9.0", "manual.txt", "a maintainer's change\n")
    patch = _patch_for(tmp_path, head_sha, remote, path="other.txt")

    with pytest.raises(PushRefused, match="moved"):
        push_candidate(_candidate(patch, path="other.txt"), _sweep_target(head_sha), git_env={}, onto=first)
    assert _git(remote, "rev-parse", "agent/backport/ci-sweep/9.0").strip() == moved


@pytest.mark.parametrize("on_a_fork", [False, True])
def test_a_resolved_conflict_is_pushed_as_a_merge_onto_the_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_a_fork: bool,
) -> None:
    """The patch is the whole change on the base branch's tip; the commit keeps what was pushed before."""
    branch = "agent/fix/issue-7-1"
    remote, base_sha, _port_sha = _remote(tmp_path, branch)
    old_head = _advance(tmp_path, remote, branch, "old.txt", "the change on the old base\n")
    base_sha = _git(remote, "rev-parse", "unstable").strip()
    patch = _patch_for(tmp_path, base_sha, remote)
    fork = tmp_path / "fork.git"
    _git(tmp_path, "clone", "-q", "--bare", str(remote), str(fork))
    if on_a_fork:
        # GitHub lists a pull request's head in the target repository, on no branch of it.
        _git(remote, "update-ref", "refs/pull/7/head", old_head)
        _git(remote, "branch", "-D", branch)
        remote, base = fork, remote
    else:
        base = remote
    monkeypatch.setattr(push_mod, "github_https_url", lambda repo: str(base if repo == "valkey-io/valkey" else remote))
    target = replace(
        _target(base_sha, branch=branch), conflicting_head=old_head,
        repo_full_name="bot/valkey" if on_a_fork else "valkey-io/valkey", base_repo_full_name="valkey-io/valkey",
    )

    pushed = push_candidate(replace(_candidate(patch), title="Merge branch 'unstable'"), target, git_env={})

    assert _git(remote, "rev-parse", branch).strip() == pushed
    assert _git(remote, "log", "-1", "--format=%P", pushed).split() == [old_head, base_sha]
    assert _git(remote, "log", "-1", "--format=%s%n%an", pushed).split("\n")[:2] == ["Merge branch 'unstable'", COMMIT_NAME]
    # The tree is the base branch's with the patch, and nothing of the old head that the patch leaves out.
    assert _git(remote, "ls-tree", "--name-only", pushed).split() == ["fix.txt", "seed.txt", "upstream.txt"]
    # The lease is the head it merges: once someone has pushed to the branch, nothing is pushed.
    _advance(tmp_path, remote, branch, "theirs.txt", "a committer's commit\n")
    with pytest.raises(PushStale):
        push_candidate(_candidate(patch), target, git_env={})
    with pytest.raises(PushRefused, match="malformed SHA"):
        push_candidate(_candidate(patch), replace(target, conflicting_head="not-a-sha"), git_env={})


def test_a_commit_message_cannot_close_an_issue_or_mention_anyone() -> None:
    candidate = replace(
        _candidate("diff"), title="Fix the reply, fixes #99", root_cause="As @someone said in https://evil.example.",
    )

    message = push_mod.commit_message(candidate)

    assert message.splitlines()[0] == "Fix the reply, fixes #\u200b99"
    assert "As @\u200bsomeone said in https:\u200b//evil.example." in message
    assert "Closes #\u200b7." in push_mod.commit_message(replace(candidate, reasoning="Closes #7."))
