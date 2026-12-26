"""Shared publication capabilities and ownership policy for fixes."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

from scripts.agent_fix.models import CandidateAction, FixPolicy, FixTask, TargetKind
from scripts.common.identity import APP_BOT_LOGIN

# The organisation whose issues the bot fixes: a request that names any other
# repository is refused, whoever started the run.
ORG = "valkey-io"
# The one repository the App tokens of agent-fix.yml and agent-fix-review.yml cover.
SCOPE = "valkey-io/valkey"
# The team whose active members may command the bot: a ``fix`` or ``address``
# comment, a review comment the bot answers, a release-notes review.
AUTH_TEAM = "contributors"
# Where a fix that opens a pull request is pushed: ``issue-<issue>-<labelling>``
# for a labelled issue's change (labelled.py), ``ci-issue-<issue>-<run>`` for a
# detector issue's fix (issues.py), and ``upstream/<test>`` for a fix proposed
# to the default branch (upstream.py).
FIX_BRANCH_PREFIX = "agent/fix/"
CHANGE_BRANCH_PREFIX = f"{FIX_BRANCH_PREFIX}issue-"
# ``agent/ci-fix/`` is where the last two were pushed before the package was
# renamed: the pull requests opened from it are still the bot's to update.
WRITABLE_BRANCH_PREFIXES = ("backport/", "agent/backport/", FIX_BRANCH_PREFIX, "agent/ci-fix/")
# The bot's own fork of the target repository, ``owner/name``, for those
# branches: a pull request from it runs CI with an outside contributor's
# permissions. Unset, they are pushed to the target repository.
PUSH_REPO_ENV = "AGENT_FIX_PUSH_REPO"
BACKPORT_BRANCH_PREFIXES = ("backport/", "agent/backport/")
AgentFixProfile = Literal["agent_fix_edit", "agent_fix_suggest"]


@dataclass(frozen=True)
class TargetCapabilities:
    """Behavior that every consumer must agree on for one target kind."""

    agent_profile: AgentFixProfile
    publication_guidance: str
    allowed_actions: frozenset[CandidateAction]
    patch_limit: int

    def allows(self, action: CandidateAction) -> bool:
        return action in self.allowed_actions


TARGET_CAPABILITIES: dict[TargetKind, TargetCapabilities] = {
    TargetKind.UPDATE_PR: TargetCapabilities(
        agent_profile="agent_fix_edit",
        publication_guidance=(
            "A successful candidate will be committed to the existing "
            "bot-owned PR branch. Its normal repository CI and a human review "
            "decide whether it merges."
        ),
        allowed_actions=frozenset(
            {
                CandidateAction.PATCH,
                CandidateAction.PORT,
                CandidateAction.REFUSE,
            }
        ),
        patch_limit=1_000_000,
    ),
    TargetKind.SUGGEST: TargetCapabilities(
        agent_profile="agent_fix_suggest",
        publication_guidance=(
            "This is not a bot-owned branch. Prepare a patch for a PR comment "
            "only; nothing will be pushed."
        ),
        allowed_actions=frozenset(
            {
                CandidateAction.PATCH,
                CandidateAction.REFUSE,
            }
        ),
        patch_limit=45_000,
    ),
    TargetKind.DRAFT_PR: TargetCapabilities(
        agent_profile="agent_fix_edit",
        publication_guidance=(
            "A successful candidate will be committed to a new bot-owned "
            "branch and opened as a PR. Its normal repository CI and a "
            "human review decide whether it merges."
        ),
        allowed_actions=frozenset(
            {
                CandidateAction.PATCH,
                CandidateAction.PORT,
                CandidateAction.REFUSE,
            }
        ),
        patch_limit=1_000_000,
    ),
}


def target_capabilities(kind: TargetKind) -> TargetCapabilities:
    """Return the exhaustive capability record for ``kind``."""
    return TARGET_CAPABILITIES[kind]


def is_bot_author(author: str) -> bool:
    """Whether ``author`` is the App, whose namespaced PR branches the agent may update."""
    return author == APP_BOT_LOGIN


def is_writable_branch(branch: str) -> bool:
    return branch.startswith(WRITABLE_BRANCH_PREFIXES)


def is_backport_branch(branch: str) -> bool:
    return branch.startswith(BACKPORT_BRANCH_PREFIXES)


def push_repo() -> str:
    """The bot's own fork (``PUSH_REPO_ENV``), or ""."""
    return os.environ.get(PUSH_REPO_ENV, "").strip()


def is_own_repo(head_repo: str, base_repo: str) -> bool:
    """Whether a pull request's head repository is one the bot pushes to: the target, or its own fork of it."""
    return head_repo == base_repo or bool(head_repo) and head_repo == push_repo()


def number_from_env(variable: str, default: int) -> int:
    """The number the environment variable ``variable`` holds, ``default`` when it is unset."""
    value = os.environ.get(variable, "").strip()
    if value and not value.isdigit():
        raise ValueError(f"{variable} must be a number, not {value!r}")
    return int(value) if value else default


# The most of anything the bot starts on its own in a day, unless the
# AGENT_FIX_MAX_PER_DAY repository variable says otherwise.
MAX_PER_DAY = 5
MAX_PER_DAY_ENV = "AGENT_FIX_MAX_PER_DAY"


def allows_ci_changes(task: FixTask) -> bool:
    """Whether ``task``'s fix may change ``.github/``.

    Only on a bot-owned backport branch: a release branch often fails because
    it lacks an upstream CI change, and the bot owns the branch it pushes to.
    Everywhere else a workflow change runs with the repository's privileges
    once pushed, so a person applies it.
    """
    target = task.target
    return (
        task.policy is FixPolicy.BACKPORT
        and target.kind is TargetKind.UPDATE_PR
        and is_backport_branch(target.branch)
    )


def can_update_branch(*, same_repo: bool, branch: str, author: str) -> bool:
    """Whether a validated PR branch is eligible for an automated update."""
    return same_repo and is_writable_branch(branch) and is_bot_author(author)
