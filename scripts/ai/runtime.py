"""Central capability profiles for tool-using AI subprocesses."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from scripts.ai.claude_code import (
    DEFAULT_CLAUDE_ENV_ALLOWLIST,
    _resolve_claude_model,
    model_id,
    run_claude_code,
)
from scripts.common.isolation import isolated_user

logger = logging.getLogger(__name__)

# What a kept session's file is named after its evidence record (AgentProfile.keeps_session).
SESSION_SUFFIX = ".stream.jsonl"

AgentProfileName = Literal[
    "conflict_resolve_edit_only",
    "test_adaptation_edit_only",
    "validation_repair_edit_only",
    "fuzzer_analysis_readonly",
    "agent_fix_edit",
    "agent_fix_suggest",
    "agent_fix_review",
    "release_notes_review_edit_only",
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
    # Keep the session (the CLI's event stream) with the evidence, not only
    # its hash: for sessions over public code and logs, where what the agent
    # read and concluded is otherwise gone once the job's log is.
    keeps_session: bool = False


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
    # What the session cost, in dollars, as the CLI's result event reports it (``session_cost``); 0 when it did not.
    cost_usd: float = 0.0
    # The model that ran the session, where ``model`` is the alias it was asked for (``claude_code.model_id``).
    model_id: str = ""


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
    "agent_fix_edit": AgentProfile(
        name="agent_fix_edit",
        allowed_tools="Read,Edit,MultiEdit,Write,Grep",
        timeout=None,
        effort=_AGENT_FIX_EFFORT,
        max_turns=None,
        writes_allowed=True,
        output_schema="candidate-json",
        disallowed_tools="Bash,Glob",
        confined=True,
        isolated=True,
        keeps_session=True,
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
        keeps_session=True,
    ),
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
        keeps_session=True,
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
}


def get_agent_profile(name: AgentProfileName) -> AgentProfile:
    return AGENT_PROFILES[name]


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
) -> AgentRunResult:
    """Run Claude Code under a named capability profile.

    The profile controls tool permissions, timeout, effort, and audit labels.
    ``extra_dirs`` are directories besides ``cwd`` a confined profile may read.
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
        model_id=model_id(stdout, resolved_model),
    )
    _spent.append(result.cost_usd)
    _write_evidence(result, profile, evidence_dir)
    return result


def session_cost(stdout: str) -> float:
    """What the session whose event stream is ``stdout`` cost, in dollars: its result event's total, or 0."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            cost = event.get("total_cost_usd")
            return float(cost) if isinstance(cost, (int, float)) else 0.0
    return 0.0


# What each session run in this process cost: a fix job's sessions, summed for its outcome (``spent_usd``).
_spent: list[float] = []


def spent_usd() -> float:
    """What the sessions run so far in this process cost, in dollars, as the CLI reported it."""
    return round(sum(_spent), 4)


def discard_kept_sessions() -> None:
    """Remove the sessions kept with this run's evidence records (``AgentProfile.keeps_session``)."""
    directory = os.environ.get("CI_AGENT_EVIDENCE_DIR", "")
    for session in Path(directory).glob(f"*{SESSION_SUFFIX}") if directory else ():
        session.unlink(missing_ok=True)


def _write_evidence(
    result: AgentRunResult,
    profile: AgentProfile,
    evidence_dir: str | Path | None,
) -> None:
    configured_dir = evidence_dir or os.environ.get("CI_AGENT_EVIDENCE_DIR", "")
    if not configured_dir and os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
        configured_dir = "agent-evidence"
    if not configured_dir:
        return
    target_dir = Path(configured_dir)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        evidence = {
            "profile": asdict(profile),
            "result": {key: value for key, value in asdict(result).items() if key not in {"stdout", "stderr"}},
            "stdout_sha256": hashlib.sha256(result.stdout.encode("utf-8")).hexdigest(),
            "stderr_sha256": hashlib.sha256(result.stderr.encode("utf-8")).hexdigest(),
        }
        path = target_dir / (
            f"{result.started_at.replace(':', '').replace('+', 'Z')}-{result.profile}-{result.prompt_sha256[:12]}.json"
        )
        path.write_text(json.dumps(evidence, indent=2, sort_keys=True), encoding="utf-8")
        if profile.keeps_session:
            path.with_suffix(SESSION_SUFFIX).write_text(result.stdout, encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "Could not write agent evidence for profile %s to %s: %s",
            result.profile, target_dir, exc,
        )
