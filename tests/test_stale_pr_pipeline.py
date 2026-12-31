"""End-to-end tests of stale PR triage on a local repository, with GitHub and Claude stubbed."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ai.runtime import AgentRunResult
from scripts.stale_pr.models import CandidatePolicy, PRActivity, PRFacts
from scripts.stale_pr.pipeline import BaseBranches, select_candidates, triage

NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def upstream(tmp_path: Path) -> dict[str, str]:
    """An "upstream" repo with unstable and a PR head at refs/pull/42/head, plus a clone of it."""
    up = tmp_path / "up"
    up.mkdir()
    _git(up, "init", "-q", "-b", "unstable")
    _git(up, "config", "user.name", "T")
    _git(up, "config", "user.email", "t@example.com")
    (up / "a.c").write_text("".join(f"line {i}\n" for i in range(1, 21)))
    _git(up, "add", "a.c")
    _git(up, "commit", "-q", "-m", "base")
    _git(up, "checkout", "-q", "-b", "pr")
    (up / "a.c").write_text((up / "a.c").read_text().replace("line 2\n", "line 2 changed\n"))
    _git(up, "commit", "-q", "-am", "pr change")
    _git(up, "update-ref", "refs/pull/42/head", "pr")
    _git(up, "checkout", "-q", "unstable")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(up), str(clone))
    return {"url": str(up), "clone": str(clone)}


def _facts(number: int = 42, *, days_idle: int = 900, labels: tuple[str, ...] = (), marker: bool = False) -> PRFacts:
    idle = NOW - timedelta(days=days_idle)
    return PRFacts(
        number=number, url=f"https://github.com/o/r/pull/{number}", title=f"PR {number}", body="", author="a",
        draft=False, labels=labels, created_at=idle, base_ref="unstable", head_sha="",
        activity=PRActivity(idle, idle, None), maintainers=(), comments=(), changes_requested_by=(),
        linked_issues=(), cross_references=(),
        job_comment_url="https://x" if marker else None,
    )


def _runner(answer: dict):
    calls = []

    def run(profile: str, prompt: str, *, cwd: str) -> AgentRunResult:
        calls.append((profile, sorted(p.name for p in Path(cwd).iterdir())))
        return AgentRunResult(profile=profile, stdout=json.dumps({"type": "result", "result": json.dumps(answer)}),
                              stderr="", returncode=0, prompt_sha256="", cwd=cwd, allowed_tools="",
                              model="", started_at="", finished_at="")
    run.calls = calls  # type: ignore[attr-defined]
    return run


ASK = {"action": "ask-author", "state": "still-relevant", "implemented_today": "no", "summary": "Still a gap.",
       "evidence": [{"kind": "pr-code", "ref": "a.c:2"}], "rebase_cost": "trivial", "confidence": 0.9}


def test_triage_runs_every_step_and_cleans_up(upstream) -> None:
    bases = BaseBranches(upstream["clone"], upstream["url"])
    runner = _runner(ASK)
    try:
        result = triage(None, 42, repo_dir=upstream["clone"], bases=bases, remote_url=upstream["url"],
                        runner=runner, fetcher=lambda repo, n: _facts(n))
    finally:
        bases.cleanup()
    assert result.error == ""
    assert result.evidence["landing"].hunks_total == 1
    assert result.evidence["conflicts"].clean
    assert runner.calls == [("stale_pr_analysis_readonly", ["evidence.json", "main", "pr", "pr.diff"])]
    assert result.verdict.state == "still-relevant"
    assert "to-be-closed" in result.would_do
    assert "Still a gap." in result.comment
    assert _git(Path(upstream["clone"]), "for-each-ref", "refs/valkey-ci-agent/") == ""
    assert _git(Path(upstream["clone"]), "worktree", "list").count("\n") == 0


def test_triage_asks_the_core_team_about_a_needed_pr_waiting_on_a_major_decision(upstream) -> None:
    bases = BaseBranches(upstream["clone"], upstream["url"])
    try:
        result = triage(None, 42, repo_dir=upstream["clone"], bases=bases, remote_url=upstream["url"],
                        runner=_runner(ASK), fetcher=lambda repo, n: _facts(n, labels=("major-decision-pending",)))
    finally:
        bases.cleanup()
    assert result.verdict.action == "needs-decision"
    assert result.verdict.notes[-1] == "waiting on a major decision, so the core team decides"
    assert result.would_do == "would ask @valkey-io/core-team to decide"
    assert "@valkey-io/core-team" in result.comment


def test_triage_without_ai_reports_evidence_only(upstream) -> None:
    bases = BaseBranches(upstream["clone"], upstream["url"])
    result = triage(None, 42, repo_dir=upstream["clone"], bases=bases, remote_url=upstream["url"],
                    runner=None, fetcher=lambda repo, n: _facts(n))
    bases.cleanup()
    assert result.verdict is None
    assert result.would_do == "evidence only (AI step skipped)"


def test_triage_error_is_reported_not_raised(upstream) -> None:
    bases = BaseBranches(upstream["clone"], upstream["url"])
    result = triage(None, 99, repo_dir=upstream["clone"], bases=bases, remote_url=upstream["url"],
                    runner=None, fetcher=lambda repo, n: _facts(n))
    bases.cleanup()
    assert result.error
    assert result.would_do == "nothing (error)"


def test_select_candidates_skips_cheaply_and_picks_oldest() -> None:
    def pull(number: int, days: int, *labels: str):
        return SimpleNamespace(number=number, created_at=NOW - timedelta(days=days),
                               labels=[SimpleNamespace(name=n) for n in labels])

    pulls = [pull(1, 1000), pull(2, 900, "do-not-close"), pull(3, 800), pull(4, 700), pull(5, 10)]
    facts = {1: _facts(1, days_idle=1000), 3: _facts(3, days_idle=800, labels=("to-be-closed",), marker=True), 4: _facts(4, days_idle=700)}
    fetched = []

    def fetcher(repo, n):
        fetched.append(n)
        return facts[n]

    gh_repo = SimpleNamespace(get_pulls=lambda **kw: pulls)
    picked, decisions = select_candidates(gh_repo, CandidatePolicy(), now=NOW, fetcher=fetcher)
    assert fetched == [1, 3, 4]  # #2 has a skip label, #5 is too new to read
    assert [d.number for d in picked] == [1, 4]
    assert {d.number: d.reason for d in decisions}[3] == "already waiting for a reply"


def test_select_candidates_skips_a_pr_that_cannot_be_read() -> None:
    pulls = [SimpleNamespace(number=n, created_at=NOW - timedelta(days=1000), labels=[]) for n in (1, 2)]

    def fetcher(repo, n):
        if n == 1:
            raise RuntimeError("timeline failed")
        return _facts(n, days_idle=1000)

    picked, decisions = select_candidates(SimpleNamespace(get_pulls=lambda **kw: pulls), CandidatePolicy(),
                                          now=NOW, fetcher=fetcher)
    assert [d.number for d in picked] == [2]
    failed = {d.number: d for d in decisions}[1]
    assert failed.read_failed and not failed.due
    assert failed.reason == "could not be read: RuntimeError: timeline failed"
