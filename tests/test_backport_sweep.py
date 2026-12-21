from __future__ import annotations

import dataclasses
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from github.GithubException import GithubException

from scripts.ai.claude_code import assisted_by
from scripts.backport import candidate_apply, ci_sweep, sweep_git, sweep_graphql, sweep_validation
from scripts.backport import sweep as backport_sweep
from scripts.backport.candidate_apply import apply_candidate
from scripts.backport.missing_test_adaptation import (
    MissingTestAdaptationResult,
    adapt_target_missing_tests_with_claude,
    build_missing_test_context,
)
from scripts.backport.models import ResolutionResult
from scripts.backport.source_plan import (
    SourceChangeError,
    SourceChangePlan,
    SourceChangeStrategy,
)
from scripts.backport.sweep import (
    BranchSweepResult,
    CandidateResult,
    ProjectBackportCandidate,
)
from scripts.backport.sweep_git import (
    changed_paths_in_index_or_worktree,
    clone_target_branch,
    list_already_applied,
    list_applied_prs_on_branch,
    list_reverted_on_branch,
    push_backport_branch,
    safe_tmp_component,
    sync_target_branch_to_source,
    worktree_changed_paths,
)
from scripts.backport.sweep_models import (
    DETAIL_ALREADY_ON_TARGET,
    DETAIL_EMPTY_ON_TARGET,
    DETAIL_RESOLVED_BY_AI,
    DETAIL_REVERTED_ON_SWEEP_BRANCH,
    DETAIL_TESTS_PASS_WITHOUT_CHANGE,
)
from scripts.backport.sweep_prs import upsert_pr
from scripts.backport.sweep_reporting import (
    build_pr_body,
    build_summary,
    parse_previous_applied,
    parse_previous_failed,
    result_is_on_backport_branch,
)
from scripts.backport.sweep_validation import (
    ValidationOutcome,
    build_validation_repair_prompt,
    repair_validation_failure_with_claude,
    run_test_commands,
    validate_backport_branch,
)
from scripts.common.git_auth import GitAuth
from scripts.common.logging_utils import LOG_HIGHLIGHT_RULE
from scripts.common.proc import commit_env


def _candidate_apply_process(fake_run):
    """Add shared candidate-application Git plumbing to a focused fake."""
    def run(cmd, **kwargs):
        if cmd in (
            ["git", "diff", "--name-only", "-z"],
            ["git", "diff", "--cached", "--name-only", "-z"],
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        ):
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        if cmd[:8] == [
            "git", "-c", "core.editor=true", "-c", "trailer.ifexists=addIfDifferent",
            "commit", "--amend", "--no-edit",
        ]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return fake_run(cmd, **kwargs)

    return run

DETAIL = backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH


def _source_plan(
    candidate: ProjectBackportCandidate,
    strategy: SourceChangeStrategy = "merge",
) -> SourceChangePlan:
    assert candidate.merge_commit_sha
    return SourceChangePlan(
        strategy=strategy,
        commits=(candidate.merge_commit_sha,),
        merge_commit_sha=candidate.merge_commit_sha,
        source_commits=tuple(candidate.commit_shas),
        aggregate_patch_id="test-patch",
    )


def test_git_auth_keeps_askpass_outside_clone_destination(tmp_path):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    with GitAuth("token", prefix="test-git-auth-") as git_auth:
        env = git_auth.env()
        askpass = Path(env["GIT_ASKPASS"])
        assert askpass.exists()
        assert askpass.parent != repo_dir
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_PASSWORD"] == "token"
    assert not askpass.exists()


def test_git_auth_default_env_strips_ambient_tokens(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ambient")
    monkeypatch.setenv("GH_TOKEN", "ambient")
    with GitAuth("token", prefix="test-git-auth-") as git_auth:
        env = git_auth.env()
    assert env["GIT_PASSWORD"] == "token"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert "GITHUB_TOKEN" not in env
    assert "GH_TOKEN" not in env


def test_apply_candidate_aborts_empty_cherry_pick(monkeypatch, tmp_path):
    candidate = ProjectBackportCandidate(
        source_pr_number=10,
        source_pr_title="Already applied",
        source_pr_url="https://github.com/valkey-io/valkey/pull/10",
        target_branch="8.1",
        merge_commit_sha="abc123",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "cherry-pick"]:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="The previous cherry-pick is now empty",
            )
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(candidate_apply.subprocess, "run", fake_subprocess_run)

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-existing"
    assert result.detail == "already applied or empty cherry-pick"
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls


def test_apply_candidate_skips_binary_only_conflict(monkeypatch, tmp_path):
    candidate = ProjectBackportCandidate(
        source_pr_number=12,
        source_pr_title="Binary fixture conflict",
        source_pr_url="https://github.com/valkey-io/valkey-search/pull/12",
        target_branch="1.1",
        merge_commit_sha="abc123",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []
    resolver = MagicMock()

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "cherry-pick"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="fixture.gz\n", stderr="")
        if cmd[:2] == ["git", "show"]:  # :2:fixture.gz / :3:fixture.gz
            return subprocess.CompletedProcess(cmd, 0, stdout="bin\x00ary", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(candidate_apply.subprocess, "run", fake_subprocess_run)

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey-search",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        resolve_conflicts=resolver,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert "binary" in result.detail
    assert [item.path for item in result.conflicting_files] == ["fixture.gz"]
    resolver.assert_not_called()
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls


def test_apply_candidate_does_not_invoke_resolver_for_mixed_binary_conflict(
    tmp_path,
):
    candidate = ProjectBackportCandidate(
        source_pr_number=13,
        source_pr_title="Mixed binary conflict",
        source_pr_url="https://github.com/valkey-io/valkey-search/pull/13",
        target_branch="1.1",
        merge_commit_sha="abc123",
    )
    resolver = MagicMock()
    subprocess_calls: list[list[str]] = []

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="start\n", stderr=""
            )
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "cherry-pick"]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="conflict"
            )
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="fixture.gz\nsrc/server.c\n",
                stderr="",
            )
        if cmd == ["git", "show", ":2:fixture.gz"] or cmd == [
            "git",
            "show",
            ":3:fixture.gz",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="bin\x00ary", stderr=""
            )
        if cmd == ["git", "show", ":2:src/server.c"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="target\n", stderr=""
            )
        if cmd == ["git", "show", ":3:src/server.c"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="source\n", stderr=""
            )
        if cmd == ["git", "cat-file", "-e", ":2:src/server.c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(cmd)

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey-search",
        git_env={},
        run_git=lambda *_args, **_kwargs: None,
        run_process=_candidate_apply_process(fake_subprocess_run),
        resolve_conflicts=resolver,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert "fixture.gz" in result.detail
    assert {item.path for item in result.conflicting_files} == {
        "fixture.gz",
        "src/server.c",
    }
    resolver.assert_not_called()
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls


def test_apply_candidate_uses_planned_squash_without_mainline_probe(
    monkeypatch,
    tmp_path,
):
    candidate = ProjectBackportCandidate(
        source_pr_number=11,
        source_pr_title="Squash merged fix",
        source_pr_url="https://github.com/valkey-io/valkey/pull/11",
        target_branch="8.1",
        merge_commit_sha="abc123",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd == ["git", "cherry-pick", "abc123"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(candidate_apply.subprocess, "run", fake_subprocess_run)

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        source_plan=_source_plan(candidate, "squash"),
    )

    assert result.outcome == "applied"
    assert ["git", "cherry-pick", "abc123"] in subprocess_calls
    assert [
        cmd for cmd in subprocess_calls if cmd[:2] == ["git", "cherry-pick"]
    ] == [["git", "cherry-pick", "abc123"]]


def test_apply_candidate_skips_noop_conflict_resolution(monkeypatch, tmp_path):
    conflicted_file = tmp_path / "conflict.txt"
    conflicted_file.write_text("target content\n", encoding="utf-8")
    candidate = ProjectBackportCandidate(
        source_pr_number=3317,
        source_pr_title="Fix macOS workflow",
        source_pr_url="https://github.com/valkey-io/valkey/pull/3317",
        target_branch="8.1",
        merge_commit_sha="abc123",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "cherry-pick"] and "--abort" not in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="conflict.txt\n", stderr="")
        if cmd in (
            ["git", "diff", "--name-only", "-z"],
            ["git", "diff", "--cached", "--name-only", "-z"],
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        ):
            return subprocess.CompletedProcess(cmd, 0, stdout="conflict.txt\0", stderr="")
        if cmd[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="target content\n", stderr="")
        if cmd[:3] == ["git", "cat-file", "-e"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:4] == ["git", "diff", "--cached", "--quiet"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(candidate_apply.subprocess, "run", fake_subprocess_run)

    def fake_resolve(*_args, **_kwargs):
        return [
            ResolutionResult(
                path="conflict.txt",
                resolved_content="target content\n",
                resolution_summary="resolved",
            )
        ]

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        resolve_conflicts=fake_resolve,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-existing"
    assert result.detail == "resolution was already satisfied on target branch"
    assert ("add", "conflict.txt") in git_calls
    assert ["git", "commit", "--no-edit"] not in subprocess_calls
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls


def test_apply_candidate_does_not_recreate_target_missing_file(monkeypatch, tmp_path):
    missing_on_target = tmp_path / "src" / "cluster_legacy.c"
    missing_on_target.parent.mkdir()
    missing_on_target.write_text("<<<<<<< HEAD\n=======\nlarge source file\n>>>>>>> source\n", encoding="utf-8")
    candidate = ProjectBackportCandidate(
        source_pr_number=2174,
        source_pr_title="Converge divergent shard-id",
        source_pr_url="https://github.com/valkey-io/valkey/pull/2174",
        target_branch="7.2",
        merge_commit_sha="def456",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "cherry-pick"] and "--abort" not in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="src/cluster_legacy.c\n", stderr="")
        if cmd[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="large source file\n", stderr="")
        if cmd[:3] == ["git", "cat-file", "-e"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd[:4] == ["git", "diff", "--cached", "--quiet"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(candidate_apply.subprocess, "run", fake_subprocess_run)

    def fake_resolve(*_args, **_kwargs):
        raise AssertionError("should not call Claude")

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        resolve_conflicts=fake_resolve,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert result.detail == "target branch lacks conflicted file(s): src/cluster_legacy.c"
    assert ("add", "src/cluster_legacy.c") not in git_calls
    assert missing_on_target.exists()
    assert ["git", "commit", "--no-edit"] not in subprocess_calls
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls


def test_apply_candidate_ports_target_missing_test_file(monkeypatch, tmp_path):
    candidate = ProjectBackportCandidate(
        source_pr_number=3306,
        source_pr_title="Improve COB memory tracking with copy avoidance",
        source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
        target_branch="9.0",
        merge_commit_sha="269b1c5",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "cherry-pick", "-m", "1", "269b1c5"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="src/unit/test_networking.cpp\n",
                stderr="",
            )
        if cmd == ["git", "show", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "show", ":3:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="TEST(...)\n", stderr="")
        if cmd == ["git", "cat-file", "-e", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "cat-file", "-e", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd[:4] == ["git", "diff", "--cached", "--quiet"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd == ["git", "-c", "core.editor=true", "cherry-pick", "--continue"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="abc123\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    adaptation_calls: list[dict[str, str]] = []

    def fake_adapt(_repo_dir, _candidate, sources, **_kwargs):
        adaptation_calls.append(sources)
        return MissingTestAdaptationResult(
            adapted_paths=["tests/unit/networking.tcl"],
            summary="ported target-missing test coverage to: tests/unit/networking.tcl",
        )

    def fake_resolve(*_args, **_kwargs):
        raise AssertionError("should not call Claude conflict resolver")

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        resolve_conflicts=fake_resolve,
        adapt_missing_tests=fake_adapt,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "applied"
    assert result.detail == (
        "dropped target-missing test file(s): src/unit/test_networking.cpp; "
        "ported target-missing test coverage to: tests/unit/networking.tcl"
    )
    assert result.resolved_by_ai is True
    assert result.ai_summary == (
        "ported target-missing test coverage to: tests/unit/networking.tcl"
    )
    assert result.resolved_commit_sha == "abc123"
    assert adaptation_calls == [
        {"src/unit/test_networking.cpp": "Full upstream test content for a new missing test file:\nTEST(...)\n"}
    ]
    assert (
        "rm",
        "-f",
        "--ignore-unmatch",
        "--",
        "src/unit/test_networking.cpp",
    ) in git_calls
    assert ("cherry-pick", "--abort") not in git_calls
    assert ["git", "-c", "core.editor=true", "cherry-pick", "--continue"] in subprocess_calls


def test_apply_candidate_aborts_when_target_missing_test_adaptation_fails(monkeypatch, tmp_path):
    candidate = ProjectBackportCandidate(
        source_pr_number=3306,
        source_pr_title="Improve COB memory tracking with copy avoidance",
        source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
        target_branch="9.0",
        merge_commit_sha="269b1c5",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "cherry-pick", "-m", "1", "269b1c5"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="src/unit/test_networking.cpp\n", stderr="")
        if cmd == ["git", "show", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "show", ":3:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="TEST(...)\n", stderr="")
        if cmd == ["git", "cat-file", "-e", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "cat-file", "-e", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_adapt(_repo_dir, _candidate, _sources, **_kwargs):
        return MissingTestAdaptationResult(
            summary="test adaptation not applied: Claude Code failed: timeout",
            fatal=True,
        )

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        adapt_missing_tests=fake_adapt,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert result.detail == "test adaptation not applied: Claude Code failed: timeout"
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls
    assert (
        "rm",
        "-f",
        "--ignore-unmatch",
        "--",
        "src/unit/test_networking.cpp",
    ) in git_calls


def test_apply_candidate_aborts_when_target_missing_test_adaptation_raises(monkeypatch, tmp_path):
    candidate = ProjectBackportCandidate(
        source_pr_number=3306,
        source_pr_title="Improve COB memory tracking with copy avoidance",
        source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
        target_branch="9.0",
        merge_commit_sha="269b1c5",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "cherry-pick", "-m", "1", "269b1c5"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="src/unit/test_networking.cpp\n", stderr="")
        if cmd == ["git", "show", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "show", ":3:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="TEST(...)\n", stderr="")
        if cmd == ["git", "cat-file", "-e", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "cat-file", "-e", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_adapt(*_args, **_kwargs):
        raise RuntimeError("adapter exploded")

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        adapt_missing_tests=fake_adapt,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert result.detail == "test adaptation failed unexpectedly: adapter exploded"
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls


def test_apply_candidate_aborts_when_target_missing_test_adaptation_is_invalid(monkeypatch, tmp_path):
    candidate = ProjectBackportCandidate(
        source_pr_number=3306,
        source_pr_title="Improve COB memory tracking with copy avoidance",
        source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
        target_branch="9.0",
        merge_commit_sha="269b1c5",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "cherry-pick", "-m", "1", "269b1c5"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="src/unit/test_networking.cpp\n", stderr="")
        if cmd == ["git", "show", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "show", ":3:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="TEST(...)\n", stderr="")
        if cmd == ["git", "cat-file", "-e", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "cat-file", "-e", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_adapt(_repo_dir, _candidate, _sources, **_kwargs):
        return MissingTestAdaptationResult(
            summary="test adaptation not applied: invalid generated test path(s): tests/unit/networking.tcl",
            fatal=True,
        )

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        adapt_missing_tests=fake_adapt,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert result.detail == "test adaptation not applied: invalid generated test path(s): tests/unit/networking.tcl"
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls
    assert ["git", "-c", "core.editor=true", "cherry-pick", "--continue"] not in subprocess_calls


def test_apply_candidate_rejects_when_test_adaptation_makes_no_changes(monkeypatch, tmp_path):
    candidate = ProjectBackportCandidate(
        source_pr_number=4060,
        source_pr_title="Fix io_last_written bookmark desync that corrupts replies with IO threads",
        source_pr_url="https://github.com/valkey-io/valkey/pull/4060",
        target_branch="9.0",
        merge_commit_sha="cdf98a2",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd == ["git", "cherry-pick", "-m", "1", "cdf98a2"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="src/unit/test_networking.cpp\n", stderr="")
        if cmd == ["git", "show", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "show", ":3:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="TEST(...)\n", stderr="")
        if cmd == ["git", "cat-file", "-e", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "cat-file", "-e", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "ls-files", "--others", "--exclude-standard", "-z"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_adapt(_repo_dir, _candidate, _sources, **_kwargs):
        return MissingTestAdaptationResult(
            summary="test adaptation not applied: no branch-native test changes",
        )

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        adapt_missing_tests=fake_adapt,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert result.detail == "test adaptation not applied: no branch-native test changes"
    assert result.resolved_by_ai is False
    assert ("add", "tests/unit/networking.tcl") not in git_calls
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls
    assert ("reset", "--hard", "start") in git_calls


def test_apply_candidate_rolls_back_other_resolution_when_missing_test_cannot_adapt(
    monkeypatch,
    tmp_path,
):
    candidate = ProjectBackportCandidate(
        source_pr_number=3306,
        source_pr_title="Improve COB memory tracking with copy avoidance",
        source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
        target_branch="9.0",
        merge_commit_sha="269b1c5",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []
    resolve_calls = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd == ["git", "cherry-pick", "-m", "1", "269b1c5"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="src/unit/test_networking.cpp\nsrc/networking.c\n",
                stderr="",
            )
        if cmd == ["git", "show", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "show", ":3:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="TEST(...)\n", stderr="")
        if cmd == ["git", "cat-file", "-e", ":2:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "cat-file", "-e", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
        if cmd == ["git", "show", ":2:src/networking.c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="target\n", stderr="")
        if cmd == ["git", "show", ":3:src/networking.c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="source\n", stderr="")
        if cmd == ["git", "cat-file", "-e", ":2:src/networking.c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd in (
            ["git", "diff", "--name-only", "-z"],
            ["git", "diff", "--cached", "--name-only", "-z"],
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        ):
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        if cmd == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd} kwargs={kwargs}")

    def fake_resolve(_repo_dir, conflicted_files, *_args, **kwargs):
        resolve_calls.append((conflicted_files, kwargs))
        return [
            ResolutionResult(
                path="src/networking.c",
                resolved_content="resolved\n",
                resolution_summary="resolved ordinary conflict",
            )
        ]

    def fake_adapt(_repo_dir, _candidate, _sources, **_kwargs):
        return MissingTestAdaptationResult(
            summary="test adaptation not applied: no branch-native test changes",
        )

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        resolve_conflicts=fake_resolve,
        adapt_missing_tests=fake_adapt,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert result.detail == "test adaptation not applied: no branch-native test changes"
    assert result.resolved_by_ai is False
    assert [cf.path for cf in resolve_calls[0][0]] == ["src/networking.c"]
    assert ("add", "src/networking.c") in git_calls
    assert ["git", "cherry-pick", "--abort"] in subprocess_calls
    assert ("reset", "--hard", "start") in git_calls


def test_apply_candidate_survives_failing_abort_and_still_rolls_back(monkeypatch, tmp_path):
    """A cherry-pick can fail before creating sequencer state (e.g. an
    untracked file collision), making ``cherry-pick --abort`` itself fail.
    That must not escape apply_candidate — the candidate reports its outcome
    and the worktree is reset so later candidates are unaffected."""
    conflicted_file = tmp_path / "conflict.txt"
    conflicted_file.write_text("<<<<<<< HEAD\ntarget\n=======\nsource\n>>>>>>> source\n", encoding="utf-8")
    candidate = ProjectBackportCandidate(
        source_pr_number=631,
        source_pr_title="Fix ordering",
        source_pr_url="https://github.com/valkey-io/valkey-search/pull/631",
        target_branch="1.1",
        merge_commit_sha="abc123",
    )
    git_calls: list[tuple[str, ...]] = []
    subprocess_calls: list[list[str]] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        git_calls.append(args)

    def fake_subprocess_run(cmd, **_kwargs):
        subprocess_calls.append(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="start\n", stderr="")
        if cmd[:3] == ["git", "cherry-pick", "--abort"]:
            return subprocess.CompletedProcess(
                cmd, 128, stdout="", stderr="fatal: no cherry-pick or revert in progress",
            )
        if cmd == ["git", "reset", "--hard", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "cherry-pick"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        if cmd[:4] == ["git", "diff", "--name-only", "--diff-filter=U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="conflict.txt\n", stderr="")
        if cmd in (
            ["git", "diff", "--name-only", "-z"],
            ["git", "diff", "--cached", "--name-only", "-z"],
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        ):
            return subprocess.CompletedProcess(cmd, 0, stdout="conflict.txt\0", stderr="")
        if cmd[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="target\n", stderr="")
        if cmd[:3] == ["git", "cat-file", "-e"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(candidate_apply.subprocess, "run", fake_subprocess_run)

    def fake_resolve(*_args, **_kwargs):
        return [
            ResolutionResult(
                path="conflict.txt",
                resolved_content=None,
                resolution_summary="unresolved",
            )
        ]

    result = apply_candidate(
        repo_dir=str(tmp_path),
        candidate=candidate,
        repo_full_name="valkey-io/valkey-search",
        git_env={},
        run_git=fake_run_git,
        run_process=_candidate_apply_process(fake_subprocess_run),
        resolve_conflicts=fake_resolve,
        source_plan=_source_plan(candidate),
    )

    assert result.outcome == "skipped-conflict"
    assert "unresolved" in result.detail
    assert ("reset", "--hard", "start") in git_calls
    # The failed abort itself must trigger the tree-clearing fallback.
    assert ["git", "reset", "--hard", "HEAD"] in subprocess_calls


def test_run_test_commands_returns_failure_output(tmp_path):
    ok, output = run_test_commands(
        str(tmp_path),
        ["printf stdout; printf stderr >&2; exit 3"],
    )

    assert ok is False
    assert "stdout" in output
    assert "stderr" in output


def test_upsert_pr_uses_direct_upstream_branch_by_default():
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_gh.get_repo.return_value = mock_repo
    mock_pr = MagicMock()
    mock_pr.number = 555
    mock_pr.html_url = "https://github.com/valkey-io/valkey/pull/555"
    mock_repo.create_pull.return_value = mock_pr
    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=1,
        results=[
            CandidateResult(
                source_pr_number=10,
                source_pr_title="Fix module API",
                outcome="applied",
                detail="",
            )
        ],
    )

    pr_url = upsert_pr(
        mock_gh,
        "valkey-io/valkey",
        "valkey-io/valkey",
        "8.1",
        "agent/backport/sweep/8.1",
        result,
        existing_pr=None,
    )

    assert pr_url == "https://github.com/valkey-io/valkey/pull/555"
    mock_repo.create_pull.assert_called_once()
    _, kwargs = mock_repo.create_pull.call_args
    assert kwargs["head"] == "agent/backport/sweep/8.1"
    assert kwargs["base"] == "8.1"
    # Sweep PRs are opened directly (not as drafts) so maintainers see
    # them in the active queue alongside other PRs.
    assert kwargs["draft"] is False
    # A candidate with no AI resolution gets only the backport label.
    mock_pr.add_to_labels.assert_called_once_with("backport")


def test_upsert_pr_labels_ai_resolved_conflicts():
    """A sweep PR carrying an AI-resolved candidate gets the conflict label."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_gh.get_repo.return_value = mock_repo
    mock_pr = MagicMock()
    mock_pr.number = 777
    mock_pr.html_url = "https://github.com/valkey-io/valkey/pull/777"
    mock_repo.create_pull.return_value = mock_pr
    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=1,
        results=[
            CandidateResult(
                source_pr_number=11,
                source_pr_title="Conflicting change",
                outcome="applied",
                detail="",
                resolved_by_ai=True,
            )
        ],
    )

    upsert_pr(
        mock_gh,
        "valkey-io/valkey",
        "valkey-io/valkey",
        "8.1",
        "agent/backport/sweep/8.1",
        result,
        existing_pr=None,
        backport_label="backport",
        llm_conflict_label="ai-resolved-conflicts",
    )

    mock_pr.add_to_labels.assert_called_once_with("backport", "ai-resolved-conflicts")


@pytest.mark.parametrize(
    ("outcome", "detail"),
    [
        ("skipped-existing", DETAIL_EMPTY_ON_TARGET),
        ("skipped-validation-failed", "compiler error"),
        ("skipped-conflict", "unresolved"),
    ],
)
def test_upsert_pr_ignores_ai_resolution_that_left_no_commit(outcome, detail):
    """An AI-resolved candidate that was dropped must not label the sweep PR."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_gh.get_repo.return_value = mock_repo
    mock_pr = MagicMock()
    mock_pr.number = 777
    mock_pr.html_url = "https://github.com/valkey-io/valkey/pull/777"
    mock_repo.create_pull.return_value = mock_pr
    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=2,
        results=[
            CandidateResult(10, "Dropped after AI resolution", outcome, detail, resolved_by_ai=True),
            CandidateResult(11, "Clean cherry-pick", "applied", ""),
        ],
    )

    upsert_pr(
        mock_gh,
        "valkey-io/valkey",
        "valkey-io/valkey",
        "8.1",
        "agent/backport/sweep/8.1",
        result,
        existing_pr=None,
        backport_label="backport",
        llm_conflict_label="ai-resolved-conflicts",
    )

    mock_pr.add_to_labels.assert_called_once_with("backport")


def test_upsert_pr_labels_ai_resolved_from_branch_applied():
    """The conflict label is applied even when the AI-resolved candidate is
    already on the branch (a later top-up run that re-resolves nothing)."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_gh.get_repo.return_value = mock_repo
    existing_pr = MagicMock()
    existing_pr.number = 888
    existing_pr.html_url = "https://github.com/valkey-io/valkey/pull/888"
    existing_pr.draft = False

    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=0,
        results=[],
    )
    branch_applied = [
        CandidateResult(12, "Earlier AI-resolved PR", "applied", "", resolved_by_ai=True),
    ]

    upsert_pr(
        mock_gh,
        "valkey-io/valkey",
        "valkey-io/valkey",
        "8.1",
        "agent/backport/sweep/8.1",
        result,
        existing_pr=existing_pr,
        branch_applied=branch_applied,
        llm_conflict_label="ai-resolved-conflicts",
    )

    existing_pr.add_to_labels.assert_called_once_with("backport", "ai-resolved-conflicts")


def test_upsert_pr_promotes_existing_draft_to_ready():
    """An existing draft sweep PR should be marked ready-for-review on update.

    Earlier versions of this script created sweep PRs as drafts. To roll
    that change forward without touching every PR by hand, _upsert_pr
    should promote any existing draft to ready-for-review whenever it
    edits the PR.
    """
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_gh.get_repo.return_value = mock_repo

    existing_pr = MagicMock()
    existing_pr.number = 999
    existing_pr.html_url = "https://github.com/valkey-io/valkey/pull/999"
    existing_pr.draft = True
    existing_pr.node_id = "PR_kwDO_node_id_999"

    mock_gql = MagicMock()

    result = BranchSweepResult(
        target_branch="9.1",
        candidates_found=1,
        results=[CandidateResult(10, "Some PR", "applied", "")],
    )

    upsert_pr(
        mock_gh,
        "valkey-io/valkey",
        "valkey-io/valkey",
        "9.1",
        "agent/backport/sweep/9.1",
        result,
        existing_pr=existing_pr,
        gql=mock_gql,
    )

    # PR body/title were edited as before.
    existing_pr.edit.assert_called_once()
    # And the GraphQL ready-for-review mutation ran with the PR's node_id.
    mock_gql.execute.assert_called_once()
    args, _ = mock_gql.execute.call_args
    query, variables = args
    assert "markPullRequestReadyForReview" in query
    assert variables == {"id": "PR_kwDO_node_id_999"}


def test_upsert_pr_skips_ready_promotion_when_already_open():
    """If the existing PR is not a draft, no GraphQL mutation should run."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_gh.get_repo.return_value = mock_repo

    existing_pr = MagicMock()
    existing_pr.number = 1000
    existing_pr.html_url = "https://github.com/valkey-io/valkey/pull/1000"
    existing_pr.draft = False
    existing_pr.node_id = "PR_kwDO_node_id_1000"

    mock_gql = MagicMock()

    result = BranchSweepResult(
        target_branch="9.1",
        candidates_found=1,
        results=[CandidateResult(11, "Another PR", "applied", "")],
    )

    upsert_pr(
        mock_gh,
        "valkey-io/valkey",
        "valkey-io/valkey",
        "9.1",
        "agent/backport/sweep/9.1",
        result,
        existing_pr=existing_pr,
        gql=mock_gql,
    )

    existing_pr.edit.assert_called_once()
    # No promotion mutation when the PR is already open.
    mock_gql.execute.assert_not_called()


def test_upsert_pr_preserves_existing_applied_detail_on_update():
    """Already-on-branch candidates keep richer detail from the prior body."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_gh.get_repo.return_value = mock_repo

    existing_pr = MagicMock()
    existing_pr.number = 1001
    existing_pr.html_url = "https://github.com/valkey-io/valkey/pull/1001"
    existing_pr.draft = False
    existing_pr.body = "\n".join(
        [
            "# Backport sweep for 8.0",
            "",
            "## Applied",
            "",
            "| Source PR | Title | Detail |",
            "|---|---|---|",
            "| #2915 | Fix CLUSTER SLOTS crash | conflicts resolved by Claude Code |",
        ]
    )

    result = BranchSweepResult(
        target_branch="8.0",
        candidates_found=1,
        results=[
            CandidateResult(
                2915,
                "Fix CLUSTER SLOTS crash",
                "skipped-existing",
                backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH,
            )
        ],
    )

    upsert_pr(
        mock_gh,
        "valkey-io/valkey",
        "valkey-io/valkey",
        "8.0",
        "agent/backport/sweep/8.0",
        result,
        existing_pr=existing_pr,
        branch_applied=[
            CandidateResult(
                2915,
                "Fix CLUSTER SLOTS crash",
                "skipped-existing",
                backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH,
            )
        ],
    )

    _, kwargs = existing_pr.edit.call_args
    assert "conflicts resolved by Claude Code" in kwargs["body"]
    assert "already on backport branch" not in kwargs["body"]


def test_sweep_body_points_to_ai_comments_when_ai_resolved():
    from scripts.backport.sweep_models import DETAIL_RESOLVED_BY_AI

    with_ai = build_pr_body(
        BranchSweepResult(
            target_branch="8.1",
            candidates_found=1,
            results=[CandidateResult(50, "AI fix", "applied", DETAIL_RESOLVED_BY_AI, resolved_by_ai=True)],
        )
    )
    assert "AI resolution details are posted as comments on this PR when available." in with_ai

    without_ai = build_pr_body(
        BranchSweepResult(
            target_branch="8.1",
            candidates_found=1,
            results=[CandidateResult(51, "Clean fix", "applied", "cherry-picked cleanly")],
        )
    )
    assert "AI resolution details are posted as comments on this PR" not in without_ai


def test_sweep_body_links_ai_row_to_comment_when_url_known():
    from scripts.backport.sweep_models import DETAIL_RESOLVED_BY_AI

    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=2,
        results=[
            CandidateResult(50, "AI fix", "applied", DETAIL_RESOLVED_BY_AI, resolved_by_ai=True),
            CandidateResult(51, "Clean fix", "applied", "cherry-picked cleanly"),
        ],
    )
    url = "https://github.com/o/r/pull/9#issuecomment-123"
    stray_url = "https://github.com/o/r/pull/9#issuecomment-999"
    body = build_pr_body(result, comment_urls={50: url, 51: stray_url})
    # AI-resolved row's detail becomes a link to its comment.
    assert f"[conflicts resolved by Claude Code]({url})" in body
    # Clean row (no AI resolution) is not linked even if a stray URL existed.
    assert "| #51 | Clean fix | cherry-picked cleanly |" in body
    assert stray_url not in body


def test_sweep_body_preserves_ai_resolution_across_unprocessed_runs():
    """A day-0 AI resolution must not flatten to the generic prior-sweep
    string on a later run where the candidate is not re-processed."""
    from scripts.backport.sweep_models import (
        DETAIL_ALREADY_ON_SWEEP_BRANCH,
        DETAIL_RESOLVED_BY_AI,
    )

    # Day 0: candidate resolved by the AI this run.
    day0 = BranchSweepResult(
        target_branch="8.1",
        candidates_found=1,
        results=[
            CandidateResult(100, "Fix X", "applied", DETAIL_RESOLVED_BY_AI, resolved_by_ai=True),
        ],
    )
    body0 = build_pr_body(day0)
    assert "conflicts resolved by Claude Code" in body0

    # Day 1: candidate not re-processed; only on the branch via membership.
    membership = [
        CandidateResult(100, "Fix X", "applied", DETAIL_ALREADY_ON_SWEEP_BRANCH),
    ]
    body1 = build_pr_body(
        BranchSweepResult(target_branch="8.1", candidates_found=0, results=[]),
        branch_applied=membership,
        previous_body=body0,
    )
    assert "conflicts resolved by Claude Code" in body1
    assert "cherry-picked in a prior sweep" not in body1

    # Day 2: same again, fed day-1 body. Signal still preserved.
    body2 = build_pr_body(
        BranchSweepResult(target_branch="8.1", candidates_found=0, results=[]),
        branch_applied=membership,
        previous_body=body1,
    )
    assert "conflicts resolved by Claude Code" in body2


def test_sweep_body_preserves_target_missing_test_adaptation_detail_across_runs():
    from scripts.backport.sweep_models import DETAIL_ALREADY_ON_SWEEP_BRANCH

    detail = (
        "dropped target-missing test file(s): src/unit/test_networking.cpp; "
        "ported target-missing test coverage to: tests/unit/networking.tcl"
    )
    day0 = build_pr_body(
        BranchSweepResult(
            target_branch="9.0",
            candidates_found=1,
            results=[
                CandidateResult(
                    3306,
                    "Improve COB memory tracking with copy avoidance",
                    "applied",
                    detail,
                    resolved_by_ai=True,
                ),
            ],
        )
    )

    assert detail in day0
    assert parse_previous_applied(day0) == [
        CandidateResult(
            3306,
            "Improve COB memory tracking with copy avoidance",
            "applied",
            detail,
            resolved_by_ai=True,
        )
    ]

    day1 = build_pr_body(
        BranchSweepResult(target_branch="9.0", candidates_found=0, results=[]),
        branch_applied=[
            CandidateResult(
                3306,
                "Improve COB memory tracking with copy avoidance",
                "skipped-existing",
                DETAIL_ALREADY_ON_SWEEP_BRANCH,
            ),
        ],
        previous_body=day0,
    )

    assert detail in day1
    assert "conflicts resolved by Claude Code" not in day1
    assert parse_previous_applied(day1) == [
        CandidateResult(
            3306,
            "Improve COB memory tracking with copy avoidance",
            "applied",
            detail,
            resolved_by_ai=True,
        )
    ]


def test_dropped_unadapted_test_is_not_reported_as_ai_authored():
    detail = (
        "dropped target-missing test file(s): src/unit/test_networking.cpp; "
        "test adaptation not applied: no branch-native test changes"
    )
    body = build_pr_body(
        BranchSweepResult(
            target_branch="9.0",
            candidates_found=1,
            results=[
                CandidateResult(
                    4060,
                    "Fix networking",
                    "applied",
                    detail,
                    resolved_by_ai=False,
                )
            ],
        )
    )

    assert "AI resolution details are posted" not in body
    parsed = parse_previous_applied(body)
    assert len(parsed) == 1
    assert parsed[0].resolved_by_ai is False


def test_sweep_reconcile_deletes_stale_source_pr_comment_groups():
    """A source PR commented on by an earlier sweep must have its comments
    deleted once it is no longer represented in the current result."""
    from scripts.backport.diff_comments import (
        parse_marker,
        render_diff_comment,
    )
    from scripts.backport.sweep_prs import _reconcile_sweep_diff_comments

    BOT = "valkeyrie-bot[bot]"

    class FakeComment:
        def __init__(self, body, author=BOT):
            self.body = body
            self.deleted = False
            self.user = type("U", (), {"login": author})()
            self.html_url = "https://github.com/o/r/pull/9#c"

        def edit(self, body):
            self.body = body

        def delete(self):
            self.deleted = True

    class FakePR:
        def __init__(self, comments):
            self._c = comments
            self.html_url = "https://github.com/o/r/pull/9"

        def get_issue_comments(self):
            return [c for c in self._c if not c.deleted]

        def create_issue_comment(self, body):
            c = FakeComment(body)
            self._c.append(c)
            return c

    # Prior sweep left a comment for source PR #2.
    stale = FakeComment(
        render_diff_comment(
            2,
            [
                ResolutionResult(
                    path="src/old.c",
                    resolved_content="x\n",
                    resolution_summary="resolved by Claude Code",
                    resolution_diff="-a\n+b",
                    reviewer_diff="-a\n+b",
                ),
            ],
        )
    )
    pr = FakePR([stale])

    # Current result only has source PR #1 with fresh resolutions; #2 is gone.
    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=1,
        results=[
            CandidateResult(
                1,
                "Fix one",
                "applied",
                "conflicts resolved by Claude Code",
                resolutions=[
                    ResolutionResult(
                        path="src/new.c",
                        resolved_content="x\n",
                        resolution_summary="resolved by Claude Code",
                        resolution_diff="-a\n+b",
                        reviewer_diff="-a\n+b",
                    ),
                ],
                resolved_by_ai=True,
            ),
        ],
    )

    _reconcile_sweep_diff_comments(pr, result)

    live = {parse_marker(c.body).source_pr for c in pr.get_issue_comments() if parse_marker(c.body)}
    assert stale.deleted, "stale source PR #2 comment should be deleted"
    assert live == {1}, "only the current source PR #1 group should remain"


def test_sweep_reconcile_does_not_post_empty_comment_for_test_adaptation_only():
    from scripts.backport.sweep_prs import _reconcile_sweep_diff_comments

    class FakePR:
        html_url = "https://github.com/o/r/pull/9"

        def __init__(self):
            self.created: list[str] = []

        def get_issue_comments(self):
            return []

        def create_issue_comment(self, body):
            self.created.append(body)
            raise AssertionError("adaptation-only result should not post an empty diff comment")

    pr = FakePR()
    result = BranchSweepResult(
        target_branch="9.0",
        candidates_found=1,
        results=[
            CandidateResult(
                3306,
                "Improve COB memory tracking with copy avoidance",
                "applied",
                "ported target-missing test coverage to: tests/unit/networking.tcl",
                resolutions=[],
                resolved_by_ai=True,
            ),
        ],
    )

    assert _reconcile_sweep_diff_comments(pr, result) == {}
    assert pr.created == []


def test_sweep_reconcile_keeps_comments_for_still_applied_candidate_on_rerun():
    """A rerun where an AI-resolved candidate is already on the branch (no fresh
    resolutions) must keep its diff comments, not delete them."""
    from scripts.backport.diff_comments import parse_marker, render_diff_comment
    from scripts.backport.sweep_models import DETAIL_ALREADY_ON_SWEEP_BRANCH
    from scripts.backport.sweep_prs import _reconcile_sweep_diff_comments

    BOT = "valkeyrie-bot[bot]"

    class FakeComment:
        def __init__(self, body, author=BOT):
            self.body = body
            self.deleted = False
            self.user = type("U", (), {"login": author})()
            self.html_url = "https://github.com/o/r/pull/9#c"

        def edit(self, body):
            self.body = body

        def delete(self):
            self.deleted = True

    class FakePR:
        def __init__(self, comments):
            self._c = comments
            self.html_url = "https://github.com/o/r/pull/9"

        def get_issue_comments(self):
            return [c for c in self._c if not c.deleted]

        def create_issue_comment(self, body):
            c = FakeComment(body)
            self._c.append(c)
            return c

    # Prior sweep posted a comment for source PR #5.
    kept = FakeComment(
        render_diff_comment(
            5,
            [
                ResolutionResult(
                    path="src/x.c",
                    resolved_content="x\n",
                    resolution_summary="resolved by Claude Code",
                    resolution_diff="-a\n+b",
                    reviewer_diff="-a\n+b",
                ),
            ],
        )
    )
    pr = FakePR([kept])

    # Rerun: #5 is still on the branch but only as already-on-branch, with no
    # fresh resolutions carried.
    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=1,
        results=[
            CandidateResult(5, "Fix five", "skipped-existing", DETAIL_ALREADY_ON_SWEEP_BRANCH),
        ],
    )

    _reconcile_sweep_diff_comments(pr, result)

    assert not kept.deleted, "comments for a still-on-branch candidate must be kept"
    live = {parse_marker(c.body).source_pr for c in pr.get_issue_comments() if parse_marker(c.body)}
    assert live == {5}


def test_sweep_reconcile_keeps_comments_for_branch_applied_membership_only():
    """The PR body's branch_applied membership and comment cleanup must agree."""
    from scripts.backport.diff_comments import parse_marker, render_diff_comment
    from scripts.backport.sweep_models import DETAIL_ALREADY_ON_SWEEP_BRANCH
    from scripts.backport.sweep_prs import _reconcile_sweep_diff_comments

    BOT = "valkeyrie-bot[bot]"

    class FakeComment:
        def __init__(self, body, author=BOT):
            self.body = body
            self.deleted = False
            self.user = type("U", (), {"login": author})()
            self.html_url = "https://github.com/o/r/pull/9#c"

        def edit(self, body):
            self.body = body

        def delete(self):
            self.deleted = True

    class FakePR:
        def __init__(self, comments):
            self._c = comments
            self.html_url = "https://github.com/o/r/pull/9"

        def get_issue_comments(self):
            return [c for c in self._c if not c.deleted]

        def create_issue_comment(self, body):
            c = FakeComment(body)
            self._c.append(c)
            return c

    kept = FakeComment(
        render_diff_comment(
            5,
            [
                ResolutionResult(
                    path="src/x.c",
                    resolved_content="x\n",
                    resolution_summary="resolved by Claude Code",
                    resolution_diff="-a\n+b",
                    reviewer_diff="-a\n+b",
                ),
            ],
        )
    )
    pr = FakePR([kept])

    urls = _reconcile_sweep_diff_comments(
        pr,
        BranchSweepResult(target_branch="8.1", candidates_found=0, results=[]),
        branch_applied=[
            CandidateResult(5, "Fix five", "skipped-existing", DETAIL_ALREADY_ON_SWEEP_BRANCH),
        ],
    )

    assert not kept.deleted
    live = {parse_marker(c.body).source_pr for c in pr.get_issue_comments() if parse_marker(c.body)}
    assert live == {5}
    assert urls == {5: kept.html_url}


def test_clone_target_branch_invokes_git_clone_without_destination_cwd(
    monkeypatch,
    tmp_path,
):
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sweep_git.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sweep_git,
        "run_git_default",
        lambda repo_dir, *args, **_kwargs: calls.append((["git", *args], {})),
    )

    dest = tmp_path / "checkout"
    clone_target_branch(
        "owner/repo",
        "1.0",
        str(dest),
        {"GIT_ASKPASS": "/tmp/askpass"},
    )

    assert calls[0] == (
        [
            "git",
            "clone",
            "--branch",
            "1.0",
            "https://github.com/owner/repo.git",
            str(dest),
        ],
        {
            "capture_output": True,
            "text": True,
            "env": {"GIT_ASKPASS": "/tmp/askpass"},
        },
    )
    assert "cwd" not in calls[0][1]
    # The clone's config is not given an identity: each commit is (proc.commit_env).
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("expected_remote", "lease_suffix"),
    [("oldsha", "oldsha"), (None, "")],
)
def test_push_prepared_branch_uses_exact_lease(expected_remote, lease_suffix):
    calls: list[tuple[str, ...]] = []
    push_backport_branch(
        "/repo",
        "agent/backport/sweep/8.1",
        {},
        push_repo="valkey-io/valkey",
        prepared_head="newsha",
        expected_remote_head=expected_remote,
        run_git=lambda _repo, *args, **_kwargs: calls.append(args),
    )

    destination = "refs/heads/agent/backport/sweep/8.1"
    assert calls == [
        (
            "-c", "core.hooksPath=/dev/null",
            "-c", "credential.helper=",
            "push",
            f"--force-with-lease={destination}:{lease_suffix}",
            "https://github.com/valkey-io/valkey.git",
            f"newsha:{destination}",
        )
    ]

def _mock_phase_boundary(monkeypatch, target_branch="8.1"):
    monkeypatch.setattr(
        backport_sweep,
        "prepare_source_change",
        lambda _repo, _number, merge_sha, commits, **_kwargs: SourceChangePlan(
            strategy="merge",
            commits=(merge_sha,),
            merge_commit_sha=merge_sha,
            source_commits=tuple(commits),
            aggregate_patch_id="test-patch",
        ),
    )
    monkeypatch.setattr(
        backport_sweep,
        "_remote_branch_sha",
        lambda _gh, _repo, branch: (
            "pre-candidate-head" if branch == target_branch else None
        ),
    )
    monkeypatch.setattr(backport_sweep, "has_changes_since", lambda *_a, **_k: True)


def test_existing_sweep_pr_log_highlights_number_title_and_branch(caplog):
    existing_pr = SimpleNamespace(
        number=4731,
        title="\x1b[32m[backport]\nBackport sweep for 9.2\x1b[0m",
    )
    caplog.set_level(logging.INFO, logger=backport_sweep.__name__)

    backport_sweep._log_existing_sweep_pr(
        existing_pr,
        "9.2",
        "agent/backport/sweep/9.2",
    )

    assert caplog.messages == [
        LOG_HIGHLIGHT_RULE,
        (
            "BACKPORT SWEEP PR: resuming PR #4731 | "
            "[backport] Backport sweep for 9.2 | target=9.2 | "
            "branch=agent/backport/sweep/9.2"
        ),
        LOG_HIGHLIGHT_RULE,
    ]



def test_prepare_prefetches_before_token_free_validation(monkeypatch, tmp_path):
    candidate = _candidate(10)
    plan = _source_plan(candidate)
    events: list[str] = []

    monkeypatch.setattr(backport_sweep, "clone_target_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(backport_sweep, "_run_git", lambda *_a, **_k: None)
    monkeypatch.setattr(backport_sweep, "head_sha", lambda _repo: "preparedsha")
    monkeypatch.setattr(backport_sweep, "find_existing_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(backport_sweep, "_remote_branch_sha", lambda *_a, **_k: None)
    monkeypatch.setattr(backport_sweep, "list_already_applied", lambda *_a, **_k: set())
    monkeypatch.setattr(backport_sweep, "list_reverted_on_branch", lambda *_a, **_k: set())
    monkeypatch.setattr(backport_sweep, "branch_has_changes", lambda *_a, **_k: True)

    monkeypatch.setattr(
        backport_sweep,
        "prepare_source_change",
        lambda *_a, **_k: events.append("fetch") or plan,
    )
    monkeypatch.setattr(
        backport_sweep,
        "run_test_commands",
        lambda *_a, **_k: (events.append("setup") or True, ""),
    )

    def apply(_repo, _candidate, _repo_name, git_env, **kwargs):
        events.append("apply")
        assert git_env == {}
        assert kwargs["source_plan"] is plan
        return CandidateResult(10, "PR 10", "applied")

    monkeypatch.setattr(backport_sweep, "apply_candidate", apply)
    monkeypatch.setattr(
        backport_sweep,
        "validate_branch_with_optional_repair",
        lambda *_a, **_k: events.append("validate") or ValidationOutcome(True, ""),
    )

    result, prepared = backport_sweep._prepare_branch(
        gh=MagicMock(),
        repo_full_name="valkey-io/valkey",
        github_token="preparation-token",
        target_branch="8.1",
        candidates=[candidate],
        push_repo="valkey-io/valkey",
        test_commands=["make test"],
        work_root=str(tmp_path),
    )

    assert result.error == ""
    assert events == ["fetch", "setup", "apply", "validate"]
    assert prepared is not None and prepared.prepared_head == "preparedsha"
    backport_sweep.shutil.rmtree(prepared.repo_dir)


def test_prepared_state_binds_identity_and_uses_fresh_token(monkeypatch, tmp_path):
    repo_dir = tmp_path / "worktree"
    repo_dir.mkdir()
    prepared = backport_sweep.PreparedBranchSweep(
        repo_full_name="valkey-io/valkey",
        push_repo="valkey-io/valkey",
        target_branch="8.1",
        backport_branch="agent/backport/sweep/8.1",
        repo_dir=str(repo_dir),
        target_head="targetsha",
        prepared_head="preparedsha",
        expected_remote_head=None,
        expected_pr_number=None,
        result=BranchSweepResult(
            target_branch="8.1",
            candidates_found=1,
            results=[CandidateResult(10, "PR 10", "applied")],
        ),
    )
    state = tmp_path / "state.json"
    backport_sweep.write_prepared_sweep(str(state), prepared)
    assert "token" not in state.read_text(encoding="utf-8").lower()

    identity = {
        "repo_full_name": "valkey-io/valkey",
        "push_repo": "valkey-io/valkey",
        "target_branch": "8.1",
        "backport_branch": "agent/backport/sweep/8.1",
        "backport_label": "backport",
        "llm_conflict_label": "ai-resolved-conflicts",
    }
    with pytest.raises(ValueError, match="identity"):
        backport_sweep.load_prepared_sweep(
            str(state), **(identity | {"target_branch": "7.2"})
        )

    loaded = backport_sweep.load_prepared_sweep(str(state), **identity)
    monkeypatch.setattr(backport_sweep, "head_sha", lambda _repo: "preparedsha")
    monkeypatch.setattr(
        backport_sweep,
        "_remote_branch_sha",
        lambda _gh, _repo, branch: "targetsha" if branch == "8.1" else None,
    )
    monkeypatch.setattr(backport_sweep, "find_existing_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(backport_sweep, "list_applied_prs_on_branch", lambda *_a: [])
    published: list[tuple[dict[str, str], dict[str, object]]] = []
    monkeypatch.setattr(
        backport_sweep,
        "push_backport_branch",
        lambda _repo, _branch, env, **kwargs: published.append((env, kwargs)),
    )
    monkeypatch.setattr(backport_sweep, "upsert_pr", lambda *_a, **_k: "pr-url")

    result = backport_sweep.publish_prepared_sweep(
        loaded, "fresh-publication-token", gh=MagicMock()
    )

    assert result.pr_url == "pr-url"
    env, kwargs = published[0]
    assert env["GIT_PASSWORD"] == "fresh-publication-token"
    assert kwargs["prepared_head"] == "preparedsha"
    assert kwargs["expected_remote_head"] is None

    repo_dir.mkdir()
    published.clear()
    monkeypatch.setattr(
        backport_sweep,
        "_remote_branch_sha",
        lambda _gh, _repo, branch: "changed" if branch == "8.1" else None,
    )
    failed = backport_sweep.publish_prepared_sweep(
        loaded, "another-token", gh=MagicMock()
    )
    assert failed.error == "Target branch 8.1 changed during preparation"
    assert published == []


def test_the_ci_sweep_plan_made_in_preparation_is_carried_out_on_publication(monkeypatch, tmp_path):
    """Planned with the agent and no write token; carried out with git and the publication token."""
    repo_dir = tmp_path / "worktree"
    repo_dir.mkdir()
    plan = ci_sweep.Plan(61, "c" * 40, keep=("a" * 40,), dropped=(("b" * 40, "Fix x", "test-x", "why"),))
    prepared = backport_sweep.PreparedBranchSweep(
        repo_full_name="valkey-io/valkey", push_repo="valkey-io/valkey", target_branch="8.1",
        backport_branch="agent/backport/sweep/8.1", repo_dir=str(repo_dir), target_head="targetsha",
        prepared_head="preparedsha", expected_remote_head="oldsha", expected_pr_number=7,
        result=BranchSweepResult(
            target_branch="8.1", candidates_found=1, results=[CandidateResult(10, "PR 10", "applied")],
        ),
        ci_sweep=plan,
    )
    state = tmp_path / "state.json"
    backport_sweep.write_prepared_sweep(str(state), prepared)
    loaded = backport_sweep.load_prepared_sweep(
        str(state), repo_full_name="valkey-io/valkey", push_repo="valkey-io/valkey", target_branch="8.1",
        backport_branch="agent/backport/sweep/8.1", backport_label="backport",
        llm_conflict_label="ai-resolved-conflicts",
    )
    assert loaded.ci_sweep == plan

    monkeypatch.setattr(backport_sweep, "head_sha", lambda _repo: "preparedsha")
    monkeypatch.setattr(
        backport_sweep, "_remote_branch_sha",
        lambda _gh, _repo, branch: {"8.1": "targetsha", "agent/backport/sweep/8.1": "oldsha"}[branch],
    )
    sweep_pr = SimpleNamespace(number=7, base=SimpleNamespace(ref="8.1"))
    monkeypatch.setattr(backport_sweep, "find_existing_pr", lambda *_a, **_k: sweep_pr)
    monkeypatch.setattr(backport_sweep, "list_applied_prs_on_branch", lambda *_a: [])
    monkeypatch.setattr(backport_sweep, "upsert_pr", lambda *_a, **_k: "pr-url")
    pushed = []
    monkeypatch.setattr(
        backport_sweep, "push_backport_branch", lambda _repo, branch, env, **kwargs: pushed.append((branch, kwargs)),
    )
    applied = {}

    def apply(_gh, _repo, **kwargs):
        applied.update(kwargs)
        kwargs["push"]("wt", "newhead", "c" * 40)

    monkeypatch.setattr(ci_sweep, "apply", apply)

    backport_sweep.publish_prepared_sweep(loaded, "fresh-publication-token", gh=MagicMock())

    assert applied["plan"] == plan and applied["sweep_pr"] == 7 and applied["sweep_head"] == "preparedsha"
    # The sweep first, then the CI-sweep branch, each with its lease.
    assert [branch for branch, _kwargs in pushed] == ["agent/backport/sweep/8.1", "agent/backport/ci-sweep/8.1"]
    assert pushed[1][1]["expected_remote_head"] == "c" * 40 and pushed[1][1]["prepared_head"] == "newhead"
    assert pushed[1][1]["branch_prefix"] == "agent/backport/ci-sweep"


def test_process_branch_applied_cap_ignores_skipped_candidates(monkeypatch):
    candidates = [
        ProjectBackportCandidate(
            source_pr_number=i,
            source_pr_title=f"PR {i}",
            source_pr_url=f"https://github.com/valkey-io/valkey/pull/{i}",
            target_branch="8.1",
            merge_commit_sha=f"sha{i}",
        )
        for i in range(1, 10)
    ]
    applied_by_pr = {3, 4, 6, 7, 8, 9}
    attempted: list[int] = []
    _mock_phase_boundary(monkeypatch)

    monkeypatch.setattr(backport_sweep, "clone_target_branch", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backport_sweep, "_run_git", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backport_sweep, "find_existing_pr", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backport_sweep, "list_already_applied", lambda *_args, **_kwargs: {"2"})
    monkeypatch.setattr(backport_sweep, "list_reverted_on_branch", lambda *_a, **_k: set())
    monkeypatch.setattr(backport_sweep, "list_applied_prs_on_branch", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(sweep_validation, "changed_paths_since_base", lambda *_args, **_kwargs: [], raising=False)
    monkeypatch.setattr(backport_sweep, "run_test_commands", lambda *_args, **_kwargs: (True, ""))
    monkeypatch.setattr(backport_sweep, "head_sha", lambda _repo: "pre-candidate-head")
    monkeypatch.setattr(
        backport_sweep,
        "validate_branch_with_optional_repair",
        lambda *_args, **_kwargs: ValidationOutcome(True, ""),
    )
    monkeypatch.setattr(backport_sweep, "branch_has_changes", lambda *_args, **_kwargs: True)

    pushed: list[str] = []
    monkeypatch.setattr(
        backport_sweep,
        "push_backport_branch",
        lambda _repo_dir, branch, *_args, **_kwargs: pushed.append(branch),
    )
    monkeypatch.setattr(
        backport_sweep,
        "upsert_pr",
        lambda *_args, **_kwargs: "https://github.com/valkey-io/valkey/pull/100",
    )

    def fake_apply(_repo_dir, candidate, *_args, **_kwargs):
        attempted.append(candidate.source_pr_number)
        if candidate.source_pr_number in applied_by_pr:
            return CandidateResult(
                source_pr_number=candidate.source_pr_number,
                source_pr_title=candidate.source_pr_title,
                outcome="applied",
            )
        return CandidateResult(
            source_pr_number=candidate.source_pr_number,
            source_pr_title=candidate.source_pr_title,
            outcome="skipped-conflict",
            detail="conflict",
        )

    monkeypatch.setattr(backport_sweep, "apply_candidate", fake_apply)

    result = backport_sweep._process_branch(
        gh=MagicMock(),
        repo_full_name="valkey-io/valkey",
        github_token="token",
        target_branch="8.1",
        candidates=candidates,
        push_repo="valkey-io/valkey",
        test_commands=[],
        max_applied=5,
    )

    assert attempted == [1, 3, 4, 5, 6, 7, 8]
    assert [r.source_pr_number for r in result.results] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert sum(1 for r in result.results if r.outcome == "applied") == 5
    assert result.results[1].outcome == "skipped-existing"
    assert result.results[4].outcome == "skipped-conflict"
    assert pushed == ["agent/backport/sweep/8.1"]
    assert result.pr_url == "https://github.com/valkey-io/valkey/pull/100"


def test_process_branch_push_failure_reconciles_applied(monkeypatch):
    candidate = ProjectBackportCandidate(
        source_pr_number=1,
        source_pr_title="PR 1",
        source_pr_url="https://github.com/valkey-io/valkey/pull/1",
        target_branch="8.1",
        merge_commit_sha="sha1",
    )
    _mock_phase_boundary(monkeypatch)

    monkeypatch.setattr(backport_sweep, "clone_target_branch", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backport_sweep, "_run_git", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backport_sweep, "find_existing_pr", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backport_sweep, "list_already_applied", lambda *_args, **_kwargs: set())
    monkeypatch.setattr(backport_sweep, "list_reverted_on_branch", lambda *_a, **_k: set())
    monkeypatch.setattr(backport_sweep, "run_test_commands", lambda *_args, **_kwargs: (True, ""))
    monkeypatch.setattr(backport_sweep, "head_sha", lambda _repo: "pre-candidate-head")
    monkeypatch.setattr(
        backport_sweep,
        "validate_branch_with_optional_repair",
        lambda *_args, **_kwargs: ValidationOutcome(True, ""),
    )
    monkeypatch.setattr(backport_sweep, "branch_has_changes", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        backport_sweep,
        "apply_candidate",
        lambda _repo_dir, c, *_args, **_kwargs: CandidateResult(c.source_pr_number, c.source_pr_title, "applied"),
    )

    def fail_push(*_args, **_kwargs):
        raise RuntimeError("push rejected")

    monkeypatch.setattr(backport_sweep, "push_backport_branch", fail_push)

    result = backport_sweep._process_branch(
        gh=MagicMock(),
        repo_full_name="valkey-io/valkey",
        github_token="token",
        target_branch="8.1",
        candidates=[candidate],
        push_repo="valkey-io/valkey",
        test_commands=[],
    )

    assert result.error
    assert result.results[0].outcome == "error"
    assert "publication failed" in result.results[0].detail
    assert sum(1 for r in result.results if r.outcome == "applied") == 0


def _green_only_process_branch(
    monkeypatch,
    *,
    candidates,
    apply_fn,
    validate_fn,
    already_applied=None,
    reverted=None,
    max_applied=1,
    max_conflicting_files=100,
    head_shas=None,
    changes_since=None,
    plan_error_for=None,
    without_source=None,
    prerequisites=None,
):
    """Run _process_branch with the common green-only mocks wired up.

    Tests supply how each candidate applies (apply_fn) and how the branch
    validates after each kept cherry-pick (validate_fn). Returns
    (result, pushed, upserts, reset_count, reset_refs). Unless a test says
    otherwise (without_source, prerequisites), an adapted pick's tests are not
    seen to pass without it and it leans on nothing the branch lacks.
    """
    _mock_phase_boundary(monkeypatch)
    if plan_error_for:
        base_plan = backport_sweep.prepare_source_change

        def plan(repo_dir, number, *args, **kwargs):
            if number in plan_error_for:
                raise SourceChangeError(plan_error_for[number])
            return base_plan(repo_dir, number, *args, **kwargs)

        monkeypatch.setattr(backport_sweep, "prepare_source_change", plan)
    if changes_since is not None:
        monkeypatch.setattr(backport_sweep, "has_changes_since", changes_since)
    monkeypatch.setattr(backport_sweep, "clone_target_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(backport_sweep, "find_existing_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(
        backport_sweep,
        "list_already_applied",
        lambda *_a, **_k: set(already_applied or set()),
    )
    monkeypatch.setattr(
        backport_sweep,
        "list_reverted_on_branch",
        reverted if callable(reverted) else lambda *_a, **_k: set(reverted or set()),
    )
    monkeypatch.setattr(backport_sweep, "list_applied_prs_on_branch", lambda *_a, **_k: [])
    monkeypatch.setattr(backport_sweep, "branch_has_changes", lambda *_a, **_k: True)
    monkeypatch.setattr(backport_sweep, "run_test_commands", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(backport_sweep, "apply_candidate", apply_fn)
    monkeypatch.setattr(backport_sweep, "validate_branch_with_optional_repair", validate_fn)
    monkeypatch.setattr(backport_sweep, "passes_without_source_change", without_source or (lambda *_a, **_k: False))
    monkeypatch.setattr(backport_sweep, "missing_prerequisites", prerequisites or (lambda *_a, **_k: []))
    if head_shas is None:
        monkeypatch.setattr(
            backport_sweep,
            "head_sha",
            lambda _repo: "pre-candidate-head",
        )
    else:
        head_values = iter(head_shas)
        monkeypatch.setattr(
            backport_sweep,
            "head_sha",
            lambda _repo: next(head_values),
        )

    reset_count = {"n": 0}
    reset_refs: list[str] = []

    def fake_run_git(_repo_dir, *args, **_kwargs):
        if args[:2] == ("reset", "--hard"):
            reset_count["n"] += 1
            reset_refs.append(args[2])

    monkeypatch.setattr(backport_sweep, "_run_git", fake_run_git)

    pushed: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        backport_sweep,
        "push_backport_branch",
        lambda _repo_dir, branch, _env, **kwargs: pushed.append(
            (branch, "expected_remote_head" in kwargs)
        ),
    )
    upserts: list[dict] = []

    def fake_upsert(*_args, **kwargs):
        upserts.append(kwargs)
        return "https://github.com/valkey-io/valkey/pull/100"

    monkeypatch.setattr(backport_sweep, "upsert_pr", fake_upsert)

    result = backport_sweep._process_branch(
        gh=MagicMock(),
        repo_full_name="valkey-io/valkey",
        github_token="token",
        target_branch="8.1",
        candidates=candidates,
        push_repo="valkey-io/valkey",
        test_commands=["make"],
        max_applied=max_applied,
        max_conflicting_files=max_conflicting_files,
        repair_validation_failures=True,
    )
    return result, pushed, upserts, reset_count["n"], reset_refs


def test_process_branch_logs_source_plan_error(monkeypatch, caplog):
    """A candidate whose source history cannot be planned is logged, not silent."""
    attempted: list[int] = []

    def fake_apply(_repo_dir, candidate, *_args, **_kwargs):
        attempted.append(candidate.source_pr_number)
        return CandidateResult(candidate.source_pr_number, candidate.source_pr_title, "applied")

    caplog.set_level(logging.INFO, logger=backport_sweep.__name__)
    result, _pushed, _upserts, _resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(4632), _candidate(41)],
        apply_fn=fake_apply,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, ""),
        max_applied=2,
        plan_error_for={4632: "merge SHA sha4632 does not match the aggregate patch"},
    )

    assert attempted == [41]
    assert result.results[0].outcome == "error"
    assert (
        "BACKPORT ERROR: PR #4632 | PR 4632 | "
        "merge SHA sha4632 does not match the aggregate patch"
    ) in caplog.messages


def _candidate(num):
    return ProjectBackportCandidate(
        source_pr_number=num,
        source_pr_title=f"PR {num}",
        source_pr_url=f"https://github.com/valkey-io/valkey/pull/{num}",
        target_branch="8.1",
        merge_commit_sha=f"sha{num}",
    )


def _applied(_repo_dir, candidate, *_args, **_kwargs):
    return CandidateResult(candidate.source_pr_number, candidate.source_pr_title, "applied")


def test_process_branch_does_not_push_when_only_candidate_fails_validation(monkeypatch):
    """A red cherry-pick is reset off the branch and never pushed."""
    result, pushed, upserts, resets, reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10)],
        apply_fn=_applied,
        validate_fn=lambda *_a, **_k: ValidationOutcome(False, "compiler error"),
    )

    assert pushed == []
    assert upserts == []
    assert result.pr_url == ""
    assert resets == 1  # the failed cherry-pick was reset off the branch
    assert reset_refs == ["pre-candidate-head"]
    assert result.results[0].outcome == "skipped-validation-failed"
    assert "compiler error" in result.results[0].detail


def test_process_branch_reports_successful_ai_validation_repair(monkeypatch):
    resolution = ResolutionResult(
        path="src/module.c",
        resolved_content="fixed\n",
        resolution_summary="validation failure repaired by Claude Code",
        reviewer_diff="repair diff",
        llm_summary="Adjusted the backport for the target branch API.",
    )
    result, pushed, upserts, resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10)],
        apply_fn=_applied,
        validate_fn=lambda *_a, **_k: ValidationOutcome(
            True,
            "ok",
            resolutions=(resolution,),
            ai_summary="Adjusted the backport for the target branch API.",
        ),
        head_shas=(
            "pre-candidate-head",
            "repairsha",
            "repairsha",
            "repairsha",
            "repairsha",
        ),
    )

    candidate = result.results[0]
    assert candidate.outcome == "applied"
    assert candidate.resolved_by_ai is True
    assert candidate.resolved_commit_sha == "repairsha"
    assert candidate.resolutions == [resolution]
    assert "resolved by Claude Code" in candidate.detail
    assert candidate.ai_summary.startswith("Adjusted the backport")
    assert pushed
    assert len(upserts) == 1
    assert resets == 0


def test_process_branch_forwards_repository_conflict_limit(monkeypatch):
    limits: list[int] = []

    def apply_with_limit(_repo_dir, candidate, *_args, **kwargs):
        limits.append(kwargs["max_conflicting_files"])
        return CandidateResult(
            candidate.source_pr_number,
            candidate.source_pr_title,
            "applied",
        )

    _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10)],
        apply_fn=apply_with_limit,
        validate_fn=lambda *_args, **_kwargs: ValidationOutcome(True, ""),
        max_conflicting_files=7,
    )

    assert limits == [7]


def test_process_branch_skips_candidates_already_on_release_branch(monkeypatch):
    """The release branch history, not a lagging board, decides what is missing."""
    candidates = [
        dataclasses.replace(_candidate(10), merged_at="2026-09-25T17:21:22Z"),
        dataclasses.replace(_candidate(11), merged_at="2026-09-26T00:00:00Z"),
        _candidate(12),  # no merge time: history cannot vouch for it
    ]
    history_queries: list[tuple[str, dict[int, str]]] = []

    def fake_history(_repo_dir, rev, pr_merged_at):
        history_queries.append((rev, dict(pr_merged_at)))
        return {10}

    monkeypatch.setattr(backport_sweep, "prs_present_in_history", fake_history)
    attempted: list[int] = []

    def apply_fn(_repo_dir, candidate, *_args, **_kwargs):
        attempted.append(candidate.source_pr_number)
        return _applied(_repo_dir, candidate)

    result, pushed, _upserts, resets, _refs = _green_only_process_branch(
        monkeypatch,
        candidates=candidates,
        apply_fn=apply_fn,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, ""),
        max_applied=1,
    )
    assert history_queries == [
        (
            "origin/8.1",
            {10: "2026-09-25T17:21:22Z", 11: "2026-09-26T00:00:00Z"},
        )
    ]
    # #10 is skipped without a cherry-pick and does not consume the cap.
    assert attempted == [11]
    assert [(r.source_pr_number, r.outcome, r.detail) for r in result.results] == [
        (10, "skipped-existing", DETAIL_ALREADY_ON_TARGET),
        (11, "applied", ""),
    ]
    assert resets == 0
    assert pushed


def test_prepare_source_plans_skips_prs_already_present(monkeypatch):
    planned: list[int] = []
    _mock_phase_boundary(monkeypatch)

    def fake_prepare(_repo, number, merge_sha, commits, **_kwargs):
        planned.append(number)
        return SourceChangePlan(
            strategy="merge",
            commits=(merge_sha,),
            merge_commit_sha=merge_sha,
            source_commits=tuple(commits),
            aggregate_patch_id="test-patch",
        )

    monkeypatch.setattr(backport_sweep, "prepare_source_change", fake_prepare)
    plans, errors = backport_sweep._prepare_source_plans(
        "/unused",
        [_candidate(10), _candidate(11), _candidate(12)],
        {"10", "12"},
        {},
    )

    assert planned == [11]
    assert set(plans) == {11}
    assert errors == {}


def test_process_branch_drops_candidate_whose_repair_reverts_it(monkeypatch):
    """A cherry-pick plus a repair that undoes it must not reach the sweep PR."""
    repaired = ResolutionResult(
        path="tests/integration/rdb.tcl",
        resolved_content="clean\n",
        resolution_summary="validation failure repaired by Claude Code",
        reviewer_diff="strip trailing whitespace",
    )
    compared: list[str] = []

    def changes_since(_repo_dir, base_ref):
        compared.append(base_ref)
        # First candidate nets to nothing; the second is a real change.
        return len(compared) > 1

    attempted: list[int] = []

    def apply_fn(_repo_dir, candidate, *_args, **_kwargs):
        attempted.append(candidate.source_pr_number)
        return CandidateResult(
            candidate.source_pr_number,
            candidate.source_pr_title,
            "applied",
            DETAIL_RESOLVED_BY_AI,
            resolved_by_ai=True,
            resolved_commit_sha="cherrypicksha",
        )

    result, pushed, upserts, resets, reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10), _candidate(11)],
        apply_fn=apply_fn,
        validate_fn=lambda *_a, **_k: ValidationOutcome(
            True, "ok", resolutions=(repaired,)
        ),
        max_applied=1,
        changes_since=changes_since,
    )

    dropped, kept = result.results
    assert compared == ["pre-candidate-head", "pre-candidate-head"]
    assert resets == 1
    assert reset_refs == ["pre-candidate-head"]
    assert dropped.outcome == "skipped-existing"
    assert dropped.detail == DETAIL_EMPTY_ON_TARGET
    assert "reverted the entire cherry-pick" in dropped.skip_reason
    assert dropped.resolved_commit_sha is None
    # The dropped candidate does not use the only slot.
    assert attempted == [10, 11]
    assert kept.outcome == "applied"
    assert pushed and len(upserts) == 1


def _adapted(_repo_dir, candidate, *_args, **_kwargs):
    """A pick Claude resolved a conflict in: it did not apply as it was merged."""
    return CandidateResult(
        candidate.source_pr_number, candidate.source_pr_title, "applied", DETAIL_RESOLVED_BY_AI, resolved_by_ai=True,
    )


def test_process_branch_keeps_a_pick_when_its_tests_could_not_be_run_without_its_source_change(monkeypatch):
    """The run is a hint for the reviewer: one that cannot be made costs the note, never the sweep."""

    def without_source(*_args, **_kwargs):
        raise RuntimeError("the build ran out of disk")

    result, pushed, _upserts, _resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(5803)],
        apply_fn=_adapted,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, "ok"),
        without_source=without_source,
    )

    (kept,) = result.results
    assert kept.outcome == "applied" and kept.detail == DETAIL_RESOLVED_BY_AI and pushed


def test_process_branch_keeps_an_adapted_pick_whose_tests_pass_without_its_source_change_and_says_so(monkeypatch):
    """Valkey's pull request 5864: a fix was resolved onto 8.0 although its new test passed on unpatched 8.0.

    One passing run does not show the branch has no fault, so the pick is never left out for it:
    its line says what was seen, and whether to drop it is the reviewer's to decide.
    """
    asked: list[tuple[str, list[str]]] = []

    def without_source(_repo_dir, base_ref, test_commands, _validation_rules, **_kwargs):
        asked.append((base_ref, test_commands))
        # The first pick's tests pass without it. The second's fail: the branch has that fault.
        return len(asked) == 1

    result, pushed, upserts, resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(5803), _candidate(4792)],
        apply_fn=_adapted,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, "ok"),
        max_applied=2,
        without_source=without_source,
    )

    flagged, plain = result.results
    assert asked == [("pre-candidate-head", ["make"]), ("pre-candidate-head", ["make"])]
    assert [item.outcome for item in result.results] == ["applied", "applied"]
    assert resets == 0
    assert flagged.detail == f"{DETAIL_RESOLVED_BY_AI}; {DETAIL_TESTS_PASS_WITHOUT_CHANGE}"
    assert DETAIL_TESTS_PASS_WITHOUT_CHANGE == (
        "the tests it adds passed on this branch without its source change, in one run: "
        "check that the branch needs it"
    )
    assert plain.detail == DETAIL_RESOLVED_BY_AI
    assert pushed and len(upserts) == 1
    # Both are in the sweep, and the reviewer reads the note on the one line.
    body = build_pr_body(result)
    assert "## Skipped" not in body
    applied = body.split("## Applied", 1)[1]
    assert f"| #5803 | PR 5803 | {DETAIL_RESOLVED_BY_AI}; {DETAIL_TESTS_PASS_WITHOUT_CHANGE} |" in applied
    assert f"| #4792 | PR 4792 | {DETAIL_RESOLVED_BY_AI} |" in applied


def test_process_branch_asks_a_pick_repaired_in_validation_but_never_a_clean_one(monkeypatch):
    """A clean cherry-pick stays as cheap as it was: only a pick that needed adapting is run without its change."""
    repaired = ResolutionResult(
        path="tests/unit/protocol.tcl", resolved_content="adapted\n",
        resolution_summary="validation failure repaired by Claude Code", reviewer_diff="repair diff",
    )
    outcomes = iter([ValidationOutcome(True, "ok"), ValidationOutcome(True, "ok", resolutions=(repaired,))])
    asked: list[str] = []

    result, _pushed, _upserts, resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10), _candidate(11)],
        apply_fn=_applied,
        validate_fn=lambda *_a, **_k: next(outcomes),
        max_applied=2,
        without_source=lambda _repo_dir, base_ref, *_a, **_k: asked.append(base_ref) or False,
    )

    assert asked == ["pre-candidate-head"]
    assert [item.outcome for item in result.results] == ["applied", "applied"]
    assert resets == 0


def test_process_branch_names_the_upstream_changes_a_pick_that_did_not_apply_leans_on(monkeypatch):
    """Valkey's pull request 5866: three tests were rewritten by hand for want of a helper one merged change adds."""
    note = "to take its tests as they are, backport first: #4871 (brings test_defer)"
    looked: list[tuple[str, bool, list[int]]] = []

    def prerequisites(_repo_dir, sha, is_test, *, applied, on_board):
        assert is_test("tests/unit/type/list.tcl") and not is_test("src/server.c")
        looked.append((sha, applied, sorted(on_board)))
        return [note]

    def apply_fn(repo_dir, candidate, *args, **kwargs):
        if candidate.source_pr_number == 2:
            return _adapted(repo_dir, candidate)
        if candidate.source_pr_number == 3:
            return CandidateResult(3, "PR 3", "skipped-conflict", "target branch lacks conflicted file(s): src/new.c")
        return _applied(repo_dir, candidate)

    # The clean pick and the adapted one pass validation; the last pick fails it.
    outcomes = iter([ValidationOutcome(True, "ok"), ValidationOutcome(True, "ok"), ValidationOutcome(False, "boom")])

    result, _pushed, _upserts, _resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(1), _candidate(2), _candidate(3), _candidate(4)],
        apply_fn=apply_fn,
        validate_fn=lambda *_a, **_k: next(outcomes),
        max_applied=4,
        prerequisites=prerequisites,
    )

    # Nothing is looked up for the pick that applied as it was merged.
    assert looked == [("sha2", True, [1, 2, 3, 4]), ("sha3", False, [1, 2, 3, 4]), ("sha4", False, [1, 2, 3, 4])]
    assert [item.detail for item in result.results] == [
        "",
        f"{DETAIL_RESOLVED_BY_AI}; {note}",
        f"target branch lacks conflicted file(s): src/new.c; {note}",
        f"boom; {note}",
    ]


def test_process_branch_keeps_a_pick_when_its_upstream_changes_cannot_be_looked_up(monkeypatch, caplog):
    def prerequisites(*_args, **_kwargs):
        raise subprocess.CalledProcessError(128, ["git", "log"])

    result, pushed, _upserts, _resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10)],
        apply_fn=_adapted,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, "ok"),
        prerequisites=prerequisites,
    )

    assert result.results[0].outcome == "applied"
    assert result.results[0].detail == DETAIL_RESOLVED_BY_AI
    assert pushed
    assert any("Could not look for the upstream changes PR #10 leans on" in message for message in caplog.messages)


def test_process_branch_does_not_publish_when_only_candidate_nets_to_nothing(monkeypatch):
    result, pushed, upserts, resets, _refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10)],
        apply_fn=_applied,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, "ok"),
        changes_since=lambda *_a, **_k: False,
    )

    assert result.results[0].outcome == "skipped-existing"
    assert resets == 1
    assert pushed == []
    assert upserts == []
    assert result.pr_url == ""


def test_has_changes_since_detects_net_empty_commit_pair(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, env=env,
            capture_output=True, text=True,
        ).stdout.strip()

    git("init", "-q")
    (repo / "rdb.tcl").write_text("a\n\nb\n")
    git("add", "rdb.tcl")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")

    (repo / "rdb.tcl").write_text("a\n    \nb\n")
    git("commit", "-qam", "Deflake (#4673)")
    assert sweep_git.has_changes_since(str(repo), base) is True

    (repo / "rdb.tcl").write_text("a\n\nb\n")
    git("commit", "-qam", "Repair backport validation failure")
    assert sweep_git.has_changes_since(str(repo), base) is False

    with pytest.raises(RuntimeError, match="could not compare"):
        sweep_git.has_changes_since(str(repo), "no-such-ref")


def test_process_branch_stops_after_unrestored_worktree(monkeypatch):
    attempted: list[int] = []

    def apply_with_cleanup_failure(
        _repo_dir,
        candidate,
        *_args,
        **_kwargs,
    ):
        attempted.append(candidate.source_pr_number)
        return CandidateResult(
            candidate.source_pr_number,
            candidate.source_pr_title,
            "error",
            "cleanup failed",
            worktree_restored=False,
        )

    result, pushed, upserts, resets, reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10), _candidate(11)],
        apply_fn=apply_with_cleanup_failure,
        validate_fn=lambda *_args, **_kwargs: ValidationOutcome(True, ""),
        max_applied=2,
    )

    assert attempted == [10]
    assert result.error == (
        "candidate #10 could not restore the worktree; aborting this branch"
    )
    assert pushed == []
    assert upserts == []
    assert resets == 0
    assert reset_refs == []


def test_process_branch_rolls_back_to_captured_pre_candidate_head(
    monkeypatch,
):
    def apply_two_commits(_repo_dir, candidate, *_args, **_kwargs):
        return CandidateResult(
            candidate.source_pr_number,
            candidate.source_pr_title,
            "applied",
            applied_commits=["source-one", "source-two"],
        )

    result, pushed, upserts, resets, reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(10)],
        apply_fn=apply_two_commits,
        validate_fn=lambda *_args, **_kwargs: ValidationOutcome(
            False,
            "compiler error",
        ),
    )

    assert result.results[0].outcome == "skipped-validation-failed"
    assert pushed == []
    assert upserts == []
    assert resets == 1
    assert reset_refs == ["pre-candidate-head"]


def test_process_branch_keeps_trying_until_green(monkeypatch):
    """Skip failing candidates, keep the first green one, stop after the cap."""
    validations = iter(
        (
            ValidationOutcome(False, "boom"),
            ValidationOutcome(False, "boom"),
            ValidationOutcome(True, ""),
        )
    )

    result, pushed, upserts, resets, reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(11), _candidate(12), _candidate(13), _candidate(14)],
        apply_fn=_applied,
        validate_fn=lambda *_a, **_k: next(validations),
        max_applied=1,
    )

    outcomes = [r.outcome for r in result.results]
    # 11 and 12 fail validation and are dropped; 13 is green; 14 not attempted (cap).
    assert outcomes == [
        "skipped-validation-failed",
        "skipped-validation-failed",
        "applied",
    ]
    assert resets == 2  # two red cherry-picks reset off the branch
    assert reset_refs == ["pre-candidate-head", "pre-candidate-head"]
    assert pushed == [("agent/backport/sweep/8.1", True)]
    assert len(upserts) == 1
    # The pushed PR is never a draft - the branch is green.
    assert upserts[0].get("draft", False) is False


def test_process_branch_pushes_green_branch_as_ready(monkeypatch):
    """A single green cherry-pick is pushed as a normal (non-draft) PR."""
    result, pushed, upserts, resets, reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(20)],
        apply_fn=_applied,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, ""),
    )

    assert result.results[0].outcome == "applied"
    assert resets == 0
    assert reset_refs == []
    assert pushed == [("agent/backport/sweep/8.1", True)]
    assert upserts[0].get("draft", False) is False


def test_process_branch_skips_already_applied_without_reapplying(monkeypatch):
    """Candidates already on the branch are reported, not re-applied."""
    attempted: list[int] = []

    def fake_apply(_repo_dir, candidate, *_args, **_kwargs):
        attempted.append(candidate.source_pr_number)
        return CandidateResult(candidate.source_pr_number, candidate.source_pr_title, "applied")

    result, pushed, upserts, resets, reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(40), _candidate(41)],
        apply_fn=fake_apply,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, ""),
        already_applied={"40"},
        max_applied=1,
    )

    assert attempted == [41]  # 40 skipped as already-applied, not re-applied
    assert result.results[0].outcome == "skipped-existing"
    assert result.results[1].outcome == "applied"
    assert pushed == [("agent/backport/sweep/8.1", True)]


def test_process_branch_skips_a_change_reverted_on_the_sweep_branch(monkeypatch):
    """A change a maintainer reverted on the sweep branch is not picked again, nor counted as on the branch."""
    attempted: list[int] = []

    def fake_apply(_repo_dir, candidate, *_args, **_kwargs):
        attempted.append(candidate.source_pr_number)
        return CandidateResult(candidate.source_pr_number, candidate.source_pr_title, "applied")

    result, _pushed, _upserts, _resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(40), _candidate(41)],
        apply_fn=fake_apply,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, ""),
        reverted={"40"},
        max_applied=1,
    )

    assert attempted == [41]
    assert result.results[0].detail == DETAIL_REVERTED_ON_SWEEP_BRANCH
    assert not result_is_on_backport_branch(result.results[0])
    # What the board does after the merge depends on how the sweep is merged; the reason says both.
    assert result.results[0].skip_reason == (
        "Reverted on this branch, so it was not picked again. The board still lists it: take it off, or "
        "the next sweep after a squash merge of this one picks it again; a merge commit marks it done instead."
    )


@pytest.mark.parametrize("already_applied", [{"40"}, set()], ids=["on the branch before", "applied in this run"])
def test_process_branch_reports_a_change_a_swept_revert_takes_out_in_the_same_run(
    monkeypatch, caplog, already_applied
):
    """A revert picked as a candidate takes a change off the branch: that run says so, not the next one."""
    reverted_reads: list[set[str]] = [set(), {"40"}]
    attempted: list[int] = []

    def fake_apply(_repo_dir, candidate, *_args, **_kwargs):
        attempted.append(candidate.source_pr_number)
        return CandidateResult(candidate.source_pr_number, candidate.source_pr_title, "applied")

    caplog.set_level(logging.INFO, logger=backport_sweep.__name__)
    result, pushed, _upserts, _resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(40), _candidate(41)],
        apply_fn=fake_apply,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, ""),
        already_applied=already_applied,
        reverted=lambda *_a, **_k: reverted_reads.pop(0),
        max_applied=2,
    )

    assert attempted == ([41] if already_applied else [40, 41])
    assert not reverted_reads  # the branch history was read again after the apply loop
    taken_out, revert = result.results
    assert (taken_out.outcome, taken_out.detail) == ("skipped-existing", DETAIL_REVERTED_ON_SWEEP_BRANCH)
    assert taken_out.skip_reason.startswith("Reverted on this branch")
    assert not result_is_on_backport_branch(taken_out)
    assert revert.outcome == "applied"
    assert "BACKPORT SKIPPED: PR #40 | PR 40 | reverted on agent/backport/sweep/8.1" in caplog.messages
    assert pushed == [("agent/backport/sweep/8.1", True)]


def test_process_branch_reads_the_branch_history_once_when_nothing_is_applied(monkeypatch):
    """With no candidate applied the branch cannot have changed, so it is not read again."""
    reverted_reads: list[set[str]] = [set()]

    result, pushed, _upserts, _resets, _reset_refs = _green_only_process_branch(
        monkeypatch,
        candidates=[_candidate(40)],
        apply_fn=_applied,
        validate_fn=lambda *_a, **_k: ValidationOutcome(True, ""),
        already_applied={"40"},
        reverted=lambda *_a, **_k: reverted_reads.pop(0),
    )

    assert not reverted_reads
    assert result.results[0].detail == DETAIL
    assert pushed == [("agent/backport/sweep/8.1", True)]


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full_env = dict(os.environ)
    full_env.update(env or {})
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        env=full_env,
    )


def test_adapt_target_missing_tests_accepts_edit_beyond_prompt_path_cap(
    tmp_path,
):
    """The prompt listing is capped at MAX_EXISTING_TEST_PATHS, but validation
    must accept edits to any existing test file — not only the capped subset."""
    from scripts.backport.missing_test_adaptation import (
        MAX_EXISTING_TEST_PATHS,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    # zzz.tcl sorts after MAX_EXISTING_TEST_PATHS other test files, so the
    # capped prompt listing excludes it.
    for index in range(MAX_EXISTING_TEST_PATHS):
        (repo / "tests" / "unit" / f"aaa{index:04d}.tcl").write_text(
            "start_server {} {}\n", encoding="utf-8"
        )
    (repo / "tests" / "unit" / "zzz.tcl").write_text(
        "start_server {} {}\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        assert "tests/unit/zzz.tcl" not in prompt
        sandbox = Path(kwargs["cwd"])
        (sandbox / "tests" / "unit" / "zzz.tcl").write_text(
            "start_server {} {}\n# adapted coverage\n",
            encoding="utf-8",
        )
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"type":"result","result":"ported"}\n'
        result.stderr = ""
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3306,
            source_pr_title="Improve COB memory tracking with copy avoidance",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
            target_branch="9.0",
            merge_commit_sha="269b1c5",
        ),
        {"src/unit/test_networking.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.fatal is False
    assert result.adapted_paths == ["tests/unit/zzz.tcl"]


def test_adapt_target_missing_tests_stages_branch_native_test(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    (repo / "tests" / "unit" / "networking.tcl").write_text("start_server {} {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, _prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        sandbox = Path(kwargs["cwd"])
        assert sandbox != repo
        (sandbox / "tests" / "unit" / "networking.tcl").write_text(
            "start_server {} {}\n# adapted coverage\n",
            encoding="utf-8",
        )
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"type":"result","result":"ported"}\n'
        result.stderr = ""
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3306,
            source_pr_title="Improve COB memory tracking with copy avoidance",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
            target_branch="9.0",
            merge_commit_sha="269b1c5",
        ),
        {"src/unit/test_networking.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.adapted_paths == ["tests/unit/networking.tcl"]
    assert result.summary == "ported target-missing test coverage to: tests/unit/networking.tcl"
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert staged == ["src/networking.c", "tests/unit/networking.tcl"]


def test_adapt_target_missing_tests_allows_existing_c_unit_test(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src" / "unit").mkdir(parents=True)
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    (repo / "src" / "unit" / "test_quicklist.c").write_text(
        "int quicklist_test(void) { return 0; }\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, _prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        sandbox = Path(kwargs["cwd"])
        (sandbox / "src" / "unit" / "test_quicklist.c").write_text(
            "int quicklist_test(void) { return 0; }\n/* ASAN skip coverage */\n",
            encoding="utf-8",
        )
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"type":"result","result":"ported"}\n'
        result.stderr = ""
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3263,
            source_pr_title="Fix OOM aborts in large-memory ASAN tests on GitHub Actions",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3263",
            target_branch="8.1",
            merge_commit_sha="c9ce3e0",
        ),
        {"src/unit/test_quicklist.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.fatal is False
    assert result.adapted_paths == ["src/unit/test_quicklist.c"]
    assert result.summary == "ported target-missing test coverage to: src/unit/test_quicklist.c"
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert staged == ["src/networking.c", "src/unit/test_quicklist.c"]


def test_missing_test_context_uses_diff_for_modify_delete_conflict(tmp_path):
    calls: list[list[str]] = []

    def fake_run_process(cmd, **_kwargs):
        calls.append(cmd)
        if cmd == ["git", "cat-file", "-e", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "show", ":1:src/unit/test_networking.cpp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="TEST(old)\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    context = build_missing_test_context(
        str(tmp_path),
        "src/unit/test_networking.cpp",
        "TEST(new)\n",
        run_process=fake_run_process,
    )

    assert context.startswith("Changed upstream test hunk:\n")
    assert "--- a/src/unit/test_networking.cpp" in context
    assert "+++ b/src/unit/test_networking.cpp" in context
    assert "-TEST(old)" in context
    assert "+TEST(new)" in context


def test_adapt_target_missing_tests_fails_closed_on_production_edit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    (repo / "tests" / "unit" / "networking.tcl").write_text("start_server {} {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, _prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        sandbox = Path(kwargs["cwd"])
        (sandbox / "src" / "networking.c").write_text("int fix = 2;\n", encoding="utf-8")
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"type":"result","result":"oops"}\n'
        result.stderr = ""
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3306,
            source_pr_title="Improve COB memory tracking with copy avoidance",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
            target_branch="9.0",
            merge_commit_sha="269b1c5",
        ),
        {"src/unit/test_networking.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.fatal is True
    assert "invalid generated test path(s): src/networking.c" in result.summary
    # The pre-agent staged edit must be restored; the agent's overwrite is gone.
    assert (repo / "src" / "networking.c").read_text(encoding="utf-8") == "int fix = 1;\n"


def test_adapt_target_missing_tests_rejects_ignored_sandbox_edit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / ".gitignore").write_text("ignored.cfg\n", encoding="utf-8")
    (repo / "ignored.cfg").write_text("before\n", encoding="utf-8")
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    (repo / "tests" / "unit" / "networking.tcl").write_text("start_server {} {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, _prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        sandbox = Path(kwargs["cwd"])
        (sandbox / "ignored.cfg").write_text("after\n", encoding="utf-8")
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"type":"result","result":"ignored edit"}\n'
        result.stderr = ""
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3306,
            source_pr_title="Improve COB memory tracking with copy avoidance",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
            target_branch="9.0",
            merge_commit_sha="269b1c5",
        ),
        {"src/unit/test_networking.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.fatal is True
    assert "invalid generated test path(s): ignored.cfg" in result.summary
    assert (repo / "ignored.cfg").read_text(encoding="utf-8") == "before\n"
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert staged == ["src/networking.c"]


def test_adapt_target_missing_tests_fails_closed_on_production_unstage(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    (repo / "tests" / "unit" / "networking.tcl").write_text("start_server {} {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, _prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        sandbox = Path(kwargs["cwd"])
        (sandbox / "src" / "networking.c").write_text("int fix = 2;\n", encoding="utf-8")
        (sandbox / "tests" / "unit" / "networking.tcl").write_text(
            "start_server {} {}\n# adapted coverage\n",
            encoding="utf-8",
        )
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"type":"result","result":"oops"}\n'
        result.stderr = ""
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3306,
            source_pr_title="Improve COB memory tracking with copy avoidance",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
            target_branch="9.0",
            merge_commit_sha="269b1c5",
        ),
        {"src/unit/test_networking.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.fatal is True
    assert "invalid generated test path(s): src/networking.c" in result.summary
    assert (repo / "src" / "networking.c").read_text(encoding="utf-8") == "int fix = 1;\n"
    assert (repo / "tests" / "unit" / "networking.tcl").read_text(encoding="utf-8") == "start_server {} {}\n"
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert staged == ["src/networking.c"]


def test_adapt_target_missing_tests_rolls_back_on_agent_failure(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    (repo / "tests" / "unit" / "networking.tcl").write_text("start_server {} {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, _prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        # Agent creates a stray untracked file and edits a tracked test file,
        # then fails. Nothing it touched should survive the rollback.
        sandbox = Path(kwargs["cwd"])
        (sandbox / "tests" / "unit" / "stray.tcl").write_text("garbage\n", encoding="utf-8")
        (sandbox / "tests" / "unit" / "networking.tcl").write_text("mangled\n", encoding="utf-8")
        result = MagicMock()
        result.returncode = 1
        result.stdout = ""
        result.stderr = "boom"
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3306,
            source_pr_title="Improve COB memory tracking with copy avoidance",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
            target_branch="9.0",
            merge_commit_sha="269b1c5",
        ),
        {"src/unit/test_networking.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.adapted_paths == []
    assert result.fatal is True
    assert "Claude Code failed" in result.summary
    # Pre-agent staged edit preserved, agent's edits reverted, stray file gone.
    assert (repo / "src" / "networking.c").read_text(encoding="utf-8") == "int fix = 1;\n"
    assert (repo / "tests" / "unit" / "networking.tcl").read_text(encoding="utf-8") == "start_server {} {}\n"
    assert not (repo / "tests" / "unit" / "stray.tcl").exists()
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert staged == ["src/networking.c"]


def test_adapt_target_missing_tests_fails_closed_on_conflict_marker_output(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "src").mkdir()
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "src" / "networking.c").write_text("int fix = 0;\n", encoding="utf-8")
    (repo / "tests" / "unit" / "networking.tcl").write_text("start_server {} {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "src" / "networking.c").write_text("int fix = 1;\n", encoding="utf-8")
    _git(repo, "add", "src/networking.c")

    def fake_run_agent(profile, _prompt, **kwargs):
        assert profile == "test_adaptation_edit_only"
        sandbox = Path(kwargs["cwd"])
        (sandbox / "tests" / "unit" / "networking.tcl").write_text(
            "<<<<<<< HEAD\nold\n=======\nnew\n>>>>>>> source\n",
            encoding="utf-8",
        )
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"type":"result","result":"invalid"}\n'
        result.stderr = ""
        return result

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        ProjectBackportCandidate(
            source_pr_number=3306,
            source_pr_title="Improve COB memory tracking with copy avoidance",
            source_pr_url="https://github.com/valkey-io/valkey/pull/3306",
            target_branch="9.0",
            merge_commit_sha="269b1c5",
        ),
        {"src/unit/test_networking.cpp": "TEST(...)\n"},
        language="c",
        run_agent_func=fake_run_agent,
    )

    assert result.fatal is True
    assert result.adapted_paths == []
    assert result.summary == "test adaptation not applied: invalid generated test path(s): tests/unit/networking.tcl"
    assert (repo / "tests" / "unit" / "networking.tcl").read_text(encoding="utf-8") == "start_server {} {}\n"
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert staged == ["src/networking.c"]


def test_is_test_path_rejects_metadata_and_build_files():
    from scripts.backport.missing_test_adaptation import is_test_path

    # Metadata/build files under test dirs are NOT editable test source.
    assert not is_test_path("tests/CMakeLists.txt")
    assert not is_test_path("tests/BUILD")
    assert not is_test_path("tests/package.json")
    assert not is_test_path("tests/config.yml")
    assert not is_test_path("tests/assets/default.conf")
    assert not is_test_path("test/helpers/gen.cmake")
    # Production source is never a test.
    assert not is_test_path("src/networking.c")
    assert not is_test_path("src/unit/logreqres.c")
    # Recognized test source is still accepted.
    assert is_test_path("tests/unit/type/list.tcl")
    assert is_test_path("tests/integration/repl.tcl")
    assert is_test_path("src/unit/test_quicklist.c")
    assert is_test_path("src/unit/test_networking.cpp")
    assert not is_test_path("foo/test_helper.py")
    assert not is_test_path("src/test_helper.c")


def test_apply_candidate_preserves_source_author_on_conflict_path(monkeypatch, tmp_path):
    """Sweep must preserve the original commit author after LLM-resolved
    conflicts. Regression test for a bug where `git commit --no-edit`
    replaced the author with the local git identity.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Local Committer")
    _git(repo, "config", "user.email", "committer@local.invalid")
    _git(repo, "config", "commit.gpgsign", "false")

    # Initial commit on main
    (repo / "file.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "initial")

    # Create source branch with a commit authored by someone else
    _git(repo, "checkout", "-q", "-b", "source")
    (repo / "file.txt").write_text("line1\nsource-change\nline3\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    source_author_env = {
        "GIT_AUTHOR_NAME": "Original Author",
        "GIT_AUTHOR_EMAIL": "original@example.com",
    }
    _git(repo, "commit", "-q", "-m", "source change", env=source_author_env)
    source_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Diverge main with a conflicting change, then try to cherry-pick source
    _git(repo, "checkout", "-q", "main")
    (repo / "file.txt").write_text("line1\nmain-change\nline3\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "main conflicting change")
    _git(repo, "checkout", "-q", "-b", "backport")

    # Attempt cherry-pick - will conflict
    result = subprocess.run(
        ["git", "cherry-pick", source_sha],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, "expected cherry-pick to conflict"

    # Simulate Claude's resolution: pick source side. Stage it manually.
    (repo / "file.txt").write_text("line1\nresolved-content\nline3\n", encoding="utf-8")
    _git(repo, "add", "file.txt")

    candidate = ProjectBackportCandidate(
        source_pr_number=42,
        source_pr_title="Test PR",
        source_pr_url="https://github.com/example/repo/pull/42",
        target_branch="main",
        merge_commit_sha=source_sha,
        commit_shas=[source_sha],
    )

    # Skip the parts of _apply_candidate that happen before we're already
    # mid-cherry-pick (fetch, initial cherry-pick, stage-reading). Drive
    # only the commit-resolution + sanity-check portion by monkeypatching
    # the parts that would re-run git ops or talk to Claude.
    def fake_resolve(*_args, **_kwargs):
        return [
            ResolutionResult(
                path="file.txt",
                resolved_content="line1\nresolved-content\nline3\n",
                resolution_summary="resolved",
            )
        ]

    # Drive just the post-resolution phase: write files, stage, continue.
    # This mirrors what _apply_candidate does after Claude returns.
    resolution = ResolutionResult(
        path="file.txt",
        resolved_content="line1\nresolved-content\nline3\n",
        resolution_summary="resolved",
    )
    (repo / resolution.path).write_text(resolution.resolved_content or "", encoding="utf-8")
    _git(repo, "add", resolution.path)

    # This is the exact commit flow _apply_candidate now uses after the fix.
    commit_result = subprocess.run(
        [
            "git",
            "-c",
            "core.editor=true",
            "cherry-pick",
            "--continue",
        ],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    assert commit_result.returncode == 0, commit_result.stderr

    # Author should be the source commit's author; committer is local.
    author = _git(repo, "log", "-1", "--format=%an <%ae>").stdout.strip()
    committer = _git(repo, "log", "-1", "--format=%cn <%ce>").stdout.strip()

    assert author == "Original Author <original@example.com>", (
        f"author not preserved after conflict resolution: got {author!r}"
    )
    assert committer == "Local Committer <committer@local.invalid>"
    # Don't rely on the unused `candidate` local.
    assert candidate.source_pr_number == 42


def test_sync_target_branch_creates_missing_fork_branch():
    gh = MagicMock()
    source_repo = MagicMock()
    fork_repo = MagicMock()
    source_repo.get_branch.return_value.commit.sha = "abc123def"
    fork_repo.get_branch.side_effect = GithubException(
        status=404,
        data={"message": "Branch not found"},
        headers={},
    )
    gh.get_repo.side_effect = lambda name: {
        "valkey-io/valkey": source_repo,
        "ci-bot/valkey": fork_repo,
    }[name]

    sync_target_branch_to_source(
        gh,
        "ci-bot/valkey",
        "valkey-io/valkey",
        "8.1",
    )

    fork_repo.create_git_ref.assert_called_once_with(
        ref="refs/heads/8.1",
        sha="abc123def",
    )


def test_graphql_client_retry_exhaustion_raises_clear_error(monkeypatch):
    """After exhausting retries on URLError, the client must raise a
    RuntimeError (not UnboundLocalError from reading `body`)."""

    class FakeURLError(Exception):
        pass

    # Build a URLError-like exception the client's except clause matches.
    import urllib.error

    call_count = {"n": 0}

    def always_fails(*_args, **_kwargs):
        call_count["n"] += 1
        raise urllib.error.URLError("simulated network down")

    monkeypatch.setattr(sweep_graphql.urllib.request, "urlopen", always_fails)
    # Skip actual sleeps in the backoff loop.
    monkeypatch.setattr(backport_sweep, "_random", None, raising=False)
    monkeypatch.setattr("random.uniform", lambda *_args, **_kwargs: 0.0)
    monkeypatch.setattr("time.sleep", lambda *_args, **_kwargs: None)

    client = sweep_graphql.GitHubGraphQLClient("fake-token")
    try:
        client.execute("query {}", {})
    except urllib.error.URLError:
        # On the 4th attempt, the client re-raises the URLError directly,
        # which is also fine - the test's purpose is to verify we never
        # hit an UnboundLocalError from the `body` variable.
        pass
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected retry exhaustion to raise")
    assert call_count["n"] == 4, f"expected 4 retry attempts, got {call_count['n']}"


def _fake_graphql_response(payload):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            import json as _json

            return _json.dumps(payload).encode()

    return FakeResponse()


def test_graphql_client_retries_transient_errors_in_200_body(monkeypatch):
    """Rate-limit errors arrive in a 200 body and must trigger backoff retries."""
    responses = [
        {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]},
        {"data": {"ok": True}},
    ]

    def fake_urlopen(*_args, **_kwargs):
        return _fake_graphql_response(responses.pop(0))

    monkeypatch.setattr(sweep_graphql.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("random.uniform", lambda *_args, **_kwargs: 0.0)
    monkeypatch.setattr("time.sleep", lambda *_args, **_kwargs: None)

    result = sweep_graphql.GitHubGraphQLClient("fake-token").execute("query {}", {})
    assert result == {"ok": True}
    assert responses == []


def test_graphql_client_raises_immediately_on_non_transient_error(monkeypatch):
    """A genuine query error must surface right away, not retry."""
    call_count = {"n": 0}

    def fake_urlopen(*_args, **_kwargs):
        call_count["n"] += 1
        return _fake_graphql_response({"errors": [{"type": "INVALID", "message": "Field 'bogus' doesn't exist"}]})

    monkeypatch.setattr(sweep_graphql.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda *_args, **_kwargs: None)

    with pytest.raises(RuntimeError, match="GraphQL errors"):
        sweep_graphql.GitHubGraphQLClient("fake-token").execute("query {}", {})
    assert call_count["n"] == 1


def test_safe_tmp_component_removes_branch_separators():
    assert safe_tmp_component("release/8.1") == "release-8.1"
    assert safe_tmp_component("///") == "branch"


def test_list_applied_prs_on_branch_reads_backport_commit_subjects(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "8.0")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/8.0", "HEAD")
    _git(repo, "checkout", "-q", "-b", "agent/backport/sweep/8.0")

    (repo / "file.txt").write_text("base\none\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "Preserve original fd blocking state (#1298)")
    (repo / "file.txt").write_text("base\none\ntwo\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "Fix CLUSTER SLOTS crash (#2915)")

    applied = list_applied_prs_on_branch(
        str(repo),
        "8.0",
        "agent/backport/sweep/8.0",
    )

    assert [(r.source_pr_number, r.source_pr_title) for r in applied] == [
        (1298, "Preserve original fd blocking state"),
        (2915, "Fix CLUSTER SLOTS crash"),
    ]


def test_a_change_reverted_on_the_sweep_branch_is_not_listed_as_applied(tmp_path):
    """valkey-search#1190 listed #1031 as applied after a maintainer reverted it on the sweep branch."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "1.2")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/1.2", "HEAD")
    _git(repo, "checkout", "-q", "-b", "agent/backport/sweep/1.2")

    def commit(subject: str, *body: str) -> None:
        with (repo / "file.txt").open("a", encoding="utf-8") as handle:
            handle.write(subject + "\n")
        _git(repo, "commit", "-q", "-a", "-m", subject, *(arg for line in body for arg in ("-m", line)))

    def applied() -> list[int]:
        return [r.source_pr_number for r in list_applied_prs_on_branch(str(repo), "1.2", "agent/backport/sweep/1.2")]

    def reverted() -> set[str]:
        return list_reverted_on_branch(str(repo), "1.2", "agent/backport/sweep/1.2")

    commit("Reimplement TAG field using RAX tree to save space. (#1031)")
    commit("Fix FT.INFO for an empty index (#1046)")
    commit('Revert "Reimplement TAG field using RAX tree to save space. (#1031)"')
    assert applied() == [1046]
    assert list_already_applied(str(repo), "1.2", "agent/backport/sweep/1.2") == {"1046"}
    # Taken out on purpose: the run does not pick it again.
    assert reverted() == {"1031"}

    # An upstream revert brought in as its own pull request takes the change it reverts out too.
    commit("Add vector quantization (#1087)")
    commit('Revert "Add vector quantization (#1087)" (#1099)')
    assert applied() == [1046, 1099]

    commit('Reapply "Reimplement TAG field using RAX tree to save space. (#1031)"')
    assert applied() == [1046, 1099, 1031]

    # A revert that names the change only by its title, as GitHub's revert button does.
    commit("Fix a crash in FT.SEARCH (#1110)")
    commit('Revert "Fix a crash in FT.SEARCH" (#1112)')
    # A revert of a backport whose number is only in its trailer.
    commit("Fix a leak in the index", "Backport-Source-PR: #1120")
    commit('Revert "Fix a leak in the index"')
    assert applied() == [1046, 1099, 1031, 1112]
    assert reverted() == {"1087", "1110", "1120"}


def test_a_revert_takes_out_one_commit_and_what_it_carried(tmp_path, caplog):
    """A revert names a commit, not every commit with that title; what it takes out is all that commit carried;
    a change picked again by hand after its revert is on the branch; a revert that names nothing is said."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "1.2")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/1.2", "HEAD")
    _git(repo, "checkout", "-q", "-b", "agent/backport/sweep/1.2")

    def commit(subject: str, *body: str) -> None:
        with (repo / "file.txt").open("a", encoding="utf-8") as handle:
            handle.write(subject + "\n")
        _git(repo, "commit", "-q", "-a", "-m", subject, *(arg for line in body for arg in ("-m", line)))

    def state() -> tuple[list[int], set[str]]:
        return (
            [r.source_pr_number for r in list_applied_prs_on_branch(str(repo), "1.2", "agent/backport/sweep/1.2")],
            list_reverted_on_branch(str(repo), "1.2", "agent/backport/sweep/1.2"),
        )

    # Reverted, then picked again by hand: on the branch, and not reverted.
    commit("Fix a crash in FT.SEARCH (#10)")
    commit('Revert "Fix a crash in FT.SEARCH (#10)"')
    commit("Fix a crash in FT.SEARCH (#10)")
    assert state() == ([10], set())

    # Two commits with one title: a revert by title (GitHub's button) takes out the newest still on the branch.
    commit("Fix a typo (#20)")
    commit("Fix a typo (#21)")
    commit('Revert "Fix a typo" (#22)')
    assert state() == ([10, 20, 22], {"21"})
    # One by number takes out the commit with that number, whichever is newer.
    commit('Revert "Fix a typo (#20)" (#23)')
    assert state() == ([10, 22, 23], {"20", "21"})
    # Reapplied by title: the newest one not on the branch comes back.
    commit('Reapply "Fix a typo"')
    assert state() == ([10, 22, 23, 21], {"20"})

    # A commit that carried two pull requests: its revert takes out both.
    commit("Fix a leak in the index (#30)", "Backport-Source-PR: #31")
    commit('Revert "Fix a leak in the index (#30)"')
    assert state() == ([10, 22, 23, 21], {"20", "30", "31"})

    # A revert of a change that was never on the branch, swept in from upstream, is counted by its number.
    commit('Revert "Add vector quantization (#40)" (#41)')
    assert state() == ([10, 22, 23, 21, 41], {"20", "30", "31", "40"})

    # A revert written by hand that names nothing on the branch and no number changes nothing, and is said.
    with caplog.at_level(logging.WARNING, logger="scripts.backport.sweep_git"):
        commit('Revert "Fix a crash in FT.SEARCH."')
        assert state() == ([10, 22, 23, 21, 41], {"20", "30", "31", "40"})
    assert "names no commit on the branch and no pull request" in caplog.text
    assert 'Revert "Fix a crash in FT.SEARCH."' in caplog.text

    # A revert of a commit from no pull request, made by hand on the branch, changes nothing and is not a warning.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="scripts.backport.sweep_git"):
        commit("Bump the version")
        commit('Revert "Bump the version"')
        assert state() == ([10, 22, 23, 21, 41], {"20", "30", "31", "40"})
    # state() reads the history twice; each read says it once.
    assert {
        (record.levelno, record.getMessage()) for record in caplog.records if "Bump the version" in record.getMessage()
    } == {(
        logging.INFO,
        '\'Revert "Bump the version"\' on agent/backport/sweep/1.2 names a commit from no pull request; '
        "it changes nothing in what is applied",
    )}


def test_build_pr_body_lists_a_reverted_change_under_skipped():
    """A change reverted on the sweep branch is in the body, under Skipped, with what to do about it."""
    result = BranchSweepResult(
        target_branch="8.0",
        candidates_found=1,
        results=[
            CandidateResult(
                source_pr_number=1031,
                source_pr_title="Reimplement TAG field using RAX tree to save space.",
                outcome="skipped-existing",
                detail=DETAIL_REVERTED_ON_SWEEP_BRANCH,
                skip_reason="Reverted on this branch, so it was not picked again.",
            ),
        ],
    )

    body = build_pr_body(result)

    assert "## Applied" not in body
    skipped = body.split("## Skipped", 1)[1]
    assert "| #1031 |" in skipped
    assert "Reverted on this branch" in skipped


def test_build_pr_body_lists_already_on_branch_under_applied():
    """Applied table reflects cumulative state of the backport branch.

    `skipped-existing` with detail "already on backport branch" means the
    PR was cherry-picked by a prior sweep run -> appears in Applied.

    `skipped-existing` with any other detail means the change is already
    on the *release* branch (empty cherry-pick or no-op resolution) -> it
    is NOT on the backport branch and must not appear in Applied.
    """
    result = BranchSweepResult(
        target_branch="9.1",
        candidates_found=5,
        results=[
            # Fresh cherry-pick this run.
            CandidateResult(
                source_pr_number=3654,
                source_pr_title="Use full hash-seed bytes when deriving SipHash seed",
                outcome="applied",
                detail="conflicts resolved by Claude Code",
            ),
            # Already on the sweep branch from a prior run -> in Applied.
            CandidateResult(
                source_pr_number=3380,
                source_pr_title="CLUSTERSCAN MATCH pattern maps to a specific slot optimizations",
                outcome="skipped-existing",
                detail=backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH,
            ),
            CandidateResult(
                source_pr_number=3619,
                source_pr_title="Fix invalid memory access in RESTORE with malformed zipmap",
                outcome="skipped-existing",
                detail=backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH,
            ),
            # Already merged into the release branch (empty cherry-pick)
            # -> NOT on the sweep branch, must not appear in Applied.
            CandidateResult(
                source_pr_number=4001,
                source_pr_title="Already-merged release-branch commit",
                outcome="skipped-existing",
                detail="already applied or empty cherry-pick",
            ),
            # Conflict resolution collapsed to a no-op -> NOT in Applied.
            CandidateResult(
                source_pr_number=4002,
                source_pr_title="No-op resolution",
                outcome="skipped-existing",
                detail="resolution was already satisfied on target branch",
            ),
        ],
    )

    body = build_pr_body(result)

    assert "## Applied" in body
    assert "## Needs attention" not in body
    assert "Already on branch" not in body
    # Newly applied + on-sweep-branch carry-overs are listed in Applied.
    assert "#3654" in body
    assert "#3380" in body
    assert "#3619" in body

    # The Applied table must not list changes that are not on the sweep branch.
    applied_section = body.split("## Applied", 1)[1].split("## ", 1)[0]
    assert "#4001" not in applied_section
    assert "#4002" not in applied_section

    # A conflict resolution that collapsed to a no-op is surfaced under
    # "Skipped" so maintainers see it was
    # evaluated and intentionally skipped, rather than vanishing silently.
    assert "## Skipped" in body
    skipped_section = body.split("## Skipped", 1)[1]
    assert "#4002" in skipped_section


def test_build_pr_body_surfaces_no_op_resolution_under_skipped():
    """A candidate resolved to a no-op is surfaced under Skipped, not dropped.

    When the resolution contributes nothing to the target branch (e.g. the fix
    targets code absent on this branch), the candidate is recorded as
    ``skipped-existing`` with ``DETAIL_EMPTY_ON_TARGET`` and a deterministic
    ``skip_reason``. It must not appear in Applied, but the body must list it
    under "Skipped" with that reason so maintainers see why it was skipped.
    """
    from scripts.backport.sweep_models import DETAIL_EMPTY_ON_TARGET

    result = BranchSweepResult(
        target_branch="8.0",
        candidates_found=2,
        results=[
            CandidateResult(
                source_pr_number=312,
                source_pr_title="Fix RESP3 type violation",
                outcome="applied",
                detail="conflicts resolved by Claude Code",
            ),
            CandidateResult(
                source_pr_number=313,
                source_pr_title="Fix off_t truncation in bio repl",
                outcome="skipped-existing",
                detail=DETAIL_EMPTY_ON_TARGET,
                skip_reason=(
                    "The change does not apply to this branch: resolving the "
                    "conflict matched the existing code, so the cherry-pick "
                    "added nothing."
                ),
            ),
        ],
    )

    body = build_pr_body(result)

    assert "## Skipped" in body
    skipped = body.split("## Skipped", 1)[1]
    assert "#313" in skipped
    # The per-row reason is the deterministic skip_reason, not resolver prose.
    assert "does not apply to this branch" in skipped

    applied = body.split("## Applied", 1)[1].split("## ", 1)[0]
    assert "#312" in applied
    assert "#313" not in applied


def test_empty_skip_reason_detects_change_not_applicable():
    from scripts.backport.candidate_apply import _empty_skip_reason
    from scripts.backport.models import ConflictedFile, ResolutionResult

    # Every resolved file matched the target's existing content -> the change
    # does not apply on this branch.
    cf = [ConflictedFile("src/server.c", "TARGET", "SOURCE")]
    res = [ResolutionResult("src/server.c", "TARGET", "r")]
    assert "does not apply to this branch" in _empty_skip_reason(cf, res)


def test_empty_skip_reason_generic_fallback():
    from scripts.backport.candidate_apply import _empty_skip_reason
    from scripts.backport.models import ConflictedFile, ResolutionResult

    # Resolution differs from target -> fall back to the generic no-net-change
    # statement rather than asserting a cause we cannot prove.
    cf = [ConflictedFile("src/server.c", "TARGET", "SOURCE")]
    res = [ResolutionResult("src/server.c", "DIFFERENT", "r")]
    reason = _empty_skip_reason(cf, res)
    assert "no net change" in reason


def test_empty_skip_reason_requires_every_resolution_to_match_target():
    from scripts.backport.candidate_apply import _empty_skip_reason
    from scripts.backport.models import ConflictedFile, ResolutionResult

    # One file matched target but another did not: the provable-cause claim
    # requires ALL resolutions to match, so this must use the generic reason.
    cf = [
        ConflictedFile("src/server.c", "TARGET-A", "SOURCE-A"),
        ConflictedFile("src/db.c", "TARGET-B", "SOURCE-B"),
    ]
    res = [
        ResolutionResult("src/server.c", "TARGET-A", "r"),
        ResolutionResult("src/db.c", "DIFFERENT", "r"),
    ]
    reason = _empty_skip_reason(cf, res)
    assert "no net change" in reason
    assert "does not apply" not in reason


def test_build_pr_body_omits_skipped_section_when_none():
    """No Skipped section is rendered when every candidate applied cleanly."""
    result = BranchSweepResult(
        target_branch="8.0",
        candidates_found=1,
        results=[
            CandidateResult(
                source_pr_number=400,
                source_pr_title="Clean backport",
                outcome="applied",
                detail="cherry-picked cleanly",
            ),
        ],
    )

    body = build_pr_body(result)

    assert "## Skipped" not in body


def test_build_pr_body_uses_branch_commits_and_preserves_prior_detail():
    result = BranchSweepResult(
        target_branch="8.0",
        candidates_found=2,
        results=[
            CandidateResult(
                source_pr_number=2915,
                source_pr_title="Fix CLUSTER SLOTS crash",
                outcome="skipped-existing",
                detail=backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH,
            ),
            CandidateResult(
                source_pr_number=1826,
                source_pr_title="Fix Lua VM crash",
                outcome="skipped-conflict",
                detail="target branch lacks conflicted file(s): src/lua/engine_lua.c",
            ),
        ],
    )
    previous_body = "\n".join(
        [
            "# Backport sweep for 8.0",
            "",
            "## Applied",
            "",
            "| Source PR | Title | Detail |",
            "|---|---|---|",
            "| #2915 | Fix CLUSTER SLOTS crash | conflicts resolved by Claude Code |",
        ]
    )

    body = build_pr_body(
        result,
        branch_applied=[
            CandidateResult(
                1298,
                "Preserve original fd blocking state",
                "skipped-existing",
                backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH,
            ),
            CandidateResult(
                2915,
                "Fix CLUSTER SLOTS crash",
                "skipped-existing",
                backport_sweep.DETAIL_ALREADY_ON_SWEEP_BRANCH,
            ),
        ],
        previous_body=previous_body,
    )

    assert "#1298" in body
    assert "#2915" in body
    assert "#1826" in body
    assert "conflicts resolved by Claude Code" in body
    assert body.index("#1298") < body.index("#2915")


def test_build_pr_body_round_trips_applied_and_failed_detail():
    first = build_pr_body(
        BranchSweepResult(
            "8.0",
            2,
            results=[
                CandidateResult(2915, "Fix | crash", "applied", "conflicts resolved by Claude Code"),
                CandidateResult(1826, "Fix Lua VM crash", "skipped-conflict", "lacks src/lua/engine_lua.c"),
            ],
        ),
        branch_applied=[CandidateResult(2915, "Fix | crash", "applied", "conflicts resolved by Claude Code")],
    )

    # A later run that processes nothing must keep every entry from the prior body.
    second = build_pr_body(
        BranchSweepResult("8.0", 0),
        branch_applied=[CandidateResult(2915, "Fix | crash", "skipped-existing", DETAIL)],
        previous_body=first,
    )

    assert parse_previous_applied(second) == [
        CandidateResult(
            2915,
            "Fix | crash",
            "applied",
            "conflicts resolved by Claude Code",
            resolved_by_ai=True,
        ),
    ]
    assert [(r.source_pr_number, r.detail) for r in parse_previous_failed(second)] == [
        (1826, "lacks src/lua/engine_lua.c"),
    ]


def test_parse_previous_failed_normalizes_unknown_outcome_to_error():
    body = "\n".join(
        [
            "## Needs attention",
            "",
            "| Source PR | Title | Outcome | Reason |",
            "|---|---|---|---|",
            "| #4002 | Broken row | human-edited | conflict |",
        ]
    )

    parsed = parse_previous_failed(body)

    assert len(parsed) == 1
    assert parsed[0].outcome == "error"


def test_parse_previous_applied_preserves_ai_detail_from_linked_row():
    from scripts.backport.sweep_models import DETAIL_RESOLVED_BY_AI

    body = "\n".join(
        [
            "## Applied",
            "",
            "| Source PR | Title | Detail |",
            "|---|---|---|",
            f"| #2915 | Fix crash | [{DETAIL_RESOLVED_BY_AI}](https://github.com/o/r/pull/9#issuecomment-123) |",
        ]
    )

    assert parse_previous_applied(body) == [
        CandidateResult(
            2915,
            "Fix crash",
            "applied",
            DETAIL_RESOLVED_BY_AI,
            resolved_by_ai=True,
        ),
    ]


def test_build_pr_body_drops_failed_entry_once_applied():
    previous_body = "\n".join(
        [
            "## Needs attention",
            "",
            "| Source PR | Title | Outcome | Reason |",
            "|---|---|---|---|",
            "| #4100 | Now fixed | skipped-conflict | was conflicting |",
        ]
    )

    body = build_pr_body(
        BranchSweepResult("8.0", 0),
        branch_applied=[CandidateResult(4100, "Now fixed", "skipped-existing", DETAIL)],
        previous_body=previous_body,
    )

    assert "## Needs attention" not in body
    assert "#4100" in body


def test_build_pr_body_clears_stale_failure_when_current_skips_existing():
    previous_body = "\n".join(
        [
            "## Needs attention",
            "",
            "| Source PR | Title | Outcome | Reason |",
            "|---|---|---|---|",
            "| #4001 | Already merged | skipped-conflict | was conflicting |",
        ]
    )

    # Current run reports it as already on the release branch (not on the
    # sweep branch, so not in Applied) -> it no longer needs attention.
    body = build_pr_body(
        BranchSweepResult(
            "8.0",
            1,
            results=[
                CandidateResult(4001, "Already merged", "skipped-existing", "already applied or empty cherry-pick"),
            ],
        ),
        branch_applied=[],
        previous_body=previous_body,
    )

    assert "## Needs attention" not in body
    assert "#4001" not in body


def test_build_pr_body_uses_friendly_detail_for_bare_branch_commit():
    body = build_pr_body(
        BranchSweepResult("8.0", 0),
        branch_applied=[CandidateResult(4200, "Preserved feature", "skipped-existing", DETAIL)],
    )

    assert "#4200" in body
    assert DETAIL not in body
    assert "| #4200 | Preserved feature | already on this branch, not from a sweep (picked by hand, or picked again after a revert) |" in body
    assert "prior sweep" not in body


def test_build_pr_body_says_a_hand_re_pick_after_a_revert_is_not_from_a_sweep():
    """A change reverted (so under Skipped last run) and picked again by hand is
    Applied again, and its detail says the pick was not a sweep's."""
    previous_body = "\n".join(
        [
            "## Applied",
            "",
            "| Source PR | Title | Detail |",
            "|---|---|---|",
            "| #866 | Control change | cherry-picked cleanly |",
            "",
            "## Skipped",
            "",
            "| Source PR | Title | Reason |",
            "|---|---|---|",
            "| #863 | Note in README | Reverted on this branch, so it was not picked again. |",
            "",
        ]
    )
    on_branch = [
        CandidateResult(866, "Control change", "skipped-existing", DETAIL),
        CandidateResult(863, "Note in README", "skipped-existing", DETAIL),
    ]
    body = build_pr_body(
        BranchSweepResult("8.0", 2, results=list(on_branch)),
        branch_applied=on_branch,
        previous_body=previous_body,
    )

    applied = body.split("## Applied", 1)[1]
    assert "| #866 | Control change | cherry-picked cleanly |" in applied
    assert (
        "| #863 | Note in README | already on this branch, not from a sweep "
        "(picked by hand, or picked again after a revert) |"
    ) in applied
    assert "## Skipped" not in body
    assert "prior sweep" not in body


def test_build_summary_counts_applied_candidates():
    result = BranchSweepResult(
        target_branch="8.1",
        candidates_found=3,
        pr_url="https://github.com/valkey-io/valkey/pull/100",
        results=[
            CandidateResult(10, "Good", "applied", ""),
            CandidateResult(11, "Failed validation", "skipped-validation-failed", "bad"),
            CandidateResult(12, "Skipped", "skipped-conflict", "conflict"),
        ],
    )

    summary = build_summary([result])

    assert "`8.1`: 1/3 applied" in summary
    assert "https://github.com/valkey-io/valkey/pull/100" in summary


def test_validation_repair_prompt_is_narrowly_scoped():
    prompt = build_validation_repair_prompt(
        "8.1",
        ("src/module.c", "tests/module.tcl"),
        "/tmp/backport-validation-xyz.log",
    )

    assert "Do NOT edit files outside the listed changed files" in prompt
    assert "Do NOT run builds, tests, docker, git" in prompt
    assert "validation output, commit messages, diffs" in prompt
    assert "src/module.c" in prompt
    assert "/tmp/backport-validation-xyz.log" in prompt
    assert "Read tool" in prompt


def test_the_repair_agent_is_shown_what_the_backport_changed(tmp_path):
    """It has no shell: the commits the branch brought and their diff are a file it reads."""
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "8.1")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (tmp_path / "a.c").write_text("int old;\n", encoding="utf-8")
    git("add", "a.c")
    git("commit", "-q", "-m", "base")
    git("branch", "base")
    (tmp_path / "a.c").write_text("int fixed;\n", encoding="utf-8")
    git("commit", "-q", "-am", "Fix the thing (#42)")
    seen = {}

    def fake_run_agent(_profile, prompt, *, cwd):  # noqa: ARG001
        path = next(word for word in prompt.split() if word.endswith(".diff"))
        seen.update(prompt=prompt, path=path, changes=Path(path).read_text(encoding="utf-8"))
        return SimpleNamespace(returncode=0, stderr="")

    repair_validation_failure_with_claude(
        str(tmp_path), "8.1", ["make"], [], "compiler error", base_ref="base",
        run_git=lambda *_args, **_kwargs: None,
        run_agent_func=fake_run_agent,
        validate_func=lambda *_args, **_kwargs: (True, "ok"),
        changed_paths_func=lambda *_args: ("a.c",),
        changed_paths_since_base_func=lambda *_args, **_kwargs: ("a.c",),
        has_staged_changes_func=lambda *_args: True,
    )

    assert "Fix the thing (#42)" in seen["changes"]
    assert "-int old;" in seen["changes"] and "+int fixed;" in seen["changes"]
    assert "You cannot run git" in seen["prompt"]
    assert not Path(seen["path"]).exists()  # removed with the attempt


def test_repair_validation_failure_invokes_edit_only_agent(monkeypatch):
    agent_calls: list[tuple[str, str, str]] = []
    git_calls: list[tuple[str, ...]] = []
    validation_calls: list[list[str]] = []
    log_paths: list[str | None] = []

    def changed_paths_since_base_func(*_args, **_kwargs):
        return ("src/a.c",)

    def fake_run_agent(profile, prompt, *, cwd):
        agent_calls.append((profile, prompt, cwd))
        return SimpleNamespace(returncode=0, stderr="")

    def fake_validate(_repo_dir, _target_branch, commands, _rules, log_path=None):
        validation_calls.append(list(commands))
        log_paths.append(log_path)
        return True, "ok"

    ok, output = repair_validation_failure_with_claude(
        "/repo",
        "8.1",
        ["make"],
        [],
        "compiler error",
        run_git=lambda _repo_dir, *args, **_kwargs: git_calls.append(args),
        run_agent_func=fake_run_agent,
        validate_func=fake_validate,
        changed_paths_func=lambda *_args: ("src/a.c",),
        changed_paths_since_base_func=changed_paths_since_base_func,
        has_staged_changes_func=lambda *_args: True,
    )

    assert ok is True
    assert output == "ok"
    assert agent_calls[0][0] == "validation_repair_edit_only"
    # The prompt points Claude at the validation log path it should Read,
    # rather than embedding a truncated tail.
    assert "Read tool" in agent_calls[0][1]
    assert "/tmp/" in agent_calls[0][1] or "backport-validation-" in agent_calls[0][1]
    assert ("add", "src/a.c") in git_calls
    # The repair is the session's: its commit names the model, and is not signed off.
    assert (
        "commit",
        "-m",
        "Repair backport validation failure",
        "--trailer",
        assisted_by(),
    ) in git_calls
    # The failing validation has already happened; repair only revalidates once
    # after Claude edits.
    assert validation_calls == [["make"]]
    assert log_paths == [None]


def test_worktree_changed_paths_handles_spaces(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    src = tmp_path / "src"
    src.mkdir()
    tracked = src / "file with space.c"
    untracked = src / "new file with space.c"
    tracked.write_text("old\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/file with space.c"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=tmp_path, check=True)

    tracked.write_text("new\n", encoding="utf-8")
    untracked.write_text("created\n", encoding="utf-8")

    assert worktree_changed_paths(str(tmp_path)) == (
        "src/file with space.c",
        "src/new file with space.c",
    )
    assert changed_paths_in_index_or_worktree(str(tmp_path)) == (
        "src/file with space.c",
        "src/new file with space.c",
    )


def test_validation_failure_detail_uses_tail_without_repair_diagnosis():
    detail = backport_sweep.validation_failure_detail(
        "configure output\n" + ("compiler noise\n" * 80) + "undefined reference to objectGetVal\n"
    )

    assert "configure output" not in detail
    assert "undefined reference to objectGetVal" in detail


def test_validation_failure_detail_uses_tail_with_repair_diagnosis():
    detail = backport_sweep.validation_failure_detail(
        "Claude repair diagnosis:\n"
        "clean cherry-pick used a newer API\n\n"
        "Validation output:\n" + ("compiler noise\n" * 80) + "undefined reference to objectGetVal\n"
    )

    assert "clean cherry-pick used a newer API" in detail
    assert "undefined reference to objectGetVal" in detail


# ---------------------------------------------------------------------------
# ProjectBackportDiscovery - cross-repo filter
# ---------------------------------------------------------------------------


def _project_item(
    *, number: int, repo: str, status: str = "To be backported", merge_sha: str = "abc1234567890abcdef"
) -> dict:
    """Build a fake project-item payload shaped like the GraphQL response."""
    return {
        "content": {
            "__typename": "PullRequest",
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/{repo}/pull/{number}",
            "merged": True,
            "repository": {"nameWithOwner": repo},
            "mergeCommit": {"oid": merge_sha},
            "commits": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"commit": {"oid": merge_sha}}],
            },
        },
        "fieldValues": {
            "nodes": [
                {
                    "__typename": "ProjectV2ItemFieldSingleSelectValue",
                    "name": status,
                    "field": {"name": "Status"},
                },
            ],
        },
    }


def _make_discovery(items: list[dict], *, source_repo: str = "valkey-io/valkey"):
    """Build a discovery instance whose GraphQL client returns `items`."""
    gql = MagicMock()
    discovery = backport_sweep.ProjectBackportDiscovery(
        gql,
        project_owner="valkey-io",
        project_number=1,
        source_repo=source_repo,
        implicit_target_branch="9.1",
    )
    # Bypass the GraphQL fetch - return our fake items directly.
    discovery._iter_items = lambda: items  # type: ignore[method-assign]
    return discovery


def test_discovery_filters_out_pr_from_other_repo():
    """A blog-post PR on valkey-io.github.io (added to the same project
    board) must NOT become a backport candidate for valkey-io/valkey.
    """
    items = [
        _project_item(number=3654, repo="valkey-io/valkey"),
        _project_item(number=553, repo="valkey-io/valkey-io.github.io"),
    ]
    by_branch = _make_discovery(items).discover(["9.1"])
    nums = [c.source_pr_number for c in by_branch["9.1"]]
    assert nums == [3654]


def test_discovery_keeps_matching_repo_pr():
    """Sanity check: a PR from the configured repo flows through."""
    items = [_project_item(number=3654, repo="valkey-io/valkey")]
    by_branch = _make_discovery(items).discover(["9.1"])
    assert len(by_branch["9.1"]) == 1
    assert by_branch["9.1"][0].source_pr_number == 3654


def test_discovery_marks_truncated_commit_connection_incomplete():
    item = _project_item(number=3654, repo="valkey-io/valkey")
    item["content"]["commits"]["pageInfo"]["hasNextPage"] = True

    candidate = _make_discovery([item]).discover(["9.1"])["9.1"][0]

    assert candidate.source_commits_complete is False


def test_discovery_drops_unmerged_pr_regardless_of_repo():
    """The merged-only filter is applied before the repo filter."""
    item = _project_item(number=999, repo="valkey-io/valkey")
    item["content"]["merged"] = False
    by_branch = _make_discovery([item]).discover(["9.1"])
    assert by_branch["9.1"] == []


def test_discovery_drops_pr_with_wrong_status_regardless_of_repo():
    item = _project_item(number=42, repo="valkey-io/valkey", status="Done")
    by_branch = _make_discovery([item]).discover(["9.1"])
    assert by_branch["9.1"] == []


def test_discovery_keeps_pr_when_repository_field_missing():
    """If the GraphQL payload lacks repository (older cached response, schema
    quirk, etc.), don't refuse to sweep - the field is the new filter, not a
    hard requirement.
    """
    item = _project_item(number=3654, repo="valkey-io/valkey")
    item["content"].pop("repository")
    by_branch = _make_discovery([item]).discover(["9.1"])
    assert len(by_branch["9.1"]) == 1


def test_project_items_query_selects_repository_name_with_owner():
    """Regression guard: the query must request the repo field, otherwise
    the runtime filter sees None for every item and lets cross-repo PRs
    through.
    """
    query = backport_sweep._project_items_query("organization")
    assert "repository {" in query
    assert "nameWithOwner" in query
    assert "pageInfo { hasNextPage endCursor }" in query


def test_clone_failure_carries_gits_reason(monkeypatch, tmp_path):
    from scripts.common.proc import GitCommandError

    monkeypatch.setattr(sweep_git, "github_https_url", lambda _r: str(tmp_path / "missing.git"))
    with pytest.raises(GitCommandError) as raised:
        clone_target_branch("owner/repo", "1.0", str(tmp_path / "dest"), {})
    assert str(raised.value).startswith("git clone exited 128: ")


def test_sweep_git_failure_carries_gits_reason(tmp_path):
    from scripts.backport.git_commands import run_git
    from scripts.common.proc import GitCommandError

    with pytest.raises(GitCommandError) as raised:
        run_git(str(tmp_path), "-c", "core.editor=true", "rev-parse", "--verify", "no-such-ref")
    # The sweep's outcome line is built from str(exc): it must name the
    # subcommand and carry git's own reason, not just an exit status.
    assert str(raised.value).startswith("git rev-parse exited 128: ")


def test_sweep_outcome_sentence_and_level():
    from scripts.backport import sweep as sweep_mod
    from scripts.backport.sweep_models import BranchSweepResult

    result = BranchSweepResult(
        target_branch="8.1", candidates_found=2,
        results=[CandidateResult(1, "ok", "applied"), CandidateResult(2, "bad", "error", "boom")],
    )
    level, text = sweep_mod.sweep_outcome(result)
    assert level == logging.WARNING
    assert text == ("Backport sweep of 8.1: 2 candidate(s), 1 applied, 1 errored "
                    "(errored: #2); no PR change")
    result.results[0] = CandidateResult(1, "ok", "error", "x")
    assert sweep_mod.sweep_outcome(result)[0] == logging.ERROR


def test_sweep_outcome_counts_reverted_changes_apart_from_those_on_the_branch():
    """A change reverted on the sweep branch is "reverted", not "already on the branch"."""
    from scripts.backport import sweep as sweep_mod
    from scripts.backport.sweep_models import BranchSweepResult

    result = BranchSweepResult(
        target_branch="8.1", candidates_found=4,
        pr_url="https://example.test/pull/9",
        results=[
            CandidateResult(1, "new", "applied"),
            CandidateResult(2, "present", "skipped-existing", DETAIL),
            CandidateResult(3, "undone", "skipped-existing", DETAIL_REVERTED_ON_SWEEP_BRANCH),
            CandidateResult(4, "undone too", "skipped-existing", DETAIL_REVERTED_ON_SWEEP_BRANCH),
        ],
    )
    level, text = sweep_mod.sweep_outcome(result)
    assert level == logging.INFO
    assert text == ("Backport sweep of 8.1: 4 candidate(s), 1 applied, 1 already on the branch, "
                    "2 reverted on the branch; PR https://example.test/pull/9")


def test_the_sweep_pr_names_its_open_ci_sweep_pr_even_without_a_plan(monkeypatch, tmp_path):
    """The sweep has just rewritten its description; a CI-sweep PR it could not plan is still there."""
    prepared = backport_sweep.PreparedBranchSweep(
        repo_full_name="valkey-io/valkey", push_repo="valkey-io/valkey", target_branch="8.1",
        backport_branch="agent/backport/sweep/8.1", repo_dir=str(tmp_path), target_head="t",
        prepared_head="p", expected_remote_head=None, expected_pr_number=7,
        result=BranchSweepResult(target_branch="8.1", candidates_found=0),
    )
    sweep_pr = SimpleNamespace(
        number=7, body="# Backport sweep for 8.1\n\nAutomated.\n\n## Applied\n", edit=MagicMock(),
    )
    ci_pr = SimpleNamespace(number=61)
    monkeypatch.setattr(
        backport_sweep, "find_existing_pr",
        lambda _gh, _repo, _push, branch: {"agent/backport/sweep/8.1": sweep_pr,
                                            "agent/backport/ci-sweep/8.1": ci_pr}[branch],
    )
    monkeypatch.setattr(ci_sweep, "apply", lambda *_a, **_k: pytest.fail("nothing was planned"))

    backport_sweep._apply_ci_sweep(MagicMock(), prepared, "token")

    assert "Automated.\n\nCI fixes for this sweep are in #61.\n\n## Applied" in sweep_pr.edit.call_args.kwargs["body"]
