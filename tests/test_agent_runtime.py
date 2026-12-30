from __future__ import annotations

import json
import subprocess

from scripts.ai import claude_code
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
    """The CLI's result event carries the session's total cost; the trials summed it by hand from the logs.

    A session that reports none has no known cost, not a cost of nothing.
    """
    streams = iter([
        '{"type":"system","subtype":"init"}\n{"type":"result","subtype":"success","total_cost_usd":1.25,"num_turns":3}\n',
        "not json\n",  # a session that died before its result event
        '{"type":"result","total_cost_usd":"a lot"}\n',
        '{"type":"result","total_cost_usd":0.5}\n',
    ])
    monkeypatch.setattr(agent_runtime, "run_claude_code", lambda *_args, **_kwargs: (next(streams), "", 0))
    before = agent_runtime.spent_usd()

    costs = [agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp").cost_usd for _ in range(4)]

    assert costs == [1.25, None, None, 0.5]
    assert agent_runtime.spent_usd() - before == 1.75


def test_a_session_taken_up_again_is_counted_for_what_each_run_added(monkeypatch) -> None:
    """The CLI reports a resumed session's cost from its start: summed as it came, the first run counted twice."""
    streams = iter([
        '{"type":"system","subtype":"init","session_id":"s-1"}\n{"type":"result","total_cost_usd":0.25}\n',
        '{"type":"system","subtype":"init","session_id":"s-1"}\n{"type":"result","total_cost_usd":0.375}\n',
        '{"type":"system","subtype":"init","session_id":"s-2"}\n{"type":"result","total_cost_usd":0.5}\n',
    ])
    monkeypatch.setattr(agent_runtime, "run_claude_code", lambda *_args, **_kwargs: (next(streams), "", 0))
    before = agent_runtime.spent_usd()

    agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp", config_dir="/tmp/kept")
    agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp", config_dir="/tmp/kept", resume="s-1")
    agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp", config_dir="/tmp/other")

    assert round(agent_runtime.spent_usd() - before, 4) == 0.875


def test_a_run_that_could_not_take_a_session_up_takes_nothing_off_what_was_spent(monkeypatch) -> None:
    """It reports a cost of its own, of nothing, and the kept session's whole cost was subtracted for it."""
    streams = iter([
        ('{"type":"system","subtype":"init","session_id":"s-7"}\n{"type":"result","total_cost_usd":0.5}\n', 0),
        ('{"type":"result","is_error":true,"total_cost_usd":0,"errors":["No conversation found with session ID: s-7"]}\n', 1),
        ('{"type":"system","subtype":"init","session_id":"s-8"}\n{"type":"result","total_cost_usd":0.25}\n', 0),
    ])
    monkeypatch.setattr(agent_runtime, "run_claude_code", lambda *_args, **_kwargs: (*(run := next(streams))[:1], "", run[1]))
    before = agent_runtime.spent_usd()

    agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp", config_dir="/tmp/kept")
    agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp", config_dir="/tmp/kept", resume="s-7")
    # The session that starts in its place.
    agent_runtime.run_agent("conflict_resolve_edit_only", "x", cwd="/tmp", config_dir="/tmp/kept")

    assert round(agent_runtime.spent_usd() - before, 4) == 0.75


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
    # What its shell runs is kept from the model's credentials (claude_code.run_claude_code).
    assert "Bash" in edit.allowed_tools and edit.disallowed_tools == ""
    # Bounded by the engine's deadline alone: no session timeout or turn cap.
    assert edit.timeout is None and edit.max_turns is None
    assert edit.effort == "xhigh"
    assert suggest.writes_allowed is True
    assert suggest.confined is True
    assert suggest.disallowed_tools == "Bash,Glob"
    assert suggest.timeout is None and suggest.max_turns is None
    assert suggest.effort == "xhigh"


def test_a_profile_has_a_shell_only_where_its_session_is_given_one(monkeypatch) -> None:
    """A prompt says what its session can run, and a profile that lists a shell does not always get it."""
    asked = []
    for name in claude_code._CREDENTIAL_FILES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(agent_runtime, "isolated_user", lambda: "fix-user")
    monkeypatch.setattr(claude_code, "_commands_cannot_see_the_session", lambda run_as: asked.append(run_as) or True)

    assert agent_runtime.has_shell("agent_fix_edit") and asked == ["fix-user"]
    assert not agent_runtime.has_shell("agent_fix_suggest")
    # As in a job's container: a confined session's shell is taken away, and no other's.
    monkeypatch.setattr(claude_code, "_commands_cannot_see_the_session", lambda run_as: False)
    assert not agent_runtime.has_shell("agent_fix_edit")
    assert agent_runtime.has_shell("conflict_resolve_edit_only")
    # Nor where no account is set aside for it: its commands would run as whoever started the agent.
    monkeypatch.setattr(agent_runtime, "isolated_user", lambda: "")
    monkeypatch.setattr(claude_code, "_commands_cannot_see_the_session", lambda run_as: True)
    assert not agent_runtime.has_shell("agent_fix_edit")
    # Nor where the model's credentials are in a file, which the account's commands could read.
    monkeypatch.setattr(agent_runtime, "isolated_user", lambda: "fix-user")
    assert agent_runtime.has_shell("agent_fix_edit")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", "/var/run/secrets/token")
    assert not agent_runtime.has_shell("agent_fix_edit")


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


def test_evidence_names_its_run_and_keeps_a_stream_that_cannot_hold_a_credential(tmp_path, monkeypatch) -> None:
    """A session's evidence says which workflow run it was and which agent commit, so it can be found again.

    Its event stream is kept only when nothing the session could read held
    the job's credentials, or it had no tools: evidence goes to a public
    artifact.
    """
    stream = '{"type":"result","total_cost_usd":0.25}\n'
    calls: list[dict] = []

    def fake_run_claude_code(prompt, **kwargs):
        calls.append({"prompt": prompt, **kwargs})
        return stream, "", 0

    monkeypatch.setattr(agent_runtime, "run_claude_code", fake_run_claude_code)
    monkeypatch.setattr(agent_runtime, "isolated_user", lambda: "")
    monkeypatch.delenv("CI_AGENT_CLAUDE_MODEL", raising=False)
    for name, value in {
        "GITHUB_REPOSITORY": "valkey-io/valkey-ci-agent", "GITHUB_WORKFLOW": "Release Notes Cut",
        "GITHUB_JOB": "cut", "GITHUB_RUN_ID": "47179739608", "GITHUB_RUN_ATTEMPT": "2",
    }.items():
        monkeypatch.setenv(name, value)
    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    agent_runtime.run_agent("conflict_resolve_edit_only", "resolve", cwd=str(tmp_path), evidence_dir=tmp_path)
    agent_runtime.run_agent("agent_fix_review", "review", cwd=str(tmp_path), evidence_dir=tmp_path)
    answer = agent_runtime.run_prompt(
        "write the notes", task="release_notes_write", cwd=str(tmp_path), model=None, effort="high",
        allowed_tools="", evidence_dir=tmp_path,
    )

    assert answer == (stream, "", 0)
    # A prompt-only session's options reach the CLI as they were given.
    assert calls[2] == {
        "prompt": "write the notes", "cwd": str(tmp_path), "model": None, "effort": "high", "allowed_tools": "",
    }
    records = {
        json.loads(path.read_text(encoding="utf-8"))["result"].get("task")
        or json.loads(path.read_text(encoding="utf-8"))["profile"]["name"]: path
        for path in tmp_path.glob("*.json")
    }
    assert set(records) == {"conflict_resolve_edit_only", "agent_fix_review", "release_notes_write"}
    for path in records.values():
        record = json.loads(path.read_text(encoding="utf-8"))
        assert record["run"] == {
            "repository": "valkey-io/valkey-ci-agent", "workflow": "Release Notes Cut", "job": "cut",
            "run_id": "47179739608", "run_attempt": "2", "agent_commit": commit,
        }
        assert record["result"]["cost_usd"] == 0.25
    # A session with Bash in the job's own account keeps only its record.
    assert not records["conflict_resolve_edit_only"].with_suffix(agent_runtime.SESSION_SUFFIX).exists()
    for task in ("agent_fix_review", "release_notes_write"):
        assert records[task].with_suffix(agent_runtime.SESSION_SUFFIX).read_text(encoding="utf-8") == stream
    written = json.loads(records["release_notes_write"].read_text(encoding="utf-8"))
    assert written["profile"] is None
    assert written["result"]["model"] == "fable" and written["result"]["allowed_tools"] == ""


def test_the_learning_reflection_can_only_read_and_only_where_it_is_started() -> None:
    """It reads committers' comments, which may ask for anything: it can read and search, nothing else."""
    profile = agent_runtime.AGENT_PROFILES["learning_reflect_readonly"]

    assert profile.allowed_tools == "Read,Grep"
    assert profile.writes_allowed is False and profile.confined is True
    assert set(profile.disallowed_tools.split(",")) >= {"Bash", "Glob", "Edit", "MultiEdit", "Write"}


def test_the_learning_fix_cannot_run_anything_and_runs_as_the_isolated_account() -> None:
    """It changes the agent's own code from committers' comments; code runs the checks, not the session."""
    edit = agent_runtime.AGENT_PROFILES["learning_fix_edit"]
    review = agent_runtime.AGENT_PROFILES["learning_fix_review"]

    assert edit.writes_allowed is True and review.writes_allowed is False
    assert set(review.disallowed_tools.split(",")) >= {"Bash", "Glob", "Edit", "MultiEdit", "Write"}
    for profile in (edit, review):
        assert "Bash" not in profile.allowed_tools and "Bash" in profile.disallowed_tools
        assert profile.confined is True and profile.isolated is True
