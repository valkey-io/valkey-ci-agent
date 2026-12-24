"""Review old, inactive pull requests and report what the job would do about each one.

This version is a dry run only: it reads GitHub and git, asks Claude, and
prints the result and the comment it would post. It never writes to GitHub,
so a read-only token is enough.

Examples::

    # One PR, using an existing clone instead of cloning again
    python -m scripts.stale_pr.main --pr 1418 --repo-dir ~/valkey

    # The PRs the weekly run would pick, facts and git checks only
    python -m scripts.stale_pr.main --repo-dir ~/valkey --skip-ai

    # Compare the results with a hand-reviewed answer key
    python -m scripts.stale_pr.main --repo-dir ~/valkey --eval answers.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from github import Auth, Github

from scripts.ai.runtime import run_agent
from scripts.common.job_summary import emit_job_summary
from scripts.common.logging_utils import configure_logging
from scripts.common.proc import NETWORK_ENV, PROCESS_BASICS, filter_env, run_git
from scripts.stale_pr.analyze import to_jsonable
from scripts.stale_pr.models import NO_LONGER_NEEDED_STATES, CandidatePolicy
from scripts.stale_pr.pipeline import BaseBranches, TriageResult, select_candidates, triage

logger = logging.getLogger(__name__)

RESULT_VERSION = 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    configure_logging(verbose=args.verbose)
    if not args.dry_run:
        _parser().error("only dry runs are supported: this version never writes to GitHub")

    token = args.token or os.environ.get("GITHUB_TOKEN", "")
    if not token:
        logger.warning("No GITHUB_TOKEN: using anonymous access, limited to 60 API requests an hour")
    gh = Github(auth=Auth.Token(token)) if token else Github()
    gh_repo = gh.get_repo(args.repo)
    remote_url = f"https://github.com/{args.repo}.git"
    policy = CandidatePolicy(max_per_run=args.max)
    answer_key = _load_answer_key(args.eval) if args.eval else None

    numbers: list[tuple[int, str]]
    unread = 0
    if args.pr:
        numbers = [(n, "requested") for n in args.pr]
    elif answer_key is not None:
        numbers = [(n, "in the answer key") for n in sorted(answer_key)]
    else:
        picked, decisions = select_candidates(gh_repo, policy, now=datetime.now(timezone.utc), scan_limit=args.scan_limit)
        logger.info("Scanned %d PRs, %d are due; reviewing %d", len(decisions), sum(d.due for d in decisions), len(picked))
        unread = sum(d.read_failed for d in decisions)
        if unread:
            logger.error("%d of %d PRs could not be read", unread, len(decisions))
        numbers = [(d.number, d.reason) for d in picked]
        if args.candidates_only:
            for d in decisions:
                print(f"#{d.number}: {'DUE' if d.due else 'skip'} - {d.reason}")
            return 1 if unread else 0

    with tempfile.TemporaryDirectory(prefix="stale-pr-clone-") as tmp:
        repo_dir = str(Path(args.repo_dir).expanduser()) if args.repo_dir else _clone(remote_url, Path(tmp) / "repo")
        bases = BaseBranches(repo_dir, remote_url)
        runner = None if args.skip_ai else run_agent
        results: list[TriageResult] = []
        try:
            for number, reason in numbers:
                logger.info("Reviewing #%d (%s)", number, reason)
                result = triage(gh_repo, number, repo_dir=repo_dir, bases=bases, remote_url=remote_url,
                                runner=runner, candidate_reason=reason)
                results.append(result)
                _print_result(result)
        finally:
            bases.cleanup()

    report = render_report(results, answer_key)
    print(report)
    emit_job_summary(report)
    if args.output:
        Path(args.output).write_text(json.dumps(result_payload(args.repo, results), indent=2) + "\n", encoding="utf-8")
        logger.info("Wrote %s", args.output)
    return 1 if unread or any(r.error for r in results) else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default="valkey-io/valkey", help="owner/name of the repository")
    parser.add_argument("--pr", type=int, action="append", help="review this PR; repeat for more")
    parser.add_argument("--repo-dir", help="an existing clone to use instead of cloning; only private refs are added")
    parser.add_argument("--token", help="GitHub token (default: GITHUB_TOKEN); read-only is enough")
    parser.add_argument("--max", type=int, default=CandidatePolicy().max_per_run, help="PRs to review per run")
    parser.add_argument("--scan-limit", type=int, help="stop after reading this many PRs' timelines")
    parser.add_argument("--candidates-only", action="store_true", help="only list which PRs are due, and why")
    parser.add_argument("--skip-ai", action="store_true", help="collect facts and git evidence only")
    parser.add_argument("--eval", help="JSON answer key to compare against: {\"1418\": \"keep\", ...}")
    parser.add_argument("--output", help="write every result as JSON to this file")
    parser.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=True,
                        help="report only (the default, and the only mode supported)")
    parser.add_argument("--verbose", action="store_true")
    return parser


def _clone(url: str, dest: Path) -> str:
    logger.info("Cloning %s", url)
    run_git(None, "clone", "--quiet", "--no-tags", "--single-branch", "--branch", "unstable", url, str(dest),
            env=filter_env(PROCESS_BASICS + NETWORK_ENV), timeout=1800)
    return str(dest)


def _load_answer_key(path: str) -> dict[int, dict[str, Any]]:
    """``{"1418": "keep"}`` or ``{"1418": {"verdict": "keep", "superseded_by": [4356]}}``, keyed by PR."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    key: dict[int, dict[str, Any]] = {}
    for number, entry in raw.items():
        entry = {"verdict": entry} if isinstance(entry, str) else dict(entry)
        if entry.get("verdict") not in {"keep", "close"}:
            raise ValueError(f"answer key entry for #{number} needs verdict keep or close")
        key[int(number)] = entry
    return key


def _print_result(result: TriageResult) -> None:
    print(f"\n=== #{result.number} {result.title}")
    if result.error:
        print(f"error: {result.error}")
        return
    landing = result.evidence.get("landing")
    conflicts = result.evidence.get("conflicts")
    if landing is not None:
        print(f"on main: same change {len(landing.same_change_commits)}, fully present {landing.fully_present}, "
              f"hunks {landing.hunks_present}/{landing.hunks_total}")
    if conflicts is not None:
        print("conflicts: none" if conflicts.clean else
              "conflicts: " + ", ".join(f"{f.path} ({f.lines if f.lines is not None else '?'} lines)" for f in conflicts.files))
    if result.verdict is not None:
        v = result.verdict
        print(f"finding: {v.state} (implemented today: {v.implemented_today}, confidence {v.confidence:.2f})")
        for note in v.notes:
            print(f"note: {note}")
    print(f"action: {result.would_do}")
    if result.comment:
        print("--- comment it would post ---")
        print(result.comment.rstrip())


def render_report(results: list[TriageResult], answer_key: dict[int, dict[str, Any]] | None = None) -> str:
    """A Markdown table of every PR, and, with an answer key, how the results compare."""
    lines = ["## Stale PR triage (dry run)", "", "| PR | Finding | Action | Notes |", "|---|---|---|---|"]
    for r in results:
        finding = r.verdict.state if r.verdict else ("error" if r.error else "-")
        notes = r.error or ("; ".join(r.verdict.notes) if r.verdict else "")
        lines.append(f"| #{r.number} | {finding} | {r.would_do} | {notes.replace('|', '/')} |")
    if answer_key:
        lines += ["", *_compare(results, answer_key)]
    return "\n".join(lines) + "\n"


def _compare(results: list[TriageResult], answer_key: dict[int, dict[str, Any]]) -> list[str]:
    """The checks from the design: no kept PR called no longer needed, and how many closes agree."""
    wrong_keeps, closes, agreed, missed_superseders = [], 0, 0, []
    for r in results:
        expected = answer_key.get(r.number)
        if expected is None or r.verdict is None:
            continue
        claimed = r.verdict.state in NO_LONGER_NEEDED_STATES
        if expected["verdict"] == "keep" and claimed:
            wrong_keeps.append(f"#{r.number} ({r.verdict.state})")
        if expected["verdict"] == "close":
            closes += 1
            agreed += r.verdict.action == "ask-author"
            superseders = set(expected.get("superseded_by") or ())
            if superseders and not superseders & cited_prs(r):
                missed_superseders.append(f"#{r.number}")
    return [
        "### Compared with the answer key",
        f"- Kept PRs called no longer needed: {', '.join(wrong_keeps) or 'none'}",
        f"- Close PRs the job would ask about: {agreed} of {closes}",
        f"- Close PRs missing the expected replacement: {', '.join(missed_superseders) or 'none'}",
    ]


def cited_prs(result: TriageResult) -> set[int]:
    """PR numbers the verdict cites, directly or through a commit the related changes tie to a PR."""
    if result.verdict is None:
        return set()
    code = result.evidence.get("code")
    by_sha = {change.sha: change.pr_number for change in getattr(code, "related_changes", ()) if change.pr_number}
    numbers: set[int] = set()
    for citation in result.verdict.evidence:
        if citation.kind == "pr":
            tail = citation.ref.lstrip("#").rstrip("/").rsplit("/", 1)[-1]
            if tail.isdigit():
                numbers.add(int(tail))
        elif citation.kind == "commit":
            numbers.update(pr for sha, pr in by_sha.items() if sha.startswith(citation.ref.lower()))
    return numbers


def result_payload(repo: str, results: list[TriageResult]) -> dict[str, Any]:
    """Every result as JSON: the audit record of the run."""
    return {
        "version": RESULT_VERSION,
        "repo": repo,
        "run_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": True,
        "prs": {
            str(r.number): {
                "title": r.title, "url": r.url, "candidate_reason": r.candidate_reason, "error": r.error,
                "would_do": r.would_do, "verdict": to_jsonable(r.verdict), "comment": r.comment,
                "evidence": to_jsonable({k: v for k, v in r.evidence.items() if k != "facts"}),
            }
            for r in results
        },
    }


if __name__ == "__main__":
    raise SystemExit(main())
