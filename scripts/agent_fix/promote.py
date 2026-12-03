"""Publish the private security repository's bug-class reports as public issues, for the bot to fix.

Reports arrive in a private repository. One that carries ``impact:bug`` is a
defect and not a vulnerability, and gets a public issue in the repository
of the project's organisation that its ``repo:`` label names. Each run
publishes the oldest open ones that are not public yet, up to a cap. In the
repository whose issues the bot fixes they carry ``needs-agent-fix``, so
that the labelled-issue flow (:mod:`scripts.agent_fix.labelled`) picks them
up. Nothing outside that organisation is read or published to: a label can
name no repository elsewhere.

A report that carries ``impact:security`` is never published, whatever else
it carries: its labels are read when the reports are listed and again right
before it would go public. A report also stays where it is while it is a
duplicate, already has a fix open or merged, came in by mail (its text is a
reporter's own letter), already names a public issue or pull request, or
holds what looks like a credential.

What is published is the report's text without what belongs to the private
repository: who reported it, mail addresses, the lines about the archive it
came with, and its references to other private reports, which would link
to unrelated public issues. Its comments are not published.

No report is published twice. Before the public issue is created the report
gets a comment that says so, which is then completed with the issue's
number. A report whose comment has no number is one an earlier run did not
finish, and is left for a person.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from github import Auth, Github
from github.GithubException import GithubException

from scripts.agent_fix.issue_state import AGENT_LABEL, PROMOTED_MARKER
from scripts.agent_fix.publish import secret_in
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN
from scripts.common.logging_utils import configure_logging
from scripts.common.text_utils import defused

logger = logging.getLogger(__name__)

ORG = "valkey-io"
BUG_LABEL = "impact:bug"
_REPO_LABEL = "repo:"
# What GitHub answers when the bot may not open an issue in a repository, or it takes none.
_NOT_ALLOWED = frozenset({403, 404, 410})
# Why a report with ``BUG_LABEL`` is not published, by the label that says so.
# A vulnerability first: no other label makes one public.
_HELD = {
    "impact:security": "it is labelled a vulnerability",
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
# The lines that say who reported it, and the ones about the archive a report came with.
_PRIVATE_LINE_RE = re.compile(r"^(?:\W*Reporter:|.*\b(?:archive|passphrase)\b).*\n?", re.IGNORECASE | re.MULTILINE)
_MAIL_RE = re.compile(r"<?\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b>?")
# ``#12`` in the private repository is another report there; in public it would link issue 12.
_REPORT_RE = re.compile(r"(?<![\w/#&])#(\d+)\b")


@dataclass(frozen=True)
class Decision:
    report: int
    action: str  # "published", "would publish" (dry run) or "skipped"
    detail: str = ""


def held(report: Any, public: re.Pattern[str]) -> str:
    """Why ``report``, which carries ``BUG_LABEL``, is not published, or "".

    ``public`` matches a link to an issue or a pull request that is already public.
    """
    labels = {str(getattr(label, "name", "") or "") for label in getattr(report, "labels", ())}
    if BUG_LABEL not in labels:
        return "it is no longer labelled a bug"
    for label, why in _HELD.items():
        if label in labels:
            return why
    body = str(getattr(report, "body", "") or "")
    if public.search(body):
        return "it already names a public issue or pull request"
    found = secret_in(body)
    return f"its text holds what looks like {found}" if found else ""


def public_text(body: str) -> str:
    """``body`` as it is published: without what belongs to the private repository, and with nothing GitHub acts on."""
    text = _PRIVATE_LINE_RE.sub("", _FOLD_RE.sub("", body))
    text = _REPORT_RE.sub(r"private report \1", _MAIL_RE.sub("(address removed)", text))
    return f"{defused(text).strip()}\n\n---\n\n{_FOOTER}\n{PROMOTED_MARKER}"


def public_title(title: str) -> str:
    """``title`` as Valkey's issue template writes a bug's."""
    title = " ".join(title.split())
    return title if title.startswith("[") else f"[BUG] {title}"


def promote(
    source: Any,
    client: Any,
    *,
    labelled: str,
    bot_login: str,
    max_issues: int,
    dry_run: bool = False,
) -> list[Decision]:
    """Publish up to ``max_issues`` of ``source``'s bug-class reports, oldest first, each in its own repository.

    A report's ``repo:`` label names the repository of ``source``'s
    organisation it is published in, which ``client`` opens. Only an issue
    in ``labelled``, the repository whose issues the bot fixes, gets the
    bot's label.
    """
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
        if getattr(report, "pull_request", None) is not None:
            continue
        if published >= max_issues:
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
        why = held(report, public) or (
            "a comment already names a public issue or pull request"
            if any(public.search(str(comment.body or "")) for comment in comments) else ""
        )
        if not why:
            # Read again right before it goes public: one labelled a vulnerability since the listing stays private.
            report = retry_github_call(
                lambda: source.get_issue(number), retries=2, description=f"read report #{number} again",
            )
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
            issue = retry_github_call(
                lambda: target.create_issue(
                    title=public_title(str(report.title or "")), body=public_text(str(report.body or "")),
                    labels=[AGENT_LABEL] if name == labelled else [],
                ),
                retries=2,
                description=f"publish report #{number}",
            )
        except GithubException as exc:
            if exc.status not in _NOT_ALLOWED:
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
    parser.add_argument("--max-issues", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.max_issues < 1:
        parser.error("--max-issues must be at least 1")
    outside = [name for name in (args.source, args.labelled) if not name.startswith(f"{ORG}/")]
    if outside:
        parser.error(f"only {ORG}'s repositories are read and published to, not {', '.join(outside)}")
    configure_logging()

    client = Github(auth=Auth.Token(os.environ["PROMOTE_TOKEN"]))
    decisions = promote(
        client.get_repo(args.source), client, labelled=args.labelled, bot_login=f"{APP_LOGIN}[bot]",
        max_issues=args.max_issues, dry_run=args.dry_run,
    )
    print(json.dumps([asdict(decision) for decision in decisions], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
