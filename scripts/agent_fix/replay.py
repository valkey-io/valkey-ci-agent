"""Replay past failures through the fix agent's first attempt, and check what it hands back.

A change to the agent's prompts, its guide or the checks on its patch is a
guess until it is tried on failures whose answer is known. Each case in
``replay_cases.json`` is one: a failed job, the commit its fix was written
on, and what a committer's review of the bot's own pull request says the fix
has to be (a change to the server, an existing helper, no change at all).

``logs`` downloads the cases' job logs, the only step that needs a GitHub
token. ``run`` then gives the agent each failure as a fix job does, on a
clone at the case's commit with the log, the prompt and the guide, lets code
check what it hands back (:func:`scripts.agent_fix.engine.agent_round`), and
holds the result to the case. A case can also name an executable check to
run against the candidate. Nothing is published.
"""

from __future__ import annotations

import argparse
import logging
import os
import shlex
from dataclasses import dataclass, replace
from pathlib import Path

from github import Auth, Github

from scripts.agent_fix.agent import run_fix_agent
from scripts.agent_fix.engine import (
    _MIN_HASH_CHARS,
    MAX_REWORDINGS,
    AgentFunc,
    RoundOutcome,
    _changed_since_head,
    _establish,
    _in_tree,
    agent_round,
    changed_text,
    checkout,
    failed_tests,
    locate_unit_tests,
    named_blocks,
    run_test_command,
    upstream_task,
)
from scripts.agent_fix.models import FailedTest, Failure, FixPolicy, FixTarget, FixTask, TargetKind
from scripts.agent_fix.prior_fixes import function_changes, paths_in_log, render_function_changes
from scripts.agent_fix.replay_checks import BUILDS
from scripts.agent_fix.state import load, save
from scripts.common.isolation import isolated_user
from scripts.common.logging_utils import configure_logging
from scripts.common.proc import run_git
from scripts.common.valkey_ci import Source
from scripts.common.workflow_artifacts import ArtifactClient

logger = logging.getLogger(__name__)

CASES_FILE = Path(__file__).with_name("replay_cases.json")

# Time for the author session, excluding any subsequent executable check.
_SESSION_S = 40 * 60


@dataclass(frozen=True)
class Expect:
    """What a committer's review says the fix has to be."""

    action: str = "patch"
    # Path prefixes the patch has to change, and ones it may not.
    touches: tuple[str, ...] = ()
    leaves: tuple[str, ...] = ()
    # Text the lines it adds have to hold, and text they may not.
    adds: tuple[str, ...] = ()
    lacks: tuple[str, ...] = ()
    # Tests whose own blocks it has to change, in their code and not a comment, each to hold what ``adds``
    # names: a helper's name anywhere in it does not say where it went.
    changes_tests: tuple[FailedTest, ...] = ()
    # Text none of the files it changes may hold once it is applied: every copy of what is to go.
    drops: tuple[str, ...] = ()
    # For a refusal: the commit it has to give as why the default branch does not fail.
    unaffected_since: str = ""
    # Optional factory-owned check to run against the built patch.
    check: str = ""


@dataclass(frozen=True)
class Case:
    """One past failure, and the fix its review asked for."""

    name: str
    why: str
    repo: str
    # The commit the fix is written on, and the failed job whose log is the evidence.
    sha: str
    run_id: int
    job_id: int
    job_name: str
    # The branch that failed. A release branch's failure is fixed on ``onto``,
    # the default branch, with ``release_fix`` as its evidence.
    branch: str
    expect: Expect
    onto: str = ""
    release_fix: str = ""
    # The tests the release branch's fix was run with, for a log that names none.
    tests: tuple[FailedTest, ...] = ()
    # Not met yet by any instructions: reported, and no reason for the run to fail.
    open: bool = False


@dataclass(frozen=True)
class Cases:
    cases: tuple[Case, ...]


@dataclass(frozen=True)
class Replayed:
    """How one case went: ``met``, ``not met``, ``expired`` (its log is gone) or ``failed`` (no session finished)."""

    name: str
    result: str
    short: tuple[str, ...] = ()
    title: str = ""
    changed_paths: tuple[str, ...] = ()
    patch: str = ""
    open: bool = False
    evidence: str = ""


def task_for(case: Case) -> FixTask:
    """The fix task a fix job would be given for ``case``."""
    failure = Failure(
        repo_full_name=case.repo, run_id=case.run_id, head_sha=case.sha, job_id=case.job_id,
        job_name=case.job_name, base_branch=case.branch, source=Source.DAILY, workflow="daily",
    )
    target = FixTarget(
        kind=TargetKind.DRAFT_PR, repo_full_name=case.repo, base_repo_full_name=case.repo,
        branch=f"{case.branch}-fix", expected_sha=case.sha,
    )
    if not case.onto:
        return FixTask(failure=failure, target=target, policy=FixPolicy.GENERAL)
    release = FixTask(
        failure=failure, target=replace(target, kind=TargetKind.UPDATE_PR, upstream_branch=case.onto),
        policy=FixPolicy.BACKPORT,
    )
    return upstream_task(release, case.sha)


def judge(expect: Expect, outcome: RoundOutcome, repo_dir: str = "") -> tuple[str, ...]:
    """Where what the agent handed back falls short of ``expect``; empty when it meets it.

    ``repo_dir`` is the checkout with the patch on, which says which test each changed line is in and what the
    changed files hold.
    """
    candidate = outcome.candidate
    if outcome.feedback:
        return (f"Code sent it back: {outcome.feedback.splitlines()[0]}",)
    if candidate.action.value != expect.action:
        return (f"It chose `{candidate.action.value}`, not `{expect.action}`.",)
    paths, added = candidate.changed_paths, "\n".join(changed_text(candidate.patch, "+"))
    # By their code: a test the patch gave only a comment is not changed.
    code = [
        test for test in expect.changes_tests
        if repo_dir and outcome.applied and _in_tree(repo_dir, test) and _changed_since_head(repo_dir, test)
    ]
    named = candidate.unaffected_since
    return (
        *(f"It does not change `{prefix}`." for prefix in expect.touches if not any(p.startswith(prefix) for p in paths)),
        *(f"It changes `{path}`." for prefix in expect.leaves for path in paths if path.startswith(prefix)),
        *(f"It does not add `{text}`." for text in expect.adds if text not in added),
        *(f"It adds `{text}`." for text in expect.lacks if text in added),
        *(f"It does not change the code of the test `{test.name}` in `{test.file}`." for test in expect.changes_tests
          if test not in code),
        *(f"The test `{test.name}` in `{test.file}` does not hold `{text}`." for test in expect.changes_tests
          if test in code for text in expect.adds if text not in _block(repo_dir, test)),
        *(f"`{path}` still holds `{text}`." for path in paths for text in expect.drops if text in _read(repo_dir, path)),
        *((f"It does not give `{expect.unaffected_since[:12]}` as why the default branch does not fail.",)
          if expect.unaffected_since and not (len(named) >= _MIN_HASH_CHARS and expect.unaffected_since.startswith(named))
          else ()),
    )


def _read(repo_dir: str, path: str) -> str:
    """``path`` as the patched checkout has it; "" when it has none."""
    try:
        return Path(repo_dir, path).read_text(encoding="utf-8", errors="replace") if repo_dir else ""
    except OSError:
        return ""


def _block(repo_dir: str, test: FailedTest) -> str:
    """``test``'s own blocks as the patched checkout has them."""
    source = _read(repo_dir, test.file).splitlines()
    return "\n".join("\n".join(source[start - 1:end]) for start, end in named_blocks(source, test.name))


def _check_patch(repo_dir: str, check: str) -> tuple[str, str]:
    """Run the patch and the factory-owned check in the fix job's loopback-only environment."""
    # This is replay's disposable clone. Ignored files left by the author are not part of the returned patch.
    run_git(repo_dir, "clean", "-fdXq")
    build = run_test_command(repo_dir, BUILDS[check], 1200, offline=True)
    if not build.passed:
        return "failed", f"Could not build the candidate for `{check}`.\n{build.output}"
    script = Path(__file__).resolve().parent / "replay_checks" / f"{check}.py"
    run = run_test_command(repo_dir, f"python3 -I {shlex.quote(str(script))} .", 300, offline=True)
    if run.passed:
        return "met", run.output.strip()
    return ("not met" if run.returncode == 1 else "failed"), run.output.strip()


def replay(case: Case, job_log: str, agent_func: AgentFunc = run_fix_agent) -> Replayed:
    """``case``, given to the agent with ``job_log`` for one round, and held to what its review asked for."""
    if not job_log:
        return Replayed(case.name, "expired", open=case.open)
    check = case.expect.check
    if check:
        if check not in BUILDS:
            return Replayed(case.name, "failed", (f"Unknown replay check `{check}`.",), open=case.open)
        if not isolated_user():
            return Replayed(case.name, "failed", ("The executable replay needs the fix job's isolated account.",), open=case.open)
    task = task_for(case)
    try:
        with checkout(task) as (repo_dir, head):
            tests = locate_unit_tests(repo_dir, failed_tests(task, job_log)) or case.tests
            context, _plan = _establish(
                task, repo_dir, tests, paths_in_log(repo_dir, job_log), runs_tests=True, job_log=job_log,
            )
            # What a fix job finds in the history of the functions the release branch's diagnosis names.
            diagnosis = case.release_fix.split("```diff", 1)[0]
            changes = function_changes(repo_dir, (f"origin/{case.branch}",), diagnosis) if case.onto else ()
            shown = replace(context, release_fix=case.release_fix, function_changes=render_function_changes(changes))
            outcome = agent_round(task, repo_dir, head, job_log, shown, "", attempt=1, timeout=_SESSION_S, agent_func=agent_func)
            # As in a fix job: what goes back only for how it is written is written again, and no round is spent.
            for again in range(MAX_REWORDINGS):
                if not outcome.reworded:
                    break
                outcome = agent_round(
                    task, repo_dir, head, job_log, shown, outcome.feedback,
                    attempt=again + 2, timeout=_SESSION_S, agent_func=agent_func,
                )
            # While the patched files are still there to say which test each changed line is in.
            short = judge(case.expect, outcome, repo_dir)
            result, evidence = ("not met" if short else "met"), ""
            if not short and check:
                result, evidence = _check_patch(repo_dir, check)
                if result != "met":
                    reason = "failed" if result == "not met" else "did not complete"
                    short = (f"Check `{check}` {reason}.",)
    except Exception as exc:  # noqa: BLE001 - a clone or a session that fails says nothing of the case
        logger.exception("Case %s did not finish", case.name)
        return Replayed(case.name, "failed", (str(exc),), open=case.open)
    candidate = outcome.candidate
    return Replayed(
        case.name, result, short, candidate.title, candidate.changed_paths,
        outcome.applied or candidate.patch, case.open, evidence,
    )


def summary(cases: tuple[Case, ...], results: list[Replayed]) -> str:
    """The run's results as a table, for the workflow's summary."""
    why = {case.name: case.why for case in cases}
    lines = [
        "## Replayed failures", "",
        "First author attempts. An open case is one no instructions have met yet.", "",
        "| Case | Result | Where it falls short | What its review asked for |", "|---|---|---|---|",
    ]
    for result in results:
        outcome = f"{result.result} (open)" if result.open and result.result != "met" else result.result
        lines.append(f"| {result.name} | {outcome} | {' '.join(result.short)} | {why[result.name]} |")
    return "\n".join(lines) + "\n"


def _chosen(names: list[str]) -> tuple[Case, ...]:
    cases = load(CASES_FILE, Cases).cases
    unknown = sorted(set(names) - {case.name for case in cases})
    if unknown:
        raise SystemExit(f"no such case: {', '.join(unknown)}")
    return tuple(case for case in cases if not names or case.name in names)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("logs", "run"))
    parser.add_argument("--logs", type=Path, required=True, help="the directory the cases' job logs are kept in")
    parser.add_argument("--out", type=Path, help="for run: where to write the results, as JSON")
    parser.add_argument("--case", action="append", default=[], help="a case to replay, by name; all of them when omitted")
    args = parser.parse_args(argv)
    configure_logging()
    cases = _chosen(args.case)
    if args.step == "logs":
        token = os.environ["TARGET_TOKEN"]
        client = ArtifactClient(Github(auth=Auth.Token(token)), token=token)
        args.logs.mkdir(parents=True, exist_ok=True)
        for case in cases:
            (args.logs / f"{case.name}.log").write_text(client.download_job_log(case.repo, case.job_id), encoding="utf-8")
        return 0
    if args.out is None:
        parser.error("run needs --out")
    results = []
    for case in cases:
        log = args.logs / f"{case.name}.log"
        results.append(replay(case, log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""))
        logger.info("Case %s: %s %s", case.name, results[-1].result, " ".join(results[-1].short))
        save(args.out, tuple(results))
    table = summary(cases, results)
    print(table)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as out:
            out.write(table)
    # A case with no log was not tried: the run is incomplete, whatever the others showed.
    turned = [
        result.name for result in results
        if result.result in ("failed", "expired") or (result.result == "not met" and not result.open)
    ]
    return 1 if turned else 0


if __name__ == "__main__":
    raise SystemExit(main())
