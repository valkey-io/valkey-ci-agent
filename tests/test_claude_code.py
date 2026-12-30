from __future__ import annotations

import contextlib
import io
import json
import logging
import subprocess
import time
from types import SimpleNamespace

import pytest

from scripts.ai import claude_code


class _RecordingStdin(io.StringIO):
    def close(self):
        pass


class _FakeProcess:
    def __init__(
        self,
        cmd,
        *,
        stdout_text: str = "",
        returncode: int = 0,
        timeout: bool = False,
        **kwargs,
    ):
        self.cmd = cmd
        self.kwargs = kwargs
        self.stdin = _RecordingStdin()
        self.stdout = io.StringIO(stdout_text)
        self.returncode = returncode
        self.timeout = timeout
        self.killed = False

    def wait(self, timeout=None):
        if self.timeout:
            raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=timeout)
        return self.returncode

    def kill(self):
        self.killed = True


def test_run_claude_code_streams_json_and_uses_bedrock_env(monkeypatch, caplog):
    captured = {}
    stream = (
        '{"type":"system","subtype":"init","session_id":"abc","model":"fable","cwd":"/tmp/checkout"}\n'
        '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read","input":{"file_path":"src/a.c"}}]}}\n'
        '{"type":"result","subtype":"success","num_turns":2,"duration_ms":123,"total_cost_usd":0.01,"result":"done"}\n'
    )

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        captured["process"] = _FakeProcess(cmd, stdout_text=stream, **kwargs)
        return captured["process"]

    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("CI_AGENT_CLAUDE_MODEL", raising=False)
    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    with caplog.at_level(logging.INFO, logger="scripts.ai.claude_code"):
        stdout, stderr, rc = claude_code.run_claude_code(
            "fix this", cwd="/tmp/checkout"
        )

    assert stdout == stream
    assert stderr == ""
    assert rc == 0
    assert captured["process"].stdin.getvalue() == "fix this"
    assert captured["cmd"][:4] == ["claude", "--print", "--max-turns", "200"]
    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "fable"
    assert captured["cmd"][captured["cmd"].index("--effort") + 1] == "max"
    assert (
        captured["cmd"][captured["cmd"].index("--output-format") + 1] == "stream-json"
    )
    assert "--verbose" in captured["cmd"]
    # Every session is told never to read Redis's sources or cite them, whatever it works on.
    told = captured["cmd"][captured["cmd"].index("--append-system-prompt") + 1]
    assert told.startswith("Never read Redis's sources") and "Never name or link one" in told
    tools = captured["cmd"][captured["cmd"].index("--tools") + 1]
    assert "Edit" in tools
    assert "MultiEdit" in tools
    assert "--dangerously-skip-permissions" in captured["cmd"]
    assert "--strict-mcp-config" in captured["cmd"]
    assert "--disallowedTools" not in captured["cmd"]
    assert captured["kwargs"]["cwd"] == "/tmp/checkout"
    assert captured["kwargs"]["env"]["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert (
        captured["kwargs"]["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL"]
        == "us.anthropic.claude-fable-5-2"
    )
    assert (
        captured["kwargs"]["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"]
        == "us.anthropic.claude-opus-4-8"
    )
    assert captured["kwargs"]["env"]["AWS_REGION"] == "us-east-1"
    assert (
        "Claude stream: system init model=fable session=abc cwd=/tmp/checkout"
        in caplog.text
    )
    assert "Claude stream: assistant tool=Read file_path=src/a.c" in caplog.text
    assert (
        "Claude stream: result success turns=2 duration_ms=123 cost_usd=0.01 text=done"
        in caplog.text
    )


def test_a_quiet_session_logs_what_it_did_and_nothing_it_wrote(monkeypatch, caplog):
    stream = (
        '{"type":"system","subtype":"init","session_id":"abc","model":"fable","cwd":"/tmp/checkout"}\n'
        '{"type":"assistant","message":{"content":[{"type":"text","text":"DEBUG RELOAD crashes the server"},'
        '{"type":"tool_use","name":"Write","input":{"file_path":"tests/unit/crash.tcl","content":"r debug reload"}}]}}\n'
        'a line that is not an event: r debug reload\n'
        '{"type":"result","subtype":"success","num_turns":2,"duration_ms":123,"result":"The server crashes."}\n'
    )
    monkeypatch.setattr(claude_code.subprocess, "Popen", lambda cmd, **kwargs: _FakeProcess(cmd, stdout_text=stream, **kwargs))

    with caplog.at_level(logging.INFO, logger="scripts.ai.claude_code"):
        stdout, _stderr, _rc = claude_code.run_claude_code("write the test", cwd="/tmp/checkout", quiet=True)

    # The caller still gets all of it.
    assert stdout == stream
    assert "Claude stream: system init model=fable session=abc cwd=/tmp/checkout" in caplog.text
    assert "Claude stream: assistant text; tool=Write" in caplog.text
    assert "Claude stream: result success turns=2 duration_ms=123" in caplog.text
    for written in ("crashes", "crash.tcl", "debug reload"):
        assert written not in caplog.text


def test_run_claude_code_preserves_existing_region_and_model(monkeypatch):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return _FakeProcess(
            cmd, stdout_text='{"type":"result","result":"ok"}\n', **kwargs
        )

    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.delenv("CI_AGENT_CLAUDE_MODEL", raising=False)
    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    stdout, stderr, rc = claude_code.run_claude_code("prompt", model="model-id")

    assert (stdout, stderr, rc) == ('{"type":"result","result":"ok"}\n', "", 0)
    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "model-id"
    assert captured["env"]["AWS_REGION"] == "us-west-2"


def test_run_claude_code_does_not_inherit_github_tokens(monkeypatch):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs["env"]
        return _FakeProcess(
            cmd, stdout_text='{"type":"result","result":"ok"}\n', **kwargs
        )

    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    monkeypatch.setenv("GH_TOKEN", "gh-secret")
    monkeypatch.setenv("BACKPORT_GITHUB_TOKEN", "backport-secret")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    stdout, stderr, rc = claude_code.run_claude_code("prompt")

    assert (stdout, stderr, rc) == ('{"type":"result","result":"ok"}\n', "", 0)
    assert captured["env"]["AWS_REGION"] == "us-west-2"
    assert "GITHUB_TOKEN" not in captured["env"]
    assert "GH_TOKEN" not in captured["env"]
    assert "BACKPORT_GITHUB_TOKEN" not in captured["env"]


def test_run_claude_code_denies_bash_and_write_when_not_allowed(monkeypatch):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProcess(
            cmd, stdout_text='{"type":"result","result":"ok"}\n', **kwargs
        )

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    stdout, stderr, rc = claude_code.run_claude_code(
        "prompt",
        allowed_tools="Read,Edit,MultiEdit,Grep,Glob",
    )

    assert (stdout, stderr, rc) == ('{"type":"result","result":"ok"}\n', "", 0)
    assert (
        captured["cmd"][captured["cmd"].index("--tools") + 1]
        == "Read,Edit,MultiEdit,Grep,Glob"
    )
    assert "--dangerously-skip-permissions" in captured["cmd"]
    assert (
        captured["cmd"][captured["cmd"].index("--disallowedTools") + 1] == "Bash,Write"
    )


def test_run_claude_code_respects_explicit_empty_disallowed_tools(monkeypatch):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProcess(
            cmd, stdout_text='{"type":"result","result":"ok"}\n', **kwargs
        )

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    stdout, stderr, rc = claude_code.run_claude_code(
        "prompt",
        allowed_tools="Read,Edit,MultiEdit,Grep,Glob",
        disallowed_tools="",
    )

    assert (stdout, stderr, rc) == ('{"type":"result","result":"ok"}\n', "", 0)
    assert "--disallowedTools" not in captured["cmd"]


def test_run_claude_code_honors_the_model_alias_override_only(monkeypatch):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return _FakeProcess(
            cmd, stdout_text='{"type":"result","result":"ok"}\n', **kwargs
        )

    monkeypatch.setenv("CI_AGENT_CLAUDE_MODEL", "custom-opus")
    # The inference profiles behind the aliases are constants: no environment variable moves them.
    monkeypatch.setenv("CI_AGENT_CLAUDE_BEDROCK_FABLE_MODEL", "global.anthropic.claude-fable-5-2")
    monkeypatch.setenv("CI_AGENT_CLAUDE_BEDROCK_OPUS_MODEL", "global.anthropic.claude-opus-4-7")
    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    stdout, stderr, rc = claude_code.run_claude_code("prompt", model="ignored")

    assert (stdout, stderr, rc) == ('{"type":"result","result":"ok"}\n', "", 0)
    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "custom-opus"
    assert captured["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "us.anthropic.claude-fable-5-2"
    assert captured["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "us.anthropic.claude-opus-4-8"


def test_a_run_keeps_its_conversation_where_it_is_told_and_a_later_one_takes_it_up(monkeypatch):
    captured = {}
    stream = (
        '{"type":"system","subtype":"init","session_id":"0b9d-1"}\n'
        'not an event\n'
        '{"type":"result","subtype":"success","result":"done","session_id":"0b9d-1"}\n'
    )

    def fake_popen(cmd, **kwargs):
        captured.update(cmd=cmd, env=kwargs["env"])
        return _FakeProcess(cmd, stdout_text=stream, **kwargs)

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    stdout, _stderr, _rc = claude_code.run_claude_code("fix this", cwd="/tmp/checkout", config_dir="/tmp/session")
    assert captured["env"]["CLAUDE_CONFIG_DIR"] == "/tmp/session" and "--resume" not in captured["cmd"]
    assert claude_code.session_id(stdout) == "0b9d-1" and claude_code.session_id("no event\n{}\n[1]\n") == ""

    claude_code.run_claude_code("what the run showed", cwd="/tmp/checkout", config_dir="/tmp/session", resume="0b9d-1")
    assert captured["cmd"][captured["cmd"].index("--resume") + 1] == "0b9d-1"
    # The same tools and limits as the first run: the CLI restores the conversation, not what it may do.
    assert "--tools" in captured["cmd"] and "--strict-mcp-config" in captured["cmd"]

    # Without one, nothing is kept: no later run can be given a conversation the caller did not ask for.
    claude_code.run_claude_code("fix this", cwd="/tmp/checkout")
    assert "CLAUDE_CONFIG_DIR" not in captured["env"]


def test_an_isolated_run_hands_its_conversation_over_as_what_is_kept_from_the_account_between_runs(monkeypatch, tmp_path):
    """What ``handed_to`` does with it is its own tests' to show (tests/test_isolation.py)."""
    handed = {}

    @contextlib.contextmanager
    def handed_to(user, root, readable=(), kept=()):
        handed.update(user=user, root=root, kept=kept)
        yield str(tmp_path / "home")

    monkeypatch.setattr(claude_code, "handed_to", handed_to)
    monkeypatch.setattr(claude_code, "as_user", lambda user, env, cmd, *, home, cwd: SimpleNamespace(argv=tuple(cmd), env=env))
    monkeypatch.setattr(claude_code, "_run_streaming", lambda *args, **kwargs: ("", "", 0))

    claude_code.run_claude_code(
        "fix this", cwd=str(tmp_path), run_as="agent-fix", config_dir=str(tmp_path / "session"),
        allowed_tools="Read,Grep", confined=True,
    )

    assert handed == {"user": "agent-fix", "root": tmp_path, "kept": (tmp_path / "session",)}


def test_run_claude_code_reports_timeout(monkeypatch):
    fake_processes = []

    def fake_popen(cmd, **kwargs):
        process = _FakeProcess(
            cmd,
            stdout_text='{"type":"assistant","message":{"content":[]}}\n',
            timeout=True,
            **kwargs,
        )
        fake_processes.append(process)
        return process

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    stdout, stderr, rc = claude_code.run_claude_code("prompt", timeout=3)

    assert stdout == '{"type":"assistant","message":{"content":[]}}\n'
    assert stderr == "timeout after 3s"
    assert rc == 1
    assert fake_processes[0].killed is True


def test_an_isolated_cli_that_times_out_is_stopped_through_its_account(monkeypatch):
    """The CLI sits under root's sudo, which the runner may not signal."""
    process = _FakeProcess(["sudo"], timeout=True)

    def no_signal(*_args):
        raise PermissionError("Operation not permitted")

    killed = []
    monkeypatch.setattr(claude_code.subprocess, "Popen", lambda cmd, **_kwargs: process)
    monkeypatch.setattr(claude_code.os, "killpg", no_signal)
    monkeypatch.setattr(process, "kill", no_signal)
    monkeypatch.setattr(claude_code, "kill_all", killed.append)

    stdout, stderr, rc = claude_code._run_streaming(
        ["sudo"], "prompt", cwd=None, env={}, timeout=3, run_as="agent-fix",
    )

    assert (stderr, rc) == ("timeout after 3s", 1)
    assert killed == ["agent-fix"]


def test_a_process_that_may_not_be_signalled_does_not_turn_a_timeout_into_a_crash(monkeypatch):
    def no_signal(*_args):
        raise PermissionError("Operation not permitted")

    process = _FakeProcess(["cli"])
    monkeypatch.setattr(claude_code.os, "killpg", no_signal)
    monkeypatch.setattr(process, "kill", no_signal)

    claude_code._kill_process_group(process)


def test_run_claude_code_reports_missing_cli(monkeypatch):
    def fake_popen(_cmd, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    assert claude_code.run_claude_code("prompt") == ("", "claude not found", 127)


def test_timeout_fires_even_when_the_cli_never_reads_its_prompt(monkeypatch):
    # A prompt larger than the pipe buffer, to a process that never reads
    # stdin and spawns a child: the call must still time out and kill both.
    real_popen = subprocess.Popen

    def fake_popen(cmd, **kwargs):
        return real_popen(["sh", "-c", "sleep 30 & sleep 30"], **kwargs)

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)
    started = time.monotonic()
    stdout, stderr, rc = claude_code.run_claude_code("x" * 1_000_000, timeout=2)
    assert stderr == "timeout after 2s" and rc == 1
    assert time.monotonic() - started < 20


# --- confined runs: the CLI's working-directory boundary is kept ---------------------

def _captured_cmd(monkeypatch, seen=None, **kwargs):
    from scripts.ai import claude_code

    captured = {}

    class _Proc:
        stdout = iter(())
        stdin = io.StringIO()

        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        if seen is not None:
            seen["env"] = kw.get("env")
        return _Proc()

    @contextlib.contextmanager
    def handed_to(user, root, readable=(), kept=()):
        yield "/home"

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)
    # For a run as the isolated account: the command as it is, with no account to switch to.
    monkeypatch.setattr(claude_code, "handed_to", handed_to)
    monkeypatch.setattr(claude_code, "as_user", lambda user, env, cmd, *, home, cwd: SimpleNamespace(argv=tuple(cmd), env=env))
    claude_code.run_claude_code("p", cwd="/repo", **kwargs)
    return captured["cmd"]


def test_a_confined_read_only_run_keeps_permission_checks(monkeypatch):
    cmd = _captured_cmd(monkeypatch, allowed_tools="Read,Grep", confined=True, extra_dirs=("/work/logs",))
    assert "--dangerously-skip-permissions" not in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "default"
    assert cmd[cmd.index("--add-dir") + 1] == "/work/logs"
    assert "--allowedTools" not in cmd  # a blanket allow would lift the path boundary
    # A checkout's or user's settings file could add directories or allow rules.
    assert cmd[cmd.index("--setting-sources") + 1] == ""


def test_a_confined_edit_run_accepts_edits_only_inside(monkeypatch):
    cmd = _captured_cmd(monkeypatch, allowed_tools="Read,Edit,MultiEdit,Grep", confined=True)
    assert "--dangerously-skip-permissions" not in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert "--add-dir" not in cmd


def test_a_confined_profiles_shell_is_given_no_credentials(monkeypatch):
    monkeypatch.setattr(claude_code, "_commands_cannot_see_the_session", lambda run_as: True)
    for name in claude_code._CREDENTIAL_FILES:
        monkeypatch.delenv(name, raising=False)
    seen = {}
    cmd = _captured_cmd(
        monkeypatch, seen, allowed_tools="Read,Edit,MultiEdit,Write,Grep,Glob,Bash", confined=True, run_as="agent-fix",
    )
    assert "--dangerously-skip-permissions" not in cmd
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert cmd[cmd.index("--tools") + 1] == "Read,Edit,MultiEdit,Write,Grep,Glob,Bash"
    # Only the shell is allowed outright. Each tool that writes is allowed inside the checkout and nowhere else:
    # the CLI holds a session whose commands get no credentials to its default mode, which accepts no edit of
    # its own accord, and a tool allowed outright would write anywhere.
    assert cmd[cmd.index("--permission-mode") + 1] == "default"
    assert cmd[cmd.index("--allowedTools") + 1] == "Bash,Edit(//repo/**),MultiEdit(//repo/**),Write(//repo/**)"
    assert seen["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    # No command is left running when the CLI ends: a session taken up again would answer the notice of its end.
    assert seen["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert int(seen["env"]["BASH_DEFAULT_TIMEOUT_MS"]) < int(seen["env"]["BASH_MAX_TIMEOUT_MS"])


def test_a_session_gets_no_shell_where_a_command_could_see_its_process(monkeypatch):
    """As in a job's container, where no command gets a process namespace of its own."""
    monkeypatch.setattr(claude_code, "_commands_cannot_see_the_session", lambda run_as: False)
    cmd = _captured_cmd(
        monkeypatch, allowed_tools="Read,Edit,MultiEdit,Grep,Glob,Bash", disallowed_tools="", confined=True,
        run_as="agent-fix",
    )
    assert cmd[cmd.index("--tools") + 1] == "Read,Edit,MultiEdit,Grep"
    assert cmd[cmd.index("--disallowedTools") + 1] == "Bash,Glob"
    assert "--allowedTools" not in cmd


def test_a_confined_session_gets_no_shell_unless_it_runs_as_the_isolated_account(monkeypatch):
    """Run as its caller, a command reads the caller's own files and keys, which no process namespace hides."""
    monkeypatch.setattr(claude_code, "_commands_cannot_see_the_session", lambda run_as: True)
    seen = {}
    cmd = _captured_cmd(
        monkeypatch, seen, allowed_tools="Read,Edit,MultiEdit,Grep,Glob,Bash", disallowed_tools="", confined=True,
    )
    assert cmd[cmd.index("--tools") + 1] == "Read,Edit,MultiEdit,Grep"
    assert cmd[cmd.index("--disallowedTools") + 1] == "Bash,Glob"
    assert "--allowedTools" not in cmd and "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" not in seen["env"]


@pytest.mark.parametrize("name", ["AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "AWS_WEB_IDENTITY_TOKEN_FILE"])
def test_a_session_whose_credentials_are_in_a_file_gets_no_shell(monkeypatch, name):
    """The CLI takes a variable out of a command's environment, and cannot take a file out of the account's reach."""
    monkeypatch.setattr(claude_code, "_commands_cannot_see_the_session", lambda run_as: True)
    monkeypatch.setenv(name, "/var/run/secrets/credentials")
    seen = {}
    cmd = _captured_cmd(
        monkeypatch, seen, allowed_tools="Read,Edit,MultiEdit,Grep,Glob,Bash", disallowed_tools="", confined=True,
        run_as="agent-fix",
    )
    assert cmd[cmd.index("--tools") + 1] == "Read,Edit,MultiEdit,Grep"
    assert cmd[cmd.index("--disallowedTools") + 1] == "Bash,Glob" and "--allowedTools" not in cmd
    # The CLI itself still has what it signs its requests with.
    assert seen["env"][name] == "/var/run/secrets/credentials"
    # A profile that is not given the variable has nothing of the kind to be read.
    assert claude_code.gets_shell("Read,Bash", True, "agent-fix", ("PATH", "AWS_ACCESS_KEY_ID"))


def test_a_confined_profile_cannot_allow_glob(monkeypatch):
    """Glob's absolute patterns are not boundary-checked, so it would list names anywhere."""
    import pytest

    with pytest.raises(ValueError, match="cannot allow Glob"):
        _captured_cmd(monkeypatch, allowed_tools="Read,Grep,Glob", confined=True)


def test_unconfined_runs_keep_their_existing_flags(monkeypatch):
    cmd = _captured_cmd(monkeypatch, allowed_tools="Read,Edit,Bash")
    assert "--dangerously-skip-permissions" in cmd
    assert "--permission-mode" not in cmd


def test_an_uncapped_run_passes_no_turn_limit(monkeypatch):
    """An agent-fix profile has no turn cap: the CLI is given no --max-turns at all."""
    captured = {}
    stream = '{"type":"result","subtype":"success","num_turns":1,"result":"done"}\n'

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProcess(cmd, stdout_text=stream, **kwargs)

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)

    _stdout, _stderr, rc = claude_code.run_claude_code(
        "fix this", cwd="/tmp/checkout", max_turns=None, timeout=None, effort="xhigh",
    )

    assert rc == 0
    assert "--max-turns" not in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--effort") + 1] == "xhigh"


@pytest.mark.parametrize(("env", "trailer"), [
    ({}, "Assisted-by: valkeyrie-ops:claude-fable-5-2"),
    ({"CI_AGENT_CLAUDE_MODEL": "opus"}, "Assisted-by: valkeyrie-ops:claude-opus-4-8"),
    # The variable may hold a model, a profile or an alias this module sets no model for; never an ARN's text.
    ({"CI_AGENT_CLAUDE_MODEL": "us.anthropic.claude-opus-4-8"}, "Assisted-by: valkeyrie-ops:claude-opus-4-8"),
    ({"CI_AGENT_CLAUDE_MODEL": "sonnet"}, "Assisted-by: valkeyrie-ops:sonnet"),
    ({"CI_AGENT_CLAUDE_MODEL": "arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/x"},
     "Assisted-by: valkeyrie-ops:claude"),
])
def test_a_sessions_commit_names_the_app_and_the_model_sessions_are_set_to_run(monkeypatch, env, trailer):
    monkeypatch.delenv("CI_AGENT_CLAUDE_MODEL", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert claude_code.assisted_by() == trailer


def test_the_placeholders_a_shell_leaves_at_the_top_of_a_checkout_are_removed(tmp_path):
    """Only what is empty and was not there before the run: the session's own files stay."""
    (tmp_path / "Makefile").write_text("")
    there_before = {"Makefile"}
    (tmp_path / ".env").write_text("")
    (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
    (tmp_path / "new-test.tcl").write_text("test {x} {}\n")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.o").write_text("")
    (tmp_path / "link").symlink_to(tmp_path / "Makefile")

    claude_code._remove_placeholders(tmp_path, there_before)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["Makefile", "build", "link", "new-test.tcl"]
