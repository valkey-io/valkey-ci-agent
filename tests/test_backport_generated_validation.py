"""Real-Git tests for generated-file regeneration, convergence, and rollback."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ai.claude_code import assisted_by
from scripts.backport import sweep_validation
from scripts.backport.missing_test_adaptation import MissingTestAdaptationResult
from scripts.backport.models import BackportCandidate, ResolutionResult
from scripts.backport.registry import GeneratedFileRule, ValidationRule
from scripts.backport.sweep_validation import (
    ValidationOutcome,
    adapt_added_tests_for_target,
    passes_without_source_change,
    prepare_generated_files,
    repair_validation_failure_with_claude,
    validate_branch_with_optional_repair,
)
from scripts.backport.validation import UNMAPPED_TEST_PATHS_PREFIX


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src/unit").mkdir(parents=True)
    (repo / "src/unit/test_example.c").write_text("int test_new(void) {}\n", encoding="utf-8")
    (repo / "src/unit/test_files.h").write_text("stale\n", encoding="utf-8")
    (repo / "generate.py").write_text(
        "from pathlib import Path\n"
        "Path('src/unit/test_files.h').write_text('generated\\n')\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "candidate")


def test_generated_output_is_amended_into_candidate_and_converges(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    starting_count = _git(tmp_path, "rev-list", "--count", "HEAD")

    outcome = prepare_generated_files(
        str(tmp_path),
        ("src/unit/test_example.c",),
        [
            GeneratedFileRule(
                paths=("src/unit/*.c",),
                command="python3 generate.py",
                outputs=("src/unit/test_files.h",),
            )
        ],
    )

    assert outcome.ok is True
    assert outcome.generated_paths == ("src/unit/test_files.h",)
    assert outcome.amended_commit_sha == _git(tmp_path, "rev-parse", "HEAD")
    assert _git(tmp_path, "rev-list", "--count", "HEAD") == starting_count
    assert (tmp_path / "src/unit/test_files.h").read_text() == "generated\n"
    assert _git(tmp_path, "status", "--porcelain") == ""


def test_generated_command_fails_closed_on_unexpected_path(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "unexpected.txt").write_text("before\n", encoding="utf-8")
    _git(tmp_path, "add", "unexpected.txt")
    _git(tmp_path, "commit", "-q", "-m", "track unexpected")
    (tmp_path / "generate.py").write_text(
        "from pathlib import Path\n"
        "Path('src/unit/test_files.h').write_text('generated\\n')\n"
        "Path('unexpected.txt').write_text('changed\\n')\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "generate.py")
    _git(tmp_path, "commit", "-q", "-m", "bad generator")

    outcome = prepare_generated_files(
        str(tmp_path),
        ("src/unit/test_example.c",),
        [
            GeneratedFileRule(
                paths=("src/unit/*.c",),
                command="python3 generate.py",
                outputs=("src/unit/test_files.h",),
            )
        ],
    )

    assert outcome.ok is False
    assert "unexpected path" in outcome.output
    assert (tmp_path / "src/unit/test_files.h").read_text() == "stale\n"
    assert (tmp_path / "unexpected.txt").read_text() == "before\n"
    assert _git(tmp_path, "status", "--porcelain") == ""


_UNIT_TEST_HEADER_RULE = GeneratedFileRule(
    paths=("src/unit/*.c",),
    command="python3 generate.py",
    outputs=("src/unit/test_files.h",),
)


def test_generated_files_ignore_untracked_artifact_from_earlier_build(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    leftover = tmp_path / "src/commands_with_reply_schema.def"
    leftover.write_text("earlier LOG_REQ_RES build\n", encoding="utf-8")

    outcome = prepare_generated_files(
        str(tmp_path),
        ("src/unit/test_example.c",),
        [_UNIT_TEST_HEADER_RULE],
    )

    assert outcome.ok is True
    assert outcome.generated_paths == ("src/unit/test_files.h",)
    assert _git(tmp_path, "ls-files", "src/commands_with_reply_schema.def") == ""
    assert _git(tmp_path, "status", "--porcelain") == (
        "?? src/commands_with_reply_schema.def"
    )


def test_generated_files_reject_edit_to_preexisting_untracked_artifact(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    leftover = tmp_path / "src/commands_with_reply_schema.def"
    leftover.write_text("earlier LOG_REQ_RES build\n", encoding="utf-8")
    (tmp_path / "generate.py").write_text(
        "from pathlib import Path\n"
        "Path('src/unit/test_files.h').write_text('generated\\n')\n"
        "Path('src/commands_with_reply_schema.def').write_text('changed\\n')\n",
        encoding="utf-8",
    )
    _git(tmp_path, "commit", "-q", "-am", "generator touches the artifact")

    outcome = prepare_generated_files(
        str(tmp_path),
        ("src/unit/test_example.c",),
        [_UNIT_TEST_HEADER_RULE],
    )

    assert outcome.ok is False
    assert "unexpected path(s): src/commands_with_reply_schema.def" in outcome.output
    assert (tmp_path / "src/unit/test_files.h").read_text() == "stale\n"


def test_generated_rule_rejects_partially_untracked_outputs(tmp_path: Path) -> None:
    """One tracked output and one missing one is a misconfiguration, not a skip.

    The generator demonstrably belongs on this branch, so a typo'd or renamed
    second output would silently shrink the allowlist the generator is held to.
    """
    _init_repo(tmp_path)

    outcome = prepare_generated_files(
        str(tmp_path),
        ("src/unit/test_example.c",),
        [
            GeneratedFileRule(
                paths=("src/unit/*.c",),
                command="python3 generate.py",
                outputs=("src/unit/test_files.h", "src/unit/not-on-target.h"),
            )
        ],
    )

    assert outcome.ok is False
    assert "not tracked on the target branch" in outcome.output
    assert "src/unit/not-on-target.h" in outcome.output
    assert (tmp_path / "src/unit/test_files.h").read_text() == "stale\n"
    assert _git(tmp_path, "status", "--porcelain") == ""


def test_generated_rule_with_no_tracked_outputs_is_skipped(tmp_path: Path) -> None:
    """A generator that does not exist on this branch must not fail the candidate.

    Registry rules are shared across every release line, and Valkey's unit-test
    header generator is absent from 7.2 and 9.1, so a rule with nothing tracked
    is inapplicable rather than broken.
    """
    _init_repo(tmp_path)

    outcome = prepare_generated_files(
        str(tmp_path),
        ("src/unit/test_example.c",),
        [
            GeneratedFileRule(
                paths=("src/unit/*.c",),
                command="python3 generate.py",
                outputs=("src/unit/not-on-target.h",),
            )
        ],
    )

    assert outcome.ok is True
    assert outcome.generated_paths == ()
    assert outcome.amended_commit_sha == ""
    assert (tmp_path / "src/unit/test_files.h").read_text() == "stale\n"
    assert _git(tmp_path, "status", "--porcelain") == ""


def test_successful_repair_regenerates_and_revalidates_final_tree(monkeypatch) -> None:
    generated_calls: list[tuple[str, ...]] = []
    validation_calls: list[str] = []

    def fake_prepare(_repo_dir, changed_paths, _rules, **_kwargs):
        generated_calls.append(changed_paths)
        if len(generated_calls) == 1:
            return ValidationOutcome(True, "")
        return ValidationOutcome(
            True,
            "",
            generated_paths=("src/unit/test_files.h",),
            amended_commit_sha="c" * 40,
        )

    def fake_validate(*_args, **_kwargs):
        validation_calls.append("validate")
        if len(validation_calls) == 1:
            return False, "initial failure"
        return True, "final tree passed"

    monkeypatch.setattr(sweep_validation, "prepare_generated_files", fake_prepare)
    monkeypatch.setattr(sweep_validation, "validate_backport_branch", fake_validate)
    monkeypatch.setattr(
        sweep_validation,
        "repair_validation_failure_with_claude",
        lambda *_args, **_kwargs: ValidationOutcome(
            True,
            "repaired tree passed",
            ai_summary="updated generator input",
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "changed_paths_since_base",
        lambda *_args: ("src/unit/test_example.c", "generate.py"),
    )
    monkeypatch.setattr(sweep_validation, "head_sha", lambda *_args: "b" * 40)

    outcome = validate_branch_with_optional_repair(
        "/repo",
        "9.0",
        ["make"],
        [],
        repair=True,
        generated_file_rules=[object()],
    )

    assert outcome.ok is True
    assert outcome.output == "final tree passed"
    assert outcome.generated_paths == ("src/unit/test_files.h",)
    assert outcome.amended_commit_sha == "c" * 40
    assert generated_calls == [
        ("src/unit/test_example.c", "generate.py"),
        ("src/unit/test_example.c", "generate.py"),
    ]
    assert len(validation_calls) == 2


def test_failed_post_repair_generation_rolls_back_exact_repair_base(monkeypatch) -> None:
    generated_calls = 0
    git_calls: list[tuple[str, ...]] = []

    def fake_prepare(*_args, **_kwargs):
        nonlocal generated_calls
        generated_calls += 1
        if generated_calls == 1:
            return ValidationOutcome(True, "")
        return ValidationOutcome(False, "generated-file command did not converge")

    monkeypatch.setattr(sweep_validation, "prepare_generated_files", fake_prepare)
    monkeypatch.setattr(
        sweep_validation,
        "validate_backport_branch",
        lambda *_args, **_kwargs: (False, "initial failure"),
    )
    monkeypatch.setattr(
        sweep_validation,
        "repair_validation_failure_with_claude",
        lambda *_args, **_kwargs: ValidationOutcome(True, "repaired tree passed"),
    )
    monkeypatch.setattr(
        sweep_validation,
        "changed_paths_since_base",
        lambda *_args: ("generate.py",),
    )
    monkeypatch.setattr(sweep_validation, "head_sha", lambda *_args: "b" * 40)

    outcome = validate_branch_with_optional_repair(
        "/repo",
        "9.0",
        ["make"],
        [],
        repair=True,
        generated_file_rules=[object()],
        run_git=lambda _repo_dir, *args, **_kwargs: git_calls.append(args),
    )

    assert outcome.ok is False
    assert "did not converge" in outcome.output
    assert git_calls == [("reset", "--hard", "b" * 40)]


def test_optional_repair_routes_unmapped_added_test_to_native_adaptation(
    monkeypatch,
) -> None:
    candidate = BackportCandidate(
        source_pr_number=42,
        source_pr_title="Fix networking regression",
        source_pr_url="https://example.test/pull/42",
        target_branch="8.0",
    )
    initial_output = (
        f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]\n'
        "target branch does not build this test suffix"
    )
    adaptation_calls: list[tuple[str, BackportCandidate | None]] = []
    repair_calls: list[str] = []

    monkeypatch.setattr(
        sweep_validation,
        "prepare_generated_files",
        lambda *_args, **_kwargs: ValidationOutcome(True, ""),
    )
    monkeypatch.setattr(
        sweep_validation,
        "validate_backport_branch",
        lambda *_args, **_kwargs: (False, initial_output),
    )
    monkeypatch.setattr(
        sweep_validation,
        "repair_validation_failure_with_claude",
        lambda *_args, **_kwargs: (
            repair_calls.append("repair")
            or ValidationOutcome(False, "repair refused")
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "adapt_added_tests_for_target",
        lambda _repo, _branch, _commands, _rules, output, **kwargs: (
            adaptation_calls.append((output, kwargs["candidate"]))
            or ValidationOutcome(
                True,
                "branch-native test passed",
                amended_commit_sha="c" * 40,
            )
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "changed_paths_since_base",
        lambda *_args: ("src/unit/test_networking.cpp",),
    )
    monkeypatch.setattr(sweep_validation, "head_sha", lambda *_args: "b" * 40)

    outcome = validate_branch_with_optional_repair(
        "/repo",
        "8.0",
        ["make"],
        [],
        repair=True,
        candidate=candidate,
    )

    assert outcome.ok is True
    assert outcome.amended_commit_sha == "c" * 40
    assert len(adaptation_calls) == 1
    assert UNMAPPED_TEST_PATHS_PREFIX in adaptation_calls[0][0]
    assert adaptation_calls[0][1] is candidate
    assert repair_calls == []


def test_partial_source_repair_combines_with_native_test_adaptation(
    monkeypatch,
) -> None:
    candidate = BackportCandidate(
        source_pr_number=42,
        source_pr_title="Fix networking regression",
        source_pr_url="https://example.test/pull/42",
        target_branch="8.0",
    )
    source_resolution = ResolutionResult(
        path="src/networking.c",
        resolved_content="fixed source\n",
        resolution_summary="adapted source API",
    )
    test_resolution = ResolutionResult(
        path="tests/unit/networking.tcl",
        resolved_content="test regression {}\n",
        resolution_summary="ported test",
    )
    marker = f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]'

    monkeypatch.setattr(
        sweep_validation,
        "prepare_generated_files",
        lambda *_args, **_kwargs: ValidationOutcome(True, ""),
    )
    monkeypatch.setattr(
        sweep_validation,
        "validate_backport_branch",
        lambda *_args, **_kwargs: (False, "source compile failed"),
    )
    monkeypatch.setattr(
        sweep_validation,
        "repair_validation_failure_with_claude",
        lambda *_args, **_kwargs: ValidationOutcome(
            False,
            f"{marker}\nsource repair exposed unsupported test",
            resolutions=(source_resolution,),
            ai_summary="adapted source API",
            amended_commit_sha="b" * 40,
            partial_repair=True,
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "adapt_added_tests_for_target",
        lambda *_args, **_kwargs: ValidationOutcome(
            True,
            "combined candidate passed",
            resolutions=(test_resolution,),
            ai_summary="ported test",
            amended_commit_sha="c" * 40,
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "changed_paths_since_base",
        lambda *_args: (
            "src/networking.c",
            "src/unit/test_networking.cpp",
        ),
    )
    monkeypatch.setattr(sweep_validation, "head_sha", lambda *_args: "a" * 40)

    outcome = validate_branch_with_optional_repair(
        "/repo",
        "8.0",
        ["make"],
        [],
        repair=True,
        candidate=candidate,
    )

    assert outcome.ok is True
    assert outcome.output == "combined candidate passed"
    assert outcome.resolutions == (source_resolution, test_resolution)
    assert outcome.ai_summary == "adapted source API; ported test"
    assert outcome.amended_commit_sha == "c" * 40


def test_partial_source_repair_carries_unmapped_paths_outside_truncated_output(
    monkeypatch,
) -> None:
    path = "src/unit/test_networking.cpp"
    adaptation_outputs: list[str] = []

    monkeypatch.setattr(
        sweep_validation,
        "prepare_generated_files",
        lambda *_args, **_kwargs: ValidationOutcome(True, ""),
    )
    monkeypatch.setattr(
        sweep_validation,
        "validate_backport_branch",
        lambda *_args, **_kwargs: (False, "source compile failed"),
    )
    monkeypatch.setattr(
        sweep_validation,
        "repair_validation_failure_with_claude",
        lambda *_args, **_kwargs: ValidationOutcome(
            False,
            "tail without the machine marker",
            partial_repair=True,
            unmapped_test_paths=(path,),
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "adapt_added_tests_for_target",
        lambda _repo, _branch, _commands, _rules, output, **_kwargs: (
            adaptation_outputs.append(output)
            or ValidationOutcome(
                True,
                "combined candidate passed",
                amended_commit_sha="c" * 40,
            )
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "changed_paths_since_base",
        lambda *_args: ("src/networking.c", path),
    )
    monkeypatch.setattr(sweep_validation, "head_sha", lambda *_args: "a" * 40)

    outcome = validate_branch_with_optional_repair(
        "/repo",
        "8.0",
        ["make"],
        [],
        repair=True,
        candidate=BackportCandidate(
            source_pr_number=42,
            source_pr_title="Fix networking regression",
            source_pr_url="https://example.test/pull/42",
            target_branch="8.0",
        ),
    )

    assert outcome.ok is True
    assert len(adaptation_outputs) == 1
    assert f'{UNMAPPED_TEST_PATHS_PREFIX}["{path}"]' in adaptation_outputs[0]


def test_failed_test_adaptation_rolls_back_retained_source_repair(
    monkeypatch,
) -> None:
    git_calls: list[tuple[str, ...]] = []
    marker = f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]'

    monkeypatch.setattr(
        sweep_validation,
        "prepare_generated_files",
        lambda *_args, **_kwargs: ValidationOutcome(True, ""),
    )
    monkeypatch.setattr(
        sweep_validation,
        "validate_backport_branch",
        lambda *_args, **_kwargs: (False, "source compile failed"),
    )
    monkeypatch.setattr(
        sweep_validation,
        "repair_validation_failure_with_claude",
        lambda *_args, **_kwargs: ValidationOutcome(
            False,
            marker,
            partial_repair=True,
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "adapt_added_tests_for_target",
        lambda *_args, **_kwargs: ValidationOutcome(
            False,
            "no safe branch-native adaptation",
        ),
    )
    monkeypatch.setattr(
        sweep_validation,
        "changed_paths_since_base",
        lambda *_args: ("src/unit/test_networking.cpp",),
    )
    monkeypatch.setattr(sweep_validation, "head_sha", lambda *_args: "a" * 40)

    outcome = validate_branch_with_optional_repair(
        "/repo",
        "8.0",
        ["make"],
        [],
        repair=True,
        candidate=BackportCandidate(
            source_pr_number=42,
            source_pr_title="Fix networking regression",
            source_pr_url="https://example.test/pull/42",
            target_branch="8.0",
        ),
        run_git=lambda _repo, *args, **_kwargs: git_calls.append(args),
    )

    assert outcome.ok is False
    assert outcome.output == "no safe branch-native adaptation"
    assert git_calls == [("reset", "--hard", "a" * 40)]


def test_cleanly_added_test_is_ported_to_branch_native_test(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    native = tmp_path / "tests/unit/networking.tcl"
    native.parent.mkdir(parents=True)
    native.write_text("test existing {}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "target branch")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")

    added = tmp_path / "src/unit/test_networking.cpp"
    added.parent.mkdir(parents=True)
    added.write_text("TEST(Networking, Regression) {}\n", encoding="utf-8")
    companion = tmp_path / "src/unit/custom_matchers.hpp"
    companion.write_text("// shared C++ harness helper\n", encoding="utf-8")
    native_added = tmp_path / "src/unit/test_quicklist.c"
    native_added.write_text("void test_quicklist(void) {}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "clean upstream test")

    def adapt(repo_dir, _candidate, sources, **kwargs):
        assert sources == {
            "src/unit/custom_matchers.hpp": "// shared C++ harness helper\n",
            "src/unit/test_networking.cpp": "TEST(Networking, Regression) {}\n",
        }
        assert kwargs["excluded_test_paths"] == (
            "src/unit/test_networking.cpp",
            "src/unit/custom_matchers.hpp",
            "src/unit/test_quicklist.c",
        )
        Path(repo_dir, "tests/unit/networking.tcl").write_text(
            "test existing {}\ntest regression {}\n",
            encoding="utf-8",
        )
        _git(Path(repo_dir), "add", "tests/unit/networking.tcl")
        return MissingTestAdaptationResult(
            adapted_paths=["tests/unit/networking.tcl"],
            summary=(
                "ported target-missing test coverage to: "
                "tests/unit/networking.tcl"
            ),
        )

    def validate(repo_dir, *_args, **_kwargs):
        assert not Path(repo_dir, "src/unit/test_networking.cpp").exists()
        assert not Path(repo_dir, "src/unit/custom_matchers.hpp").exists()
        assert Path(repo_dir, "src/unit/test_quicklist.c").is_file()
        assert "test regression" in Path(
            repo_dir,
            "tests/unit/networking.tcl",
        ).read_text(encoding="utf-8")
        return True, "branch-native test passed"

    outcome = adapt_added_tests_for_target(
        str(tmp_path),
        "9.0",
        ["make"],
        [],
        f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]\n'
        "new test harness is unavailable",
        candidate=BackportCandidate(
            source_pr_number=42,
            source_pr_title="Fix networking regression",
            source_pr_url="https://example.test/pull/42",
            target_branch="9.0",
        ),
        language="c",
        test_path_patterns=None,
        base_ref=base_sha,
        adapt_missing_tests_func=adapt,
        validate_func=validate,
    )

    assert outcome.ok is True
    assert outcome.output == "branch-native test passed"
    assert outcome.amended_commit_sha == _git(tmp_path, "rev-parse", "HEAD")
    assert not added.exists()
    assert not companion.exists()
    assert native_added.exists()
    assert _git(tmp_path, "log", "-1", "--format=%s") == (
        "Adapt tests for target branch"
    )
    # The agent's own commit names the model, last, and is not signed off.
    assert "Signed-off-by" not in _git(tmp_path, "log", "-1", "--format=%B")
    assert assisted_by() == _git(
        tmp_path,
        "log",
        "-1",
        "--format=%(trailers:only,unfold)",
    )


def test_added_unsafe_test_harness_companion_fails_closed(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    native = tmp_path / "tests/unit/networking.tcl"
    native.parent.mkdir(parents=True)
    native.write_text("test existing {}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "target branch")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")

    unit_dir = tmp_path / "src/unit"
    unit_dir.mkdir(parents=True)
    added = unit_dir / "test_networking.cpp"
    added.write_text("TEST(Networking, Regression) {}\n", encoding="utf-8")
    companion = unit_dir / "custom_matchers.hpp"
    companion.symlink_to("/tmp/external-test-helper")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "upstream C++ test")
    candidate_head = _git(tmp_path, "rev-parse", "HEAD")

    outcome = adapt_added_tests_for_target(
        str(tmp_path),
        "9.0",
        ["make"],
        [],
        f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]\n'
        "new test harness is unavailable",
        candidate=BackportCandidate(
            source_pr_number=42,
            source_pr_title="Fix networking regression",
            source_pr_url="https://example.test/pull/42",
            target_branch="9.0",
        ),
        language="c",
        test_path_patterns=None,
        base_ref=base_sha,
        adapt_missing_tests_func=lambda *_args, **_kwargs: (
            pytest.fail("unsafe companion must fail before adaptation")
        ),
    )

    assert outcome.ok is False
    assert "cannot safely inspect" in outcome.output
    assert "src/unit/custom_matchers.hpp" in outcome.output
    assert _git(tmp_path, "rev-parse", "HEAD") == candidate_head
    assert added.exists()
    assert companion.is_symlink()


def test_replaced_test_is_restored_and_adapted_in_branch_native_format(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    native = tmp_path / "src/unit/test_networking.c"
    native.parent.mkdir(parents=True)
    native.write_text("void test_existing(void) {}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "target branch")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")

    native.unlink()
    added = tmp_path / "src/unit/test_networking.cpp"
    added.write_text("TEST(Networking, Regression) {}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "replace C test with C++ test")

    def adapt(repo_dir, _candidate, sources, **_kwargs):
        restored = Path(repo_dir, "src/unit/test_networking.c")
        assert restored.read_text(encoding="utf-8") == (
            "void test_existing(void) {}\n"
        )
        assert sources == {
            "src/unit/test_networking.cpp": "TEST(Networking, Regression) {}\n"
        }
        restored.write_text(
            "void test_existing(void) {}\n"
            "void test_regression(void) {}\n",
            encoding="utf-8",
        )
        _git(Path(repo_dir), "add", "src/unit/test_networking.c")
        return MissingTestAdaptationResult(
            adapted_paths=["src/unit/test_networking.c"],
            summary=(
                "ported target-missing test coverage to: "
                "src/unit/test_networking.c"
            ),
        )

    outcome = adapt_added_tests_for_target(
        str(tmp_path),
        "9.0",
        ["make"],
        [],
        f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]\n'
        "new test harness is unavailable",
        candidate=BackportCandidate(
            source_pr_number=42,
            source_pr_title="Fix networking regression",
            source_pr_url="https://example.test/pull/42",
            target_branch="9.0",
        ),
        language="c",
        test_path_patterns=None,
        base_ref=base_sha,
        adapt_missing_tests_func=adapt,
        validate_func=lambda *_args, **_kwargs: (
            True,
            "branch-native test passed",
        ),
    )

    assert outcome.ok is True
    assert not added.exists()
    assert "test_regression" in native.read_text(encoding="utf-8")
    assert _git(tmp_path, "diff", "--name-status", f"{base_sha}...HEAD") == (
        "M\tsrc/unit/test_networking.c"
    )


def test_cleanly_added_test_without_native_adaptation_fails_closed(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    (tmp_path / "README.md").write_text("target\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "target branch")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")
    added = tmp_path / "src/unit/test_networking.cpp"
    added.parent.mkdir(parents=True)
    added.write_text("TEST(Networking, Regression) {}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "clean upstream test")
    candidate_head = _git(tmp_path, "rev-parse", "HEAD")

    outcome = adapt_added_tests_for_target(
        str(tmp_path),
        "9.0",
        ["make"],
        [],
        f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]\n'
        "new test harness is unavailable",
        candidate=BackportCandidate(
            source_pr_number=42,
            source_pr_title="Fix networking regression",
            source_pr_url="https://example.test/pull/42",
            target_branch="9.0",
        ),
        language="c",
        test_path_patterns=None,
        base_ref=base_sha,
        adapt_missing_tests_func=lambda *_args, **_kwargs: MissingTestAdaptationResult(
            summary="test adaptation not applied: no branch-native test changes",
        ),
    )

    assert outcome.ok is False
    assert "no branch-native test changes" in outcome.output
    assert _git(tmp_path, "rev-parse", "HEAD") == candidate_head
    assert added.exists()


def test_validation_repair_cannot_delete_changed_test_coverage(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    test_path = tmp_path / "tests/unit/networking.tcl"
    test_path.parent.mkdir(parents=True)
    test_path.write_text("test regression {}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "candidate")

    def remove_test(_profile, _prompt, *, cwd):
        Path(cwd, "tests/unit/networking.tcl").unlink()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    outcome = repair_validation_failure_with_claude(
        str(tmp_path),
        "8.0",
        ["make"],
        [],
        "test failed",
        run_agent_func=remove_test,
        changed_paths_func=lambda *_args: ("tests/unit/networking.tcl",),
        changed_paths_since_base_func=lambda *_args: (
            "tests/unit/networking.tcl",
        ),
    )

    assert outcome.ok is False
    assert "removed changed test coverage" in outcome.output
    assert test_path.read_text(encoding="utf-8") == "test regression {}\n"
    assert _git(tmp_path, "status", "--porcelain") == ""


def test_validation_repair_carries_unmapped_paths_without_retained_edits(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    unsupported_test = tmp_path / "src/unit/test_networking.cpp"
    unsupported_test.parent.mkdir(parents=True)
    unsupported_test.write_text(
        "TEST(Networking, OriginalIntent) {}\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "candidate")
    candidate_head = _git(tmp_path, "rev-parse", "HEAD")

    def rewrite_test(_profile, _prompt, *, cwd):
        Path(cwd, "src/unit/test_networking.cpp").write_text(
            "TEST(Networking, GenericRepairRewrite) {}\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    marker = f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]'
    validation_log = tmp_path.with_suffix(".validation.log")

    def validate_after_repair(*_args, **kwargs):
        Path(kwargs["log_path"]).write_text(marker, encoding="utf-8")
        return False, "tail without the machine marker"

    outcome = repair_validation_failure_with_claude(
        str(tmp_path),
        "8.0",
        ["make"],
        [],
        "source compile failed",
        run_agent_func=rewrite_test,
        validate_func=validate_after_repair,
        validation_log_path=str(validation_log),
        changed_paths_func=lambda *_args: ("src/unit/test_networking.cpp",),
        changed_paths_since_base_func=lambda *_args: (
            "src/unit/test_networking.cpp",
        ),
    )

    assert outcome.ok is False
    assert outcome.partial_repair is False
    assert outcome.unmapped_test_paths == ("src/unit/test_networking.cpp",)
    assert _git(tmp_path, "rev-parse", "HEAD") == candidate_head
    assert unsupported_test.read_text(encoding="utf-8") == (
        "TEST(Networking, OriginalIntent) {}\n"
    )
    assert _git(tmp_path, "status", "--porcelain") == ""


def test_validation_repair_retains_commit_when_only_unmapped_test_remains(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    source = tmp_path / "src/networking.c"
    source.parent.mkdir(parents=True)
    source.write_text("old API\n", encoding="utf-8")
    unsupported_test = tmp_path / "src/unit/test_networking.cpp"
    unsupported_test.parent.mkdir()
    unsupported_test.write_text(
        "TEST(Networking, OriginalIntent) {}\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "candidate")
    candidate_head = _git(tmp_path, "rev-parse", "HEAD")

    def repair_source(_profile, _prompt, *, cwd):
        Path(cwd, "src/networking.c").write_text(
            "target branch API\n",
            encoding="utf-8",
        )
        Path(cwd, "src/unit/test_networking.cpp").write_text(
            "TEST(Networking, GenericRepairRewrite) {}\n",
            encoding="utf-8",
        )
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"adapted source API"}\n',
            stderr="",
        )

    marker = f'{UNMAPPED_TEST_PATHS_PREFIX}["src/unit/test_networking.cpp"]'
    validation_log = tmp_path.with_suffix(".validation.log")

    def validate_after_repair(*_args, **kwargs):
        Path(kwargs["log_path"]).write_text(
            f"{marker}\nunsupported test remains",
            encoding="utf-8",
        )
        return False, "tail without the machine marker"

    outcome = repair_validation_failure_with_claude(
        str(tmp_path),
        "8.0",
        ["make"],
        [],
        "source compile failed",
        run_agent_func=repair_source,
        validate_func=validate_after_repair,
        validation_log_path=str(validation_log),
        changed_paths_func=lambda *_args: (
            "src/networking.c",
            "src/unit/test_networking.cpp",
        ),
        changed_paths_since_base_func=lambda *_args: (
            "src/networking.c",
            "src/unit/test_networking.cpp",
        ),
    )

    assert outcome.ok is False
    assert outcome.partial_repair is True
    assert outcome.unmapped_test_paths == ("src/unit/test_networking.cpp",)
    assert outcome.ai_summary == "adapted source API"
    assert outcome.amended_commit_sha == _git(tmp_path, "rev-parse", "HEAD")
    assert outcome.amended_commit_sha != candidate_head
    assert source.read_text(encoding="utf-8") == "target branch API\n"
    assert unsupported_test.read_text(encoding="utf-8") == (
        "TEST(Networking, OriginalIntent) {}\n"
    )
    assert [resolution.path for resolution in outcome.resolutions] == [
        "src/networking.c"
    ]
    # The agent's own commit names the model, last, and is not signed off.
    assert "Signed-off-by" not in _git(tmp_path, "log", "-1", "--format=%B")
    assert assisted_by() == _git(
        tmp_path,
        "log",
        "-1",
        "--format=%(trailers:only,unfold)",
    )


def _init_whitespace_candidate(repo: Path) -> Path:
    """Mirror #4673 on 9.2: a whitespace-only diff failure after a LOG_REQ_RES build."""
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    test_path = repo / "tests/integration/rdb.tcl"
    test_path.parent.mkdir(parents=True)
    test_path.write_text("test deflake {\n        \n}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "candidate")
    (repo / "src").mkdir()
    (repo / "src/commands_with_reply_schema.def").write_text(
        "earlier LOG_REQ_RES build\n",
        encoding="utf-8",
    )
    return test_path


def test_validation_repair_ignores_untracked_artifact_from_earlier_build(
    tmp_path: Path,
) -> None:
    test_path = _init_whitespace_candidate(tmp_path)
    candidate_head = _git(tmp_path, "rev-parse", "HEAD")

    def strip_whitespace(_profile, _prompt, *, cwd):
        Path(cwd, "tests/integration/rdb.tcl").write_text(
            "test deflake {\n\n}\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    outcome = repair_validation_failure_with_claude(
        str(tmp_path),
        "9.2",
        ["git diff --check"],
        [],
        "tests/integration/rdb.tcl:2: trailing whitespace.",
        run_agent_func=strip_whitespace,
        validate_func=lambda *_args, **_kwargs: (True, "ok"),
        changed_paths_since_base_func=lambda *_args: ("tests/integration/rdb.tcl",),
    )

    assert outcome.ok is True
    assert [resolution.path for resolution in outcome.resolutions] == [
        "tests/integration/rdb.tcl"
    ]
    assert _git(tmp_path, "rev-parse", "HEAD^") == candidate_head
    assert _git(tmp_path, "show", "--name-only", "--format=", "HEAD") == (
        "tests/integration/rdb.tcl"
    )
    assert test_path.read_text(encoding="utf-8") == "test deflake {\n\n}\n"
    assert _git(tmp_path, "status", "--porcelain", "--untracked-files=all") == (
        "?? src/commands_with_reply_schema.def"
    )


def test_validation_repair_rejects_edit_to_preexisting_untracked_artifact(
    tmp_path: Path,
) -> None:
    test_path = _init_whitespace_candidate(tmp_path)
    candidate_head = _git(tmp_path, "rev-parse", "HEAD")

    def edit_artifact(_profile, _prompt, *, cwd):
        Path(cwd, "tests/integration/rdb.tcl").write_text(
            "test deflake {\n\n}\n",
            encoding="utf-8",
        )
        Path(cwd, "src/commands_with_reply_schema.def").write_text(
            "edited by the agent\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    outcome = repair_validation_failure_with_claude(
        str(tmp_path),
        "9.2",
        ["git diff --check"],
        [],
        "tests/integration/rdb.tcl:2: trailing whitespace.",
        run_agent_func=edit_artifact,
        validate_func=lambda *_args, **_kwargs: pytest.fail("must not revalidate"),
        changed_paths_since_base_func=lambda *_args: ("tests/integration/rdb.tcl",),
    )

    assert outcome.ok is False
    assert outcome.output == (
        "Claude Code validation repair edited files outside the backport diff: "
        "src/commands_with_reply_schema.def"
    )
    assert _git(tmp_path, "rev-parse", "HEAD") == candidate_head
    assert test_path.read_text(encoding="utf-8") == "test deflake {\n        \n}\n"


# The branch's test runner in these. It runs the Tcl tests a list names, one beside them or the
# build's, and every C++ unit test file, and prints each result as Valkey's runners do. A test passes
# when the source gives every reply it expects.
_CHECK_REPLIES = """\
import pathlib, re, sys
open("ran.log", "a").write("ran\\n")
replies = pathlib.Path("src/replies.txt").read_text().split()
enabled = [
    name
    for listing in ("tests/unit/enabled.list", "build/tests.list")
    if pathlib.Path(listing).is_file()
    for name in pathlib.Path(listing).read_text().split()
]
files = [pathlib.Path("tests/unit", name) for name in enabled] + sorted(pathlib.Path("src/unit").glob("*.cpp"))
for file in files:
    for line in file.read_text().splitlines():
        if started := re.match(r"test \\{(.+)\\} \\{|TEST_F\\((\\w+), (\\w+)\\) \\{", line):
            tcl, name = started[1], started[1] or f"{started[2]}.{started[3]}"
            passed = True
        elif line.startswith("expect "):
            passed = passed and line.split()[1] in replies
        elif line == "}":
            if not passed:
                print(f"[err]: {name} in {file}" if tcl else f"[  FAILED  ] {name} (1 ms)")
                sys.exit(1)
            print(f"[ok]: {name} (1 ms)" if tcl else f"[       OK ] {name} (1 ms)")
"""
_RUN_A_CHANGED_TEST = [
    ValidationRule(paths=("tests/*.tcl", "src/unit/test_*.cpp"), commands=("python3 check.py",)),
]
_ANSWERS_PING = "test {PING is answered} {\nexpect pong\n}\n"


def _picked_fix(repo: Path, *, replies: str, fix: dict[str, str], branch: dict[str, str] | None = None) -> str:
    """A release branch whose source gives ``replies``, and ``fix`` picked onto it; returns the commit before the pick.

    ``branch`` replaces or adds files of the release branch.
    """
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    files = {
        "check.py": _CHECK_REPLIES,
        ".gitignore": "ran.log\n",
        "build/tests.list": "",
        "src/replies.txt": replies,
        "src/old_name.c": "int unrelated;\n",
        "tests/unit/enabled.list": "replies.tcl\n",
        "tests/unit/replies.tcl": "test {OK is answered} {\nexpect ok\n}\n",
        "tests/unit/ping.tcl": "test {OK is answered to a ping} {\nexpect ok\n}\n",
        **(branch or {}),
    }
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "release branch")
    base = _git(repo, "rev-parse", "HEAD")
    for path, text in fix.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "Fix PING (#42)")
    return base


def test_a_fix_whose_new_test_runs_and_passes_on_the_branch_without_it_is_seen(tmp_path: Path) -> None:
    """Valkey's pull request 5864: a fix resolved onto 8.0 brought a test that passed on unpatched 8.0."""
    base = _picked_fix(
        tmp_path,
        # The branch already answers PING, so it never had the fault.
        replies="ok\npong\n",
        fix={
            "src/replies.txt": "ok\npong\n# PING is answered\n",
            "tests/unit/replies.tcl": "test {OK is answered} {\nexpect ok\n}\n" + _ANSWERS_PING,
        },
    )
    # The fix also moves a source file, which goes back under its old name.
    _git(tmp_path, "mv", "src/old_name.c", "src/new_name.c")
    _git(tmp_path, "commit", "-q", "--amend", "--no-edit")
    picked = _git(tmp_path, "rev-parse", "HEAD")

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is True

    # One run on the source without the fix, one with it to count each test's results, and the pick is whole again.
    assert (tmp_path / "ran.log").read_text(encoding="utf-8") == "ran\nran\n"
    assert _git(tmp_path, "rev-parse", "HEAD") == picked
    assert _git(tmp_path, "status", "--porcelain") == ""
    assert (tmp_path / "src/replies.txt").read_text(encoding="utf-8").endswith("# PING is answered\n")
    assert (tmp_path / "src/new_name.c").is_file() and not (tmp_path / "src/old_name.c").exists()


def test_a_new_unit_test_file_that_runs_and_passes_without_the_fix_is_seen_too(tmp_path: Path) -> None:
    """Another runner's result lines, and a test file the fix adds, which this build takes by pattern."""
    base = _picked_fix(
        tmp_path,
        replies="ok\npong\n",
        fix={
            "src/replies.txt": "ok\npong\n# PING is answered\n",
            "src/unit/test_ping.cpp": "TEST_F(PingTest, IsAnswered) {\nexpect pong\n}\n",
        },
    )

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is True


def test_a_fix_whose_test_fails_on_the_branch_without_it_shows_nothing(tmp_path: Path) -> None:
    """The usual backport: the branch has the fault, and the fix's own test shows it."""
    base = _picked_fix(
        tmp_path,
        replies="ok\n",
        fix={
            "src/replies.txt": "ok\npong\n",
            "tests/unit/replies.tcl": "test {OK is answered} {\nexpect ok\n}\n" + _ANSWERS_PING,
        },
    )

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is False

    assert (tmp_path / "ran.log").is_file()
    assert _git(tmp_path, "status", "--porcelain") == ""
    assert (tmp_path / "src/replies.txt").read_text(encoding="utf-8") == "ok\npong\n"


def test_commands_that_pass_without_running_the_new_test_show_nothing(tmp_path: Path) -> None:
    """The fix enables its test in the build's list, outside the tests' directory. That file goes back
    with the source, the test is not run, and the commands pass: the branch has the fault all the same."""
    base = _picked_fix(
        tmp_path,
        replies="ok\n",
        fix={
            "src/replies.txt": "ok\npong\n",
            "build/tests.list": "ping.tcl\n",
            "tests/unit/ping.tcl": _ANSWERS_PING,
        },
    )
    # With the test enabled it passes with the fix, and fails on the old source.
    ran = subprocess.run(["python3", "check.py"], cwd=tmp_path, capture_output=True, text=True)
    assert ran.returncode == 0 and "[ok]: PING is answered (1 ms)" in ran.stdout
    _git(tmp_path, "checkout", base, "--", "src/replies.txt")
    ran = subprocess.run(["python3", "check.py"], cwd=tmp_path, capture_output=True, text=True)
    assert ran.returncode == 1 and "[err]: PING is answered in tests/unit/ping.tcl" in ran.stdout
    _git(tmp_path, "reset", "-q", "--hard", "HEAD")
    (tmp_path / "ran.log").unlink()

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is False

    # The commands did run, and passed: only the result lines say the test was not among them.
    assert (tmp_path / "ran.log").read_text(encoding="utf-8") == "ran\n"


def test_a_result_line_that_is_another_tests_of_the_same_name_shows_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list that enables the fix's test goes back with the source, and a test of the same name in another file
    passes: its ``[ok]`` line names no file. With its name built at run time no reading of the files finds it, and
    only the count of them with the whole change tells it apart."""
    base = _picked_fix(
        tmp_path,
        replies="ok\n",
        branch={"tests/unit/replies.tcl": "test {OK is answered} {\nexpect ok\n}\ntest {PING is answered} {\nexpect ok\n}\n"},
        fix={
            "src/replies.txt": "ok\npong\n",
            "build/tests.list": "ping.tcl\n",
            "tests/unit/ping.tcl": _ANSWERS_PING,
        },
    )
    monkeypatch.setattr(sweep_validation, "checkout_tests", lambda _repo: iter(()))

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is False

    # Without the fix the namesake passed once; with it, it and the fix's test both did.
    assert (tmp_path / "ran.log").read_text(encoding="utf-8") == "ran\nran\n"
    assert _git(tmp_path, "status", "--porcelain") == ""


def test_a_test_of_the_same_name_the_change_stops_running_shows_nothing(tmp_path: Path) -> None:
    """Without the fix its list runs the namesake and not the fix's test, and with it the other way round: one
    ``[ok]`` line in each run, for two tests, of which the fix's fails on the branch."""
    base = _picked_fix(
        tmp_path,
        replies="ok\n",
        branch={
            "tests/unit/enabled.list": "",
            "build/tests.list": "replies.tcl\n",
            "tests/unit/replies.tcl": "test {PING is answered} {\nexpect ok\n}\n",
        },
        fix={
            "src/replies.txt": "ok\npong\n",
            "build/tests.list": "ping.tcl\n",
            "tests/unit/ping.tcl": _ANSWERS_PING,
        },
    )

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is False

    assert not (tmp_path / "ran.log").exists()


def test_a_list_of_tests_beside_them_stays_when_the_source_change_is_taken_out(tmp_path: Path) -> None:
    """With the line that enables it kept, the fix's test runs without the fix, and fails."""
    base = _picked_fix(
        tmp_path,
        replies="ok\npong\n",
        fix={
            "src/replies.txt": "ok\npong\n# PING is answered\n",
            "tests/unit/enabled.list": "replies.tcl\nping.tcl\n",
            "tests/unit/ping.tcl": _ANSWERS_PING,
        },
    )

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is True


def test_nothing_is_run_when_no_command_is_the_tests_own(tmp_path: Path) -> None:
    """A repository with one build command for everything: its passing says nothing about one test."""
    base = _picked_fix(
        tmp_path,
        replies="ok\npong\n",
        fix={
            "src/replies.txt": "ok\npong\n# PING is answered\n",
            "tests/unit/replies.tcl": "test {OK is answered} {\nexpect ok\n}\n" + _ANSWERS_PING,
        },
    )

    assert passes_without_source_change(str(tmp_path), base, ["python3 check.py"], []) is False

    assert not (tmp_path / "ran.log").exists()


@pytest.mark.parametrize(
    "fix",
    [
        # A new expectation in a test the branch has: no result line would tell this run from any other.
        {"src/replies.txt": "ok\npong\n# PING is answered\n", "tests/unit/replies.tcl": "test {OK is answered} {\nexpect ok\nexpect pong\n}\n"},
        # A test in a form no result line names.
        {"src/replies.txt": "ok\npong\n# PING is answered\n", "tests/unit/replies.tcl": "def test_ping():\n    pass\n"},
        # No test to ask.
        {"src/replies.txt": "ok\npong\n# PING is answered\n"},
        # No source change to take out.
        {"tests/unit/replies.tcl": "test {OK is answered} {\nexpect ok\n}\n" + _ANSWERS_PING},
    ],
    ids=["changes a test it does not add", "adds a test no result line names", "brings no test", "changes only tests"],
)
def test_nothing_is_run_for_a_pick_whose_tests_could_not_be_seen_to_run(tmp_path: Path, fix: dict[str, str]) -> None:
    base = _picked_fix(tmp_path, replies="ok\npong\n", fix=fix)

    assert passes_without_source_change(str(tmp_path), base, ["true"], _RUN_A_CHANGED_TEST) is False

    assert not (tmp_path / "ran.log").exists()
