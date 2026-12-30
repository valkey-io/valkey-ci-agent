"""Tests for checking the AI's citations before a verdict is used."""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.stale_pr.models import Citation, Comment, PRActivity, PRFacts, Verdict
from scripts.stale_pr.validate import validate

URL = "https://github.com/valkey-io/valkey/pull/42"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, str]:
    _git(tmp_path, "init", "-q", "-b", "unstable")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "user.email", "t@example.com")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.c").write_text("one\ntwo\nthree\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    landed = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    (tmp_path / "src/new.c").write_text("new\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "pr")
    head = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-q", "unstable")
    return {"dir": str(tmp_path), "base": landed, "head": head}


def _comment(url: str, author: str, association: str, day: int) -> Comment:
    return Comment(url=url, author=author, association=association,
                   created_at=datetime(2025, 1, day, tzinfo=timezone.utc), kind="comment", body="")


def _facts(comments: tuple[Comment, ...] = ()) -> PRFacts:
    return PRFacts(
        number=42, url=URL, title="t", body="", author="contributor", draft=False, labels=(),
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc), base_ref="unstable", head_sha="",
        activity=PRActivity(None, None, None), maintainers=("maintainer",), comments=comments,
        changes_requested_by=(), linked_issues=(), cross_references=(), job_comment_url=None,
    )


def _verdict(state: str, *evidence: Citation, confidence: float = 0.9, implemented: str = "yes") -> Verdict:
    return Verdict(action="ask-author", state=state, implemented_today=implemented, summary="s",
                   evidence=evidence, rebase_cost="trivial", confidence=confidence)


STATES = {4356: "merged", 7: "open", 8: "closed"}


def _validate(repo, verdict: Verdict, facts: PRFacts | None = None) -> Verdict:
    return validate(verdict, repo_dir=repo["dir"], base_sha=repo["base"], head_sha=repo["head"],
                    facts=facts or _facts(), pr_state=STATES.get)


def test_superseded_with_good_citations_stands(repo) -> None:
    verdict = _validate(repo, _verdict(
        "superseded", Citation("pr", "#4356"), Citation("code", "src/a.c:3"), Citation("commit", repo["base"]),
    ))
    assert verdict.state == "superseded"
    assert len(verdict.evidence) == 3
    assert verdict.notes == ()


def test_made_up_citations_are_dropped_and_the_claim_withdrawn(repo) -> None:
    verdict = _validate(repo, _verdict(
        "superseded", Citation("pr", "9999"), Citation("code", "src/a.c:40"), Citation("commit", "f" * 40),
    ))
    assert verdict.state == "still-relevant"
    assert verdict.evidence == ()
    assert verdict.summary == ""
    assert len([n for n in verdict.notes if n.startswith("citation did not check out")]) == 3
    assert "withdrawn" in verdict.notes[-1]


def test_superseded_needs_a_merged_replacement(repo) -> None:
    verdict = _validate(repo, _verdict("superseded", Citation("pr", "7"), Citation("code", "src/a.c:1")))
    assert verdict.state == "still-relevant"


def test_implemented_needs_a_code_location(repo) -> None:
    verdict = _validate(repo, _verdict("implemented", Citation("pr", "4356"), implemented="mostly"))
    assert verdict.state == "still-relevant"
    assert "no code location" in verdict.notes[-1]


def test_commit_must_be_on_the_base_branch(repo) -> None:
    verdict = _validate(repo, _verdict("still-relevant", Citation("commit", repo["head"]), implemented="no"))
    assert verdict.evidence == ()


def test_duplicate_needs_an_open_pr(repo) -> None:
    assert _validate(repo, _verdict("duplicate", Citation("pr", "7"))).state == "duplicate"
    assert _validate(repo, _verdict("duplicate", Citation("pr", "8"), implemented="no")).state == "still-relevant"


def test_the_pr_itself_is_not_a_citation(repo) -> None:
    assert _validate(repo, _verdict("duplicate", Citation("pr", URL), implemented="no")).state == "still-relevant"


def test_a_pr_from_another_repository_is_not_a_citation(repo) -> None:
    here = _validate(repo, _verdict("duplicate", Citation("pr", "https://github.com/valkey-io/valkey/pull/7")))
    assert here.state == "duplicate"
    other = _validate(repo, _verdict("duplicate", Citation("pr", "https://github.com/redis/redis/pull/7"),
                                     implemented="no"))
    assert other.state == "still-relevant"
    assert other.notes[0] == "citation did not check out: pr https://github.com/redis/redis/pull/7"


def test_pr_code_is_checked_against_the_pr(repo) -> None:
    verdict = _validate(repo, _verdict(
        "partly-implemented", Citation("pr-code", "src/new.c:1"), Citation("code", "src/new.c"), implemented="partly",
    ))
    assert verdict.evidence == (Citation("pr-code", "src/new.c:1"),)


def test_workspace_folder_prefixes_are_accepted(repo) -> None:
    # Claude sees the base branch as main/ and the PR as pr/, and may cite paths that way.
    verdict = _validate(repo, _verdict(
        "partly-implemented",
        Citation("code", "main/src/a.c:3"), Citation("code", "./main/src/a.c:1"),
        Citation("pr-code", "pr/src/new.c:1"), Citation("code", "pr/src/new.c:1"),
        implemented="partly",
    ))
    assert [c.ref for c in verdict.evidence] == ["main/src/a.c:3", "./main/src/a.c:1", "pr/src/new.c:1"]


def test_not_needed_needs_the_latest_comment_from_a_maintainer(repo) -> None:
    rejection = _comment("u/1", "maintainer", "MEMBER", 2)
    facts = _facts((_comment("u/0", "contributor", "CONTRIBUTOR", 1), rejection))
    assert _validate(repo, _verdict("not-needed", Citation("comment", "u/1")), facts).state == "not-needed"

    answered = _facts((rejection, _comment("u/3", "contributor", "CONTRIBUTOR", 3)))
    verdict = _validate(repo, _verdict("not-needed", Citation("comment", "u/1"), implemented="no"), answered)
    assert verdict.state == "still-relevant"
    assert "latest word" in verdict.notes[-1]

    outsider = _facts((_comment("u/4", "passer-by", "NONE", 4),))
    assert _validate(repo, _verdict("not-needed", Citation("comment", "u/4"), implemented="no"), outsider).state == "still-relevant"


def test_comment_from_elsewhere_is_dropped(repo) -> None:
    verdict = _validate(repo, _verdict("still-relevant", Citation("comment", "https://evil/x"), implemented="no"))
    assert verdict.evidence == ()


def test_low_confidence_goes_to_a_maintainer(repo) -> None:
    verdict = _validate(repo, _verdict("still-relevant", confidence=0.4, implemented="no"))
    assert verdict.action == "needs-decision"
    assert "below" in verdict.notes[-1]
