"""Security and repository-policy tests for missing-test adaptation."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.backport.missing_test_adaptation import (
    adapt_target_missing_tests_with_claude,
    build_test_adaptation_prompt,
    found_by_pattern,
    is_test_path,
)
from scripts.backport.models import BackportCandidate

SEARCH_TEST_PATTERNS = (
    "testing/*.cc",
    "vmsdk/testing/*.cc",
    "integration/test_*.py",
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _git_out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_valkey_search_test_layout_is_registry_extensible() -> None:
    assert is_test_path("testing/acl_test.cc", SEARCH_TEST_PATTERNS)
    assert is_test_path(
        "testing/coordinator/client_test.cc",
        SEARCH_TEST_PATTERNS,
    )
    assert is_test_path("vmsdk/testing/module_test.cc", SEARCH_TEST_PATTERNS)
    assert is_test_path("integration/test_cancel.py", SEARCH_TEST_PATTERNS)
    assert not is_test_path("src/module.cc", SEARCH_TEST_PATTERNS)


def test_adaptation_rejects_repository_symlink_without_touching_target(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    tests_dir = repo / "testing"
    tests_dir.mkdir()
    victim = tmp_path / "outside.cc"
    victim.write_text("outside original\n", encoding="utf-8")
    link = tests_dir / "acl_test.cc"
    link.symlink_to(victim)
    _git(repo, "add", "testing/acl_test.cc")
    _git(repo, "commit", "-q", "-m", "tracked test symlink")

    def fake_agent(_profile, _prompt, *, cwd):
        sandbox_path = Path(cwd, "testing", "acl_test.cc")
        assert not sandbox_path.exists()
        sandbox_path.write_text("sandbox adaptation\n", encoding="utf-8")
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"adapted"}\n',
            stderr="",
        )

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        BackportCandidate(
            source_pr_number=42,
            source_pr_title="test",
            source_pr_url="https://example.test/pull/42",
            target_branch="1.2",
        ),
        {"testing/new_test.cc": "TEST(NewTest, Works) {}\n"},
        language="c++",
        test_path_patterns=SEARCH_TEST_PATTERNS,
        run_agent_func=fake_agent,
    )

    assert result.fatal is True
    assert "invalid generated test path" in result.summary
    assert victim.read_text(encoding="utf-8") == "outside original\n"


def test_adaptation_reports_removed_existing_test_without_deleting_it(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    test_path = repo / "testing" / "acl_test.cc"
    test_path.parent.mkdir()
    test_path.write_text("TEST(ACL, Existing) {}\n", encoding="utf-8")
    _git(repo, "add", "testing/acl_test.cc")
    _git(repo, "commit", "-q", "-m", "existing test")

    def fake_agent(_profile, _prompt, *, cwd):
        Path(cwd, "testing", "acl_test.cc").unlink()
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"adapted"}\n',
            stderr="",
        )

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        BackportCandidate(
            source_pr_number=42,
            source_pr_title="test",
            source_pr_url="https://example.test/pull/42",
            target_branch="1.2",
        ),
        {"testing/new_test.cc": "TEST(NewTest, Works) {}\n"},
        language="c++",
        test_path_patterns=SEARCH_TEST_PATTERNS,
        run_agent_func=fake_agent,
    )

    assert result.fatal is True
    assert result.summary == (
        "test adaptation not applied: removed existing test path(s): "
        "testing/acl_test.cc"
    )
    assert test_path.read_text(encoding="utf-8") == "TEST(ACL, Existing) {}\n"


def test_a_long_upstream_test_is_given_whole_as_a_file_not_cut(tmp_path: Path) -> None:
    """Its first 12,000 characters were all the agent saw, with nothing to say there was more."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    candidate = BackportCandidate(
        source_pr_number=42, source_pr_title="test", source_pr_url="https://example.test/pull/42",
        target_branch="1.2",
    )
    long_test = "TEST(New, Start) {}\n" + "// filler\n" * 2_000 + "TEST(New, AtTheEnd) {}\n"
    sources = {"testing/long_test.cc": long_test, "testing/short_test.cc": "TEST(Short, Works) {}\n"}

    prompt = build_test_adaptation_prompt(
        str(repo), candidate, sources, language="c++", context_dir=tmp_path / "upstream",
    )

    whole = tmp_path / "upstream" / "00-long_test.cc"
    assert whole.read_text(encoding="utf-8") == long_test
    assert f"Read the whole text at {whole}" in prompt and "TEST(New, AtTheEnd)" not in prompt
    # A short one is inline, as before, and nothing is written for it.
    assert "TEST(Short, Works) {}" in prompt
    assert [path.name for path in (tmp_path / "upstream").iterdir()] == ["00-long_test.cc"]

    # With nowhere to write it, the cut is at least said.
    assert "more characters are not shown" in build_test_adaptation_prompt(
        str(repo), candidate, sources, language="c++",
    )


def test_adaptation_hides_cleanly_added_upstream_test_from_editable_sandbox(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    native = repo / "testing/acl_test.cc"
    native.parent.mkdir()
    native.write_text("TEST(ACL, Existing) {}\n", encoding="utf-8")
    added = repo / "testing/new_test.cc"
    added.write_text("TEST(NewTest, Works) {}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "candidate")

    def fake_agent(_profile, _prompt, *, cwd):
        assert not Path(cwd, "testing/new_test.cc").exists()
        Path(cwd, "testing/acl_test.cc").write_text(
            "TEST(ACL, Existing) {}\nTEST(ACL, PortedRegression) {}\n",
            encoding="utf-8",
        )
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ported regression"}\n',
            stderr="",
        )

    result = adapt_target_missing_tests_with_claude(
        str(repo),
        BackportCandidate(
            source_pr_number=42,
            source_pr_title="test",
            source_pr_url="https://example.test/pull/42",
            target_branch="1.2",
        ),
        {"testing/new_test.cc": "TEST(NewTest, Works) {}\n"},
        language="c++",
        test_path_patterns=SEARCH_TEST_PATTERNS,
        excluded_test_paths=("testing/new_test.cc",),
        run_agent_func=fake_agent,
    )

    assert result.fatal is False
    assert result.adapted_paths == ["testing/acl_test.cc"]
    assert "PortedRegression" in native.read_text(encoding="utf-8")
    assert added.exists()


def _branch(repo: Path, files: dict[str, str]) -> Path:
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "release branch")
    return repo


def _writes(path: str, text: str):
    """An agent that puts ``text`` at ``path`` in its sandbox."""
    def fake_agent(_profile, prompt, *, cwd):
        fake_agent.prompt = prompt
        Path(cwd, path).write_text(text, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout='{"type":"result","result":"adapted"}\n', stderr="")

    return fake_agent


_CANDIDATE = BackportCandidate(
    source_pr_number=42, source_pr_title="test", source_pr_url="https://example.test/pull/42", target_branch="1.2",
)
# A build that takes its unit tests by pattern, as Valkey's does from 9.1, and one that lists them, as 8.0 to 9.0 do.
_TAKEN_BY_PATTERN = {
    "src/unit/Makefile": "SOURCES := $(wildcard *.cpp)\n",
    "src/unit/test_networking.cpp": "TEST_F(NetworkingTest, Writes) {}\n",
    "src/unit/test_dict.cpp": "TEST_F(DictTest, Finds) {}\n",
}
_LISTED = {
    "src/unit/test_files.h": "struct { const char *name; } files[] = {{\"test_networking\"}, {\"test_dict\"}};\n",
    "src/unit/test_networking.c": "int test_networking(void) { return 0; }\n",
    "src/unit/test_dict.c": "int test_dict(void) { return 0; }\n",
}


@pytest.mark.parametrize(
    ("files", "patterns", "path", "expected"),
    [
        (_TAKEN_BY_PATTERN, None, "src/unit/test_ae.cpp", True),
        # A word one test file shares with some other file is not a list of them.
        ({**_TAKEN_BY_PATTERN, "typos.toml": "test_dict = \"test_dict\"\n"}, None, "src/unit/test_ae.cpp", True),
        (_LISTED, None, "src/unit/test_ae.c", False),
        # No test file of that kind beside it: nothing shows the branch runs one from there.
        (_LISTED, None, "src/unit/test_ae.cpp", False),
        (
            {"integration/test_cancel.py": "def test_cancel(): pass\n", "integration/run.sh": "pytest .\n"},
            SEARCH_TEST_PATTERNS, "integration/test_flush.py", True,
        ),
        (
            {"testing/acl_test.cc": "TEST(ACL, Works) {}\n", "testing/CMakeLists.txt": "add_test(acl_test)\n"},
            SEARCH_TEST_PATTERNS, "testing/query_test.cc", False,
        ),
    ],
    ids=["by pattern", "by pattern, one name shared", "listed in a header", "no test beside it", "pytest", "cmake"],
)
def test_a_branch_runs_a_new_test_file_only_when_no_file_lists_the_ones_beside_it(
    tmp_path: Path, files: dict[str, str], patterns, path: str, expected: bool,
) -> None:
    repo = _branch(tmp_path / "repo", files)

    assert found_by_pattern(str(repo), path, test_path_patterns=patterns) is expected


def test_a_missing_test_file_is_written_at_its_upstream_path_where_the_branch_takes_tests_by_pattern(
    tmp_path: Path,
) -> None:
    """Valkey's pull request 5866: event-loop tests went into the networking file on a branch that would
    have built their own file, so the next change to that file upstream does not apply."""
    repo = _branch(tmp_path / "repo", _TAKEN_BY_PATTERN)
    agent = _writes("src/unit/test_ae.cpp", "TEST_F(AeTest, ClockJumpsBackwards) {}\n")

    result = adapt_target_missing_tests_with_claude(
        str(repo), _CANDIDATE, {"src/unit/test_ae.cpp": "TEST_F(AeTest, ClockJumpsBackwards) {}\n"},
        language="c", run_agent_func=agent,
    )

    assert result.fatal is False
    assert result.adapted_paths == ["src/unit/test_ae.cpp"]
    assert result.summary == "ported target-missing test coverage to: src/unit/test_ae.cpp"
    assert _git_out(repo, "diff", "--cached", "--name-only") == "src/unit/test_ae.cpp"
    assert "new file at its upstream path" in agent.prompt and "- src/unit/test_ae.cpp" in agent.prompt
    assert "Do not create new files." not in agent.prompt


def test_a_missing_test_file_of_another_layout_is_written_at_its_upstream_path(tmp_path: Path) -> None:
    repo = _branch(tmp_path / "repo", {
        "integration/test_cancel.py": "def test_cancel(): pass\n",
        "integration/test_query.py": "def test_query(): pass\n",
    })

    result = adapt_target_missing_tests_with_claude(
        str(repo), _CANDIDATE, {"integration/test_flush.py": "def test_flush(): pass\n"},
        language="c++", test_path_patterns=SEARCH_TEST_PATTERNS,
        run_agent_func=_writes("integration/test_flush.py", "def test_flush(): pass\n"),
    )

    assert result.adapted_paths == ["integration/test_flush.py"]
    assert (repo / "integration/test_flush.py").read_text(encoding="utf-8") == "def test_flush(): pass\n"


def test_a_missing_test_file_is_not_written_where_the_branch_lists_its_tests(tmp_path: Path) -> None:
    """A new file no list names would not run, and would look like a pass."""
    repo = _branch(tmp_path / "repo", _LISTED)
    agent = _writes("src/unit/test_ae.c", "int test_ae(void) { return 0; }\n")

    result = adapt_target_missing_tests_with_claude(
        str(repo), _CANDIDATE, {"src/unit/test_ae.c": "int test_ae(void) { return 0; }\n"},
        language="c", run_agent_func=agent,
    )

    assert result.fatal is True
    assert result.summary == "test adaptation not applied: invalid generated test path(s): src/unit/test_ae.c"
    assert not (repo / "src/unit/test_ae.c").exists()
    assert "Do not create new files." in agent.prompt and "Do not recreate the missing upstream file path." in agent.prompt


def test_a_test_file_validation_found_the_branch_cannot_run_is_not_written_again(tmp_path: Path) -> None:
    """The caller rules a path out when the branch's own checks said it does not run there."""
    repo = _branch(tmp_path / "repo", _TAKEN_BY_PATTERN)

    result = adapt_target_missing_tests_with_claude(
        str(repo), _CANDIDATE, {"src/unit/test_ae.cpp": "TEST_F(AeTest, ClockJumpsBackwards) {}\n"},
        language="c", excluded_test_paths=("src/unit/test_ae.cpp",),
        run_agent_func=_writes("src/unit/test_ae.cpp", "TEST_F(AeTest, ClockJumpsBackwards) {}\n"),
    )

    assert result.fatal is True
    assert "invalid generated test path(s): src/unit/test_ae.cpp" in result.summary
    assert not (repo / "src/unit/test_ae.cpp").exists()
