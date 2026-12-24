"""Tests for the AI step of stale PR triage. Claude is always stubbed."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.ai import runtime as agent_runtime
from scripts.ai.runtime import AgentRunResult
from scripts.stale_pr.analyze import (
    analysis_workspace,
    analyze,
    parse_verdict,
    to_jsonable,
)
from scripts.stale_pr.models import Citation

GOOD = {
    "action": "ask-author",
    "state": "superseded",
    "implemented_today": "mostly",
    "summary": "Replication throttling landed in #4356.",
    "evidence": [
        {"kind": "pr", "ref": 4356, "note": "the replacement"},
        {"kind": "code", "ref": "src/replication.c:120"},
        {"kind": "bogus", "ref": "x"},
        {"kind": "commit", "ref": ""},
    ],
    "rebase_cost": "large",
    "confidence": 0.8,
}


def _result(stdout: str, profile: str = "stale_pr_analysis_readonly", returncode: int = 0) -> AgentRunResult:
    return AgentRunResult(
        profile=profile, stdout=stdout, stderr="", returncode=returncode, prompt_sha256="0" * 64,
        cwd="", allowed_tools="Read,Grep", model="", started_at="", finished_at="",
    )


def _stream(obj: dict) -> str:
    """Claude Code's stream-json, ending in a result event carrying the answer."""
    return "\n".join([
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps({"type": "result", "subtype": "success", "result": "Here it is:\n" + json.dumps(obj)}),
    ])


class Runner:
    def __init__(self, *answers: AgentRunResult) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, profile: str, prompt: str, *, cwd: str) -> AgentRunResult:
        self.calls.append((profile, prompt))
        return self.answers.pop(0)


def test_analysis_profile_is_read_only() -> None:
    profile = agent_runtime.AGENT_PROFILES["stale_pr_analysis_readonly"]
    assert profile.writes_allowed is False
    assert profile.confined is True and profile.isolated is True
    assert profile.allowed_tools == "Read,Grep"
    assert set(profile.disallowed_tools.split(",")) >= {"Bash", "Glob", "Edit", "MultiEdit", "Write"}


def test_parse_keeps_only_well_formed_citations() -> None:
    verdict = parse_verdict(_stream(GOOD))
    assert verdict is not None
    assert (verdict.action, verdict.state, verdict.implemented_today) == ("ask-author", "superseded", "mostly")
    assert verdict.evidence == (
        Citation(kind="pr", ref="4356", note="the replacement"),
        Citation(kind="code", ref="src/replication.c:120"),
    )


@pytest.mark.parametrize("change", [
    {"action": "close"}, {"state": "obsolete"}, {"implemented_today": "maybe"}, {"confidence": "high"},
])
def test_parse_rejects_values_outside_the_schema(change: dict) -> None:
    assert parse_verdict(_stream({**GOOD, **change})) is None


def test_parse_clamps_confidence_and_defaults_rebase_cost() -> None:
    verdict = parse_verdict(_stream({**GOOD, "confidence": 3, "rebase_cost": "huge"}))
    assert verdict is not None
    assert (verdict.confidence, verdict.rebase_cost) == (1.0, "moderate")


def test_analysis_answer_is_the_verdict() -> None:
    runner = Runner(_result(_stream(GOOD)))
    verdict = analyze(Path("/ws"), runner=runner)
    assert (verdict.state, verdict.action) == ("superseded", "ask-author")
    assert [profile for profile, _ in runner.calls] == ["stale_pr_analysis_readonly"]


def test_waiting_on_maintainers_always_needs_a_decision() -> None:
    runner = Runner(_result(_stream({**GOOD, "state": "waiting-on-maintainers", "action": "ask-author"})))
    verdict = analyze(Path("/ws"), runner=runner)
    assert verdict.action == "needs-decision"
    assert verdict.notes


def test_unusable_answer_falls_back_to_a_maintainer_decision() -> None:
    verdict = analyze(Path("/ws"), runner=Runner(_result("I could not decide.")))
    assert (verdict.action, verdict.confidence) == ("needs-decision", 0.0)
    assert verdict.notes == ("the AI analysis gave no usable answer",)


def test_failed_session_raises() -> None:
    with pytest.raises(RuntimeError, match=r"exit 1"):
        analyze(Path("/ws"), runner=Runner(_result("", returncode=1)))


def test_prompt_shapes_the_summary_for_its_reader() -> None:
    from scripts.stale_pr.analyze import ANALYSIS_PROMPT
    text = " ".join(ANALYSIS_PROMPT.split())
    assert "3 or 4 sentences" in text
    assert 'Say "the main branch"' in text
    assert "Do not end with a question" in text


def test_prompt_asks_for_repository_paths() -> None:
    from scripts.stale_pr.analyze import ANALYSIS_PROMPT
    assert 'without the main/ or pr/' in " ".join(ANALYSIS_PROMPT.split())


def test_to_jsonable_handles_dataclasses_dates_and_sets() -> None:
    value = {"when": datetime(2024, 1, 1, tzinfo=timezone.utc), "c": Citation("pr", "1"), "s": frozenset({"b", "a"})}
    assert to_jsonable(value) == {
        "when": "2024-01-01T00:00:00+00:00", "c": {"kind": "pr", "ref": "1", "note": ""}, "s": ["a", "b"],
    }


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_workspace_has_both_checkouts_and_is_cleaned_up(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "unstable")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "a.c").write_text("base\n")
    _git(repo, "add", "a.c")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "pr")
    (repo / "a.c").write_text("pr\n")
    _git(repo, "commit", "-q", "-am", "pr")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "unstable")

    with analysis_workspace(str(repo), base, head, base, {"number": 1}) as ws:
        assert (ws / "main" / "a.c").read_text() == "base\n"
        assert (ws / "pr" / "a.c").read_text() == "pr\n"
        assert "+pr" in (ws / "pr.diff").read_text()
        assert json.loads((ws / "evidence.json").read_text()) == {"number": 1}
        root = ws
    assert not root.exists()
    assert _git(repo, "worktree", "list").count("\n") == 0
    assert _git(repo, "status", "--porcelain") == ""
