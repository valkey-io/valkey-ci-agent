"""Collect what committers said and changed on the bot's work, for the weekly review of it.

Once a week, and without writing anything, this reads every pull request and
issue in ``valkey-io`` that the bot opened or wrote on and that changed in the
last weeks, and keeps for each what committers did with it: their comments,
reviews and review comments, the commits they pushed to the bot's branch, and
how it ended (docs/learning.md).

A committer is someone who can push to the repository the item is in, the
check the bot makes before it takes a labelled issue
(:func:`scripts.agent_fix.labelled.committer_check`). Comments from anyone else
are counted, not kept: the review turns what it reads into the bot's
instructions, and only committers may write those. On an item someone else
opened, only what was said after the bot's first comment is about the bot.

An item that cannot be read whole says what is missing (``Item.unread``):
the review must not take a page that failed for one nobody commented on.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from github import Auth, Github, GithubException

from scripts.agent_fix.labelled import committer_check
from scripts.agent_fix.policy import CHANGE_BRANCH_PREFIX, FIX_BRANCH_PREFIX, ORG
from scripts.agent_fix.state import save
from scripts.backport.sweep_graphql import GitHubGraphQLClient
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN, COMMIT_EMAIL, LEGACY_COMMIT_EMAIL
from scripts.common.logging_utils import configure_logging
from scripts.learning.models import (
    BACKPORTS,
    CI_FIXES,
    LEARNING_BRANCH,
    RELEASE_NOTES,
    SOFTWARE_FACTORY,
    TEST_FAILURES,
    WORKFLOWS,
    Collection,
    Feedback,
    FiledPoint,
    Item,
    LearningPull,
    slug,
)
from scripts.release_notes.release_cut import PREP_BRANCH_PREFIX
from scripts.release_notes.review import ReviewRefused, list_review_threads

logger = logging.getLogger(__name__)

# How many weeks back the review reads: a point that keeps coming back takes more than a week to show.
WEEKS = 12

# A comment is kept whole up to this, and cut to it beyond.
_TEXT_CHARS = 4_000
# What one query reads of an item's comments, reviews and commits: the newest. An item with more says so in
# ``Item.unread``; a busy one is mostly what the window holds anyway.
_PAGE = 100

# Which workflow a pull request came from, by the branch the bot opened it from: the first prefix that matches.
_BRANCHES = (
    (CHANGE_BRANCH_PREFIX, SOFTWARE_FACTORY),
    (FIX_BRANCH_PREFIX, CI_FIXES),
    ("agent/ci-fix/", CI_FIXES),
    ("agent/backport/", BACKPORTS),
    ("backport/", BACKPORTS),
    (PREP_BRANCH_PREFIX, RELEASE_NOTES),
)
# Which workflow wrote a comment or an issue, by the marker it leaves in it.
_MARKER_RE = re.compile(r"<!-- valkey-ci-agent:(?P<kind>[a-z-]+)(?P<rest>[^>]*)-->")
_MARKERS = {
    "agent-fix": CI_FIXES,
    "agent-fix-rebase": CI_FIXES,
    "ci-fix-command": CI_FIXES,
    "ci-fix-result": CI_FIXES,
    "auto-ci-followup": BACKPORTS,
    "backport-eligibility": BACKPORTS,
    "backport-result": BACKPORTS,
    "backport-suggestion": BACKPORTS,
    "ci-sweep": BACKPORTS,
    "ci-sweep-foreign": BACKPORTS,
    "release-review": RELEASE_NOTES,
    "release-review-state": RELEASE_NOTES,
    "test-failure": TEST_FAILURES,
}
# A backport's result on its source pull request, from before those comments carried a marker.
_UNMARKED_BACKPORT_RE = re.compile(r"^(Backport skipped: |Backport failed: |## Backport Result\n)")
# The marker on an issue that files a point, and on each point's section of the review's pull request: which
# workflow it is about, and the point's key.
POINT_MARKER_NAMESPACE = "valkey-ci-agent:learning"
POINT_MARKER_RE = re.compile(
    rf"<!-- {re.escape(POINT_MARKER_NAMESPACE)}:(?P<workflow>[a-z-]+):(?P<key>[a-z0-9-]+) -->"
)
# The marker on the review's pull request itself; a point's section of it is headed by the point's title and
# says the week the point was added in.
PULL_MARKER = f"<!-- {POINT_MARKER_NAMESPACE}:pull-request -->"
_HEADING_RE = re.compile(r"^### (?P<title>.+)$", re.MULTILINE)
_ADDED_RE = re.compile(r"Added in the week of (?P<week>\d{4}-\d{2}-\d{2})(?: by commit (?P<commit>[0-9a-f]+))?")
_LINK_RE = re.compile(r"https://github\.com/[^\s)>\]]+")
_MERGE_SUBJECT_RE = re.compile(r"^Merge (branch|remote-tracking branch|pull request) ")
# Who commits what a person changes on GitHub's own pages.
_GITHUB_WEB_EMAIL = "noreply@github.com"

_COMMENTS = """
comments(last: 100) {
  pageInfo { hasPreviousPage }
  nodes { url body createdAt author { __typename login } }
}
"""
_ITEM_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issueOrPullRequest(number: $number) {
      __typename
      ... on Issue {
        title url body createdAt closedAt state stateReason author { __typename login }
        %(comments)s
      }
      ... on PullRequest {
        title url body createdAt closedAt merged state headRefName author { __typename login }
        %(comments)s
        reviews(last: 100) {
          pageInfo { hasPreviousPage }
          nodes { url body state submittedAt author { __typename login } comments { totalCount } }
        }
        commits(last: 100) {
          pageInfo { hasPreviousPage }
          nodes {
            url
            commit {
              messageHeadline authoredDate committedDate parents { totalCount }
              author { email user { login } }
              committer { email user { login } }
            }
          }
        }
      }
    }
  }
}
""" % {"comments": _COMMENTS}


def bot_logins() -> frozenset[str]:
    """The bot's names on GitHub: in GraphQL an App's author is its slug, in REST the slug with ``[bot]``."""
    return frozenset({APP_LOGIN, f"{APP_LOGIN}[bot]"})


def search_items(gh: Any, since: str) -> list[Any]:
    """Every issue and pull request in the organization the bot opened or wrote on, changed since ``since``.

    GitHub's search names an App ``app/<slug>``, and refuses some tokens a
    query that says neither ``is:issue`` nor ``is:pull-request``: each query
    is made once for each. An item found more than once is kept once.
    """
    found: dict[str, Any] = {}
    for query in (
        f"org:{ORG} author:app/{APP_LOGIN} updated:>={since}",
        f"org:{ORG} commenter:app/{APP_LOGIN} -author:app/{APP_LOGIN} updated:>={since}",
    ):
        for kind in ("is:issue", "is:pull-request"):
            results = retry_github_call(
                lambda: list(gh.search_issues(f"{kind} {query}", sort="updated", order="desc")),
                retries=3,
                description=f"search {kind} {query}",
            )
            for issue in results:
                found.setdefault(str(issue.html_url), issue)
    return list(found.values())


def workflow_of(branch: str, bot_texts: Iterable[str]) -> str:
    """The workflow that made an item: by its branch, or else by a marker in what the bot wrote; "" for none.

    A comment the bot posts for a labelled issue carries the label it
    answered, which is how the software factory's work on an issue someone
    else wrote is told from a CI fix's.
    """
    for prefix, workflow in _BRANCHES:
        if branch.startswith(prefix):
            return workflow
    for text in bot_texts:
        for match in _MARKER_RE.finditer(text):
            kind = match.group("kind")
            if kind == "agent-fix" and "label=" in match.group("rest"):
                return SOFTWARE_FACTORY
            if kind in _MARKERS:
                return _MARKERS[kind]
        if _UNMARKED_BACKPORT_RE.match(text):
            return BACKPORTS
    return ""


def filed_points(gh: Any, agent_repo: str) -> tuple[tuple[FiledPoint, ...], LearningPull | None]:
    """Every point the bot filed in ``agent_repo``, open or closed, however long ago, and the review's pull request.

    A point is found by its marker on an issue the bot opened, or on its
    section of a pull request the bot opened with :data:`PULL_MARKER`, with
    every link the body and comments cite, the feedback it already has, and
    when it was filed: the issue's opening, or the week its section says it
    was added in. One anyone else opened with a copied marker is not one of
    them. The pull request is the last such one the bot opened; its head is
    kept while it is open and from :data:`~scripts.learning.models.LEARNING_BRANCH`
    here, which is what a new commit may go on.
    """
    repo = retry_github_call(lambda: gh.get_repo(agent_repo), retries=2, description=f"get {agent_repo}")
    issues = retry_github_call(
        lambda: list(repo.get_issues(state="all", creator=f"{APP_LOGIN}[bot]")), retries=3, description="list issues",
    )
    workflows = {slug(workflow): workflow for workflow in WORKFLOWS}
    points: list[FiledPoint] = []
    pull: LearningPull | None = None
    for issue in issues:
        body = str(issue.body or "")
        # The points' markers, not the publisher's own (occurrences, last-key) beside them, wherever each sits.
        matches = [m for m in POINT_MARKER_RE.finditer(body) if m.group("workflow") in workflows]
        # As issue_dedup reads it: the ``pull_request`` attribute would fetch the issue again.
        is_pull_request = "pull_request" in issue._rawData
        is_learning_pull = is_pull_request and PULL_MARKER in body
        if not matches and not is_learning_pull:
            continue
        comments = retry_github_call(
            lambda: [str(comment.body or "") for comment in issue.get_comments()],
            retries=3, description=f"list comments on #{issue.number}",
        )
        head = ""
        if is_learning_pull and issue.state == "open":
            found = retry_github_call(
                lambda: repo.get_pull(issue.number), retries=3, description=f"get pull request #{issue.number}",
            )
            if found.head.repo is not None and found.head.repo.full_name == agent_repo \
                    and found.head.ref == LEARNING_BRANCH:
                head = str(found.head.sha)
        if is_learning_pull and (pull is None or issue.number > pull.number):
            pull = LearningPull(number=int(issue.number), url=str(issue.html_url), open=issue.state == "open",
                                head=head)
        # As the feedback's times read: GitHub's, to the second, in UTC.
        opened = issue.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        sections = matches if is_learning_pull else matches[:1]
        for index, match in enumerate(sections):
            title, filed_at, commit = str(issue.title), opened, ""
            if is_learning_pull:
                # The point's section is headed by its title, and runs from its marker to the next point's; the
                # week it was added in and the commit that added it are in it.
                headings = [m for m in _HEADING_RE.finditer(body, 0, match.start())]
                end = sections[index + 1].start() if index + 1 < len(sections) else len(body)
                added = _ADDED_RE.search(body, match.end(), end)
                title = headings[-1].group("title").strip() if headings else title
                filed_at = added.group("week") if added else opened
                commit = (added.group("commit") or "") if added else ""
            points.append(FiledPoint(
                workflow=workflows[match.group("workflow")], key=match.group("key"), title=title,
                url=str(issue.html_url), open=issue.state == "open",
                cited=tuple(sorted({link for text in [body, *comments] for link in _LINK_RE.findall(text)})),
                number=int(issue.number), pull_request=is_pull_request, head=head, filed_at=filed_at, commit=commit,
            ))
    return tuple(points), pull


def collect(
    gh: Any,
    gql: GitHubGraphQLClient,
    *,
    now: datetime,
    weeks: int,
    agent_repo: str = "",
    is_committer: Callable[[str, str], bool] | None = None,
) -> Collection:
    """What committers said and changed on the bot's work in the ``weeks`` before ``now``.

    With ``agent_repo``, also the points earlier weeks filed there.
    """
    since = (now - timedelta(weeks=weeks)).date().isoformat()
    committer = is_committer or committers(gh)
    items: list[Item] = []
    left_out = 0
    for found in search_items(gh, since):
        repo = _repo_of(str(found.html_url))
        read = read_items(gql, repo, int(found.number), since=since, is_committer=lambda login: committer(repo, login))
        left_out += not read
        # Work the bot did on someone else's item that nobody answered says nothing about it.
        items += [item for item in read if item.opened_by_bot or item.feedback or item.others or item.unread]
    items.sort(key=lambda item: (item.workflow, item.repo, item.number))
    logger.info(
        "Collected %d item(s) since %s (%d with something unread), left out %d of other workflows",
        len(items), since, sum(1 for item in items if item.unread), left_out,
    )
    filed, pull = filed_points(gh, agent_repo) if agent_repo else ((), None)
    return Collection(
        since=since, collected_at=now.isoformat(), items=tuple(items), left_out=left_out, filed=filed, pull=pull,
    )


def committers(gh: Any) -> Callable[[str, str], bool]:
    """Whether a login can push to a repository, each repository read once and each login checked once in it."""
    checks: dict[str, Callable[[str], bool]] = {}

    def is_committer(repo_full_name: str, login: str) -> bool:
        if repo_full_name not in checks:
            repo = retry_github_call(
                lambda: gh.get_repo(repo_full_name), retries=2, description=f"get {repo_full_name}",
            )
            checks[repo_full_name] = committer_check(repo)
        return checks[repo_full_name](login)

    return is_committer


def read_items(
    gql: GitHubGraphQLClient, repo_full_name: str, number: int, *, since: str, is_committer: Callable[[str], bool],
) -> tuple[Item, ...]:
    """What committers said and changed on one item since ``since``, as an item for each workflow it is about.

    One issue can carry two workflows' work: the detector files a test
    failure, and a CI fix is posted on it later. Feedback is about the
    workflow whose writing it follows, and what was said before the bot
    first wrote on someone else's item is not about the bot; a pull request
    from one of the bot's branches is that workflow's whole. Empty when the
    item is no reviewed workflow's.

    What cannot be read is named in ``Item.unread``, and what was read is
    kept: an item is not dropped for one page that failed.
    """
    owner, name = repo_full_name.split("/", 1)
    try:
        data = gql.execute(_ITEM_QUERY, {"owner": owner, "name": name, "number": number})
        node = data["repository"]["issueOrPullRequest"]
        if not node:
            raise ValueError("GitHub returned no such item")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Could not read %s#%d: %s", repo_full_name, number, exc)
        return (_unread_item(repo_full_name, number, f"the item: {exc}"),)
    bots = bot_logins()
    is_pull_request = node["__typename"] == "PullRequest"
    comments = list(node["comments"]["nodes"])
    body = str(node.get("body") or "")
    ours = _login(node["author"]) in bots
    # The detector's older issues were opened by GitHub Actions' account; their marker says whose they are.
    opened_by_bot = ours or ((node["author"] or {}).get("__typename") == "Bot" and bool(workflow_of("", [body])))
    branch = workflow_of(str(node.get("headRefName") or ""), ()) if ours and is_pull_request else ""
    events = sorted(
        (at, workflow)
        for at, text in ([(str(node["createdAt"]), body)] if opened_by_bot else []) + [
            (str(comment["createdAt"]), str(comment["body"] or ""))
            for comment in comments if _login(comment["author"]) in bots
        ]
        for workflow in [workflow_of("", [text])] if workflow
    )
    unread: list[str] = []
    if node["comments"]["pageInfo"]["hasPreviousPage"]:
        unread.append(f"comments before the last {_PAGE}")
    if not branch and not events:
        # The bot's comment may be among those not read: then whose the item is cannot be told.
        return (_unread_item(repo_full_name, number, "; ".join(unread)),) if unread else ()

    def about(at: str) -> str:
        """The workflow feedback made at ``at`` is about; "" before the bot wrote anything there."""
        return branch or next((workflow for when, workflow in reversed(events) if when <= at), "")

    said: list[tuple[str, Feedback]] = []
    said += [(_login(comment["author"]), _feedback("comment", comment, comment["createdAt"])) for comment in comments
             if _is_person(comment["author"], bots)]
    # On someone else's pull request, its reviews and commits are about their change, not the bot's.
    if is_pull_request and ours:
        reviews = node["reviews"]
        if reviews["pageInfo"]["hasPreviousPage"]:
            unread.append(f"reviews before the last {_PAGE}")
        said += [
            (_login(review["author"]), _feedback("review", review, review["submittedAt"], state=str(review["state"])))
            for review in reviews["nodes"]
            # A pending review is a draft only its author sees. A review with no text says nothing of its own: it is
            # kept only as the verdict over its comments, not as a comment-only review, nor as a plain approval or
            # request with no comments, whose item's outcome tells how it ended.
            if _is_person(review["author"], bots) and review["state"] != "PENDING"
            and (str(review["body"] or "").strip()
                 or (review["state"] != "COMMENTED" and review["comments"]["totalCount"]))
        ]
        said += _review_comments(gql, repo_full_name, number, str(node["url"]), bots, unread)
        commits = node["commits"]
        if commits["pageInfo"]["hasPreviousPage"]:
            unread.append(f"commits before the last {_PAGE}")
        said += [
            (login, Feedback(
                kind="commit", url=str(commit["url"]), author=login,
                created_at=str(commit["commit"]["committedDate"]), text=str(commit["commit"]["messageHeadline"]),
            ))
            for commit in commits["nodes"]
            for login in [_committed_by(commit)]
            if login and login not in bots and not _is_merge(commit)
        ]

    workflows = [branch] if branch else list(dict.fromkeys(workflow for _, workflow in events))
    feedback: dict[str, list[Feedback]] = {workflow: [] for workflow in workflows}
    others: Counter[str] = Counter()
    try:
        for login, said_item in said:
            workflow = about(said_item.created_at)
            if said_item.created_at < since or not workflow:
                continue
            if is_committer(login):
                feedback[workflow].append(said_item)
            else:
                others[workflow] += 1
    except (GithubException, OSError) as exc:
        # Whose word counts cannot be told: none of it is kept.
        unread.append(f"who can push to {repo_full_name}: {exc}")
        feedback = {workflow: [] for workflow in workflows}
        others.clear()
    return tuple(
        Item(
            repo=repo_full_name,
            number=number,
            url=str(node["url"]),
            title=str(node["title"]),
            is_pull_request=is_pull_request,
            workflow=workflow,
            # The workflow that opened it; another that wrote on it later did not.
            opened_by_bot=opened_by_bot and workflow == workflows[0],
            created_at=str(node["createdAt"]),
            outcome=_outcome(node, is_pull_request),
            closed_at=str(node.get("closedAt") or ""),
            feedback=tuple(sorted(feedback[workflow], key=lambda item: (item.created_at, item.url))),
            others=others[workflow],
            unread="; ".join(unread),
            unfinished=_unfinished(str(node.get("body") or "")) if is_pull_request else "",
        )
        for workflow in workflows
    )


def _unread_item(repo_full_name: str, number: int, unread: str) -> Item:
    """An item that could not be read far enough to tell whose it is, kept so the report says so."""
    return Item(
        repo=repo_full_name, number=number, url=f"https://github.com/{repo_full_name}/issues/{number}", title="",
        is_pull_request=False, workflow="", opened_by_bot=False, created_at="", outcome="", closed_at="",
        feedback=(), unread=unread,
    )


def _review_comments(
    gql: GitHubGraphQLClient, repo_full_name: str, number: int, url: str, bots: frozenset[str], unread: list[str],
) -> list[tuple[str, Feedback]]:
    """The people's comments in a pull request's review threads, with the file and line each is on."""
    try:
        threads = list_review_threads(gql, repo_full_name, number)
    except (ReviewRefused, RuntimeError, OSError) as exc:
        unread.append(f"review threads: {exc}")
        return []
    return [
        (comment.author_login, Feedback(
            kind="review comment",
            url=f"{url}#discussion_r{comment.database_id}",
            author=comment.author_login,
            created_at=comment.created_at,
            text=comment.body[:_TEXT_CHARS],
            path=thread.path,
            line=thread.line,
            hidden=_hidden(comment.body),
            truncated=len(comment.body) > _TEXT_CHARS,
        ))
        for thread in threads
        for comment in thread.comments
        if comment.is_human and comment.author_login not in bots
    ]


def _feedback(kind: str, node: dict[str, Any], created_at: Any, *, state: str = "") -> Feedback:
    body = str(node.get("body") or "")
    return Feedback(
        kind=kind,
        url=str(node["url"]),
        author=_login(node["author"]),
        created_at=str(created_at),
        text=body[:_TEXT_CHARS],
        state=state,
        hidden=_hidden(body),
        truncated=len(body) > _TEXT_CHARS,
    )


def _hidden(body: str) -> bool:
    """Whether ``body`` holds text its page does not show: an HTML comment."""
    return "<!--" in body


# The line a description's details open with when the fix was opened as a draft (``agent_fix.comment.verdict``).
# "Not proven" alone is also what the checks showed of a fix that was accepted: a draft's says which test is missing.
_UNFINISHED_RE = re.compile(
    r"^\*\*(Not approved by the bot's reviewer):\*\* |^\*\*(Not proven):\*\* no test here fails every run\b",
    re.MULTILINE,
)


def _unfinished(body: str) -> str:
    """What ``body``, a pull request's description, says its fix did not get past; "" for one opened for review."""
    said = _UNFINISHED_RE.search(body)
    return (said.group(1) or said.group(2)) if said else ""


def _outcome(node: dict[str, Any], is_pull_request: bool) -> str:
    if node["state"] == "OPEN":
        return "open"
    if is_pull_request:
        return "merged" if node["merged"] else "closed"
    reason = str(node.get("stateReason") or "COMPLETED")
    return reason.lower().replace("_", " ")


def _login(author: dict[str, Any] | None) -> str:
    return str((author or {}).get("login") or "")


def _is_person(author: dict[str, Any] | None, bots: frozenset[str]) -> bool:
    """Whether ``author`` is a person: not a deleted account, an App, or the bot."""
    login = _login(author)
    return bool(login) and (author or {}).get("__typename") == "User" and login not in bots


def _committed_by(commit: dict[str, Any]) -> str:
    """Who made ``commit`` on the branch: its committer, not its author.

    A backport keeps its upstream author, so the author of most commits on
    a sweep is someone who never touched it. A change made on GitHub's
    page, an edit or an applied suggestion, is committed by GitHub itself
    for the person who made it, its author, at the moment it was written. A
    rebase on GitHub's page also commits as GitHub, but keeps each commit's
    older authoring time and author: nobody made those commits there. A
    commit the bot wrote that someone moved, rebasing the branch, is still
    the bot's. "" when the committer is no person's account: the bot
    commits as an address, not as a user.
    """
    details = commit["commit"]
    author = details.get("author") or {}
    if author.get("email") in (COMMIT_EMAIL, LEGACY_COMMIT_EMAIL):
        return ""
    committer = details.get("committer") or {}
    if committer.get("email") == _GITHUB_WEB_EMAIL:
        made_there = details.get("authoredDate") == details.get("committedDate")
        return _login(author.get("user")) if made_there else ""
    return _login(committer.get("user"))


def _repo_of(html_url: str) -> str:
    """``owner/name`` from an issue's or pull request's page, without a request for its repository."""
    owner, name = html_url.removeprefix("https://github.com/").split("/")[:2]
    return f"{owner}/{name}"


def _is_merge(commit: dict[str, Any]) -> bool:
    """A merge of another branch into the bot's, which carries no correction of its own."""
    details = commit["commit"]
    return int(details["parents"]["totalCount"]) > 1 or bool(_MERGE_SUBJECT_RE.match(str(details["messageHeadline"])))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="where to write the collection, as JSON")
    args = parser.parse_args(argv)
    configure_logging()
    token = os.environ["TARGET_TOKEN"]
    collection = collect(
        Github(auth=Auth.Token(token)), GitHubGraphQLClient(token), now=datetime.now(timezone.utc), weeks=WEEKS,
        agent_repo=os.environ.get("GITHUB_REPOSITORY", ""),
    )
    save(args.out, collection)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
