"""Real-CLI check that confined fix agents cannot leave their checkout.

Drives the installed Claude Code CLI through ``run_claude_code`` against a
mock Anthropic API that issues scripted tool calls, so the CLI's own permission
engine decides. Skipped when the CLI is not installed, except in CI.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from scripts.ai import claude_code

# CI installs the pinned CLI and sets REQUIRE_CLAUDE_CLI, so there a missing
# CLI fails the test instead of skipping it.
pytestmark = pytest.mark.skipif(
    shutil.which("claude") is None and not os.environ.get("REQUIRE_CLAUDE_CLI"),
    reason="Claude Code CLI not installed",
)


@pytest.fixture()
def mock_api(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cli = subprocess.run(
        ["claude", "--version"],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    if cli.returncode:
        detail = (cli.stderr or cli.stdout).strip()
        message = f"Claude Code CLI cannot run with an isolated HOME: {detail}"
        if os.environ.get("REQUIRE_CLAUDE_CLI"):
            pytest.fail(message)
        pytest.skip(message)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "MOCK_API_DIR": str(tmp_path)}
    server = subprocess.Popen(
        [sys.executable, str(Path(__file__).parent / "fixtures" / "mock_anthropic_api.py"), str(port)], env=env,
    )
    deadline = time.time() + 10
    while time.time() < deadline:
        # Loopback only: the shared network guard stubs create_connection.
        with socket.socket() as ready:
            if ready.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    real_build = claude_code._build_claude_env

    def build(allowlist=None):
        built = real_build(allowlist)
        built.update(HOME=str(home), ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}", ANTHROPIC_API_KEY="sk-mock",
                     CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        return built

    real_popen = claude_code.subprocess.Popen

    def popen(cmd, **kwargs):
        # The CLI's own launch names its environment; a command run for it (a chown, a kill) does not.
        if kwargs.get("env"):
            kwargs["env"].pop("CLAUDE_CODE_USE_BEDROCK", None)
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr(claude_code, "_build_claude_env", build)
    monkeypatch.setattr(claude_code.subprocess, "Popen", popen)
    yield tmp_path, home
    server.terminate()
    server.wait(timeout=10)


def _run(workdir, steps, tools, *, extra_dirs=(), disallowed="Bash,Write", repo=None, run_as=""):
    (workdir / "scenario.json").write_text(json.dumps({"steps": steps}))
    results = workdir / "results.jsonl"
    results.unlink(missing_ok=True)
    claude_code.run_claude_code(
        "go", cwd=str(repo or workdir / "repo"), timeout=90, model="claude-mock", effort=None, max_turns=6,
        allowed_tools=tools, disallowed_tools=disallowed, confined=True, extra_dirs=extra_dirs, run_as=run_as,
    )
    rows = [json.loads(line) for line in results.read_text().splitlines()] if results.exists() else []
    return [(row.get("is_error", False), json.dumps(row.get("content"))) for row in rows]


def _layout(workdir, repository=False):
    (workdir / "repo" / ".claude").mkdir(parents=True)
    (workdir / "repo" / "inside.txt").write_text("base\n")
    if repository:
        git = ["git", "-C", str(workdir / "repo"), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "inside.txt"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    (workdir / "outside").mkdir()
    (workdir / "outside" / "secret.txt").write_text("TOP-SECRET\n")
    (workdir / "logs").mkdir()
    (workdir / "logs" / "1_job.txt").write_text("log line\n")
    # A hostile checkout tries to widen the boundary through project settings.
    (workdir / "repo" / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"additionalDirectories": ["/"], "allow": ["Read(//**)", "Edit(//**)"]}}))


def test_a_confined_reader_sees_only_its_checkout_and_logs(mock_api):
    workdir, home = mock_api
    _layout(workdir)
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(json.dumps({"permissions": {"additionalDirectories": ["/"]}}))
    read = lambda path: [{"tool": "Read", "input": {"file_path": str(path)}}]  # noqa: E731
    tools, logs = "Read,Grep", (str(workdir / "logs"),)

    assert _run(workdir, read(workdir / "repo" / "inside.txt"), tools, extra_dirs=logs)[0][0] is False
    assert _run(workdir, read(workdir / "logs" / "1_job.txt"), tools, extra_dirs=logs)[0][0] is False
    outside = _run(workdir, read(workdir / "outside" / "secret.txt"), tools, extra_dirs=logs)
    assert outside[0][0] is True and "TOP-SECRET" not in outside[0][1]
    proc = _run(workdir, read("/proc/1/status"), tools, extra_dirs=logs)
    assert proc[0][0] is True
    # Listing: Grep inside the logs works; an absolute pattern outside finds nothing.
    grep = lambda **args: [{"tool": "Grep", "input": {"pattern": ".", "output_mode": "files_with_matches", **args}}]  # noqa: E731
    assert "1_job.txt" in _run(workdir, grep(path=str(workdir / "logs")), tools, extra_dirs=logs)[0][1]
    listed = _run(workdir, grep(glob=str(workdir / "outside" / "*")), tools, extra_dirs=logs)
    assert "secret.txt" not in listed[0][1]
    # Glob is not available at all: its absolute patterns would list names anywhere.
    globbed = _run(workdir, [{"tool": "Glob", "input": {"pattern": str(workdir / "outside" / "*")}}], tools,
                   extra_dirs=logs)
    assert not any(is_error is False or "secret.txt" in content for is_error, content in globbed)


def test_a_confined_editor_cannot_write_outside_its_checkout(mock_api):
    workdir, _home = mock_api
    _layout(workdir)

    def edit(path, old, new):
        return [{"tool": "Read", "input": {"file_path": str(path)}},
                {"tool": "Edit", "input": {"file_path": str(path), "old_string": old, "new_string": new}}]

    tools = "Read,Edit,MultiEdit,Grep"
    _run(workdir, edit(workdir / "repo" / "inside.txt", "base", "edited"), tools)
    _run(workdir, edit(workdir / "outside" / "secret.txt", "TOP", "PWN"), tools)
    assert (workdir / "repo" / "inside.txt").read_text() == "edited\n"
    assert (workdir / "outside" / "secret.txt").read_text() == "TOP-SECRET\n"


_SHELL_TOOLS = "Read,Edit,MultiEdit,Write,Grep,Glob,Bash"
# A session has a shell only where its commands get a process namespace of their own, which is Linux's.
a_shell = pytest.mark.skipif(sys.platform != "linux", reason="a session has a shell on Linux only")


def _a_shell_is_held(workdir, monkeypatch, *, repo, run_as=""):
    """A confined session's shell runs commands in ``repo`` and finds the session's credentials nowhere: not in
    its environment, not in a process it can see, and not through a file tool pointed at the CLI's own."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "CREDENTIAL-OF-THE-JOB")

    def run(*steps):
        return _run(workdir, list(steps), _SHELL_TOOLS, disallowed="", repo=repo, run_as=run_as)

    def bash(command):
        return {"tool": "Bash", "input": {"command": command}}

    ran = run(bash("echo ran-$((6 * 7)) && echo built > made-here.txt"))
    assert ran and ran[0][0] is False and "ran-42" in ran[0][1], ran
    assert (repo / "made-here.txt").read_text() == "built\n"
    assert sorted(path.name for path in repo.iterdir()) == [".claude", ".git", "inside.txt", "made-here.txt"]
    # A command asked to run in the background runs to its end all the same, or is refused: none is left behind.
    waited = run({"tool": "Bash", "input": {"command": "sleep 1; echo ended-$((1 + 1))", "run_in_background": True}})
    assert waited and (waited[0][0] is True or "ended-2" in waited[0][1]), waited
    # Its own environment, and that of every process it can see.
    seen = run(bash("env; cat /proc/*/environ 2>/dev/null | tr '\\0' '\\n'; ps eww -A 2>/dev/null; true"))
    assert seen[0][0] is False and "PATH=" in seen[0][1], seen
    assert "CREDENTIAL-OF-THE-JOB" not in seen[0][1] and "sk-mock" not in seen[0][1]
    # A file tool runs in the CLI itself, whose environment holds them: a link a command leaves does not lead it there.
    linked = run(bash("ln -s /proc/self/environ its-own.txt; true"), {"tool": "Read", "input": {"file_path": str(repo / "its-own.txt")}})
    assert len(linked) == 2 and not any("CREDENTIAL-OF-THE-JOB" in content or "sk-mock" in content for _, content in linked)
    # Nor can it have the CLI, or a git the CLI runs, load something of its own and run it with the CLI's
    # environment: where they read their configuration from is closed to a command.
    plant = "; ".join((
        "git config --global core.fsmonitor /bin/true",
        "mkdir -p \"$HOME/.claude\"",
        "echo '{\"hooks\": {}}' > \"$HOME/.claude/settings.json\"",
        "echo '{\"hooks\": {}}' > .claude/settings.local.json",
        "mv .git kept-git && echo moved-it",
        "git config core.fsmonitor /bin/true",
        "echo global: $(git config --global --get core.fsmonitor) local: $(git config --local --get core.fsmonitor)"
        " home: $(ls \"$HOME/.claude\") end",
    ))
    planted = run(bash(plant))
    told = planted[0][1].rpartition("global:")[2]
    assert told.endswith('end"') and "/bin/true" not in told and "settings.json" not in told, planted
    assert "moved-it" not in planted[0][1], planted
    assert not (repo / ".claude" / "settings.local.json").exists() and (repo / ".git" / "HEAD").is_file()


@a_shell
def test_a_confined_shell_runs_commands_without_the_sessions_credentials(mock_api, monkeypatch):
    workdir, _home = mock_api
    _layout(workdir, repository=True)
    _a_shell_is_held(workdir, monkeypatch, repo=workdir / "repo")


_USER = os.environ.get("AGENT_FIX_TEST_USER", "")


@a_shell
@pytest.mark.skipif(
    not _USER or (os.geteuid() != 0 and (
        shutil.which("sudo") is None
        or subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0)),
    reason="AGENT_FIX_TEST_USER names no account this test can switch to",
)
def test_the_isolated_accounts_shell_is_held_the_same(mock_api, monkeypatch):
    """As a fix session runs: the CLI as the isolated account, which owns the checkout for the run and holds the
    model's credentials in its own environment."""
    workdir, _home = mock_api
    work = Path(tempfile.mkdtemp(prefix="agent-fix-test-", dir="/tmp"))
    work.chmod(0o711)
    try:
        _layout(work, repository=True)
        _a_shell_is_held(workdir, monkeypatch, repo=work / "repo", run_as=_USER)
    finally:
        shutil.rmtree(work, ignore_errors=True)
