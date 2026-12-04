"""Publish the private security repository's bug-class reports as public issues, for the bot to fix.

Reports arrive in a private repository. One that carries ``impact:bug`` is a
defect and not a vulnerability, and gets a public issue in the repository
of the project's organisation that its ``repo:`` label names. Each run
publishes the oldest open ones that are not public yet, up to a cap on a
day's reports. In the repository whose issues the bot fixes they carry
``needs-agent-fix``, so that the labelled-issue flow
(:mod:`scripts.agent_fix.labelled`) picks them up. Nothing outside that
organisation is read or published to: a label can name no repository
elsewhere.

A report that carries ``impact:security`` is never published, whatever else
it carries: its labels are read when the reports are listed and again right
before it would go public. It is passed over without a word, because a
run's log is public and which reports are vulnerabilities is not.

A report waits seven days after it was labelled a bug, so that a label put
on by mistake can be taken off first. It also stays where it is while it is
a duplicate, already has a fix open or merged, came in by mail (its text is
a reporter's own letter), already names a public issue or pull request, or
holds what looks like a credential.

What is published is the report's title and text without what belongs to
the private repository: who reported it, mail addresses, the lines about
the archive and the files it came with, links into the private repository,
and its references to other private reports, which would link to unrelated
public issues. Its comments are not published.

No report is published twice. Before the public issue is created the report
gets a comment that says so, which is then completed with the issue's
number. The issue is created in one attempt: a second, after an answer that
never arrived, could open a second issue. A report whose comment has no
number is one an earlier run did not finish, and is left for a person.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from github import Auth, Github, GithubRetry, RateLimitExceededException
from github.GithubException import GithubException
from urllib3.util.retry import Retry

from scripts.agent_fix.issue_state import AGENT_LABEL, PROMOTED_MARKER, utc
from scripts.agent_fix.publish import secret_in
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN
from scripts.common.logging_utils import configure_logging
from scripts.common.text_utils import defused

logger = logging.getLogger(__name__)

ORG = "valkey-io"
BUG_LABEL = "impact:bug"
SECURITY_LABEL = "impact:security"
_REPO_LABEL = "repo:"
# What GitHub answers when the bot may not open an issue in a repository, or it takes none.
_NOT_ALLOWED = frozenset({403, 404, 410})

# Why a report with ``BUG_LABEL`` is not published, by the label that says so.
_HELD = {
    "duplicate": "it is a duplicate",
    "status:pr-open": "a fix is already open",
    "status:needs-release": "a fix is already merged",
    "email": "it came in by mail: its text is a reporter's own letter",
}

_CLAIM_RE = re.compile(r"<!-- valkey-ci-agent:promoted issue=(?P<issue>\d*) -->")
_CLAIM = "Publishing this report as a public issue in `{target}`.\n<!-- valkey-ci-agent:promoted issue= -->"
_PUBLISHED = "Published as {target}#{issue}.\n<!-- valkey-ci-agent:promoted issue={issue} -->"
_FOOTER = (
    "<sub>Published by the CI agent from a report made in private, which was classed as a bug and not a "
    "vulnerability.</sub>"
)

_FOLD_RE = re.compile(r"</?details>|<summary>.*?</summary>", re.IGNORECASE | re.DOTALL)
# The lines that say who reported it, and the ones about the archive and the files a report came with.
_PRIVATE_LINE_RE = re.compile(
    # "Reporter: x", "**Reporter**: x", "| Reporter | x |", "Co-authored-by: x"
    r"^(?:\W*(?:Reporter|From|Credits?|Signed-off-by|Co-authored-by)\W*[:|]"
    r"|\W*(?:Reported|Discovered|Found|Credited)[- ]by\b"
    r"|\W*(?:Credit to\b|Thanks to\b|Thanks,)"
    r"|.*\b(?:archive|passphrase)\b"
    r"|.*(?:user-attachments/|private-user-images\.)).*\n?",
    re.IGNORECASE | re.MULTILINE,
)
# A day's cap is counted over this much: the daily run starts late by a different amount each day, and
# yesterday's reports must not count against a run that started a little earlier than yesterday's.
_DAY = timedelta(hours=20)
# How long a report waits after it was labelled a bug, so that a label put on by mistake can be taken off first.
_WAIT = timedelta(days=7)
_MAIL_RE = re.compile(r"<?\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b>?")
# ``#12`` in the private repository is another report there; in public it would link issue 12.
_REPORT_RE = re.compile(r"(?<![\w/#&])#(\d+)\b")


@dataclass(frozen=True)
class Decision:
    report: int
    action: str  # "published", "would publish" (dry run) or "skipped"
    detail: str = ""


def _labels(report: Any) -> set[str]:
    return {str(getattr(label, "name", "") or "") for label in getattr(report, "labels", ())}


def held(report: Any, public: re.Pattern[str]) -> str:
    """Why ``report``, which is not labelled a vulnerability, is not published, or "".

    ``public`` matches a link to an issue or a pull request that is already public.
    """
    labels = _labels(report)
    if BUG_LABEL not in labels:
        return "it is no longer labelled a bug"
    for label, why in _HELD.items():
        if label in labels:
            return why
    title, body = str(getattr(report, "title", "") or ""), str(getattr(report, "body", "") or "")
    if public.search(body):
        return "it already names a public issue or pull request"
    found = secret_in(f"{title}\n{body}")
    return f"its text holds what looks like {found}" if found else ""


def waiting(report: Any, now: datetime) -> str:
    """Why ``report`` is not published yet, for when it was last judged a bug and not a vulnerability, or "".

    That is the newest of its labelling a bug and of a vulnerability label
    coming off: a report that stopped being a vulnerability an hour ago
    waits as long as one labelled a bug an hour ago.
    """
    events = retry_github_call(
        lambda: list(report.get_events()), retries=2, description=f"read report #{report.number} events",
    )

    def times(kind: str, label: str) -> list[datetime]:
        return [
            utc(event.created_at) for event in events
            if str(getattr(event, "event", "") or "") == kind
            and str(getattr(getattr(event, "label", None), "name", "") or "") == label
        ]

    labelled = times("labeled", BUG_LABEL)
    if not labelled:
        return "there is no record of when it was labelled a bug"
    if now - max(labelled + times("unlabeled", SECURITY_LABEL)) < _WAIT:
        return f"it was judged a bug less than {_WAIT.days} days ago"
    return ""


def _cleaned(text: str) -> str:
    return _REPORT_RE.sub(r"private report \1", _MAIL_RE.sub("(address removed)", text))


def public_text(body: str, private: str) -> str:
    """``body`` as it is published: without what belongs to ``private``, and with nothing GitHub acts on."""
    link = re.compile(rf"^.*github\.com/{re.escape(private)}/.*\n?", re.IGNORECASE | re.MULTILINE)
    text = _PRIVATE_LINE_RE.sub("", link.sub("", _FOLD_RE.sub("", body)))
    return f"{defused(_cleaned(text)).strip()}\n\n---\n\n{_FOOTER}\n{PROMOTED_MARKER}"


def public_title(title: str) -> str:
    """``title`` as Valkey's issue template writes a bug's, cleaned as the text is."""
    title = defused(_cleaned(" ".join(title.split())))
    return title if title.startswith("[") else f"[BUG] {title}"


def published_since(source: Any, bot_login: str, since: datetime) -> int:
    """How many reports the bot has published, or started to, since ``since``."""
    comments = retry_github_call(
        lambda: list(source.get_issues_comments(since=since)), retries=2,
        description=f"list {source.full_name}'s recent comments",
    )
    return sum(
        1 for comment in comments
        if str(getattr(getattr(comment, "user", None), "login", "") or "") == bot_login
        and utc(comment.created_at) >= since and _CLAIM_RE.search(str(comment.body or ""))
    )


def promote(
    source: Any,
    client: Any,
    *,
    labelled: str,
    bot_login: str,
    max_per_day: int,
    dry_run: bool = False,
    now: datetime | None = None,
) -> list[Decision]:
    """Publish ``source``'s bug-class reports, oldest first, each in its own repository, up to ``max_per_day`` a day.

    A report's ``repo:`` label names the repository of ``source``'s
    organisation it is published in, which ``client`` opens. Only an issue
    in ``labelled``, the repository whose issues the bot fixes, gets the
    bot's label. The day is the last 20 hours (``_DAY``), whoever started the runs in it.
    """
    now = now or datetime.now(timezone.utc)
    left = max_per_day - published_since(source, bot_login, now - _DAY)
    if left <= 0:
        logger.info("%d reports were published in the last day (the most is %d)", max_per_day - left, max_per_day)
        return []
    owner, private = str(source.full_name).split("/", 1)
    # In the same organisation and not in the private repository itself.
    public = re.compile(rf"github\.com/{re.escape(owner)}/(?!{re.escape(private)}/)[\w.-]+/(?:issues|pull)/\d+")
    reports = retry_github_call(
        lambda: list(source.get_issues(state="open", labels=[BUG_LABEL], sort="created", direction="asc")),
        retries=2,
        description=f"list {source.full_name}'s bug-class reports",
    )
    targets: dict[str, Any] = {}
    decisions: list[Decision] = []
    published = 0
    for report in reports:
        # A vulnerability is passed over without a word: this run's log is public.
        if getattr(report, "pull_request", None) is not None or SECURITY_LABEL in _labels(report):
            continue
        if published >= left:
            break
        number = int(report.number)
        comments = retry_github_call(
            lambda: list(report.get_comments()), retries=2, description=f"read report #{number}'s comments",
        )
        claims = [
            match for comment in comments
            if str(getattr(getattr(comment, "user", None), "login", "") or "") == bot_login
            for match in [_CLAIM_RE.search(str(comment.body or ""))] if match
        ]
        if claims:
            if not claims[-1].group("issue"):
                decisions.append(Decision(number, "skipped", "an earlier run started publishing it and did not finish"))
            continue
        why = held(report, public) or waiting(report, now) or (
            "a comment already names a public issue or pull request"
            if any(public.search(str(comment.body or "")) for comment in comments) else ""
        )
        if not why:
            # Read again right before it goes public: one labelled a vulnerability since the listing stays private.
            report = retry_github_call(
                lambda: source.get_issue(number), retries=2, description=f"read report #{number} again",
            )
            if SECURITY_LABEL in _labels(report):
                continue
            why = held(report, public)
        target = None if why else _target(report, client, owner, private, targets)
        if target is None:
            decisions.append(Decision(number, "skipped", why or "its label names no repository the bot can open"))
            continue
        name = str(target.full_name)
        if dry_run:
            # By its number alone: this run's log is public, and the report is not yet.
            published += 1
            decisions.append(Decision(number, "would publish", name))
            continue
        claim = retry_github_call(
            lambda: report.create_comment(_CLAIM.format(target=name)), retries=2,
            description=f"claim report #{number}",
        )
        try:
            # One attempt: creating an issue again after an answer that never arrived could open two.
            issue = retry_github_call(
                lambda: target.create_issue(
                    title=public_title(str(report.title or "")),
                    body=public_text(str(report.body or ""), str(source.full_name)),
                    labels=[AGENT_LABEL] if name == labelled else [],
                ),
                retries=1,
                description=f"publish report #{number}",
            )
        except GithubException as exc:
            if exc.status not in _NOT_ALLOWED or _rate_limited(exc):
                # The issue may exist: the claim stays, and a person looks.
                raise
            # Nothing was created: the claim goes, and the report waits for the bot to be let into that repository.
            retry_github_call(claim.delete, retries=2, description=f"withdraw the claim on report #{number}")
            decisions.append(Decision(number, "skipped", f"the bot cannot open issues in {name}"))
            continue
        retry_github_call(
            lambda: claim.edit(_PUBLISHED.format(target=name, issue=issue.number)), retries=2,
            description=f"record where report #{number} was published",
        )
        published += 1
        logger.info("Published report #%d as %s#%d", number, name, issue.number)
        decisions.append(Decision(number, "published", f"{name}#{issue.number}"))
    return decisions


def _rate_limited(exc: GithubException) -> bool:
    """Whether GitHub turned the request down for its rate, which says nothing about what the bot may do."""
    return isinstance(exc, RateLimitExceededException) or "rate limit" in str(getattr(exc, "data", "") or "").lower()


def _target(report: Any, client: Any, owner: str, private: str, targets: dict[str, Any]) -> Any:
    """The repository of ``owner`` that ``report``'s ``repo:`` label names, or None; each is opened once."""
    for label in getattr(report, "labels", ()):
        name = str(getattr(label, "name", "") or "")
        if not name.startswith(_REPO_LABEL) or name[len(_REPO_LABEL):] == private:
            continue
        name = name[len(_REPO_LABEL):]
        if name not in targets:
            try:
                targets[name] = retry_github_call(
                    lambda: client.get_repo(f"{owner}/{name}"), retries=2, description=f"get {owner}/{name}",
                )
            except GithubException as exc:
                if exc.status != 404:
                    raise
                targets[name] = None
        if targets[name] is not None:
            return targets[name]
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="the private repository the reports are in")
    parser.add_argument("--labelled", required=True, help="the repository whose issues the bot fixes")
    parser.add_argument("--max-per-day", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.max_per_day < 1:
        parser.error("--max-per-day must be at least 1")
    outside = [name for name in (args.source, args.labelled) if not name.startswith(f"{ORG}/")]
    if outside:
        parser.error(f"only {ORG}'s repositories are read and published to, not {', '.join(outside)}")
    configure_logging()

    # PyGithub retries a POST on a 5xx by default: one issue could then be opened two or more times.
    client = Github(
        auth=Auth.Token(os.environ["PROMOTE_TOKEN"]), retry=GithubRetry(allowed_methods=Retry.DEFAULT_ALLOWED_METHODS),
    )
    decisions = promote(
        client.get_repo(args.source), client, labelled=args.labelled, bot_login=f"{APP_LOGIN}[bot]",
        max_per_day=args.max_per_day, dry_run=args.dry_run,
    )
    print(json.dumps([public_decision(decision) for decision in decisions], indent=2))
    return 0


def public_decision(decision: Decision) -> dict[str, Any]:
    """``decision`` as the run's log shows it, which is public: a skipped report by its number alone.

    Why a report stays private says something about it.
    """
    shown = asdict(decision)
    if decision.action == "skipped":
        del shown["detail"]
    return shown


if __name__ == "__main__":
    raise SystemExit(main())
