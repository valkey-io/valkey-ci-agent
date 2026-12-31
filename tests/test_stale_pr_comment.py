"""Tests for the comment the stale PR job would post."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from scripts.stale_pr.comment import render_comment
from scripts.stale_pr.github_facts import COMMENT_MARKER
from scripts.stale_pr.models import Citation, PRActivity, PRFacts, Verdict


def _facts() -> PRFacts:
    return PRFacts(
        number=42, url="u", title="t", body="", author="contributor", draft=False, labels=(),
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc), base_ref="unstable", head_sha="",
        activity=PRActivity(None, None, None), maintainers=(), comments=(), changes_requested_by=(),
        linked_issues=(), cross_references=(), job_comment_url=None,
    )


def _verdict(**changes) -> Verdict:
    base = dict(action="ask-author", state="superseded", implemented_today="mostly",
                summary="Throttling landed in #4356.",
                evidence=(Citation("pr", "4356", "the replacement"), Citation("code", "src/a.c:3")),
                rebase_cost="large", confidence=0.9)
    return Verdict(**{**base, **changes})


def test_ask_author_comment() -> None:
    text = render_comment(_facts(), _verdict())
    assert text.startswith(COMMENT_MARKER)
    assert "@contributor" in text
    assert "later work has replaced at least part of this change" in text
    assert "- pull request #4356: the replacement" in text
    assert "- `src/a.c:3` on the main branch" in text
    assert "30 days" in text


def test_claudes_text_mentions_and_links_nobody() -> None:
    verdict = _verdict(summary="@maintainer said no, see https://example.com.",
                       evidence=(Citation("pr", "4356", "@other agreed"),))
    text = render_comment(_facts(), verdict)
    assert "@contributor" in text
    assert "@maintainer" not in text and "@other" not in text
    assert "https://example.com" not in text


def test_still_relevant_only_asks() -> None:
    text = render_comment(_facts(), _verdict(state="still-relevant", summary="", evidence=()))
    assert "What this is based on" not in text
    assert "Do you still plan to work on it?" in text


def test_needs_decision_note_gives_the_reason_and_citations_not_validation_notes() -> None:
    text = render_comment(_facts(), _verdict(action="needs-decision", notes=("confidence 0.40 is below 0.6",)))
    assert "needs a maintainer to decide" in text
    assert "could not decide on its own" in text
    assert "confidence 0.40" not in text
    assert "- pull request #4356" in text
    assert "will be closed" not in text


def test_pr_waiting_on_a_major_decision_asks_the_core_team() -> None:
    facts = replace(_facts(), labels=("Major-Decision-Pending",))
    text = render_comment(facts, _verdict(action="needs-decision", state="still-relevant"))
    assert "still waiting on a major decision" in text
    assert text.rstrip().endswith("@valkey-io/core-team, could you decide whether it should go ahead?")
    assert "@contributor" not in text and "will be closed" not in text


def test_waiting_on_maintainers_reason() -> None:
    text = render_comment(_facts(), _verdict(action="needs-decision", state="waiting-on-maintainers"))
    assert "latest reply has not been answered by a maintainer" in text


def test_only_the_most_useful_citations_are_shown() -> None:
    evidence = (
        Citation("pr-code", "src/x.c:1"), Citation("comment", "https://c/1"), Citation("code", "src/a.c:1"),
        Citation("code", "src/a.c:2"), Citation("commit", "1cca6d619ebc"), Citation("code", "src/a.c:3"),
    )
    text = render_comment(_facts(), _verdict(evidence=evidence))
    bullets = [line for line in text.splitlines() if line.startswith("- ")]
    assert bullets == [
        "- commit 1cca6d619ebc",
        "- `src/a.c:1` on the main branch",
        "- `src/a.c:2` on the main branch",
        "- `src/a.c:3` on the main branch",
    ]


def test_superseded_but_not_fully_implemented_is_softened() -> None:
    assert "at least part of this change" in render_comment(_facts(), _verdict(implemented_today="mostly"))
    assert "replaced by later work" in render_comment(_facts(), _verdict(implemented_today="yes"))


def test_workspace_folders_are_removed_from_text() -> None:
    text = render_comment(_facts(), _verdict(summary="See main/src/eval.c and pr/src/x.c, not domain/x."))
    assert "See src/eval.c and src/x.c, not domain/x." in text
