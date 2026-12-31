"""Run stale PR triage for one PR, and pick which PRs to run it on.

:func:`select_candidates` lists the open PRs and applies the candidate rules.
:func:`triage` takes one PR through every step: GitHub facts, the git checks,
the AI step and validation, and returns what the job would do. Nothing here
writes to GitHub.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from scripts.common.github_client import retry_github_call
from scripts.common.proc import NETWORK_ENV, PROCESS_BASICS, filter_env, git_output, run_git
from scripts.stale_pr.analyze import AgentRunner, analysis_workspace, analyze
from scripts.stale_pr.candidates import decide, pick_candidates
from scripts.stale_pr.comment import CORE_TEAM, DECISION_LABEL, WAITING_LABEL, render_comment, waits_on_major_decision
from scripts.stale_pr.conflicts import conflict_evidence
from scripts.stale_pr.github_facts import fetch_facts
from scripts.stale_pr.landing import drop_pr_head, fetch_pr_head, landing_evidence
from scripts.stale_pr.models import CandidateDecision, CandidatePolicy, PRFacts, Verdict
from scripts.stale_pr.related import code_evidence
from scripts.stale_pr.validate import validate

logger = logging.getLogger(__name__)

FactsFetcher = Callable[[Any, int], PRFacts]


@dataclass
class TriageResult:
    """What the job found and would do for one PR."""

    number: int
    title: str = ""
    url: str = ""
    candidate_reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    verdict: Verdict | None = None
    would_do: str = ""
    comment: str = ""
    error: str = ""


def base_ref_name(branch: str) -> str:
    return f"refs/valkey-ci-agent/stale-pr/base/{branch}"


class BaseBranches:
    """Fetches each base branch once per run into a private ref, and removes them at the end."""

    def __init__(self, repo_dir: str, remote_url: str) -> None:
        self._repo_dir = repo_dir
        self._url = remote_url
        self._shas: dict[str, str] = {}

    def sha(self, branch: str) -> str:
        if branch not in self._shas:
            ref = base_ref_name(branch)
            run_git(self._repo_dir, "fetch", "--no-tags", "--quiet", self._url, f"+refs/heads/{branch}:{ref}",
                    env=filter_env(PROCESS_BASICS + NETWORK_ENV), timeout=900)
            self._shas[branch] = git_output(self._repo_dir, "rev-parse", ref).strip()
        return self._shas[branch]

    def cleanup(self) -> None:
        for branch in self._shas:
            try:
                git_output(self._repo_dir, "update-ref", "-d", base_ref_name(branch))
            except subprocess.CalledProcessError:
                pass
        self._shas.clear()


def select_candidates(
    gh_repo: Any, policy: CandidatePolicy, *, now: datetime, scan_limit: int | None = None,
    fetcher: FactsFetcher = fetch_facts,
) -> tuple[list[CandidateDecision], list[CandidateDecision]]:
    """(picked, all decisions) for the repository's open PRs, oldest first.

    A PR opened more recently than the comment threshold can never be due, so
    its timeline is not read at all. Neither is one with a skip label.
    """
    skip = {label.casefold() for label in policy.skip_labels}
    newest_possible = now - timedelta(days=policy.days_without_comments)
    decisions: list[CandidateDecision] = []
    pulls = retry_github_call(
        lambda: list(gh_repo.get_pulls(state="open", sort="created", direction="asc")),
        retries=3, description="list open PRs",
    )
    for pull in pulls:
        if scan_limit is not None and len(decisions) >= scan_limit:
            break
        if pull.created_at > newest_possible:
            break  # listed oldest first, so every later PR is newer still
        if any(label.name.casefold() in skip for label in pull.labels):
            continue
        try:
            facts = fetcher(gh_repo, pull.number)
        except Exception as exc:
            logger.exception("Reading #%d failed", pull.number)
            decisions.append(CandidateDecision(
                number=pull.number, due=False, reason=f"could not be read: {type(exc).__name__}: {exc}"[:500],
                last_activity_at=pull.created_at, read_failed=True,
            ))
            continue
        decisions.append(decide(
            facts.number, activity=facts.activity, opened_at=facts.created_at, labels=facts.labels, now=now,
            policy=policy, job_commented=facts.job_comment_url is not None,
        ))
    return pick_candidates(decisions, policy), decisions


def triage(
    gh_repo: Any, number: int, *, repo_dir: str, bases: BaseBranches, remote_url: str,
    runner: AgentRunner | None, fetcher: FactsFetcher = fetch_facts, candidate_reason: str = "",
) -> TriageResult:
    """Take PR *number* through every step. *runner* None skips the AI step."""
    result = TriageResult(number=number, candidate_reason=candidate_reason)
    try:
        facts = fetcher(gh_repo, number)
        result.title, result.url = facts.title, facts.url
        base_sha = bases.sha(facts.base_ref or "unstable")
        head_sha = fetch_pr_head(repo_dir, number, remote=remote_url)
        try:
            landing = landing_evidence(repo_dir, base_sha, head_sha)
            conflicts = conflict_evidence(repo_dir, base_sha, head_sha)
            code = code_evidence(repo_dir, landing.merge_base, head_sha, base_sha, pr_number=number)
            result.evidence = {"facts": facts, "landing": landing, "conflicts": conflicts, "code": code}
            if runner is None:
                result.would_do = "evidence only (AI step skipped)"
                return result
            with analysis_workspace(repo_dir, base_sha, head_sha, landing.merge_base, result.evidence) as ws:
                verdict = analyze(ws, runner=runner)
            checked = validate(
                verdict, repo_dir=repo_dir, base_sha=base_sha, head_sha=head_sha, facts=facts,
                pr_state=PRStates(gh_repo, facts, code.related_changes),
            )
        finally:
            drop_pr_head(repo_dir, number)
        major_decision = waits_on_major_decision(facts, checked)
        if major_decision:
            checked = replace(checked, action="needs-decision",
                              notes=(*checked.notes, "waiting on a major decision, so the core team decides"))
        result.verdict = checked
        result.comment = render_comment(facts, checked)
        if checked.action == "ask-author":
            result.would_do = f"would comment, add '{WAITING_LABEL}' and close if no reply"
        elif major_decision:
            result.would_do = f"would ask @{CORE_TEAM} to decide"
        else:
            result.would_do = f"would add '{DECISION_LABEL}' for a maintainer to decide"
    except Exception as exc:
        logger.exception("Triage of #%d failed", number)
        result.error = f"{type(exc).__name__}: {exc}"[:500]
        result.would_do = "nothing (error)"
    return result


class PRStates:
    """Looks up whether a PR is merged, open or closed, from what is known first, then GitHub."""

    def __init__(self, gh_repo: Any, facts: PRFacts, related: Iterable[Any]) -> None:
        self._gh_repo = gh_repo
        self._known: dict[int, str | None] = {}
        for ref in facts.cross_references:
            if ref.is_pr:
                self._known[ref.number] = "merged" if ref.merged else ref.state
        for change in related:
            if change.pr_number is not None:
                self._known.setdefault(change.pr_number, "merged")

    def __call__(self, number: int) -> str | None:
        if number not in self._known:
            self._known[number] = self._lookup(number)
        return self._known[number]

    def _lookup(self, number: int) -> str | None:
        try:
            pull = retry_github_call(lambda: self._gh_repo.get_pull(number), retries=3, description=f"get PR {number}")
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return None
            raise
        if getattr(pull, "merged", False):
            return "merged"
        return str(pull.state)
