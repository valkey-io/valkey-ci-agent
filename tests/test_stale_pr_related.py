"""Tests for finding what the base branch already has of what a PR adds."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.stale_pr.related import added_identifiers, code_evidence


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


SERVER = "int existingHelper(void) {\n    return 1;\n}\n"
PR_SERVER = SERVER + "int scriptStatsCommand(void) {\n    return existingHelper();\n}\n"


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, object]:
    """A PR that adds ``scriptStatsCommand`` to server.c and a new command file."""
    _git(tmp_path, "init", "-q", "-b", "unstable")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    root = _commit(tmp_path, {"src/server.c": SERVER, "src/other.c": "int x;\n"}, "base")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    head = _commit(tmp_path, {
        "src/server.c": PR_SERVER,
        "src/commands/script-stats.json": '{"name": "STATS"}\n',
    }, "Add SCRIPT STATS")
    _git(tmp_path, "checkout", "-q", "unstable")
    return {"path": tmp_path, "root": root, "head": head}


def _evidence(repo: dict[str, object], base: str, number: int = 1418):
    return code_evidence(str(repo["path"]), str(repo["root"]), str(repo["head"]), base, pr_number=number)


def test_nothing_on_base_yet(repo) -> None:
    base = _commit(repo["path"], {"src/other.c": "int y;\n"}, "unrelated (#2)")
    evidence = _evidence(repo, base)
    assert evidence.names_on_base == ()
    assert evidence.names_missing == ("scriptStatsCommand",)
    assert evidence.names_checked == 1
    assert evidence.added_files_on_base == ()
    assert evidence.related_changes == ()


def test_existing_names_are_not_counted_as_new(repo) -> None:
    evidence = _evidence(repo, str(repo["root"]))
    assert "existingHelper" not in evidence.names_missing
    assert all(use.name != "existingHelper" for use in evidence.names_on_base)


def test_name_and_file_landed_elsewhere(repo) -> None:
    base = _commit(repo["path"], {
        "src/server.c": SERVER + "int scriptStatsCommand(void) { return 2; }\n",
        "src/commands/script-stats.json": '{"name": "STATS", "other": 1}\n',
        "src/server.h": "int scriptStatsCommand(void);\n",
    }, "Add SCRIPT STATS another way (#3000)")
    evidence = _evidence(repo, base)
    [use] = evidence.names_on_base
    assert use.name == "scriptStatsCommand"
    assert use.occurrences == 2
    assert set(use.files) == {"src/server.c", "src/server.h"}
    assert use.headers_only is False
    assert evidence.added_files_on_base == ("src/commands/script-stats.json",)
    [change] = evidence.related_changes
    assert change.pr_number == 3000
    assert change.files == ("src/commands/script-stats.json", "src/server.c")
    assert change.mentions_pr is False


def test_name_only_declared_in_a_header_is_flagged(repo) -> None:
    base = _commit(repo["path"], {"src/server.h": "int scriptStatsCommand(void);\n"}, "declare (#5)")
    [use] = _evidence(repo, base).names_on_base
    assert use.headers_only is True


def test_commit_that_mentions_the_pr_is_related_and_ranked_first(repo) -> None:
    _commit(repo["path"], {"src/server.c": SERVER + "// tweak\n"}, "Tweak server (#10)")
    base = _commit(repo["path"], {"src/other.c": "int z;\n"}, "Replace #1418 with a simpler design (#11)")
    changes = _evidence(repo, base).related_changes
    assert [c.pr_number for c in changes] == [11, 10]
    assert changes[0].mentions_pr is True
    assert changes[0].files == ()


def test_mention_must_be_the_exact_number(repo) -> None:
    base = _commit(repo["path"], {"src/other.c": "int z;\n"}, "Follow up on #14180 (#12)")
    assert _evidence(repo, base).related_changes == ()


def test_added_identifiers_keeps_code_shaped_tokens_from_added_lines() -> None:
    diff = (
        "+++ b/src/server.c\n"
        "+int scriptStatsCommand(void) { return SCRIPT_STATS_FLAG + counter; }\n"
        "-int removedFunction(void);\n"
        " int contextLine_name;\n"
        "+/* plain prose words here */ scriptStatsCommand();\n"
    )
    assert added_identifiers(diff) == ["scriptStatsCommand", "SCRIPT_STATS_FLAG"]
