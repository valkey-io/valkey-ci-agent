"""Canonical bot identity, shared by every workflow.

Two GitHub accounts drive the agent and both are defined here so no workflow
hardcodes its own copy:

- ``valkeyrie-bot``: the manual-dispatch bot.
- ``valkeyrie-ops``: the GitHub App that opens PRs (sweeps, release cuts) and
  drives the comment poller. Every commit the agent makes is its commit.

Neither signs the DCO: only a person can certify it. A commit whose content an
AI run wrote says so (``assisted_by``), and a committer takes ownership of the
pull request before it merges (``take_ownership``).
"""

from __future__ import annotations

import re

# Mention logins (what appears after ``@`` in comments).
BOT_LOGIN = "valkeyrie-bot"
APP_LOGIN = "valkeyrie-ops"

BOT_NAME = f"{BOT_LOGIN}[bot]"

# Commit identity (``proc.commit_env``): the App is the author of a
# commit the agent writes and the committer of one it cherry-picks, reverts
# or rebases.
COMMIT_NAME = f"{APP_LOGIN}[bot]"
COMMIT_EMAIL = f"284117741+{APP_LOGIN}[bot]@users.noreply.github.com"

# The committer of everything the agent pushed before #180: still the bot's own
# commits while those pull requests are open. Remove once none is, 2027-03-01 at the latest.
LEGACY_COMMIT_EMAIL = f"3692572+{BOT_NAME}@users.noreply.github.com"

# The registry edit that onboards a release branch is made through GitHub's API, as GitHub Actions.
ACTIONS_NAME = "github-actions[bot]"
ACTIONS_EMAIL = f"41898282+{ACTIONS_NAME}@users.noreply.github.com"

# Every address the agent is the author of a commit under. A committer who takes a pull request over becomes
# the author of these commits and of no other (``take_ownership``).
AUTHOR_EMAILS = (COMMIT_EMAIL, LEGACY_COMMIT_EMAIL, ACTIONS_EMAIL)

_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")


def assisted_by(model_id: str) -> str:
    """The trailer of a commit whose content an AI run wrote, naming the model that ran (``claude_code.model_id``).

    The commit carries it among its trailers, so the ``Signed-off-by`` of the
    person who takes the commit over (``git commit -s``) lands below it. A
    commit no AI run wrote (a clean cherry-pick, a rebase, a revert) has none.
    """
    if not _MODEL_ID.fullmatch(model_id):
        raise ValueError(f"an AI-written commit names the model that wrote it, not {model_id!r}")
    return f"Assisted-by: {APP_LOGIN}:{model_id}"


def take_ownership() -> str:
    """The end of a pull request's description: how a committer signs its commits, which the bot did not.

    One command for every pull request the bot opens. The committer becomes
    the author of a commit whose author's address is one of ``AUTHOR_EMAILS``,
    matched whole, and the committer of every other one, whose author stays:
    a person's commit, and another App's (a dependency update the bot
    backported). The commits are taken from the pull request's first, and
    only in a checkout at the pull request's head: a lookup that fails, or a
    checkout that is behind, ahead or rebased, leaves no commit to start
    from. A merge commit among them (GitHub's "Update branch") would have
    the base branch's commits signed along. In each of those cases the
    command stops before it signs or pushes anything. The push goes to the
    branch the checkout tracks, whatever the committer's own push settings
    are. Every commit then has a person as its committer, which is how the
    bot knows a pull request it looks after is no longer its own
    (``upkeep.taken_over``).
    """
    own = " ".join(f'-e "{email}"' for email in AUTHOR_EMAILS)
    return "\n".join([
        "**Before merging:** the bot does not sign the DCO, because only a person can. A committer takes ownership "
        "of this pull request by signing its commits, from a checkout at its head (`gh pr checkout <number>`). "
        "If the branch has a merge commit, such as one from \"Update branch\", rebase it onto its base branch and "
        "force-push it first: the command stops on one.",
        "",
        "```sh",
        "first=$(gh pr view --json commits,headRefOid "
        "--jq \"select(.headRefOid == \\\"$(git rev-parse HEAD)\\\") | .commits[0].oid\") &&",
        "if [ -n \"$(git rev-list --merges \"$first~..\" 2>/dev/null)\" ]; then "
        "echo \"stopped: this branch has a merge commit\" >&2; false; fi &&",
        "git rebase --exec 'git commit --amend --no-edit --allow-empty -s "
        f"$(git log -1 --format=%ae | grep -qxF {own} && echo --reset-author)' \"$first~\" &&",
        "git -c push.default=upstream push --force-with-lease --force-if-includes",
        "```",
        "",
        "You become the author of each commit the bot authored, and every other commit keeps its author. Your "
        "`Signed-off-by` is the last trailer of each. The command stops with `invalid upstream` when the checkout "
        "is not at the pull request's head. If it stops part way, run `git rebase --abort` and start again.",
    ])
