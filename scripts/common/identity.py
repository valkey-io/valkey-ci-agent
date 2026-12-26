"""Canonical bot identity, shared by every workflow.

Two GitHub accounts drive the agent and both are defined here so no workflow
hardcodes its own copy:

- ``valkeyrie-bot``: the manual-dispatch bot.
- ``valkeyrie-ops``: the GitHub App that opens PRs (sweeps, release cuts) and
  drives the comment poller. Every commit the agent makes is its commit.

Neither signs the DCO: only a person can certify it. A commit whose content a
Claude session wrote names the model (``claude_code.assisted_by``), and a
committer signs a pull request's commits before it merges (``SIGN_BEFORE_MERGE``).
"""

from __future__ import annotations

# Mention logins (what appears after ``@`` in comments).
BOT_LOGIN = "valkeyrie-bot"
APP_LOGIN = "valkeyrie-ops"

BOT_NAME = f"{BOT_LOGIN}[bot]"
# The App's login as the REST API gives it: the author of what the bot opens, writes and commits.
APP_BOT_LOGIN = f"{APP_LOGIN}[bot]"

# Commit identity (``proc.commit_env``): the App is the author of a
# commit the agent writes and the committer of one it cherry-picks, reverts
# or rebases.
COMMIT_NAME = APP_BOT_LOGIN
COMMIT_EMAIL = f"284117741+{APP_BOT_LOGIN}@users.noreply.github.com"

# The committer of everything the agent pushed before it had the App's identity: still the bot's own
# commits while those pull requests are open. Remove once none is, 2027-03-01 at the latest.
LEGACY_COMMIT_EMAIL = f"3692572+{BOT_NAME}@users.noreply.github.com"

# Said in every pull request the bot opens. The DCO check takes a sign-off from a commit's author or its
# committer, and a rebase makes the person who runs it the committer.
SIGN_BEFORE_MERGE = (
    "**Before merging:** the bot does not sign the DCO, because only a person can. A committer signs this pull "
    "request's commits right before merging it: `git rebase --signoff origin/<base branch>` in a checkout of it, "
    "then `git push --force-with-lease`."
)
