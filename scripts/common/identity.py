"""Canonical bot identity, shared by every workflow.

Two GitHub accounts drive the agent and both are defined here so no workflow
hardcodes its own copy:

- ``valkeyrie-bot``: the manual-dispatch bot.
- ``valkeyrie-ops``: the GitHub App that opens PRs (sweeps, release cuts) and
  drives the comment poller. Every commit the agent makes is its commit, with
  its DCO sign-off.
"""

from __future__ import annotations

# Mention logins (what appears after ``@`` in comments).
BOT_LOGIN = "valkeyrie-bot"
APP_LOGIN = "valkeyrie-ops"

BOT_NAME = f"{BOT_LOGIN}[bot]"

# Commit identity (``proc.commit_env``): the App is the author of a
# commit the agent writes and the committer of one it cherry-picks, reverts
# or rebases, and signs each of them off. The DCO check takes a sign-off from
# a commit's author or its committer.
COMMIT_NAME = f"{APP_LOGIN}[bot]"
COMMIT_EMAIL = f"284117741+{APP_LOGIN}[bot]@users.noreply.github.com"
SIGN_OFF = f"Signed-off-by: {COMMIT_NAME} <{COMMIT_EMAIL}>"

# The committer of everything the agent pushed before #180: still the bot's own
# commits while those pull requests are open. Remove once none is, 2027-03-01 at the latest.
LEGACY_COMMIT_EMAIL = f"3692572+{BOT_NAME}@users.noreply.github.com"
