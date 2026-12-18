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
# Valkey's unit tests from 9.1: the directory's makefile builds every file it finds there.
_TAKEN_BY_PATTERN = {
    "src/unit/Makefile": "SOURCES := $(filter-out generated_wrappers.cpp, $(wildcard *.cpp))\n",
    "src/unit/test_networking.cpp": "TEST_F(NetworkingTest, Writes) {}\n",
    "src/unit/test_dict.cpp": "TEST_F(DictTest, Finds) {}\n",
}
# The same directory with nothing that takes it by pattern: only a header that names each test.
_LISTED = {
    "src/unit/test_files.h": "struct { const char *name; } files[] = {{\"test_networking\"}, {\"test_dict\"}};\n",
    "src/unit/test_networking.c": "int test_networking(void) { return 0; }\n",
    "src/unit/test_dict.c": "int test_dict(void) { return 0; }\n",
}
# Valkey's unit tests on 8.0 to 9.0: the makefile above builds every C file of the directory.
_BUILT_FROM_ABOVE = {**_LISTED, "src/Makefile": "ENGINE_TEST_FILES:=$(wildcard unit/*.c)\n"}
# Valkey's Tcl tests from 8.0. The harness globs the directories it lists, through a variable, and
# runs a helper or a support file only when a test calls it.
_TCL_HARNESS = {
    "tests/test_helper.tcl": (
        "source tests/support/util.tcl\n"
        "set test_dirs {\n    unit\n    unit/type\n    integration\n}\n"
        "foreach test_dir $test_dirs {\n"
        "    set files [glob -nocomplain $dir/tests/$test_dir/*.tcl]\n"
        "}\n"
        "set files [glob -nocomplain [file join [file normalize $spec] *.tcl]]\n"
    ),
    "tests/unit/acl.tcl": "test {ACL works} {}\n",
    "tests/integration/aof.tcl": "test {AOF loads} {}\n",
    "tests/helpers/bg_complex_data.tcl": "source tests/support/valkey.tcl\n",
    "tests/helpers/gen_write_load.tcl": "source tests/support/valkey.tcl\n",
    "tests/support/util.tcl": "proc wait_for_sync {} {}\n",
    "tests/support/valkey.tcl": "proc valkey {} {}\n",
}
# Valkey's Tcl tests on 7.2: the harness names each test.
_TCL_LIST = {
    "tests/test_helper.tcl": "set ::all_tests {\n    unit/acl\n    unit/dump\n}\n",
    "tests/unit/acl.tcl": "test {ACL works} {}\n",
    "tests/unit/dump.tcl": "test {DUMP works} {}\n",
}
# valkey-search: CMake names each unit test file, and pytest finds the integration tests by itself.
_SEARCH = {
    "testing/CMakeLists.txt": (
        "set(SRCS_ACL_TEST ${CMAKE_CURRENT_LIST_DIR}/acl_test.cc)\n"
        "set(SRCS_QUERY_TEST ${CMAKE_CURRENT_LIST_DIR}/query_test.cc)\n"
    ),
    "testing/acl_test.cc": "TEST(ACL, Works) {}\n",
    "testing/query_test.cc": "TEST(Query, Works) {}\n",
    "integration/run.sh": '"${PYTHON_PATH}" -m pytest "${TEST_ARGS[@]}"\n',
    "integration/test_cancel.py": "def test_cancel(): pass\n",
    "integration/test_query.py": "def test_query(): pass\n",
}
# Another layout: a runner above the tests that spells their directory out.
_SPELLED_OUT = {
    "checks/run.sh": "python3 -m pytest checks/api/test_*.py\n",
    "checks/api/test_login.py": "def test_login(): pass\n",
}


@pytest.mark.parametrize(
    ("files", "path", "expected"),
    [
        (_TAKEN_BY_PATTERN, "src/unit/test_ae.cpp", True),
        (_BUILT_FROM_ABOVE, "src/unit/test_ae.c", True),
        (_SPELLED_OUT, "checks/api/test_logout.py", True),
        # The pattern is for another suffix, another name, another directory or one level only.
        (_BUILT_FROM_ABOVE, "src/unit/test_ae.cpp", False),
        (_SPELLED_OUT, "checks/api/logout_test.py", False),
        (_SPELLED_OUT, "checks/cli/test_logout.py", False),
        (_BUILT_FROM_ABOVE, "src/unit/fuzz/test_ae.c", False),
        # Nothing takes the directory by pattern.
        (_LISTED, "src/unit/test_ae.c", False),
        (_TCL_LIST, "tests/unit/auth.tcl", False),
        (_SEARCH, "testing/index_test.cc", False),
        (_SEARCH, "integration/test_flush.py", False),
        # Files nothing lists run only when called: no name beside them is no sign that they run.
        (_TCL_HARNESS, "tests/helpers/bg_block_op.tcl", False),
        (_TCL_HARNESS, "tests/support/cluster_util.tcl", False),
        # The harness reaches these through a variable, which may hold any directory.
        (_TCL_HARNESS, "tests/unit/auth.tcl", False),
        (_TCL_HARNESS, "tests/integration/rdb.tcl", False),
        (_TCL_HARNESS, "tests/instances.tcl", False),
        # A pattern in a file that runs nothing.
        ({**_LISTED, "src/unit/README.md": "A file matching src/unit/*.c holds tests.\n"}, "src/unit/test_ae.c", False),
        ({**_LISTED, "CODEOWNERS": "src/unit/*.c @valkey-io/core\n"}, "src/unit/test_ae.c", False),
        ({**_LISTED, "src/unit/.gitattributes": "*.c text eol=lf\n"}, "src/unit/test_ae.c", False),
        # A star that is no pattern.
        ({**_LISTED, "src/unit/test_help.c": "int first(void) { return *(state->data.c); }\n"}, "src/unit/test_ae.c", False),
    ],
    ids=[
        "valkey unit tests from 9.1", "valkey unit tests 8.0 to 9.0", "a runner that spells the directory out",
        "another suffix", "another name", "another directory", "a directory below",
        "a header names each test", "valkey tcl tests on 7.2", "valkey-search unit tests", "valkey-search pytest",
        "valkey tcl helpers", "valkey tcl support", "valkey tcl unit tests", "valkey tcl integration tests",
        "a pattern joined to a variable", "a readme", "the root's owners file", "a dotfile", "a pointer in C",
    ],
)
def test_a_branch_runs_a_new_test_file_only_where_a_build_or_harness_file_takes_its_directory_by_pattern(
    tmp_path: Path, files: dict[str, str], path: str, expected: bool,
) -> None:
    repo = _branch(tmp_path / "repo", files)

    assert found_by_pattern(str(repo), path) is expected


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
    repo = _branch(tmp_path / "repo", _SPELLED_OUT)
    patterns = ("checks/api/test_*.py",)

    result = adapt_target_missing_tests_with_claude(
        str(repo), _CANDIDATE, {"checks/api/test_logout.py": "def test_logout(): pass\n"},
        language="python", test_path_patterns=patterns,
        run_agent_func=_writes("checks/api/test_logout.py", "def test_logout(): pass\n"),
    )

    assert result.adapted_paths == ["checks/api/test_logout.py"]
    assert (repo / "checks/api/test_logout.py").read_text(encoding="utf-8") == "def test_logout(): pass\n"


def test_a_missing_test_file_is_not_written_into_a_directory_nothing_is_seen_to_run(tmp_path: Path) -> None:
    """Valkey's helper files have no list naming them and run only when a test calls one: a test
    written there would never execute."""
    repo = _branch(tmp_path / "repo", _TCL_HARNESS)
    agent = _writes("tests/helpers/bg_block_op.tcl", "test {blocks} {}\n")

    result = adapt_target_missing_tests_with_claude(
        str(repo), _CANDIDATE, {"tests/helpers/bg_block_op.tcl": "test {blocks} {}\n"},
        language="c", run_agent_func=agent,
    )

    assert result.fatal is True
    assert "invalid generated test path(s): tests/helpers/bg_block_op.tcl" in result.summary
    assert not (repo / "tests/helpers/bg_block_op.tcl").exists()
    assert "Do not create new files." in agent.prompt


def test_a_missing_test_file_is_not_written_where_the_branch_lists_its_tests(tmp_path: Path) -> None:
    """A new file the list does not name would not run, and would look like a pass."""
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
