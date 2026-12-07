"""Nobody but a person signs the bot's commits off (scripts/common/identity.py)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.agent_fix import upkeep
from scripts.backport import ci_sweep, onboarding
from scripts.backport.models import BackportPRContext
from scripts.backport.pr_creator import BackportPRCreator
from scripts.backport.sweep_models import BranchSweepResult
from scripts.backport.sweep_reporting import build_pr_body
from scripts.backport.utils import pr_numbers_from_commit_messages
from scripts.common.identity import (
    ACTIONS_EMAIL,
    ACTIONS_NAME,
    AUTHOR_EMAILS,
    BOT_NAME,
    COMMIT_EMAIL,
    COMMIT_NAME,
    LEGACY_COMMIT_EMAIL,
    assisted_by,
    take_ownership,
)
from scripts.common.proc import commit_env

_MODEL = "claude-fable-5-2"
_PERSON = "Jane Doe <jane@example.com>"
_BACKPORT = BackportPRContext(1, "A fix", "https://x/1", "", "9.0", ["a" * 40])
_PROJECT = onboarding.ProjectMatch(23, "Valkey 9.2 backports", "https://x/23")
_BRANCH = "agent/fix/issue-7-500"
# The lookup the footer makes: the pull request's first commit, as GitHub lists it, when the checkout is at the
# pull request's head, and nothing otherwise.
_LOOKUP = (
    'gh pr view --json commits,headRefOid '
    '--jq "select(.headRefOid == \\"$(git rev-parse HEAD)\\") | .commits[0].oid"'
)
# Every identity the bot authors a commit as: the App, the bot before it, and the registry edit's.
_BOTS = [(COMMIT_NAME, COMMIT_EMAIL), (BOT_NAME, LEGACY_COMMIT_EMAIL), (ACTIONS_NAME, ACTIONS_EMAIL)]
# Authors that are not the bot, and stay: a person, another App, and an address that only starts like the bot's.
_UPSTREAM = "Up Stream <up@example.com>"
_OTHER_APP = "dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>"
_LOOKALIKE = f"Look Alike <{COMMIT_EMAIL}.example.org>"


def test_the_trailer_names_the_app_and_the_model_and_nothing_else() -> None:
    assert assisted_by(_MODEL) == "Assisted-by: valkeyrie-ops:claude-fable-5-2"


@pytest.mark.parametrize("model", [
    "", "<synthetic>", "claude fable", "fable\nSigned-off-by: A <a@x>", "-fable",
    "arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/abc",
])
def test_a_commit_is_not_given_a_trailer_that_names_no_model(model: str) -> None:
    with pytest.raises(ValueError, match="names the model"):
        assisted_by(model)


def test_the_footer_gives_one_command_for_every_pull_request() -> None:
    footer = take_ownership()

    assert "the bot does not sign the DCO, because only a person can" in footer
    assert footer.count("```") == 2 and _LOOKUP in _commands()
    # What to do about a merge commit is said before the command, which is copied without reading on.
    assert footer.index("If the branch has a merge commit") < footer.index("```sh")
    # The docs show the command exactly as it is printed.
    docs = Path(__file__).resolve().parent.parent / "docs" / "backport.md"
    assert f"```sh\n{_commands()}\n```" in docs.read_text(encoding="utf-8")


@pytest.mark.parametrize("body", [
    ci_sweep.body("9.0", 7, []),
    build_pr_body(BranchSweepResult("9.0")),
    BackportPRCreator.build_pr_body(_BACKPORT, False, None),
    onboarding._pr_body("valkey-io/valkey", "9.2", _PROJECT, 17),
])
def test_a_pull_request_the_backports_open_says_how_to_take_it_over(body: str) -> None:
    assert body.count(take_ownership()) == 1
    assert "sign-off" not in body


def _commands() -> str:
    """The footer's command, as a committer copies it."""
    return take_ownership().split("```sh\n")[1].split("\n```")[0]


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env,
    ).stdout.strip()


def _commit(repo: Path, name: str, message: str, env: dict[str, str], author: str = "") -> None:
    """A commit that adds the file ``name``, or an empty one; by the committer ``env`` names, or by ``author``."""
    if name:
        (repo / name).write_text(f"{name}\n", encoding="utf-8")
        _git(repo, "add", name)
    _git(repo, "commit", "-q", "--allow-empty", "-m", message, *([f"--author={author}"] if author else []), env=env)


def _log(repo: Path, fmt: str, revisions: str = f"origin/unstable..origin/{_BRANCH}") -> list[str]:
    return _git(repo, "log", "--reverse", f"--format={fmt}", revisions).splitlines()


def _as_github(repo: Path) -> SimpleNamespace:
    """The pull request's commits as GitHub lists them: what ``upkeep.taken_over`` reads."""
    commits = [
        SimpleNamespace(commit=SimpleNamespace(committer=SimpleNamespace(email=email))) for email in _log(repo, "%ce")
    ]
    return SimpleNamespace(number=77, get_commits=lambda: commits, get_reviews=lambda: [])


# A stand-in for ``gh``, which takes exactly the lookup the footer makes and answers it from the remote as GitHub
# would: the pull request's first commit when the head asked about is its head, nothing otherwise. ``GH_THEN``
# is what happens on GitHub right after the answer.
_GH = """#!/bin/sh
asked="pr view --json commits,headRefOid --jq select(.headRefOid == \\"$(git rev-parse HEAD)\\") | .commits[0].oid"
[ "$*" = "$asked" ] || { echo "unexpected: gh $*" >&2; exit 2; }
head=$(git ls-remote "$GH_REMOTE" "refs/heads/$GH_BRANCH" | cut -f1)
[ -n "$head" ] || { echo "no pull requests found for branch" >&2; exit 1; }
[ "$head" = "$(git rev-parse HEAD)" ] || exit 0
git --git-dir="$GH_REMOTE" rev-list --topo-order --reverse "unstable..$head" | head -1
eval "$GH_THEN" >/dev/null 2>&1
"""


def _take_ownership(checkout: Path, pull_request: str = _BRANCH, then: str = "") -> subprocess.CompletedProcess[str]:
    """Run the footer's command in ``checkout`` exactly as it is printed, as a person with their own identity."""
    remote = checkout.parent / "remote.git"
    gh = checkout.parent / "bin" / "gh"
    gh.parent.mkdir(exist_ok=True)
    gh.write_text(_GH, encoding="utf-8")
    gh.chmod(0o755)
    person = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    person.update(
        PATH=f"{gh.parent}{os.pathsep}{person['PATH']}", GH_REMOTE=str(remote), GH_BRANCH=pull_request, GH_THEN=then,
    )
    done = subprocess.run(_commands(), shell=True, cwd=checkout, capture_output=True, text=True, env=person)
    _git(checkout, "fetch", "-q", "origin")
    return done


@pytest.fixture
def checkout(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    """A committer's checkout of a pull request of the bot's.

    Its commits, each with the bot as its committer: the bot's fix, three it
    ported (a person's, another App's, and one by an address that only starts
    like the bot's), and the bot's second fix, which is empty.
    """
    name, email = getattr(request, "param", _BOTS[0])
    bot = {**commit_env(), "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email}
    work, remote, clone = tmp_path / "bot", tmp_path / "remote.git", tmp_path / "checkout"
    _git(tmp_path, "init", "-q", "-b", "unstable", str(work))
    _commit(work, "base.txt", "base", commit_env())
    _git(work, "checkout", "-q", "-b", _BRANCH)
    _commit(work, "first.txt", f"Fix the test\n\nCI-Fix-Job: test-ubuntu\n{assisted_by(_MODEL)}", bot)
    upstream = f"Upstream fix (#5)\n\nSigned-off-by: {_UPSTREAM}\nBackport-Source-PR: 5"
    _commit(work, "second.txt", upstream, commit_env(), author=_UPSTREAM)
    _commit(work, "third.txt", "Bump a dependency", commit_env(), author=_OTHER_APP)
    _commit(work, "fourth.txt", "A look-alike's change", commit_env(), author=_LOOKALIKE)
    _commit(work, "", f"Repair it\n\n{assisted_by(_MODEL)}", bot)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(remote))
    _git(tmp_path, "clone", "-q", "--branch", _BRANCH, str(remote), str(clone))
    _git(clone, "config", "user.name", "Jane Doe")
    _git(clone, "config", "user.email", "jane@example.com")
    # The person's own push setting, under which a bare ``git push`` pushes nothing.
    _git(clone, "config", "push.default", "nothing")
    return clone


@pytest.mark.parametrize("checkout", _BOTS, indirect=True)
def test_a_person_who_runs_the_footers_command_owns_the_bots_commits_and_signs_them_all(checkout: Path) -> None:
    """The shape Madelyn Olson gave valkey#5696 by hand: the model's line, then the person's sign-off, last."""
    base = _git(checkout, "rev-parse", "origin/unstable")
    assert set(_log(checkout, "%ce")) == {COMMIT_EMAIL}
    assert not upkeep.taken_over(None, _as_github(checkout))

    done = _take_ownership(checkout)

    assert done.returncode == 0, done.stderr
    # On the pull request, the person is the author of what the bot authored, under any identity it commits as,
    # and of nothing else: not a person's commit, not another App's, not one whose address is almost the bot's.
    assert _log(checkout, "%an <%ae>") == [_PERSON, _UPSTREAM, _OTHER_APP, _LOOKALIKE, _PERSON]
    messages = [message.strip() for message in "\n".join(_log(checkout, "%B%x00")).split("\0")[:5]]
    for message in messages:
        # The person's sign-off is the last line, once, and no bot ever signed.
        assert message.endswith(f"\nSigned-off-by: {_PERSON}")
        assert message.count(f"Signed-off-by: {_PERSON}") == 1
        assert "[bot]" not in message
    assert messages[0].endswith(f"\n\nCI-Fix-Job: test-ubuntu\n{assisted_by(_MODEL)}\nSigned-off-by: {_PERSON}")
    assert messages[4].endswith(f"\n\n{assisted_by(_MODEL)}\nSigned-off-by: {_PERSON}")
    # What reads the trailers still does.
    fix = ci_sweep.as_fix("a" * 40, messages[0])
    assert fix is not None and fix.job == "test-ubuntu"
    assert pr_numbers_from_commit_messages(messages) == {5}
    # Every commit is now a person's, so the bot leaves the pull request alone. Nothing else was touched.
    assert set(_log(checkout, "%ce")) == {"jane@example.com"}
    assert upkeep.taken_over(None, _as_github(checkout))
    assert _git(checkout, "rev-parse", f"origin/{_BRANCH}~5", "origin/unstable").split() == [base, base]


def _push(checkout: Path, branch: str) -> None:
    _git(checkout.parent / "bot", "push", "-q", str(checkout.parent / "remote.git"), f"{branch}:{branch}")


def _base_moves_on(checkout: Path) -> None:
    work = checkout.parent / "bot"
    _git(work, "checkout", "-q", "unstable")
    _commit(work, "merged.txt", "Somebody's merged change", commit_env())
    _push(checkout, "unstable")
    _git(work, "checkout", "-q", _BRANCH)
    _git(checkout, "fetch", "-q", "origin")


def _moved_on(checkout: Path) -> None:
    """The bot pushes one more commit to the pull request after the person checked it out."""
    _commit(checkout.parent / "bot", "fifth.txt", f"Repair it again\n\n{assisted_by(_MODEL)}", commit_env())
    _push(checkout, _BRANCH)


def _rebased(checkout: Path) -> None:
    """The base branch moves on, and the person rebases the pull request onto it without pushing."""
    _base_moves_on(checkout)
    _git(checkout, "rebase", "-q", "origin/unstable")


def _updated(checkout: Path) -> None:
    """The base branch moves on, and GitHub's "Update branch" merges it into the pull request."""
    _base_moves_on(checkout)
    merge = ("merge", "-q", "--no-ff", "-m", "Merge branch 'unstable'", "unstable")
    _git(checkout.parent / "bot", *merge, env=commit_env())
    _push(checkout, _BRANCH)
    _git(checkout, "pull", "-q", "--ff-only")


def _ahead(checkout: Path) -> None:
    _commit(checkout, "local.txt", "A local commit", dict(os.environ))


@pytest.mark.parametrize(("change", "pull_request", "error"), [
    (_moved_on, _BRANCH, "invalid upstream '~'"),
    (_rebased, _BRANCH, "invalid upstream '~'"),
    (_ahead, _BRANCH, "invalid upstream '~'"),
    (_updated, _BRANCH, "stopped: this branch has a merge commit"),
    (lambda _checkout: None, "agent/fix/no-pull-request", "no pull requests found"),
])
def test_a_checkout_the_command_cannot_sign_whole_is_left_as_it_is(
    checkout: Path, change, pull_request: str, error: str,
) -> None:
    """Behind, rebased, ahead, holding a merge commit, or with no pull request: nothing is signed or pushed.

    Not the newest commit alone, not somebody's merged commits beside the pull request's, and no exit code of 0.
    """
    change(checkout)
    local = _git(checkout, "rev-parse", "HEAD")
    remote = _git(checkout, "ls-remote", "origin")

    done = _take_ownership(checkout, pull_request)

    assert done.returncode != 0 and error in done.stderr
    assert _git(checkout, "rev-parse", "HEAD") == local and _git(checkout, "ls-remote", "origin") == remote


@pytest.mark.parametrize("fetched", [False, True])
def test_a_commit_the_bot_pushes_while_the_command_runs_is_not_overwritten(checkout: Path, fetched: bool) -> None:
    """Right after the lookup; and with the person's git fetching in the background, which a lease alone lets by."""
    work, remote = checkout.parent / "bot", checkout.parent / "remote.git"
    _commit(work, "fifth.txt", f"Repair it again\n\n{assisted_by(_MODEL)}", commit_env())
    pushed = f"git -C '{work}' push -q '{remote}' {_BRANCH}:{_BRANCH}" + (" && git fetch -q origin" if fetched else "")

    done = _take_ownership(checkout, then=pushed)

    assert done.returncode != 0 and "[rejected]" in done.stderr
    assert _git(checkout, "rev-parse", f"origin/{_BRANCH}") == _git(work, "rev-parse", _BRANCH)


# --- nothing under scripts/ signs a commit off -----------------------------------------------------------------

_COMMITS = {"commit", "cherry-pick", "revert", "rebase", "merge", "am"}
# A short flag that signs off, alone or combined with others: -s, -sm, -qs.
_FLAG = r"-[a-rt-zA-Z]*s[a-zA-Z]*"
_SIGNS = re.compile(
    rf"signed-off-by:|--signoff|\b(?:commit|cherry-pick|revert|rebase|merge|am)\b.*\s{_FLAG}(?:\s|$)", re.I,
)


def _sign_offs(source: str, told: str = "") -> list[int]:
    """The lines of Python ``source`` that sign a commit off.

    A string that holds a ``Signed-off-by:`` line, ``--signoff`` or a whole
    ``git commit ... -s`` command, and a call or a list whose own arguments
    name a command that commits beside ``-s``, alone or combined as in
    ``-sm`` (``git show -s`` is no sign-off). A flag that reaches the call
    some other way (``*flags``) is not seen. Docstrings and comments are
    prose, and are not read; nor is a piece of ``told``, the command a
    person is told to run.
    """
    tree = ast.parse(source)
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in prose and node.value not in told and _SIGNS.search(node.value):
                lines.append(node.lineno)
        elif isinstance(node, (ast.Call, ast.List, ast.Tuple)):
            words = {child.value for child in ast.iter_child_nodes(node) if isinstance(child, ast.Constant)}
            if words & _COMMITS and any(re.fullmatch(_FLAG, str(word)) for word in words):
                lines.append(node.lineno)
    return lines


@pytest.mark.parametrize("source", [
    'run_git(repo, "commit", "--quiet", "-s", "-m", message)',
    'subprocess.run(["git", "revert", "--no-edit", "-s", sha], cwd=repo)',
    'rebase.insert(2, "--signoff")',
    'subprocess.run("git commit -s -m fix", shell=True)',
    'run_git(repo, "commit", "-sm", message)',
    'subprocess.run("git commit -qsm fix", shell=True)',
    'message = f"{subject}\\n\\nSigned-off-by: {name} <{email}>"',
    'run_git(repo, "commit", "--amend", "--trailer", "signed-off-by: " + who)',
])
def test_the_check_below_sees_each_way_code_signs_a_commit_off(source: str) -> None:
    assert _sign_offs(source) == [1]


def test_no_code_under_scripts_signs_a_commit_off() -> None:
    """Only a person certifies the DCO: a sign-off flag given to git, or a sign-off line built in code, is a bot's."""
    assert not _sign_offs('"""Its ``Signed-off-by:`` is the person\'s."""\ngit_output(repo, "show", "-s", sha)')
    scripts = Path(__file__).resolve().parent.parent / "scripts"
    found = [
        f"{path.relative_to(scripts.parent)}:{line}"
        for path in sorted(scripts.rglob("*.py"))
        for line in _sign_offs(path.read_text(encoding="utf-8"), told=take_ownership())
    ] + [
        f"{path.relative_to(scripts.parent)}:{number}"
        for path in sorted(scripts.rglob("*.sh"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if _SIGNS.search(line)
    ]
    assert found == []
