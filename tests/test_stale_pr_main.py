"""Tests for the stale PR triage command line and its report."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.stale_pr import main as stale_main
from scripts.stale_pr.models import Citation, Verdict
from scripts.stale_pr.pipeline import TriageResult


def _result(number: int, state: str, action: str = "ask-author", *prs: str) -> TriageResult:
    verdict = Verdict(action=action, state=state, implemented_today="no", summary="",
                      evidence=tuple(Citation("pr", p) for p in prs), rebase_cost="trivial", confidence=0.9)
    return TriageResult(number=number, title=f"PR {number}", verdict=verdict, would_do="would comment")


def test_publishing_is_refused() -> None:
    with pytest.raises(SystemExit):
        stale_main.main(["--no-dry-run", "--pr", "1"])


@pytest.mark.parametrize("read_failed, code", [(False, 0), (True, 1)])
def test_run_fails_when_a_pr_could_not_be_read(monkeypatch, read_failed: bool, code: int) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from scripts.stale_pr.models import CandidateDecision

    decision = CandidateDecision(number=1, due=False, reason="r", read_failed=read_failed,
                                 last_activity_at=datetime(2024, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(stale_main, "Github", lambda **kw: SimpleNamespace(get_repo=lambda name: None))
    monkeypatch.setattr(stale_main, "select_candidates", lambda *a, **kw: ([], [decision]))
    assert stale_main.main(["--candidates-only", "--token", "t"]) == code


def test_answer_key_accepts_both_forms(tmp_path: Path) -> None:
    path = tmp_path / "key.json"
    path.write_text(json.dumps({"1418": "keep", "1672": {"verdict": "close", "superseded_by": [4356]}}))
    assert stale_main._load_answer_key(str(path)) == {
        1418: {"verdict": "keep"}, 1672: {"verdict": "close", "superseded_by": [4356]},
    }
    path.write_text(json.dumps({"1": "maybe"}))
    with pytest.raises(ValueError):
        stale_main._load_answer_key(str(path))


def test_report_compares_with_the_answer_key() -> None:
    results = [
        _result(1418, "still-relevant"),
        _result(618, "implemented", "ask-author", "999"),
        _result(1672, "superseded", "ask-author", "#4356"),
        _result(1689, "still-relevant", "needs-decision"),
        _result(599, "still-relevant"),
    ]
    key = {1418: {"verdict": "keep"}, 618: {"verdict": "keep"},
           1672: {"verdict": "close", "superseded_by": [4356]},
           1689: {"verdict": "close", "superseded_by": [4076]}, 599: {"verdict": "close"}}
    report = stale_main.render_report(results, key)
    assert "| #1418 | still-relevant | would comment |" in report
    assert "Kept PRs called no longer needed: #618 (implemented)" in report
    assert "Close PRs the job would ask about: 2 of 3" in report
    assert "missing the expected replacement: #1689" in report


def test_a_cited_commit_counts_as_its_pr() -> None:
    from scripts.stale_pr.models import CodeEvidence, RelatedChange

    result = _result(1672, "superseded")
    result.verdict = Verdict(action="ask-author", state="superseded", implemented_today="mostly", summary="",
                             evidence=(Citation("commit", "1cca6d619ebc"),), rebase_cost="large", confidence=0.8)
    result.evidence = {"code": CodeEvidence(
        added_files_on_base=(),
        related_changes=(RelatedChange(sha="1cca6d619ebc" + "0" * 28, subject="Throttling (#4356)",
                                       pr_number=4356, files=(), mentions_pr=False),),
    )}
    assert stale_main.cited_prs(result) == {4356}
    report = stale_main.render_report([result], {1672: {"verdict": "close", "superseded_by": [4356]}})
    assert "missing the expected replacement: none" in report


def test_payload_is_json_serialisable() -> None:
    payload = stale_main.result_payload("o/r", [_result(1, "still-relevant"), TriageResult(number=2, error="boom")])
    text = json.dumps(payload)
    assert json.loads(text)["prs"]["2"]["error"] == "boom"
    assert payload["dry_run"] is True
