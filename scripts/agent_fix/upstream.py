"""Fix a release branch's failure on the default branch first.

A backport sweep's failure that no upstream change fixes, in a test the
default branch shares, is fixed there: after the release branch's fix, a
second fix job, the default branch's own CI job (or the bot's runner, when
it cannot host a fix), writes the fix for it
(``engine.prepare_upstream``), and :func:`publish` opens it as a pull request
into the default branch. The sweep PR is told to backport it
once it merges. There is one such pull request a failing test, whichever
release branches fail it. A fix for a test the default branch does not have,
or that the agent finds the default branch does not need, is the release
branch's own, and goes to its CI-sweep PR as before.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import replace
from itertools import islice
from typing import Any, Callable, Iterable

from github.GithubException import GithubException

from scripts.agent_fix.comment import DETAILS, candidate_context, folded, opening, prose, verdict
from scripts.agent_fix.issue_state import open_linked_prs
from scripts.agent_fix.models import (
    FailedTest,
    FixCandidate,
    FixResult,
    FixTarget,
    FixTask,
    OpenFix,
    ResultKind,
    TargetKind,
)
from scripts.agent_fix.policy import FIX_BRANCH_PREFIX
from scripts.agent_fix.prior_fixes import _CALL_RE, _DEFINITION_RE, _LOG_PATH_RE
from scripts.agent_fix.push import PushFailed, PushRefused, commit_message, push_candidate
from scripts.ai.claude_code import assisted_by
from scripts.backport.pr_creator import create_pull_from_push_repo
from scripts.common.github_client import retry_github_call
from scripts.common.identity import APP_LOGIN, SIGN_BEFORE_MERGE

logger = logging.getLogger(__name__)

BRANCH_PREFIX = f"{FIX_BRANCH_PREFIX}upstream/"
# Where these branches were before the package was renamed. A pull request
# from there still answers for its test: open, merged or turned down.
_EARLIER_BRANCH_PREFIX = "agent/ci-fix/upstream/"
# Whose pull requests ``bot_pulls`` lists.
BOT_LOGIN = f"{APP_LOGIN}[bot]"

# Open pull requests the fix agent is shown, and how much of each diff.
_MAX_OPEN_FIXES = 5
_MAX_DIFF_CHARS = 6_000


def branch_for(tests: tuple[FailedTest, ...]) -> str:
    """The one branch for a fix of ``tests``' first test, whichever release branch failed it."""
    test = tests[0]
    return BRANCH_PREFIX + hashlib.sha256(f"{test.file}\0{test.name}".encode()).hexdigest()[:16]


def fixed_tests(branch: str, tests: Iterable[FailedTest]) -> tuple[FailedTest, ...]:
    """The one of ``tests`` that ``branch`` is the fix branch of (:func:`branch_for`), or none.

    The name is a digest of the test, so it does not say which: it can only
    be matched against the tests a checkout has. That names the test a pull
    request was made for from nothing a person can edit.
    """
    if not branch.startswith((BRANCH_PREFIX, _EARLIER_BRANCH_PREFIX)):
        return ()
    named = BRANCH_PREFIX + branch.rsplit("/", 1)[-1]
    return next(((test,) for test in tests if branch_for((test,)) == named), ())


def _author_query(bot_login: str) -> str:
    """The search qualifier for ``bot_login``'s pull requests: an App's is ``app/<slug>``."""
    return f"app/{bot_login.removesuffix('[bot]')}" if bot_login.endswith("[bot]") else bot_login


_PULLS_QUERY = """
query($search: String!, $after: String) {
  search(query: $search, type: ISSUE, first: 100, after: $after) {
    nodes { ... on PullRequest { number headRefName } }
    pageInfo { hasNextPage endCursor }
  }
}
"""
# The most pages of that search read for one answer: GitHub's search stops at 1,000 results anyway.
_MAX_SEARCH_PAGES = 10


def bot_pulls(
    repo: Any, bot_login: str, branch: str, *, enough: Callable[[list[dict[str, Any]]], bool] | None = None,
) -> list[dict[str, Any]]:
    """``bot_login``'s open pull requests into ``branch``, the most recently updated first.

    Each with its number and the branch it is from (``headRefName``). The
    search is for the bot's own, so other people's pull requests, however
    many, push none of them out. The bot's own kinds share it, though: with
    ``enough``, pages are read until it says the pull requests so far are
    enough (or ``_MAX_SEARCH_PAGES`` are read); without it, the first page.
    """
    search = f"repo:{repo.full_name} is:pr is:open base:{branch} author:{_author_query(bot_login)} sort:updated-desc"
    pulls: list[dict[str, Any]] = []
    after = None
    for _page in range(_MAX_SEARCH_PAGES):
        _headers, answer = retry_github_call(
            lambda: repo.requester.graphql_query(_PULLS_QUERY, {"search": search, "after": after}),
            retries=2,
            description=f"list the bot's open PRs into {branch}",
        )
        # Read as it is: an answer without them must not pass for the bot having none.
        found = answer["data"]["search"]
        pulls += list(found["nodes"])
        if enough is None or enough(pulls) or not found["pageInfo"]["hasNextPage"]:
            break
        after = found["pageInfo"]["endCursor"]
    return pulls


# --- the open pull requests a fix is shown ----------------------------------


def fix_base(task: FixTask) -> str:
    """The branch ``task``'s fix is to be merged into: the default branch for a sweep's own fix, else the one that failed."""
    return task.target.upstream_branch or task.failure.base_branch


def find_open_fixes(gh: Any, task: FixTask, tests: tuple[FailedTest, ...]) -> tuple[OpenFix, ...]:
    """Open pull requests into the branch a fix is for that name a failing test or close its detector issue.

    The branch is the default branch for a sweep's failure, and otherwise
    the branch that failed. One of them may already fix the failure: a sweep
    then waits for it, and no second pull request is opened for one defect.
    The bot's own branch for this task is not another pull request. When
    they cannot be listed, the agent is shown none.
    """
    try:
        return open_fixes(gh, task, tests)
    except Exception as exc:  # noqa: BLE001 - without them the agent simply is not shown any
        logger.warning("Could not list the open pull requests into %s: %s", fix_base(task), exc)
        return ()


def open_fixes(gh: Any, task: FixTask, tests: tuple[FailedTest, ...]) -> tuple[OpenFix, ...]:
    """``find_open_fixes``, raising when they cannot be listed: for a caller that has an earlier list to keep."""
    repo_full_name, branch = task.failure.repo_full_name, fix_base(task)
    numbers: dict[int, None] = {}
    for test in tests:
        phrase = test.name or test.unit
        query = f'repo:{repo_full_name} is:pr is:open base:{branch} "{phrase}"'
        # A search is at most 256 characters, and a quote would end the phrase.
        if not phrase or '"' in phrase or len(query) > 256:
            continue
        numbers.update(dict.fromkeys(int(item.number) for item in retry_github_call(
            lambda: list(islice(gh.search_issues(query), _MAX_OPEN_FIXES)),
            retries=2, description=f"search open PRs naming {phrase}",
        )))
    repo = gh.get_repo(repo_full_name)
    for issue, parsed in _open_detector_issues(repo):
        if any(test in parsed.failed_tests for test in tests):
            numbers.update(dict.fromkeys(open_linked_prs(issue)))
    named = {test.file for test in tests}
    fixes = []
    for number in islice(numbers, _MAX_OPEN_FIXES):
        pull = retry_github_call(lambda: repo.get_pull(number), retries=2, description=f"get #{number}")
        if str(getattr(pull, "state", "") or "") != "open" or str(pull.base.ref) != branch:
            continue
        if task.target.branch and str(getattr(getattr(pull, "head", None), "ref", "") or "") == task.target.branch:
            continue
        files = retry_github_call(lambda: list(pull.get_files()), retries=2, description=f"list #{number}'s files")
        chosen = [file for file in files if file.filename in named] or files
        diff = "\n".join(f"--- a/{file.filename}\n+++ b/{file.filename}\n{file.patch or ''}" for file in chosen)
        fixes.append(OpenFix(number=number, title=str(pull.title), diff=diff[:_MAX_DIFF_CHARS]))
    return tuple(fixes)


# Where a failure's cause is when it is not in the failing test's own file: the helpers tests share, and the server.
_SHARED_ROOTS = ("tests/support/", "src/")


def _shared_files(job_log: str) -> set[str]:
    """The files under ``tests/support/`` and ``src/`` that ``job_log`` names with a line number.

    Read as ``prior_fixes.paths_in_log`` reads them, without the checkout it
    looks each up in: the plan has none, and a path that no file has is in
    no pull request.
    """
    named = set()
    for match in _LOG_PATH_RE.finditer(job_log or ""):
        printed = match.group(1)
        if "/" not in printed:
            # The server builds inside src/, so gcc and valgrind print bare names.
            named.add(f"src/{printed}")
        for root in _SHARED_ROOTS:
            at = printed.rfind(root)
            if at == 0 or (at > 0 and printed[at - 1] == "/"):
                named.add(printed[at:])
    return named


def find_file_changes(
    gh: Any, task: FixTask, tests: tuple[FailedTest, ...], job_log: str, vouched: Callable[[str], bool],
) -> tuple[OpenFix, ...]:
    """Open pull requests into the branch ``task``'s fix is for, anyone's, that change a file its failure names.

    A failing test's file, or one under ``tests/support/`` or ``src/`` that
    the log names. For the session, with the ones found by the test's name
    (:func:`find_open_fixes`): a pull request that already makes the fix
    need not name the test, and one to a helper that many tests share names
    none. The ones that change a failing test's own file come first.

    Anyone can open a pull request that changes such a file, so only one
    whose author ``vouched`` accepts (a committer, the bot) keeps its title
    and its diff to those files. Anyone else's is its number and the files
    (``OpenFix.where``), which the failure already names: nothing its author
    wrote reaches the session. The bot's own branch for this task is not
    another pull request. When they cannot be read, none are found.
    """
    failing = {test.file for test in tests if test.file}
    files = failing | _shared_files(job_log)
    branch = fix_base(task)
    if not files:
        return ()
    try:
        repo = gh.get_repo(task.failure.repo_full_name)
        sharing = _sharing_a_file(
            repo, branch, files.__contains__, lambda pull: pull["headRefName"] != task.target.branch,
        )
        # A file of helpers is in many pull requests: one that changes a failing test's own file is shown before them.
        sharing.sort(key=lambda pull: not any(file["path"] in failing for file in pull["files"]["nodes"]))
        changes: list[OpenFix] = []
        for pull in sharing[:_MAX_OPEN_FIXES]:
            number = int(pull["number"])
            shared = sorted(file["path"] for file in pull["files"]["nodes"] if file["path"] in files)
            title = diff = ""
            if vouched(_author(pull)):
                theirs = retry_github_call(
                    lambda: list(repo.get_pull(number).get_files()), retries=2, description=f"list #{number}'s files",
                )
                title = str(pull["title"])
                diff = "".join(_file_diff(file) for file in theirs if file.filename in files)
            changes.append(OpenFix(
                number=number, title=title, diff=diff[:_MAX_DIFF_CHARS],
                where=", ".join(f"`{path}`" for path in shared[:_MAX_PLACES]),
            ))
        return tuple(changes)
    except Exception as exc:  # noqa: BLE001 - without them the agent is shown the ones found by name
        logger.warning("Could not read the open pull requests into %s: %s", branch, exc)
        return ()


# --- the open pull requests that change what a labelled issue's change does ---


_OPEN_PULLS_QUERY = """
query($owner: String!, $name: String!, $branch: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, baseRefName: $branch, first: 100, after: $after,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { number title headRefName author { __typename login } files(first: 100) { nodes { path } } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
# Of the pull requests that share a file, how many have their diffs read; and how many places of one are named.
_MAX_SHARING_A_FILE = 20
_MAX_PLACES = 3
# What git writes after a hunk's line numbers: the line it found above the hunk, a function's first in C.
_HUNK_RE = re.compile(r"@@ [^@]* @@ ?(.*)")
_C_SOURCE = (".c", ".h", ".cc", ".cpp", ".hpp")
# A statement that reads like a function's first line when it starts in column 0.
_NOT_A_FUNCTION = frozenset({"if", "for", "while", "switch", "return", "sizeof"})


def changed_places(patch: str) -> set[tuple[str, str]]:
    """Where ``patch`` changes product source: each file, with the function git names above a hunk of it.

    The function is "" where git names nothing above a hunk, as in a file of
    data: the place is then the file's own lines. Git names the function
    that starts above the hunk's first line, context included, so a hunk
    whose context reaches back past a function's own first line is named
    for the one before it: a function that starts inside the hunk, before a
    changed line, is that line's. Test files are left out: two changes that
    each add a test to one file do not change the same behaviour.
    """
    # Imported here: the engine imports this module, for the test a fix branch was made for.
    from scripts.agent_fix.engine import _hunk_lines, is_test_path

    places = set()
    place = ""
    for path, line in _hunk_lines(patch):
        if is_test_path(path):
            continue
        heading = _HUNK_RE.match(line)
        if heading is not None:
            function = _CALL_RE.search(heading.group(1))
            place = function.group(1) if function else heading.group(1).strip()
            continue
        text = line[1:]
        starts = _DEFINITION_RE.match(text) if path.endswith(_C_SOURCE) and ";" not in text else None
        if starts is not None and starts.group(1) not in _NOT_A_FUNCTION:
            place = starts.group(1)
        # A blank line or a comment changes no behaviour, and one above a function is not in the one before it.
        if line.startswith(("+", "-")) and text.strip() and not text.strip().startswith(("//", "/*", "*")):
            places.add((path, place))
    return places


def find_overlapping_changes(gh: Any, task: FixTask, patch: str) -> tuple[OpenFix, ...]:
    """Open pull requests into ``task``'s branch, anyone's, that change code ``patch`` changes too.

    The same function of the same file, or the same file where git names no
    function. A file in common is not the same code. The pull request opened
    for ``patch`` names them (``publish._change_body``), and none of them
    keeps it from being opened: which of two changes to one function is
    right is a reviewer's to say. Each is its number and the place, in the
    words of ``patch``'s own hunks: no title or diff of theirs is kept.
    """
    places = changed_places(patch)
    files = {path for path, _function in places}
    return _open_changes(gh, task, files.__contains__, lambda path, function: (path, function) in places)


def find_named_changes(gh: Any, task: FixTask, vouched: Callable[[str], bool]) -> tuple[OpenFix, ...]:
    """Open pull requests into ``task``'s branch, anyone's, that change code its labelled issue names.

    For the session that makes the change, before there is a change to
    compare with: a file the issue or a committer's comment on it names, in a
    function it names too, or in that file's own lines where git names no
    function. A file the issue names is not enough by itself, or an issue
    about a large file would be shown every pull request to it.

    Anyone can open a pull request that changes what an issue names, so only
    one whose author ``vouched`` accepts (a committer, the bot) keeps its
    title and diff. Anyone else's is its number and the place, which is in
    words the issue already has: nothing its author wrote reaches the session.
    """
    request = task.request
    if request is None:
        raise ValueError("only a labelled issue names the code it is about")
    text = "\n".join((request.title, request.body, *request.comments))

    def named(_path: str, function: str) -> bool:
        return not function or re.search(rf"\b{re.escape(function)}\b", text) is not None

    return _open_changes(gh, task, lambda path: path in text, named, vouched)


def _open_changes(
    gh: Any,
    task: FixTask,
    in_file: Callable[[str], bool],
    in_place: Callable[[str, str], bool],
    vouched: Callable[[str], bool] | None = None,
) -> tuple[OpenFix, ...]:
    """The open pull requests into ``task``'s branch that change a place ``in_place`` accepts.

    Only one that changes a file ``in_file`` accepts has its diff read. The
    most recently updated come first, each with the places named
    (``OpenFix.where``), and with its title and its diff to those files when
    ``vouched`` accepts its author's login. When they cannot be read, none
    are found: the change is made and opened all the same.
    """
    repo_full_name, branch = task.failure.repo_full_name, task.failure.base_branch
    try:
        repo = gh.get_repo(repo_full_name)
        changes: list[OpenFix] = []
        for pull in _sharing_a_file(repo, branch, in_file, lambda pull: pull["headRefName"] != task.target.branch):
            number = int(pull["number"])
            files = retry_github_call(
                lambda: list(repo.get_pull(number).get_files()), retries=2, description=f"list #{number}'s files",
            )
            diffs = {file.filename: _file_diff(file) for file in files if in_file(file.filename)}
            places = sorted(
                place for diff in diffs.values() for place in changed_places(diff) if in_place(*place)
            )
            if not places:
                continue
            where = ", ".join(
                f"`{function}` in `{path}`" if function else f"`{path}`" for path, function in places[:_MAX_PLACES]
            )
            title = diff = ""
            if vouched is not None and vouched(_author(pull)):
                title = str(pull["title"])
                diff = "".join(diffs[path] for path in dict.fromkeys(path for path, _function in places))
            changes.append(OpenFix(number=number, title=title, diff=diff[:_MAX_DIFF_CHARS], where=where))
            if len(changes) == _MAX_OPEN_FIXES:
                break
        return tuple(changes)
    except Exception as exc:  # noqa: BLE001 - without them the change is made and opened all the same
        logger.warning("Could not read the open pull requests into %s: %s", branch, exc)
        return ()


def _sharing_a_file(
    repo: Any, branch: str, in_file: Callable[[str], bool], wanted: Callable[[dict[str, Any]], bool],
) -> list[dict[str, Any]]:
    """The open pull requests into ``branch`` that ``wanted`` accepts and that change a file ``in_file`` accepts.

    The most recently updated first, and at most ``_MAX_SHARING_A_FILE`` of them.
    """
    owner, name = repo.full_name.split("/", 1)
    sharing: list[dict[str, Any]] = []
    after = None
    for _page in range(_MAX_SEARCH_PAGES):
        _headers, answer = retry_github_call(
            lambda: repo.requester.graphql_query(
                _OPEN_PULLS_QUERY, {"owner": owner, "name": name, "branch": branch, "after": after},
            ),
            retries=2, description=f"list the open PRs into {branch}",
        )
        # Read as it is: an answer without them must not pass for there being none.
        found = answer["data"]["repository"]["pullRequests"]
        sharing += [
            pull for pull in found["nodes"]
            if wanted(pull)
            # GitHub gives no files for a pull request whose diff it cannot compute.
            and any(in_file(file["path"]) for file in (pull["files"] or {}).get("nodes") or ())
        ]
        if len(sharing) >= _MAX_SHARING_A_FILE or not found["pageInfo"]["hasNextPage"]:
            break
        after = found["pageInfo"]["endCursor"]
    return sharing[:_MAX_SHARING_A_FILE]


_OLD_LINE_RE = re.compile(r"@@ -(\d+)")
SAME_LINES = (
    "#{number}, an open pull request into `{branch}`, already rewrites lines of `{path}` that this fix "
    "rewrites, so no second pull request was opened: the two are one change or they conflict. If that one "
    "does not fix this failure, it is the place to say so."
)


def rewritten_lines(patch: str) -> set[tuple[str, int]]:
    """The lines of its base that ``patch`` takes out or rewrites: each with its file and its number there.

    Not where it only adds lines: two changes that each add a test to one
    file rewrite nothing of each other's.
    """
    # Imported here: the engine imports this module, for the test a fix branch was made for.
    from scripts.agent_fix.engine import _hunk_lines

    lines = set()
    at = 0
    for path, line in _hunk_lines(patch):
        start = _OLD_LINE_RE.match(line)
        if start is not None:
            at = int(start.group(1))
        elif line.startswith("-"):
            lines.add((path, at))
            at += 1
        elif not line.startswith(("+", "\\")):
            at += 1
    return lines


def open_pull_rewriting(gh: Any, task: FixTask, branch: str, patch: str, *, head: str = "") -> tuple[int, str]:
    """The open pull request into ``branch``, anyone's, that rewrites a line ``patch`` rewrites, with the file.

    ``(0, "")`` when none does. A fix has one pull request, and a failing
    test's name does not say which: two tests that fail on one check each
    get a fix to that check, and a person's pull request that already makes
    the change may name neither test. Two changes that rewrite the same line
    are one change or they conflict, so the second is not opened
    (``SAME_LINES``), whoever opened the first and whatever it was opened
    for: which of the two is right is said there. Of that pull request only
    its number is kept. Not the pull request from ``head``, which is this
    fix's own. Lines are numbered as each change's own base has them, so a
    file that changed between the two bases hides what they share, and the
    second is then opened as before. So it is when the pull requests cannot
    be read.
    """
    mine = rewritten_lines(patch)
    files = {path for path, _line in mine}
    if not mine:
        return 0, ""
    try:
        repo = gh.get_repo(task.failure.repo_full_name)
        for pull in _sharing_a_file(repo, branch, files.__contains__, lambda pull: pull["headRefName"] != head):
            number = int(pull["number"])
            theirs = retry_github_call(
                lambda: list(repo.get_pull(number).get_files()), retries=2, description=f"list #{number}'s files",
            )
            shared = sorted(
                path for file in theirs if file.filename in files
                for path, line in rewritten_lines(_file_diff(file)) if (path, line) in mine
            )
            if shared:
                return number, shared[0]
    except Exception as exc:  # noqa: BLE001 - without them the fix is opened all the same
        logger.warning("Could not read the open pull requests into %s: %s", branch, exc)
    return 0, ""


def _author(pull: dict[str, Any]) -> str:
    """Who opened ``pull``, as the REST API names them; "" for an account that is gone.

    GraphQL names an App by its slug, which a person may have as a login too:
    only an author it says is a bot is ``slug[bot]``.
    """
    author = pull.get("author") or {}
    login = str(author.get("login") or "")
    return f"{login}[bot]" if login and author.get("__typename") == "Bot" else login


def _file_diff(file: Any) -> str:
    """One file of a pull request as a diff of its own, from the hunks the API gives for it."""
    path = str(file.filename)
    hunks = str(file.patch or "").rstrip("\n")
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunks}\n"


# --- publication --------------------------------------------------------------


def open_fix_result(task: FixTask, candidate: FixCandidate) -> FixResult:
    """A refusal because an open pull request into the default branch fixes it: that pull request, to backport."""
    return FixResult(
        kind=ResultKind.SUGGESTED,
        summary=f"#{candidate.open_fix}, open on {task.target.upstream_branch}, fixes it.",
        task=task, candidate=candidate, pr_number=candidate.open_fix, open_upstream=True,
    )


def publish(gh: Any, task: FixTask, candidate: FixCandidate, *, git_env: dict[str, str]) -> FixResult:
    """A sweep's own fix that was run on the default branch: a pull request into it.

    The bot's pull request for the same test is that fix, whether it is open
    or merged (it is to be backported); one that was closed unmerged turned
    the fix down.
    """
    failure, target, branch = task.failure, task.target, task.target.upstream_branch
    if candidate.upstream_refusal:
        return FixResult(kind=ResultKind.REFUSED, summary=candidate.upstream_refusal, task=task, candidate=candidate)
    run = candidate.upstream
    if run is None:
        raise ValueError("only a fix run on the default branch is opened into it")
    head = branch_for(run.tests)
    try:
        repo = gh.get_repo(failure.repo_full_name)
        owner = target.repo_full_name.split("/", 1)[0]
        for name in (head, _EARLIER_BRANCH_PREFIX + head.removeprefix(BRANCH_PREFIX)):
            earlier = _pull_from(repo, f"{owner}:{name}")
            if earlier is not None:
                return _earlier(task, candidate, earlier)
        number, path = open_pull_rewriting(gh, task, branch, on_upstream(candidate).patch, head=head)
        if number:
            # As for the bot's pull request for the same test: the sweep waits for that one's backport.
            return FixResult(kind=ResultKind.SUGGESTED, task=task, candidate=candidate, pr_number=number,
                             summary=SAME_LINES.format(number=number, branch=branch, path=path),
                             open_upstream=True, same_lines=path)
        _delete_branch(repo, head)
    except Exception as exc:  # noqa: BLE001 - retry can recover GitHub API failures
        return FixResult(kind=ResultKind.FAILED, task=task, candidate=candidate,
                         summary=f"The pull request into {branch} could not be prepared: {exc}")
    pushed = FixTarget(
        kind=TargetKind.DRAFT_PR, repo_full_name=target.repo_full_name,
        base_repo_full_name=failure.repo_full_name, branch=head, expected_sha=run.sha,
    )
    try:
        commit_sha = push_candidate(on_upstream(candidate), pushed, git_env=git_env)
    except PushRefused as exc:
        return FixResult(kind=ResultKind.REFUSED, summary=str(exc), task=task, candidate=candidate)
    except PushFailed as exc:
        return FixResult(kind=ResultKind.FAILED, summary=str(exc), task=task, candidate=candidate)
    try:
        pull = retry_github_call(
            lambda: create_pull_from_push_repo(
                repo, base_repo=failure.repo_full_name, push_repo=target.repo_full_name,
                title=commit_message(on_upstream(candidate)).splitlines()[0], body=_body(task, candidate),
                head_branch=head, base_branch=branch, draft=bool(run.draft_why),
            ),
            retries=2, description=f"open the PR from {head}",
        )
    except Exception as exc:  # noqa: BLE001 - the next attempt pushes the branch again
        return FixResult(kind=ResultKind.FAILED, task=task, candidate=candidate, commit_sha=commit_sha,
                         summary=f"The fix is on {head} ({commit_sha[:12]}), but its PR could not be opened: {exc}")
    return FixResult(
        kind=ResultKind.OPENED,
        summary=(
            f"Opened #{int(pull.number)} into {branch} as a draft. {run.draft_why}" if run.draft_why
            else f"Opened #{int(pull.number)} into {branch} with the fix."
        ),
        task=task, candidate=candidate, commit_sha=commit_sha, pr_number=int(pull.number),
        pr_url=str(getattr(pull, "html_url", "") or ""), open_upstream=True,
    )


def _earlier(task: FixTask, candidate: FixCandidate, pull: Any) -> FixResult:
    """The result when the bot already has a pull request for this test."""
    number, branch = int(pull.number), task.target.upstream_branch
    if getattr(pull, "merged_at", None):
        return FixResult(kind=ResultKind.SUGGESTED, task=task, candidate=candidate, pr_number=number,
                         summary=f"#{number} fixes it on {branch}; it is to be backported to {task.failure.base_branch}.")
    if str(getattr(pull, "state", "") or "") != "open":
        return FixResult(kind=ResultKind.REFUSED, task=task, candidate=candidate, summary=(
            f"#{number}, the bot's fix for this test on {branch}, was closed without merging."
        ))
    # A draft is the bot's pull request for the test all the same: one for a defect.
    what = "a draft open" if getattr(pull, "draft", False) is True else "open"
    return FixResult(kind=ResultKind.SUGGESTED, task=task, candidate=candidate, pr_number=number,
                     summary=f"#{number}, {what} on {branch}, fixes it.", open_upstream=True)


def _pull_from(repo: Any, head: str) -> Any | None:
    """The pull request from ``head`` (``owner:branch``), whatever its state, or None."""
    found = retry_github_call(
        lambda: list(islice(repo.get_pulls(state="all", head=head), 1)),
        retries=2, description=f"find the PR from {head}",
    )
    return found[0] if found else None


def _delete_branch(repo: Any, branch: str) -> None:
    """Delete ``branch``, an earlier attempt's push whose pull request was never opened."""
    try:
        ref = repo.get_git_ref(f"heads/{branch}")
    except GithubException as exc:
        if exc.status == 404:
            return
        raise
    logger.info("Deleting %s, pushed by an earlier attempt that opened no PR", branch)
    ref.delete()


def _open_detector_issues(repo: Any) -> list[tuple[Any, Any]]:
    # Imported here: the issues front door imports publish, which imports this module.
    from scripts.agent_fix.issues import open_detector_issues

    return open_detector_issues(repo, BOT_LOGIN, limit=100)


def on_upstream(candidate: FixCandidate) -> FixCandidate:
    """``candidate`` as it is on the default branch: the fix the agent wrote there, and what it said of it."""
    run = candidate.upstream
    if run is None:
        raise ValueError("the fix was not made for the default branch")
    return replace(
        candidate, patch=run.patch, changed_paths=run.changed_paths, title=run.title or candidate.title,
        summary=run.summary, root_cause=run.root_cause, reasoning=run.reasoning,
        verification=run.verification, validation=run.validation, draft_why=run.draft_why,
    )


def _body(task: FixTask, candidate: FixCandidate) -> str:
    failure, run, branch = task.failure, candidate.upstream, task.target.upstream_branch
    assert run is not None
    release = failure.base_branch
    tests = " and ".join(f"`{test.name}`" if test.name else f"`{test.file}`" for test in run.tests)
    made = on_upstream(candidate)
    lines = [
        *opening(made),
        DETAILS,
        "",
        f"{tests} failed in `{prose(failure.job_name, 300)}` on `{release}` ([run]({failure.run_url})). "
        f"No change on `{branch}` fixes it, so the fix is made here first, and backported to `{release}` once "
        "it merges.",
        "",
        *verdict(made),
        *folded(candidate_context(made, include_reasoning=True)),
    ]
    if candidate.patch and run.patch != candidate.patch:
        if candidate.draft_why:
            # It passed its tests there and not its last round: said where it is shown.
            lines += [f"The fix made on `{release}` is below. {prose(candidate.draft_why, 600)}", ""]
        lines += [f"<details><summary>The fix made on <code>{release}</code></summary>", "",
                  "```diff", candidate.patch.rstrip("\n"), "```", "", "</details>", ""]
    lines += [
        "---",
        "",
        "<sub>Prepared by the CI agent, which never merges. This PR's CI and a maintainer's review decide.</sub>",
        "",
        SIGN_BEFORE_MERGE,
        "",
        # Last, where a trailer is: the description is the squash commit's message.
        assisted_by(),
    ]
    return "\n".join(lines)

