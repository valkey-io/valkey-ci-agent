"""Central capability profiles for tool-using AI subprocesses."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from scripts.ai.claude_code import (
    DEFAULT_CLAUDE_ENV_ALLOWLIST,
    _resolve_claude_model,
    gets_shell,
    run_claude_code,
    session_id,
)
from scripts.common.isolation import isolated_user

logger = logging.getLogger(__name__)

# What a session's event stream is named after its evidence record.
SESSION_SUFFIX = ".stream.jsonl"
# The agent's own checkout, whose commit says which instructions a session ran with.
_AGENT_ROOT = Path(__file__).resolve().parents[2]

AgentProfileName = Literal[
    "conflict_resolve_edit_only",
    "test_adaptation_edit_only",
    "validation_repair_edit_only",
    "fuzzer_analysis_readonly",
    "agent_fix_edit",
    "agent_fix_suggest",
    "agent_fix_review",
    "release_notes_review_edit_only",
    "learning_reflect_readonly",
    "learning_fix_edit",
    "learning_fix_review",
    "stale_pr_analysis_readonly",
]


@dataclass(frozen=True)
class AgentProfile:
    """Execution contract for one kind of AI task."""

    name: AgentProfileName
    allowed_tools: str
    # None: no limit of its own. The caller's deadline bounds the session
    # (the agent-fix engine's budget), and the CLI is given no turn cap.
    timeout: int | None
    effort: str | None = "high"
    max_turns: int | None = 200
    writes_allowed: bool = False
    output_schema: str = "text"
    failure_policy: str = "fail-closed"
    disallowed_tools: str = ""
    env_allowlist: tuple[str, ...] = DEFAULT_CLAUDE_ENV_ALLOWLIST
    # Keep the CLI's working-directory boundary (see claude_code.run_claude_code).
    # Suggestion-only CI fixes are confined; bot-owned branches intentionally
    # use the same unconfined edit model as the backport agents.
    confined: bool = False
    # Run as AGENT_FIX_USER (see scripts/common/isolation.py): for a
    # profile with Bash in an untrusted checkout, which must not reach the
    # job's environment.
    isolated: bool = False


@dataclass(frozen=True)
class AgentRunResult:
    """Result and audit metadata for one AI subprocess call."""

    profile: AgentProfileName
    stdout: str
    stderr: str
    returncode: int
    prompt_sha256: str
    cwd: str
    allowed_tools: str
    model: str
    started_at: str
    finished_at: str
    # What the session cost, in dollars, as the CLI's result event reports it (``session_cost``); None when it did not.
    cost_usd: float | None = None


# Over fourteen failures whose fix is known, Fable 5.2 sessions ran 25
# seconds to 10 minutes at xhigh, about as long as at high.
_AGENT_FIX_EFFORT = "xhigh"

AGENT_PROFILES: dict[AgentProfileName, AgentProfile] = {
    "conflict_resolve_edit_only": AgentProfile(
        name="conflict_resolve_edit_only",
        allowed_tools="Read,Edit,MultiEdit,Grep,Glob,Bash",
        timeout=3600,
        effort="max",
        max_turns=240,
        writes_allowed=True,
        output_schema="edited-files",
        disallowed_tools="Write",
    ),
    "test_adaptation_edit_only": AgentProfile(
        name="test_adaptation_edit_only",
        allowed_tools="Read,Edit,MultiEdit,Grep,Glob",
        timeout=1800,
        effort="xhigh",
        max_turns=160,
        writes_allowed=True,
        output_schema="edited-files",
        disallowed_tools="Bash,Write",
    ),
    "validation_repair_edit_only": AgentProfile(
        name="validation_repair_edit_only",
        allowed_tools="Read,Edit,MultiEdit,Grep,Glob",
        timeout=1800,
        effort="xhigh",
        max_turns=160,
        writes_allowed=True,
        output_schema="edited-files",
        disallowed_tools="Bash,Write",
    ),
    "fuzzer_analysis_readonly": AgentProfile(
        name="fuzzer_analysis_readonly",
        allowed_tools="Read,Grep,Glob",
        timeout=1800,
        effort="xhigh",
        max_turns=200,
        writes_allowed=False,
        output_schema="text",
    ),
    # It builds and runs tests as a person fixing the job would: what its
    # shell runs gets none of the model's credentials
    # (claude_code.run_claude_code).
    "agent_fix_edit": AgentProfile(
        name="agent_fix_edit",
        allowed_tools="Read,Edit,MultiEdit,Write,Grep,Glob,Bash",
        timeout=None,
        effort=_AGENT_FIX_EFFORT,
        max_turns=None,
        writes_allowed=True,
        output_schema="candidate-json",
        confined=True,
        isolated=True,
    ),
    "agent_fix_review": AgentProfile(
        name="agent_fix_review",
        allowed_tools="Read,Grep",
        timeout=None,
        effort=_AGENT_FIX_EFFORT,
        max_turns=None,
        output_schema="review-json",
        disallowed_tools="Bash,Glob,Edit,MultiEdit,Write",
        confined=True,
        # It reads a tree the isolated account just ran commands in; a link
        # left there must not reach this process's environment.
        isolated=True,
    ),
    # It edits and runs nothing: for a pull request the bot does not own, and
    # for a labelled issue's work, whose text is anyone's
    # (agent._writing_profile).
    "agent_fix_suggest": AgentProfile(
        name="agent_fix_suggest",
        allowed_tools="Read,Edit,MultiEdit,Write,Grep",
        timeout=None,
        effort=_AGENT_FIX_EFFORT,
        max_turns=None,
        writes_allowed=True,
        output_schema="candidate-json",
        disallowed_tools="Bash,Glob",
        confined=True,
        # A contributor or fork PR's checkout may hold links out of it.
        isolated=True,
    ),
    "release_notes_review_edit_only": AgentProfile(
        name="release_notes_review_edit_only",
        allowed_tools="Read,Edit,MultiEdit,Grep,Glob",
        timeout=600,
        effort="xhigh",
        max_turns=120,
        writes_allowed=True,
        output_schema="edited-files",
        disallowed_tools="Bash,Write",
    ),
    # Reads a week of committers' comments, which are data and not
    # instructions, and the agent's own code: it can only read, and only there.
    # Five workflows, each asked at most twice, fit in the job's five-hour AWS session.
    "learning_reflect_readonly": AgentProfile(
        name="learning_reflect_readonly",
        allowed_tools="Read,Grep",
        timeout=1800,
        effort="xhigh",
        max_turns=200,
        output_schema="reflection-json",
        disallowed_tools="Bash,Glob,Edit,MultiEdit,Write",
        confined=True,
    ),
    # Changes the agent's own code for a point the reflection found, as the
    # fix agent changes a repository: it cannot run anything, code runs the
    # checks as the isolated account, and the review below judges the result.
    "learning_fix_edit": AgentProfile(
        name="learning_fix_edit",
        allowed_tools="Read,Edit,MultiEdit,Write,Grep",
        timeout=1800,
        effort="xhigh",
        max_turns=200,
        writes_allowed=True,
        output_schema="change-json",
        disallowed_tools="Bash,Glob",
        confined=True,
        isolated=True,
    ),
    "learning_fix_review": AgentProfile(
        name="learning_fix_review",
        allowed_tools="Read,Grep",
        timeout=900,
        effort="xhigh",
        max_turns=120,
        output_schema="review-json",
        disallowed_tools="Bash,Glob,Edit,MultiEdit,Write",
        confined=True,
        # It reads a tree the isolated account just ran tests in.
        isolated=True,
    ),
    # Stale PR triage reads a checkout of the base branch, the PR, and the
    # facts the script collected. The PR's text and code are untrusted, so it
    # can only read, and only there; its JSON answer is checked against the
    # repository before anything uses it.
    "stale_pr_analysis_readonly": AgentProfile(
        name="stale_pr_analysis_readonly",
        allowed_tools="Read,Grep",
        timeout=1800,
        effort="xhigh",
        max_turns=120,
        output_schema="json",
        disallowed_tools="Bash,Glob,Edit,MultiEdit,Write",
        confined=True,
        isolated=True,
    ),
}


def get_agent_profile(name: AgentProfileName) -> AgentProfile:
    return AGENT_PROFILES[name]


def has_shell(profile_name: AgentProfileName) -> bool:
    """Whether a session under this profile has a shell here, for a prompt that says what the session can run.

    A profile that lists one may still get none (see claude_code.run_claude_code).
    """
    profile = get_agent_profile(profile_name)
    return gets_shell(
        profile.allowed_tools, profile.confined, isolated_user() if profile.isolated else "", profile.env_allowlist,
    )


def run_agent(
    profile_name: AgentProfileName,
    prompt: str,
    *,
    cwd: str | None = None,
    timeout: int | None = None,
    model: str | None = None,
    evidence_dir: str | Path | None = None,
    extra_dirs: tuple[str, ...] = (),
    quiet: bool = False,
    config_dir: str = "",
    resume: str = "",
) -> AgentRunResult:
    """Run Claude Code under a named capability profile.

    The profile controls tool permissions, timeout, effort, and audit labels.
    ``extra_dirs`` are directories besides ``cwd`` a confined profile may read.
    ``config_dir`` keeps the conversation for a later run to take up with
    ``resume`` (see claude_code.run_claude_code).
    ``quiet`` keeps what the session writes out of the log
    (see claude_code.run_claude_code).
    Optional evidence is written after the process exits so generated files in
    the working tree cannot influence the prompt that just ran.
    """
    profile = get_agent_profile(profile_name)
    started_at = datetime.now(timezone.utc).isoformat()
    resolved_model = _resolve_claude_model(model)
    # run_claude_code logs the working directory and the exit; this names
    # which agent it was.
    logger.info("Running the %s agent (model %s)", profile_name, resolved_model or "default")
    limits = [limit for limit in (timeout, profile.timeout) if limit is not None]
    effective_timeout = min(limits) if limits else None
    stdout, stderr, rc = run_claude_code(
        prompt,
        cwd=cwd,
        timeout=effective_timeout,
        model=resolved_model,
        effort=profile.effort,
        max_turns=profile.max_turns,
        allowed_tools=profile.allowed_tools,
        disallowed_tools=profile.disallowed_tools,
        env_allowlist=profile.env_allowlist,
        confined=profile.confined,
        extra_dirs=extra_dirs,
        run_as=isolated_user() if profile.isolated else "",
        quiet=quiet,
        config_dir=config_dir,
        resume=resume,
    )
    finished_at = datetime.now(timezone.utc).isoformat()
    result = AgentRunResult(
        profile=profile_name,
        stdout=stdout,
        stderr=stderr,
        returncode=rc,
        prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        cwd=str(cwd or ""),
        allowed_tools=profile.allowed_tools,
        model=resolved_model or "",
        started_at=started_at,
        finished_at=finished_at,
        cost_usd=session_cost(stdout),
    )
    if result.cost_usd is not None:
        # A session taken up again reports what it has cost since it started: only the rise is this run's.
        # A run that could not take it up reports a cost of its own, of nothing: no less was spent for that.
        kept = _kept_cost.get(resume, 0.0)
        _spent.append(max(0.0, result.cost_usd - kept))
        if config_dir:
            _kept_cost[session_id(stdout) or resume] = max(kept, result.cost_usd)
    _write_evidence(
        profile_name, result.started_at, result.stdout, result.stderr,
        {
            "profile": asdict(profile),
            "result": {key: value for key, value in asdict(result).items() if key not in {"stdout", "stderr"}},
        },
        evidence_dir,
        keep_stream=profile.confined,
    )
    return result


def run_prompt(
    prompt: str,
    *,
    task: str,
    evidence_dir: str | Path | None = None,
    **options: Any,
) -> tuple[str, str, int]:
    """Run Claude Code with no tools on a prompt that carries all it needs, keeping evidence as :func:`run_agent` does.

    For a session with no profile: writing and triaging release notes, and
    judging backports, put everything into the prompt and read the answer
    themselves. ``task`` names the session in its evidence; ``options`` go
    to :func:`run_claude_code` as they are, but for its tools: it has none.
    """
    started_at = datetime.now(timezone.utc).isoformat()
    options["allowed_tools"] = ""
    stdout, stderr, returncode = run_claude_code(prompt, **options)
    cost = session_cost(stdout)
    if cost is not None:
        _spent.append(cost)
    _write_evidence(
        task, started_at, stdout, stderr,
        {
            "profile": None,
            "result": {
                "task": task,
                "returncode": returncode,
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "cwd": str(options.get("cwd") or ""),
                "allowed_tools": "",
                "model": _resolve_claude_model(options.get("model")) or "",
                "effort": options.get("effort"),
                "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "cost_usd": cost,
            },
        },
        evidence_dir,
        keep_stream=True,
    )
    return stdout, stderr, returncode


def session_cost(stdout: str) -> float | None:
    """What the session whose event stream is ``stdout`` cost, in dollars: its result event's total.

    None when the stream has no result event with a total, as when the
    session died first: a cost that is not known is not a cost of nothing.
    """
    for line in reversed(stdout.strip().splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            cost = event.get("total_cost_usd")
            return float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    return None


# What each session run in this process cost: a fix job's sessions, summed for its outcome (``spent_usd``).
_spent: list[float] = []
# What each kept session had cost by the end of its last run, by its id.
_kept_cost: dict[str, float] = {}


def spent_usd() -> float:
    """What the sessions run so far in this process cost, in dollars, as the CLI reported it.

    A session whose cost the CLI did not report adds nothing; its evidence says so.
    """
    return round(sum(_spent), 4)


def discard_kept_sessions() -> None:
    """Remove the sessions kept with this run's evidence records."""
    directory = os.environ.get("CI_AGENT_EVIDENCE_DIR", "")
    for session in Path(directory).glob(f"*{SESSION_SUFFIX}") if directory else ():
        session.unlink(missing_ok=True)


@functools.cache
def agent_commit() -> str:
    """The commit of the agent's own checkout, which says which instructions its sessions ran with; "" unknown.

    Not ``GITHUB_SHA``: a fix made in Valkey's own CI job runs there, where
    that names Valkey's commit.
    """
    try:
        return subprocess.run(
            ["git", "-C", str(_AGENT_ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _workflow_run() -> dict[str, str]:
    """The workflow run a session belongs to, and the agent commit it ran: what finds its evidence again."""
    return {
        "repository": os.environ.get("GITHUB_REPOSITORY", ""),
        "workflow": os.environ.get("GITHUB_WORKFLOW", ""),
        "job": os.environ.get("GITHUB_JOB", ""),
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
        "agent_commit": agent_commit(),
    }


def _write_evidence(
    name: str,
    started_at: str,
    stdout: str,
    stderr: str,
    fields: dict[str, Any],
    evidence_dir: str | Path | None,
    *,
    keep_stream: bool,
) -> None:
    """Write a session's evidence record, named ``name``, and with ``keep_stream`` its event stream beside it.

    The stream is what the agent read and concluded, which is otherwise gone
    once the job's log is; the record holds only hashes of what it printed.
    It is kept only for a confined session, whose file tools read no further
    than what it was given and whose commands, where it has a shell, run as
    an account that holds none of the job's credentials
    (claude_code.gets_shell), or for one that had no tools: one that could
    run a command in the job's own account, or read any file, could have
    printed a credential, and evidence goes to a public artifact.
    """
    configured_dir = evidence_dir or os.environ.get("CI_AGENT_EVIDENCE_DIR", "")
    if not configured_dir and os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
        configured_dir = "agent-evidence"
    if not configured_dir:
        return
    target_dir = Path(configured_dir)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        evidence = {
            **fields,
            "run": _workflow_run(),
            "stdout_sha256": hashlib.sha256(stdout.encode("utf-8")).hexdigest(),
            "stderr_sha256": hashlib.sha256(stderr.encode("utf-8")).hexdigest(),
        }
        prompt_sha256 = str(fields["result"]["prompt_sha256"])
        path = target_dir / f"{started_at.replace(':', '').replace('+', 'Z')}-{name}-{prompt_sha256[:12]}.json"
        path.write_text(json.dumps(evidence, indent=2, sort_keys=True), encoding="utf-8")
        if keep_stream:
            path.with_suffix(SESSION_SUFFIX).write_text(stdout, encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write agent evidence for %s to %s: %s", name, target_dir, exc)
