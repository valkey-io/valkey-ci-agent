"""Publish the private security repository's bug-class reports as public issues, for the bot to fix.

Reports arrive in a private repository. One that carries ``impact:bug`` is a
defect and not a vulnerability, and gets a public issue in the repository
of the project's organisation that its ``repo:`` label names. Each run
publishes the oldest open ones that are not public yet, up to five a day
unless the ``AGENT_FIX_MAX_PER_DAY`` repository variable says otherwise: a
backlog goes out over days, not in the first run. In the
repository whose issues the bot fixes they carry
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
the archive and the files it came with, and the lines that name the private
repository, on any host; ``(line removed)`` stands where each was. Its
references to other private reports, which would link to unrelated public
issues, are kept from linking. A report whose title is such a line stays
private. Its comments are not published.

No report is published twice. Before the public issue is created the report
gets a comment that says so, which is then completed with the issue's
number. The issue is created in one attempt: a second, after an answer that
never arrived, could open a second issue. A report whose comment has no
number is one an earlier run did not finish, and is left for a person. One
GitHub refused (the bot may not open issues there, the text is too long)
has that comment say so instead, once: each run tries again, and edits
that same comment, which tells the report's watchers nothing more.

Once its comment names the public issue, the report is closed as
completed: the public issue tracks it from then on. One the bot could not
close stays open with its comment, and a later run closes it. It is closed
once: one that a person opens again stays open.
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

import requests
from github import Auth, Github, GithubRetry, RateLimitExceededException
from github.GithubException import GithubException
from urllib3.util.retry import Retry

from scripts.agent_fix.issue_state import AGENT_LABEL, PROMOTED_MARKER, utc
from scripts.agent_fix.policy import MAX_PER_DAY, MAX_PER_DAY_ENV, number_from_env
from scripts.agent_fix.publish import secret_in
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN
from scripts.common.logging_utils import configure_logging
from scripts.common.text_utils import defused, unlinked

logger = logging.getLogger(__name__)

ORG = "valkey-io"
BUG_LABEL = "impact:bug"
SECURITY_LABEL = "impact:security"
_REPO_LABEL = "repo:"
# What a repository's name is made of, and not ``.`` or ``..``: a ``repo:`` label that is not one names nothing.
_REPO_NAME_RE = re.compile(r"(?!\.{1,2}$)[\w.-]+")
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
# What the claim becomes when GitHub refused the issue: the one comment the report's watchers were told by. The next
# run edits it back into its claim, which tells them nothing more, and tries again.
_REFUSED_RE = re.compile(r"<!-- valkey-ci-agent:promoted refused -->")
_REFUSED = (
    "This report was not published as a public issue in `{target}`: {why}. Each run tries again, and says no more "
    "here until it is published.\n<!-- valkey-ci-agent:promoted refused -->"
)
_FOOTER = (
    "<sub>Published by the CI agent from a report made in private, which was classed as a bug and not a "
    "vulnerability.</sub>"
)

_FOLD_RE = re.compile(r"</?details>|<summary>.*?</summary>", re.IGNORECASE | re.DOTALL)
# What stands after "found by" when it is not who found it: "the nightly fuzzer", "running it twice",
# "AddressSanitizer", "valgrind". The plain words only when written small, and the short ones as they are written:
# a capital after "by" is a name's ("A. Jane Roe", "Our customer Jane Roe", "Ming", "Ci Roe").
_NOT_A_PERSON = (
    r"(?-i:the|an?|our|my|me|us|this|that|[a-z]+ing|ci|CI|(?:a|m|t|ub)san|(?:A|M|T|UB)SAN)"
    r"|\w*sanitizer|valgrind|[\w-]*fuzz\w*"
)
# The lines that say who reported it, and the ones about the archive and the files a report came with.
# ``[^\w\n]*`` and not ``\W*`` before the first word: the markup a line starts with, never the blank lines above it.
_PRIVATE_LINE_RE = re.compile(
    # "Thanks," and, under it, a sign-off that is one word with no sentence punctuation: the name.
    r"^(?:[^\w\n]*Thanks,.*\n[ \t]*[\w'’-]{1,30}[ \t]*(?:\n|$)"
    # "Reporter: x", "**Reporter**: x", "| Reporter | x |", "Co-authored-by: x"
    r"|(?:[^\w\n]*(?:Reporter|From|Credits?|Signed-off-by|Co-authored-by)\W*[:|]"
    # "Reported-by: x" is a field; "found by Jane Roe" a name or a handle after "by", anywhere in a line. Not "found
    # by the nightly fuzzer" or "reported by valgrind": what found it is not who.
    rf"|.*\b(?:Reported|Discovered|Found|Credited)[- ]by\b(?::|[^\w\n]*(?!(?:{_NOT_A_PERSON})\b)(?:[^\W\d_]|@))"
    r"|[^\w\n]*(?:Credit to\b|Thanks to\b|Thanks,)"
    # "attachment: crash.tar.gz", "the attached core dump": a file's name that was not uploaded to GitHub
    r"|.*\b(?:archive|passphrase|attach(?:ments?|ed))\b"
    r"|.*(?:user-attachments/|private-user-images\.)).*\n?)",
    re.IGNORECASE | re.MULTILINE,
)
# A section that says who reported it: a heading ("### Reporter", "## Credits", "**Reported by**" on a line of its own)
# and every line under it, to the next heading of either kind.
_HEADING = r"#{1,6}[ \t]+|\*\*(?=[^\n*]+\*\*[ \t]*$)"
_PRIVATE_SECTION_RE = re.compile(
    rf"^(?:{_HEADING})\**(?:Reporters?|Credits?|Thanks|(?:Reported|Discovered|Found|Credited)[- ]by|Credit to|Thanks to)\b"
    rf".*\n?(?:(?!{_HEADING}).*\n?)*",
    re.IGNORECASE | re.MULTILINE,
)
# "Thanks," as a whole line, and the lines under it to the next blank one: a name in full, and where its writer
# works, are the first of them (:func:`_is_name`).
_SIGN_OFF_RE = re.compile(r"^([^\w\n]*Thanks,[ \t]*\n)((?:[ \t]*\S.*(?:\n|$))+)", re.IGNORECASE | re.MULTILINE)
# The small words in the name of where someone works: "University of Example".
_SMALL_WORDS = frozenset({"of", "and", "at", "the", "for", "de", "van", "von", "der", "&"})
# What stands where a line was taken out, so that the text does not read as if nothing was there.
_REMOVED = "(line removed)"
_SECTION_REMOVED = "(section removed)"
_ADDRESS_REMOVED = "(address removed)"
# What is not a word of a name on its line: the mark where a mail address was and what stands in brackets after a
# word ("Jane Roe (she/her)", not "(Jane Roe)"), and every mark a name is not written with. A dash between words is
# one ("Jane Roe - Acme Security"), a dash inside a word is not ("Jane-Roe").
_ASIDE_RE = re.compile(rf"{re.escape(_ADDRESS_REMOVED)}|(?<=[\w.)\]])[ \t]*(?:\([^()]*\)|\[[^\[\]]*\])")
_MARK_RE = re.compile(r"[^\w\s.'’-]|\B-|-\B")
# The day is counted over this much: the daily run starts late by a different amount each day, and
# yesterday's reports must not count against a run that started a little earlier than yesterday's.
_DAY = timedelta(hours=20)
# How long a report waits after it was labelled a bug, so that a label put on by mistake can be taken off first.
_WAIT = timedelta(days=7)
_MAIL_RE = re.compile(r"<?\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b>?")
# ``#12`` in the private repository is another report there, kept from linking issue 12 in public
# (:func:`scripts.common.text_utils.unlinked`, which what the bot writes about the issue goes through too).
# ``GH-12``, and ``owner/private#12`` (:func:`_report_re`), can only be references to a report.
_GH_RE = re.compile(r"(?<![\w/#&-])GH-(\d+)\b", re.IGNORECASE)


def _report_re(private: str) -> re.Pattern[str]:
    """``owner/private#12``: a reference to report 12 of ``private``, the private repository's full name."""
    return re.compile(rf"(?<![\w/#&-]){re.escape(private)}#(\d+)\b", re.IGNORECASE)


def _private_re(private: str) -> re.Pattern[str]:
    """A line that names ``private``, the private repository, on any host and in any form.

    ``github.com/owner/private/issues/5``, ``api.github.com/repos/owner/private``,
    ``raw.githubusercontent.com/owner/private/...``, ``github.com/owner/private.git`` and
    the bare ``github.com/owner/private``, but not ``owner/private-extra``.
    """
    return re.compile(rf"^.*(?<![\w-]){re.escape(private)}(?![\w-]).*\n?", re.IGNORECASE | re.MULTILINE)


def _removed(match: re.Match[str]) -> str:
    """One mark for each line taken out (a sign-off and the name under it are two)."""
    ends = match[0].endswith("\n")
    return "\n".join([_REMOVED] * (match[0].count("\n") + (0 if ends else 1))) + ("\n" if ends else "")


@dataclass(frozen=True)
class Decision:
    report: int
    action: str  # "published", "closed", "would publish" or "would close" (dry run), or "skipped"
    detail: str = ""


def _labels(report: Any) -> set[str]:
    return {str(getattr(label, "name", "") or "") for label in getattr(report, "labels", ())}


def held(report: Any, public: re.Pattern[str], private: str) -> str:
    """Why ``report``, which is not labelled a vulnerability, is not published, or "".

    ``public`` matches a link to an issue or a pull request that is already
    public; ``private`` is the private repository's full name.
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
    # The one line a title is would be taken out of a text: there would be no title left.
    if _private_re(private).search(title) or _PRIVATE_LINE_RE.search(title):
        return "its title holds what belongs to the private repository"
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


def _capitalised(words: list[str]) -> bool:
    """Whether ``words`` each start with a capital and are not all in capitals, the small words between them aside."""
    if len(words) > 8 or words[0] in _SMALL_WORDS:
        return False
    capitals = 0
    for word in words:
        if word in _SMALL_WORDS:
            continue
        letters = word.strip(".").replace("'", "").replace("’", "").replace("-", "")
        if not letters.isalpha() or letters.islower():
            return False
        capitals += letters.isupper() and len(letters) > 2
    return capitals < len(words)


def _is_name(line: str) -> bool:
    """Whether ``line``, under a sign-off, is a name or where its writer works, and not the report's own text.

    One word, or words that each start with a capital and are not all in
    capitals ("Jane Roe", "Senior Engineer, Acme Inc.", "IBM Research"),
    with initials and the small words between them; letters that have no
    case are a name too. Only the words of the line are read
    (:data:`_MARK_RE`): "Jane Roe (she/her)", "Jane Roe @ Acme Security"
    and "@janeroe42" are names, and so is a line that was only an address.
    Two such words or more before a mark are a name whatever follows it
    ("Jane Roe - she/her", "Jane Roe, security researcher"), unless one is
    a command's: ``SET Foo "bar"``. A sentence and a command are not a
    name: "Run it twice.", ``make test``, ``DEBUG RELOAD``.
    """
    parts = [part.split() for part in _MARK_RE.split(_ASIDE_RE.sub(" ", line)) if part.strip()]
    words = [word for part in parts for word in part]
    if not words:
        return _ADDRESS_REMOVED in line
    if len(words) == 1:
        return words[0] not in _SMALL_WORDS and any(letter.isalnum() for letter in words[0])
    first = parts[0]
    named = len(parts) > 1 and len(first) > 1 and not any(word.isupper() and len(word) > 2 for word in first)
    return _capitalised(words) or (named and _capitalised(first))


def _unsigned(match: re.Match[str]) -> str:
    """A sign-off with a mark for each line under it that is a name (:func:`_is_name`), up to the first that is not."""
    lines = match[2].splitlines(keepends=True)
    names = next((at for at, line in enumerate(lines) if not _is_name(line)), len(lines))
    marks = "".join(_REMOVED + ("\n" if line.endswith("\n") else "") for line in lines[:names])
    return match[1] + marks + "".join(lines[names:])


def _cleaned(text: str, private: str) -> str:
    """``text`` with no mail address, and no reference that would link a public issue."""
    text = _report_re(private).sub(r"private report \1", _MAIL_RE.sub(_ADDRESS_REMOVED, text))
    return unlinked(_GH_RE.sub(r"private report \1", text))


def public_text(body: str, private: str) -> str:
    """``body`` as it is published: without what belongs to ``private``, and with nothing GitHub acts on.

    A line that names the private repository, or who reported it, is replaced
    by ``(line removed)``, and a section headed by who reported it by
    ``(section removed)``: the text does not read as if nothing was there.
    """
    text = _PRIVATE_SECTION_RE.sub(f"{_SECTION_REMOVED}\n", _cleaned(_FOLD_RE.sub("", body), private))
    text = _PRIVATE_LINE_RE.sub(_removed, _SIGN_OFF_RE.sub(_unsigned, _private_re(private).sub(_removed, text)))
    return f"{defused(text, rewrite_links=False).strip()}\n\n---\n\n{_FOOTER}\n{PROMOTED_MARKER}"


def public_title(title: str, private: str) -> str:
    """``title`` as Valkey's issue template writes a bug's, cleaned as the text is.

    A title that is a line :func:`public_text` would take out holds the
    report instead (:func:`held`): there is no title left to publish.
    """
    title = defused(_cleaned(" ".join(title.split()), private), rewrite_links=False)
    return title if title.startswith("[") else f"[BUG] {title}"


def published_since(source: Any, bot_login: str, since: datetime) -> int:
    """How many reports the bot has published, or started to, since ``since``.

    By when its comment on the report was last written, not created: a
    report GitHub refused is published later in the comment it already has.
    """
    comments = retry_github_call(
        lambda: list(source.get_issues_comments(since=since)), retries=2,
        description=f"list {source.full_name}'s recent comments",
    )
    return sum(
        1 for comment in comments
        if str(getattr(getattr(comment, "user", None), "login", "") or "") == bot_login
        and utc(comment.updated_at) >= since and _CLAIM_RE.search(str(comment.body or ""))
    )


def promote(
    source: Any,
    client: Any,
    *,
    labelled: str,
    bot_login: str,
    max_per_day: int = MAX_PER_DAY,
    dry_run: bool = False,
    now: datetime | None = None,
) -> list[Decision]:
    """Publish ``source``'s bug-class reports, oldest first, each in its own repository, up to ``max_per_day`` a day.

    Each one in the repository whose issues the bot fixes becomes a
    pull request for a maintainer to read.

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
    full_name = str(source.full_name)
    owner, private = full_name.split("/", 1)
    # In the same organisation and not in the private repository itself.
    public = re.compile(rf"github\.com/{re.escape(owner)}/(?!{re.escape(private)}/)[\w.-]+/(?:issues|pull)/\d+")
    reports = retry_github_call(
        lambda: list(source.get_issues(state="open", labels=[BUG_LABEL], sort="created", direction="asc")),
        retries=2,
        description=f"list {full_name}'s bug-class reports",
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
        own = [
            comment for comment in comments
            if str(getattr(getattr(comment, "user", None), "login", "") or "") == bot_login
        ]
        claims = [match for comment in own for match in [_CLAIM_RE.search(str(comment.body or ""))] if match]
        if claims:
            if not claims[-1].group("issue"):
                decisions.append(Decision(number, "skipped", "an earlier run started publishing it and did not finish"))
            else:
                decisions += _close(report, number, claims[-1].group("issue"), bot_login, dry_run=dry_run)
            continue
        why = held(report, public, full_name) or waiting(report, now) or (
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
            why = held(report, public, full_name)
        target, why = (None, why) if why else _target(report, client, owner, private, targets)
        if target is None:
            decisions.append(Decision(number, "skipped", why))
            continue
        name = str(target.full_name)
        if dry_run:
            # By its number alone: this run's log is public, and the report is not yet.
            published += 1
            decisions.append(Decision(number, "would publish", name))
            continue
        # A claim before the issue is created; after a refusal, the notice of it becomes the claim again: a comment
        # edited tells the report's watchers nothing, a comment created tells them every day.
        notice = next((comment for comment in reversed(own) if _REFUSED_RE.search(str(comment.body or ""))), None)
        if notice is None:
            claim = retry_github_call(
                lambda: report.create_comment(_CLAIM.format(target=name)), retries=2,
                description=f"claim report #{number}",
            )
        else:
            claim = notice
            retry_github_call(
                lambda: claim.edit(_CLAIM.format(target=name)), retries=2, description=f"claim report #{number} again",
            )
        try:
            # One attempt: creating an issue again after an answer that never arrived could open two.
            issue = retry_github_call(
                lambda: target.create_issue(
                    title=public_title(str(report.title or ""), full_name),
                    body=public_text(str(report.body or ""), full_name),
                    labels=[AGENT_LABEL] if name == labelled else [],
                ),
                retries=1,
                description=f"publish report #{number}",
            )
        except GithubException as exc:
            if _may_exist(exc):
                # The claim stays, and a person looks.
                raise
            # GitHub read the request and refused it, so nothing was created: the claim becomes the notice of it,
            # and the report waits for the bot to be let into that repository, or for a person to see what GitHub
            # would not take. The run's log is public: the reason is on the report, not here.
            why = (
                f"the bot cannot open issues in {name}" if exc.status in _NOT_ALLOWED
                else f"GitHub answered {exc.status} to the issue in {name}"
            )
            retry_github_call(
                lambda: claim.edit(_REFUSED.format(target=name, why=why)), retries=2,
                description=f"record that report #{number} was refused",
            )
            logger.warning("Report #%d was not published; the reason is on the report", number)
            decisions.append(Decision(number, "skipped", why))
            continue
        retry_github_call(
            lambda: claim.edit(_PUBLISHED.format(target=name, issue=issue.number)), retries=2,
            description=f"record where report #{number} was published",
        )
        published += 1
        logger.info("Published report #%d as %s#%d", number, name, issue.number)
        decisions.append(Decision(number, "published", f"{name}#{issue.number}"))
        _close(report, number, str(issue.number), bot_login, dry_run=False)
    return decisions


# GitHub refused, or did not answer at all.
_NOT_DONE = (GithubException, requests.exceptions.ConnectionError, requests.exceptions.Timeout)


def _close(report: Any, number: int, issue: str, bot_login: str, *, dry_run: bool) -> list[Decision]:
    """Close ``report``, published as ``issue``, as completed, once: what was decided, if anything was.

    One the bot has closed before is open because a person opened it again,
    and stays open. One whose history GitHub would not give, or that it would
    not close, stays open with its comment for a later run, and the run goes
    on. A refusal for the bot's rate is raised: it stops the run.
    """
    try:
        events = retry_github_call(
            lambda: list(report.get_events()), retries=2, description=f"read report #{number} events",
        )
        if any(
            str(getattr(event, "event", "") or "") == "closed"
            and str(getattr(getattr(event, "actor", None), "login", "") or "") == bot_login
            for event in events
        ):
            return [Decision(number, "skipped", "it was opened again after the bot closed it")]
        if dry_run:
            return [Decision(number, "would close", f"published as issue {issue}")]
        retry_github_call(
            lambda: report.edit(state="closed", state_reason="completed"), retries=2,
            description=f"close report #{number}",
        )
    except _NOT_DONE as exc:
        if isinstance(exc, GithubException) and _rate_limited(exc):
            raise
        answer = f"GitHub answered {exc.status}" if isinstance(exc, GithubException) else "GitHub did not answer"
        logger.warning("Report #%d was published but not closed (%s)", number, answer)
        return []
    logger.info("Closed report #%d", number)
    return [Decision(number, "closed", f"published as issue {issue}")]


def _rate_limited(exc: GithubException) -> bool:
    """Whether GitHub turned the request down for its rate, which says nothing about what the bot may do."""
    return (
        isinstance(exc, RateLimitExceededException) or getattr(exc, "status", None) == 429
        or "rate limit" in str(getattr(exc, "data", "") or "").lower()
    )


def _may_exist(exc: GithubException) -> bool:
    """Whether the issue ``exc`` answered for may have been created all the same.

    After a 5xx, an answer with no status, or a rate limit, the request may
    have been carried out; after any other 4xx, GitHub read it and refused.
    """
    status = getattr(exc, "status", None)
    return not isinstance(status, int) or status >= 500 or _rate_limited(exc)


def _target(report: Any, client: Any, owner: str, private: str, targets: dict[str, Any]) -> tuple[Any, str]:
    """The repository of ``owner`` that ``report``'s one ``repo:`` label names, and why there is none.

    Each repository is opened once. A label that names the private
    repository, or that is not a repository's name (``repo:../x`` would be
    sent as a path and read elsewhere), names nothing. Two labels that each
    name a repository name none: an issue opened in the wrong one cannot be
    taken back.
    """
    names = sorted({
        name[len(_REPO_LABEL):] for name in _labels(report)
        if name.startswith(_REPO_LABEL) and name[len(_REPO_LABEL):] != private
        and _REPO_NAME_RE.fullmatch(name[len(_REPO_LABEL):])
    })
    if len(names) > 1:
        return None, "more than one of its labels names a repository"
    for name in names:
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
            return targets[name], ""
    return None, "its label names no repository the bot can open"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="the private repository the reports are in")
    parser.add_argument("--labelled", required=True, help="the repository whose issues the bot fixes")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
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
        max_per_day=number_from_env(MAX_PER_DAY_ENV, MAX_PER_DAY), dry_run=args.dry_run,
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
