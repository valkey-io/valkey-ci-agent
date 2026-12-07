from __future__ import annotations

import json

from scripts.ai import runtime as agent_runtime


def test_run_agent_applies_profile_and_writes_hashed_evidence(tmp_path, monkeypatch) -> None:
    calls = {}

    def fake_run_claude_code(prompt, **kwargs):
        calls["prompt"] = prompt
        calls.update(kwargs)
        return "secret stdout", "secret stderr", 0

    monkeypatch.setattr(agent_runtime, "run_claude_code", fake_run_claude_code)
    monkeypatch.delenv("CI_AGENT_CLAUDE_MODEL", raising=False)

    result = agent_runtime.run_agent(
        "conflict_resolve_edit_only",
        "review this",
        cwd="/tmp/repo",
        evidence_dir=tmp_path,
    )

    assert result.returncode == 0
    assert calls["allowed_tools"] == "Read,Edit,MultiEdit,Grep,Glob,Bash"
    assert calls["disallowed_tools"] == "Write"
    assert "GITHUB_TOKEN" not in calls["env_allowlist"]
    assert calls["timeout"] == agent_runtime.AGENT_PROFILES["conflict_resolve_edit_only"].timeout
    # A session's messages are logged unless its caller asks otherwise.
    assert calls["quiet"] is False
    agent_runtime.run_agent("conflict_resolve_edit_only", "review this", cwd="/tmp/repo", quiet=True)
    assert calls["quiet"] is True
    assert calls["effort"] == "max"

    evidence_files = list(tmp_path.glob("*.json"))
    assert len(evidence_files) == 1
    evidence = json.loads(evidence_files[0].read_text(encoding="utf-8"))
    assert evidence["profile"]["name"] == "conflict_resolve_edit_only"
    assert "stdout" not in evidence["result"]
    assert "stderr" not in evidence["result"]
    assert "secret stdout" not in evidence_files[0].read_text(encoding="utf-8")


def test_run_agent_reads_what_the_session_cost_and_adds_it_to_the_processs_total(monkeypatch) -> None:
    """The CLI's result event carries the session's total cost; the trials summed it by hand from the logs."""
    streams = iter([
        '{"type":"system","subtype":"init"}\n{"type":"result","subtype":"success","total_cost_usd":1.25,"num_turns":3}\n',
        "not json\n",  # a session that died before its result event
        '{"type":"result","total_cost_usd":"a lot"}\n',
        '{"type":"result","total_cost_usd":0.5}\n',
    ])
    monkeypatch.setattr(agent_runtime, "run_claude_code", lambda *_args, **_kwargs: (next(streams), "", 0))
    before = agent_runtime.spent_usd()

    costs = [agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp").cost_usd for _ in range(4)]

    assert costs == [1.25, 0.0, 0.0, 0.5]
    assert agent_runtime.spent_usd() - before == 1.75


def test_run_agent_writes_default_github_actions_evidence(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("CI_AGENT_EVIDENCE_DIR", raising=False)
    monkeypatch.setattr(
        agent_runtime,
        "run_claude_code",
        lambda *_args, **_kwargs: ("stdout", "", 0),
    )

    agent_runtime.run_agent("conflict_resolve_edit_only", "summarize", cwd=str(tmp_path))

    evidence_files = list((tmp_path / "agent-evidence").glob("*.json"))
    assert len(evidence_files) == 1


def test_validation_repair_profile_denies_shell_and_write_tools() -> None:
    profile = agent_runtime.AGENT_PROFILES["validation_repair_edit_only"]

    assert profile.allowed_tools == "Read,Edit,MultiEdit,Grep,Glob"
    assert profile.disallowed_tools == "Bash,Write"


def test_test_adaptation_profile_denies_shell_and_write_tools() -> None:
    profile = agent_runtime.AGENT_PROFILES["test_adaptation_edit_only"]

    assert profile.allowed_tools == "Read,Edit,MultiEdit,Grep,Glob"
    assert profile.disallowed_tools == "Bash,Write"


def test_fuzzer_profile_is_readonly() -> None:
    profile = agent_runtime.AGENT_PROFILES["fuzzer_analysis_readonly"]
    assert profile.writes_allowed is False
    assert "Edit" not in profile.allowed_tools
    assert "Bash" not in profile.allowed_tools
    assert "Read" in profile.allowed_tools


def test_agent_fix_profiles_match_their_publication_targets() -> None:
    edit = agent_runtime.AGENT_PROFILES["agent_fix_edit"]
    suggest = agent_runtime.AGENT_PROFILES["agent_fix_suggest"]

    assert edit.writes_allowed is True
    assert edit.confined is True
    assert edit.disallowed_tools == "Bash,Glob"
    assert "Bash" not in edit.allowed_tools
    # Bounded by the engine's deadline alone: no session timeout or turn cap.
    assert edit.timeout is None and edit.max_turns is None
    assert edit.effort == "xhigh"
    assert suggest.writes_allowed is True
    assert suggest.confined is True
    assert suggest.disallowed_tools == "Bash,Glob"
    assert suggest.timeout is None and suggest.max_turns is None
    assert suggest.effort == "xhigh"


def test_a_caller_cannot_extend_an_agent_profiles_timeout(monkeypatch) -> None:
    captured = {}

    def run_claude_code(_prompt, **kwargs):
        captured.update(kwargs)
        return "", "", 0

    monkeypatch.setattr(agent_runtime, "run_claude_code", run_claude_code)
    monkeypatch.setattr(agent_runtime, "isolated_user", lambda: "")

    agent_runtime.run_agent("release_notes_review_edit_only", "review it", timeout=9999)
    assert captured["timeout"] == agent_runtime.AGENT_PROFILES["release_notes_review_edit_only"].timeout

    # A profile with no timeout of its own runs to the caller's deadline, uncapped.
    agent_runtime.run_agent("agent_fix_edit", "fix it", timeout=9999)
    assert captured["timeout"] == 9999
    assert captured["max_turns"] is None
    assert captured["effort"] == "xhigh"


def test_release_notes_review_profile_is_edit_only() -> None:
    edit = agent_runtime.AGENT_PROFILES["release_notes_review_edit_only"]

    assert edit.writes_allowed is True
    assert edit.allowed_tools == "Read,Edit,MultiEdit,Grep,Glob"
    assert edit.disallowed_tools == "Bash,Write"
    assert edit.timeout <= 10 * 60


def test_run_agent_warns_when_evidence_cannot_be_written(tmp_path, monkeypatch, caplog) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way")
    monkeypatch.setattr(
        agent_runtime, "run_claude_code", lambda *_args, **_kwargs: ("out", "", 3),
    )

    result = agent_runtime.run_agent(
        "conflict_resolve_edit_only", "summarize", cwd=str(tmp_path),
        evidence_dir=str(blocker / "evidence"),
    )

    assert result.returncode == 3
    messages = [r.getMessage() for r in caplog.records]
    assert any("Could not write agent evidence" in m for m in messages)
    assert result.profile == "conflict_resolve_edit_only"


def test_only_an_agent_fix_session_is_kept_with_its_evidence(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(agent_runtime, "run_claude_code", lambda *_args, **_kwargs: ("the event stream", "", 0))
    monkeypatch.setattr(agent_runtime, "isolated_user", lambda: "")

    agent_runtime.run_agent("agent_fix_review", "review", cwd=str(tmp_path), evidence_dir=tmp_path / "fix")
    agent_runtime.run_agent("conflict_resolve_edit_only", "resolve", cwd=str(tmp_path), evidence_dir=tmp_path / "other")

    kept = list((tmp_path / "fix").glob("*.stream.jsonl"))
    assert [path.read_text(encoding="utf-8") for path in kept] == ["the event stream"]
    assert not list((tmp_path / "other").glob("*.stream.jsonl"))


def test_run_agent_records_the_model_that_ran_beside_the_alias_it_asked_for(tmp_path, monkeypatch) -> None:
    stream = '{"type":"assistant","message":{"model":"claude-opus-4-8"}}\n{"type":"result","result":"ok"}\n'
    monkeypatch.setattr(agent_runtime, "run_claude_code", lambda *_args, **_kwargs: (stream, "", 0))
    monkeypatch.delenv("CI_AGENT_CLAUDE_MODEL", raising=False)

    result = agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp", evidence_dir=tmp_path)

    assert (result.model, result.model_id) == ("fable", "claude-opus-4-8")
    evidence = json.loads(next(tmp_path.glob("*.json")).read_text(encoding="utf-8"))
    assert evidence["result"]["model_id"] == "claude-opus-4-8"
    # A session the CLI named no model for still has one: the configured one.
    monkeypatch.setattr(agent_runtime, "run_claude_code", lambda *_args, **_kwargs: ("", "timeout after 1s", 1))
    assert agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp").model_id == "claude-fable-5-2"
