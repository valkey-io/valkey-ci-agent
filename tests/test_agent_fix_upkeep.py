"""Looking after the pull request the bot opened for a labelled issue, until a committer takes it over."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from github.GithubException import GithubException

from scripts.agent_fix import github_runs, upkeep
from scripts.agent_fix.github_runs import FailedJob
from scripts.agent_fix.issue_state import AGENT_LABEL
from scripts.agent_fix.models import (
    MAX_FAILED_ATTEMPTS,
    CandidateAction,
    FixCandidate,
    FixPlan,
    FixResult,
    FrontDoor,
    ResultKind,
    TargetKind,
)
from scripts.backport import ci_followup
from scripts.backport.registry import BranchEntry, RepoEntry
from scripts.common.identity import BOT_NAME, COMMIT_EMAIL, COMMIT_NAME, LEGACY_COMMIT_EMAIL
from tests.test_agent_fix_labelled import _Comments

_BOT = "valkeyrie-ops[bot]"
_REPO = "valkey-io/valkey"
_HEAD = "a" * 40
_TIP = "b" * 40
_BRANCH = "agent/fix/issue-7-500"
_AT = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
# A page of GitHub's search, as ``upstream.bot_pulls`` asks for it.
_SEARCH_PAGE = 100
# The bots can push too: a bot's review takes nothing over because it is a bot's.
_PERMISSIONS = {"committer": "write", "triager": "read", "copilot[bot]": "write", "valkeyrie-ops[bot]": "write"}


def _login(name):
    return SimpleNamespace(login=name)


def _commit(author, committer=None):
    """A commit as GitHub returns it, the bot's with the App's git identity."""
    def identity(name):
        if name == COMMIT_NAME:
            return SimpleNamespace(name=COMMIT_NAME, email=COMMIT_EMAIL)
        if name == BOT_NAME:
            return SimpleNamespace(name=BOT_NAME, email=LEGACY_COMMIT_EMAIL)
        return SimpleNamespace(name=name or "Someone", email=f"{name or 'someone'}@example.com")

    def account(name):
        return _login(name) if name and name != COMMIT_NAME else None

    committer = author if committer is None else committer
    return SimpleNamespace(
        author=account(author), committer=account(committer),
        commit=SimpleNamespace(author=identity(author), committer=identity(committer)),
    )


def _pull(*, mergeable=True, draft=True, commits=(COMMIT_NAME,), reviewers=(), comments=(), head_repo=_REPO):
    posted: list[str] = []
    ready: list[bool] = []
    pull = SimpleNamespace(
        number=77, state="open", draft=draft, mergeable=mergeable, user=_login(_BOT),
        base=SimpleNamespace(ref="unstable"),
        head=SimpleNamespace(ref=_BRANCH, sha=_HEAD, repo=SimpleNamespace(full_name=head_repo)),
        get_commits=lambda: [_commit(*(names if isinstance(names, tuple) else (names,))) for names in commits],
        get_reviews=lambda: [SimpleNamespace(user=_login(name), body="") for name in reviewers],
        get_issue_comments=lambda: [SimpleNamespace(user=_login(_BOT), body=body) for body in comments],
        get_files=lambda: [SimpleNamespace(filename="src/t_string.c", patch="@@ -1 +1 @@\n-before\n+right")],
        create_issue_comment=posted.append,
        mark_ready_for_review=lambda: ready.append(True),
    )
    pull.posted, pull.ready = posted, ready
    return pull


def _issue(*, state="open", events=None):
    label = SimpleNamespace(
        id=500, event="labeled", label=SimpleNamespace(name=AGENT_LABEL), actor=_login("committer"), created_at=_AT,
    )
    return SimpleNamespace(
        number=7, title="[BUG] value is wrong", body="It says before.", state=state, assignees=[],
        labels=[], get_events=lambda: [label, *(events or ())],
        get_comments=lambda: _Comments([SimpleNamespace(user=_login("committer"), body="It should say right.")]),
    )


def _run(
    run_id=10, *, sha=_HEAD, branch=_BRANCH, conclusion="failure", status="completed", event=None, repo=_REPO,
    path=".github/workflows/ci.yml", workflow_id=100,
):
    """A workflow run: a pull request's on the bot's branch, or the base branch's own push run."""
    return SimpleNamespace(
        id=run_id, workflow_id=workflow_id, head_sha=sha, head_branch=branch, status=status, conclusion=conclusion,
        run_attempt=1, path=path, event=event or ("push" if branch == "unstable" else "pull_request"),
        head_repository=SimpleNamespace(full_name=repo),
    )


def _check(app, conclusion="success", status="completed", name=None):
    """A check run on the head: an App's (``dco``, ``codecov``), or a workflow job's (``github-actions``)."""
    return SimpleNamespace(app=SimpleNamespace(slug=app), name=name or app, status=status, conclusion=conclusion)


def _gh(pull, issue=None, *, runs=(), checks=(), last_edited=None):
    def permission(login):
        if login not in _PERMISSIONS:
            raise GithubException(404, {"message": "Not Found"}, None)
        return _PERMISSIONS[login]

    def workflows():
        """The repository's workflows, each listing its own runs, as GitHub does: newest first."""
        by_path = {}
        for run in runs:
            by_path.setdefault(run.path, SimpleNamespace(
                path=run.path, get_runs=lambda branch, event="", status="", path=run.path: [
                    run for run in sorted(runs, key=lambda run: -run.id)
                    if run.path == path and run.head_branch == branch and event in ("", run.event)
                    and status in ("", run.status)
                ],
            ))
        return list(by_path.values())

    def graphql(_query, variables):
        # The search for the bot's own open pull requests answers with what ``get_pulls`` holds, a page at a time.
        searches.append(variables)
        listed = repo.get_pulls(state="open")
        start = int(variables.get("after") or 0)
        return {}, {"data": {
            "repository": {"issue": {"lastEditedAt": last_edited}},
            "search": {
                "nodes": [{"number": pull.number, "headRefName": pull.head.ref} for pull in listed[start:start + _SEARCH_PAGE]],
                "pageInfo": {"hasNextPage": start + _SEARCH_PAGE < len(listed), "endCursor": str(start + _SEARCH_PAGE)},
            },
        }}

    searches: list[dict] = []

    repo = SimpleNamespace(
        full_name=_REPO, default_branch="unstable",
        get_pulls=lambda state="open", **_kwargs: [pull] if state == "open" else [],
        get_pull=lambda _number: pull, get_issue=lambda _number: issue or _issue(),
        get_branch=lambda _branch: SimpleNamespace(commit=SimpleNamespace(sha=_TIP)),
        get_collaborator_permission=permission,
        get_workflow_runs=lambda branch, head_sha="", status="": [
            run for run in runs
            if run.head_branch == branch and head_sha in ("", run.head_sha) and status in ("", run.status)
        ],
        get_workflows=workflows,
        get_commit=lambda _sha: SimpleNamespace(get_check_runs=lambda: list(checks)),
        requester=SimpleNamespace(graphql_query=graphql),
        searches=searches,
    )
    return SimpleNamespace(get_repo=lambda _name: repo)


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    entry = RepoEntry(
        repo=_REPO, project_owner="valkey-io", project_owner_type="organization", language="c",
        branches=(BranchEntry(branch="9.0", project_number=18),), automatic_ci_followup=True,
        ci_followup_ignored_jobs=("*dco*",),
    )
    monkeypatch.setattr(upkeep, "load_registry", lambda _path: SimpleNamespace(get_repo=lambda _name: entry))
    monkeypatch.delenv("AGENT_FIX_PUSH_REPO", raising=False)


def _jobs(monkeypatch, by_run):
    """The failed jobs of each run, as the follow-up and the base branch's own CI read them."""
    def failed(_gh, _repo, run_id, **_kwargs):
        return list(by_run.get(run_id, ()))

    monkeypatch.setattr(github_runs, "failed_jobs_for_run", failed)
    monkeypatch.setattr(upkeep, "failed_jobs_for_run", failed)


def _plan(gh, prior_plans=()):
    return upkeep.plan_request(gh, None, {"repo": _REPO}, bot_login=_BOT, prior_plans=prior_plans)


# --- whose pull request it is ----------------------------------------------------------


@pytest.mark.parametrize("commits", [
    # What the bot pushed it committed: a commit of its own, and its port of somebody else's.
    (COMMIT_NAME, ("committer", COMMIT_NAME)),
    # A pull request from before the bot had the App's identity: its own commits, under the old one.
    ((BOT_NAME, BOT_NAME), ("committer", BOT_NAME)),
])
def test_a_pull_request_only_the_bot_has_touched_is_still_the_bots(commits):
    pull = _pull(commits=commits, reviewers=("triager", "stranger", "copilot[bot]"))

    assert not upkeep.taken_over(_gh(pull).get_repo(_REPO), pull)


@pytest.mark.parametrize("pull", [
    _pull(commits=(COMMIT_NAME, "committer")),
    _pull(commits=(COMMIT_NAME, "")),  # somebody's commit that GitHub maps to no account either
    _pull(commits=((COMMIT_NAME, "committer"),)),  # the bot's commit, amended or rebased by somebody
    _pull(reviewers=("stranger", "committer")),
])
def test_a_committers_review_or_anyone_elses_push_takes_it_over(pull):
    assert upkeep.taken_over(_gh(pull).get_repo(_REPO), pull)


def test_a_push_is_rechecked_against_a_committer_taking_over_during_the_run():
    """The run took hours: a review that arrived meanwhile stops the push."""
    def plan_for(pull):
        task = SimpleNamespace(
            failure=SimpleNamespace(repo_full_name=_REPO, pr_number=77), target=SimpleNamespace(replaces=""),
        )
        return upkeep.taken_over_since(_gh(pull), SimpleNamespace(task=task))

    assert plan_for(_pull()) == ""
    assert "A committer has reviewed this pull request or pushed to it since." == plan_for(_pull(reviewers=("committer",)))


@pytest.mark.parametrize(("issue", "last_edited", "refused"), [
    (_issue(), None, ""),
    (_issue(state="closed"), None, "Its issue was closed or edited since."),
    (_issue(), "2026-11-20T13:00:00Z", "Its issue was closed or edited since."),
])
def test_a_change_made_again_is_rechecked_against_its_issue_changing_during_the_run(issue, last_edited, refused):
    """It was made from the issue's text as a committer labelled it, hours ago. A fix for the pull request's own
    CI is not made from that text, and is pushed whatever became of the issue."""
    def plan_for(replaces):
        task = SimpleNamespace(
            failure=SimpleNamespace(repo_full_name=_REPO, pr_number=77), target=SimpleNamespace(replaces=replaces),
        )
        return upkeep.taken_over_since(_gh(_pull(), issue, last_edited=last_edited), SimpleNamespace(task=task))

    assert plan_for(_HEAD) == refused
    assert plan_for("") == ""


def test_a_pull_request_a_committer_has_is_left_alone(monkeypatch):
    pull = _pull(mergeable=False, reviewers=("committer",))
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})

    result = _plan(_gh(pull, runs=[_run()]))

    assert result["action"] == "skipped"
    assert result["reason"] == "#77: a committer has reviewed it or pushed to it"
    assert pull.posted == [] and pull.ready == []


def test_nothing_is_planned_without_an_open_pull_request():
    gh = _gh(_pull())
    gh.get_repo(_REPO).get_pulls = lambda **_kwargs: []

    assert _plan(gh) == {"repo": _REPO, "action": "skipped", "reason": "no open pull request"}


# --- a merge conflict ------------------------------------------------------------------


def test_a_conflicting_change_is_made_again_on_the_base_branchs_tip():
    plan = _plan(_gh(_pull(mergeable=False)))

    assert isinstance(plan, FixPlan) and plan.front_door is FrontDoor.UPKEEP
    task, request = plan.task, plan.task.request
    assert task.target.kind is TargetKind.UPDATE_PR
    assert (task.target.branch, task.target.expected_sha, task.target.replaces) == (_BRANCH, _TIP, _HEAD)
    assert (task.failure.head_sha, task.failure.base_branch, task.failure.pr_number) == (_TIP, "unstable", 77)
    assert (task.failure.job_name, task.failure.workflow) == ("test-ubuntu-latest", "ci")
    assert (request.number, request.label_event, request.pr_number) == (7, 500, 77)
    assert request.earlier == "--- a/src/t_string.c\n+++ b/src/t_string.c\n@@ -1 +1 @@\n-before\n+right\n"
    assert request.comments == ("committer: It should say right.",)


def test_a_pull_request_github_has_not_said_conflicts_is_left_for_the_next_run(monkeypatch):
    """``mergeable`` is null while GitHub works it out: its green CI may be an older base's."""
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})
    green, red = _pull(mergeable=None), _pull(mergeable=None)

    for pull, run in ((green, _run(conclusion="success")), (red, _run())):
        result = _plan(_gh(pull, runs=[run]))

        assert result == {"repo": _REPO, "action": "skipped", "reason": "#77: GitHub has not yet said whether it merges"}
        assert pull.ready == []


def test_a_pull_request_that_cannot_be_read_does_not_keep_the_others_waiting():
    gone, conflicting = _pull(mergeable=False), _pull(mergeable=False)
    gone.head.repo = None  # its fork was deleted
    conflicting.number = 78
    gh = _gh(gone)
    repo = gh.get_repo(_REPO)
    repo.get_pulls = lambda state="open", **_kwargs: [gone, conflicting] if state == "open" else []
    repo.get_pull = {77: gone, 78: conflicting}.__getitem__

    plan = _plan(gh)

    assert isinstance(plan, FixPlan) and plan.task.failure.pr_number == 78
    repo.get_pulls = lambda state="open", **_kwargs: [gone] if state == "open" else []
    assert _plan(gh)["reason"] == "#77: it could not be looked at: 'NoneType' object has no attribute 'full_name'"


def test_the_first_pull_request_that_needs_a_change_gets_the_run():
    taken, conflicting = _pull(mergeable=False, reviewers=("committer",)), _pull(mergeable=False)
    conflicting.number = 78
    gh = _gh(taken)
    repo = gh.get_repo(_REPO)
    repo.get_pulls = lambda state="open", **_kwargs: [taken, conflicting] if state == "open" else []
    repo.get_pull = {77: taken, 78: conflicting}.__getitem__

    plan = _plan(gh)

    assert isinstance(plan, FixPlan) and plan.task.failure.pr_number == 78


def test_a_conflict_the_bot_answered_for_is_not_tried_again():
    answered = upkeep._REBASE_MARKER.format(head=_HEAD, outcome="refused")
    other_head = upkeep._REBASE_MARKER.format(head="c" * 40, outcome="pushed")

    result = _plan(_gh(_pull(mergeable=False, comments=(other_head, answered))))

    assert result["reason"] == "#77: it conflicts, and the bot already answered for this head"
    assert isinstance(_plan(_gh(_pull(mergeable=False, comments=(other_head,)))), FixPlan)


def test_a_conflict_is_given_up_after_its_attempts_failed():
    earlier = _plan(_gh(_pull(mergeable=False)))
    failed = (earlier,) * MAX_FAILED_ATTEMPTS

    result = _plan(_gh(_pull(mergeable=False)), prior_plans=failed)

    assert f"{MAX_FAILED_ATTEMPTS} attempts to make the change again failed" in result["reason"]
    # An attempt whose fix job never started says nothing, nor does one for another head.
    unstarted = (earlier, replace(earlier, never_started=True))
    moved = tuple(replace(plan, task=replace(plan.task, target=replace(plan.task.target, replaces="c" * 40))) for plan in failed)
    assert isinstance(_plan(_gh(_pull(mergeable=False)), prior_plans=unstarted), FixPlan)
    assert isinstance(_plan(_gh(_pull(mergeable=False)), prior_plans=moved), FixPlan)
    # A runner or a setup that stays broken is not retried every hour for as long as the head stands.
    never = (replace(earlier, never_started=True),) * ci_followup.MAX_UNSTARTED_PER_HEAD
    assert isinstance(_plan(_gh(_pull(mergeable=False)), prior_plans=never[1:]), FixPlan)
    result = _plan(_gh(_pull(mergeable=False)), prior_plans=never)
    assert f"{ci_followup.MAX_UNSTARTED_PER_HEAD} attempts to make the change again never started" in result["reason"]


@pytest.mark.parametrize(("issue", "last_edited"), [
    (_issue(state="closed"), None),
    (_issue(), "2026-11-20T13:00:00Z"),
    (_issue(events=[SimpleNamespace(id=501, event="renamed", created_at=_AT + timedelta(hours=1))]), None),
])
def test_a_change_is_not_made_again_for_an_issue_nobody_vouches_for_now(issue, last_edited):
    gh = _gh(_pull(mergeable=False), issue, last_edited=last_edited)

    assert upkeep.request_again(gh.get_repo(_REPO), _pull(), _BOT) is None
    assert "its issue is closed or was edited since it was labelled" in _plan(gh)["reason"]


def test_a_pull_request_whose_labelling_is_gone_is_not_changed():
    issue = _issue()
    issue.get_events = lambda: []

    assert upkeep.request_again(_gh(_pull(), issue).get_repo(_REPO), _pull(), _BOT) is None


# --- its own CI ------------------------------------------------------------------------


def test_a_failure_of_its_own_ci_is_planned_like_a_followup(monkeypatch):
    _jobs(monkeypatch, {10: [FailedJob("DCO", id=1), FailedJob("test-ubuntu-latest", id=3)]})

    plan = _plan(_gh(_pull(), runs=[_run(), _run(20, sha=_TIP, branch="unstable", conclusion="success")]))

    assert isinstance(plan, FixPlan) and plan.front_door is FrontDoor.UPKEEP and plan.task.request is None
    failure, target = plan.task.failure, plan.task.target
    assert (failure.run_id, failure.job_id, failure.job_name, failure.workflow) == (10, 3, "test-ubuntu-latest", "ci")
    assert (failure.head_sha, failure.base_branch, failure.pr_number) == (_HEAD, "unstable", 77)
    assert "issue #7" in failure.description and "choose `refuse`" in failure.description
    assert (target.kind, target.branch, target.expected_sha, target.replaces) == (TargetKind.UPDATE_PR, _BRANCH, _HEAD, "")
    assert plan.markers == tuple(ci_followup.markers(failure, _run(), (FailedJob("test-ubuntu-latest", id=3),)))
    assert f"head={_HEAD} run=10 attempt=1 job=3" in plan.markers[0]


def test_a_failure_on_the_bots_fork_is_fixed_there_once_the_fork_is_the_bots(monkeypatch):
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})
    client = _gh(_pull(head_repo="valkeyrie/valkey"), runs=[_run()])

    assert _plan(client)["reason"] == "#77: its branch is not where the bot pushes now"
    monkeypatch.setenv("AGENT_FIX_PUSH_REPO", "valkeyrie/valkey")
    plan = _plan(client)

    assert isinstance(plan, FixPlan)
    assert (plan.task.target.repo_full_name, plan.task.target.base_repo_full_name) == ("valkeyrie/valkey", _REPO)


@pytest.mark.parametrize(("fork", "head_repo"), [("valkeyrie/valkey", _REPO), ("", "valkeyrie/valkey")])
def test_a_pull_request_whose_branch_the_run_cannot_push_to_is_left_alone(monkeypatch, fork, head_repo):
    """The publish job's token is for the fork when one is set, and for the repository when none is."""
    monkeypatch.setenv("AGENT_FIX_PUSH_REPO", fork)
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})

    for pull in (_pull(head_repo=head_repo), _pull(head_repo=head_repo, mergeable=False)):
        assert _plan(_gh(pull, runs=[_run()]))["reason"] == "#77: its branch is not where the bot pushes now"


def test_a_draft_that_says_what_its_fix_did_not_get_past_is_not_marked_ready(monkeypatch):
    """Every green draft of the bot's was marked ready, whyever it was a draft."""
    _jobs(monkeypatch, {
        10: [FailedJob("test-ubuntu-latest", id=3)], 20: [FailedJob("test-ubuntu-latest", id=9)],
    })
    for lead in ("**Not approved by the bot's reviewer:** It waits on the log.",
                 "**Not proven:** no test here fails every run without the change to `src/a.c` and passes with it."):
        pull = _pull()
        pull.body = f"It waits.\n\nFixes #9\n\n## AI generated details\n\n{lead}\n"
        result = _plan(_gh(pull, runs=[_run(), _run(20, sha=_TIP, branch="unstable")]))
        assert pull.ready == [] and "a person marks it ready" in result["reason"]
    # What the checks showed of a fix that was accepted is no such line.
    pull = _pull()
    pull.body = "## AI generated details\n\n**Not proven:** Without the fix, the same 40 loops did not fail either.\n"
    _plan(_gh(pull, runs=[_run(), _run(20, sha=_TIP, branch="unstable")]))
    assert pull.ready == [True]


def test_a_failure_the_base_branch_has_too_is_not_the_pull_requests_to_fix(monkeypatch):
    _jobs(monkeypatch, {
        10: [FailedJob("test-ubuntu-latest", id=3)], 20: [FailedJob("test-ubuntu-latest", id=9)],
    })
    pull = _pull()

    result = _plan(_gh(pull, runs=[_run(), _run(20, sha=_TIP, branch="unstable")]))

    # Nothing to fix, and nothing of its own red: the draft is ready for a reviewer.
    assert result["reason"] == "#77: its CI is green: marked ready for review"
    assert pull.ready == [True]
    # A failure of its own besides stands in the way of both.
    pull = _pull()
    _jobs(monkeypatch, {
        10: [FailedJob("test-ubuntu-latest", id=3), FailedJob("test-macos", id=4)], 20: [FailedJob("test-ubuntu-latest", id=9)],
    })
    plan = _plan(_gh(pull, runs=[_run(), _run(20, sha=_TIP, branch="unstable")]))
    assert isinstance(plan, FixPlan) and plan.task.failure.job_name == "test-macos" and pull.ready == []


def test_the_base_branchs_failures_are_those_of_its_newest_finished_runs(monkeypatch):
    """Its tip was pushed minutes ago: that run is not over, and the one before it shows what fails there."""
    _jobs(monkeypatch, {
        10: [FailedJob("test-ubuntu-latest", id=3)], 20: [FailedJob("test-ubuntu-latest", id=9)],
    })
    before = _run(20, sha="c" * 40, branch="unstable")
    tip = _run(21, sha=_TIP, branch="unstable", status="in_progress", conclusion=None)

    result = _plan(_gh(_pull(), runs=[_run(), tip, before]))

    assert result["reason"] == "#77: its CI is green: marked ready for review"
    # A run of that workflow that passed since says the failure is gone from the branch.
    passed = _run(22, sha=_TIP, branch="unstable", conclusion="success")
    assert isinstance(_plan(_gh(_pull(), runs=[_run(), passed, before])), FixPlan)


def test_the_base_branchs_failures_are_read_workflow_by_workflow(monkeypatch):
    """A flat list of the branch's newest runs is a day or two of them, and a weekly workflow falls out of it."""
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)], 20: [FailedJob("test-ubuntu-latest", id=9)]})
    weekly = _run(20, sha="c" * 40, branch="unstable", event="schedule", path=".github/workflows/weekly.yml", workflow_id=7)
    since = [_run(30 + n, sha=_TIP, branch="unstable", conclusion="success") for n in range(150)]
    pull = _pull()

    result = _plan(_gh(pull, runs=[_run(), *since, weekly]))

    assert result["reason"] == "#77: its CI is green: marked ready for review" and pull.ready == [True]


def test_a_strangers_run_on_a_fork_branch_named_like_the_base_branch_is_not_the_base_branchs(monkeypatch):
    """A pull request from a fork's `unstable` lists under the branch too; its red run must not count as the base failing."""
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)], 20: [FailedJob("test-ubuntu-latest", id=9)]})
    strangers = _run(20, sha="c" * 40, branch="unstable", event="pull_request", repo="mallory/valkey")
    own_pr_run = _run(21, sha="d" * 40, branch="unstable", event="pull_request")
    pull = _pull()

    plan = _plan(_gh(pull, runs=[_run(), strangers, own_pr_run]))

    assert isinstance(plan, FixPlan) and plan.task.failure.job_name == "test-ubuntu-latest" and pull.ready == []


def test_a_base_branch_whose_ci_cannot_be_read_leaves_the_failure_for_the_next_run(monkeypatch):
    """Unread, a failure the base branch has too would be taken for the pull request's own."""
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})
    gh = _gh(_pull(), runs=[_run()])
    repo = gh.get_repo(_REPO)

    def unreadable():
        raise RuntimeError("GitHub is down")

    repo.get_workflows = unreadable

    assert _plan(gh)["reason"] == "#77: it could not be looked at: GitHub is down"


def test_a_green_draft_is_marked_ready_for_review(monkeypatch):
    _jobs(monkeypatch, {})
    pull = _pull()
    # A workflow that was skipped, or said nothing either way, is not a failure.
    runs = [_run(conclusion="success"), _run(11, conclusion="skipped"), _run(12, conclusion="neutral")]
    for workflow_id, run in enumerate(runs, 100):
        run.workflow_id = workflow_id

    result = _plan(_gh(pull, runs=runs))

    assert pull.ready == [True]
    assert result["reason"] == "#77: its CI is green: marked ready for review"


def test_green_skips_the_jobs_the_followup_skips(monkeypatch):
    """A draft whose only red job is one the registry ignores would otherwise sit as a draft forever."""
    _jobs(monkeypatch, {10: [FailedJob("DCO", id=1)]})
    pull = _pull()

    result = _plan(_gh(pull, runs=[_run()]))

    assert result["reason"] == "#77: its CI is green: marked ready for review" and pull.ready == [True]
    # A failed run that names no job the follow-up could skip is red: a failure at the workflow level.
    _jobs(monkeypatch, {})
    pull = _pull()
    assert _plan(_gh(pull, runs=[_run()]))["reason"] == "#77: no-unhandled-actionable-failures" and pull.ready == []


def test_green_reads_the_heads_check_runs_too(monkeypatch):
    """DCO and codecov are check runs, not workflow runs: a red one is no job of any run."""
    _jobs(monkeypatch, {})
    runs = [_run(conclusion="success")]
    pull = _pull()

    _plan(_gh(pull, runs=runs, checks=[_check("github-actions", "failure", name="test-ubuntu-latest"), _check("dco"), _check("codecov")]))

    assert pull.ready == [True]  # a job's check run is judged as its run above, and the Apps' passed
    for checks in ([_check("dco", "failure")], [_check("codecov", None, status="in_progress")], [_check("codecov", "action_required")]):
        pull = _pull()
        assert _plan(_gh(pull, runs=runs, checks=checks))["reason"] == "#77: no-unhandled-actionable-failures" and pull.ready == []


def test_every_green_draft_is_marked_ready_before_one_pull_request_gets_the_run(monkeypatch):
    _jobs(monkeypatch, {})
    conflicting, green = _pull(mergeable=False), _pull()
    green.number = 78
    gh = _gh(conflicting, runs=[_run(conclusion="success")])
    repo = gh.get_repo(_REPO)
    repo.get_pulls = lambda state="open", **_kwargs: [conflicting, green] if state == "open" else []
    repo.get_pull = {77: conflicting, 78: green}.__getitem__

    plan = _plan(gh)

    assert isinstance(plan, FixPlan) and plan.task.failure.pr_number == 77
    assert green.ready == [True] and conflicting.ready == []


def test_the_pull_requests_are_walked_oldest_first_and_no_green_draft_waits_on_the_run(monkeypatch):
    """The search lists them newest first; the oldest green draft must not wait an hour on a newer one's failure."""
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})
    old, failing, new = _pull(), _pull(), _pull()
    old.number, old.head.sha, new.number, new.head.sha = 76, "c" * 40, 78, "d" * 40
    runs = [_run(10), _run(11, sha=old.head.sha, conclusion="success"), _run(12, sha=new.head.sha, conclusion="success")]
    gh = _gh(failing, runs=runs)
    repo = gh.get_repo(_REPO)
    repo.get_pulls = lambda state="open", **_kwargs: [new, failing, old] if state == "open" else []
    walked: list[int] = []
    repo.get_pull = lambda number: walked.append(number) or {76: old, 77: failing, 78: new}[number]

    plan = _plan(gh)

    assert walked == [76, 77, 78]
    assert old.ready == [True] and new.ready == [True] and failing.ready == []
    assert isinstance(plan, FixPlan) and plan.task.failure.pr_number == 77


def test_a_pull_request_past_the_first_page_of_the_search_is_looked_after_too(monkeypatch):
    """The bot's backports and CI fixes share the search and fill its first page; the labelled change that has
    waited longest is on the next, and is still marked ready."""
    _jobs(monkeypatch, {})
    green = _pull()
    backports = []
    for number in range(100, 100 + _SEARCH_PAGE):
        backport = _pull()
        backport.number, backport.head.ref = number, f"agent/backport/sweep/{number}"
        backports.append(backport)
    gh = _gh(green, runs=[_run(conclusion="success")])
    repo = gh.get_repo(_REPO)
    repo.get_pulls = lambda state="open", **_kwargs: [*backports, green] if state == "open" else []

    plan = _plan(gh)

    assert [variables.get("after") for variables in repo.searches] == [None, "100"]
    assert green.ready == [True]
    assert plan["reason"] == "#77: its CI is green: marked ready for review"


def test_the_detector_issues_green_drafts_are_marked_ready_in_the_same_pass(monkeypatch):
    """A fork trial left 11 green CI-fix drafts unmarked: upkeep walked the labelled issues' pull requests alone.
    Every green draft of both kinds is marked in one pass, and the one fix still goes to a labelled issue's."""
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)], 13: [FailedJob("test-macos", id=4)]})
    green_ci, red_ci, failing, other = _pull(), _pull(), _pull(), _pull()
    for pull, number, branch, sha in (
        (green_ci, 70, "agent/fix/ci-issue-12-345", "c" * 40), (red_ci, 71, "agent/fix/ci-issue-13-346", "d" * 40),
        (failing, 77, _BRANCH, _HEAD), (other, 79, "agent/backport/sweep/9.0", "e" * 40),
    ):
        pull.number, pull.head.ref, pull.head.sha = number, branch, sha
    # A detector issue's branch is the repository's own, whatever the fork labelled changes are pushed to.
    monkeypatch.setenv("AGENT_FIX_PUSH_REPO", "valkeyrie/valkey")
    failing.head.repo = SimpleNamespace(full_name="valkeyrie/valkey")
    runs = [
        _run(10), _run(12, sha=green_ci.head.sha, branch=green_ci.head.ref, conclusion="success"),
        _run(13, sha=red_ci.head.sha, branch=red_ci.head.ref),
        _run(14, sha=other.head.sha, branch=other.head.ref, conclusion="success"),
    ]
    gh = _gh(failing, runs=runs)
    repo = gh.get_repo(_REPO)
    repo.get_pulls = lambda state="open", **_kwargs: [other, failing, red_ci, green_ci] if state == "open" else []
    repo.get_pull = {70: green_ci, 71: red_ci, 77: failing, 79: other}.__getitem__

    plan = _plan(gh)

    assert green_ci.ready == [True] and red_ci.ready == [] and other.ready == []
    # The run goes to the labelled issue's pull request; a detector issue's red draft gets no fix here.
    assert isinstance(plan, FixPlan) and plan.task.failure.pr_number == 77 and plan.task.failure.job_name == "test-ubuntu-latest"


def test_a_detector_issues_red_draft_is_only_waited_on(monkeypatch):
    _jobs(monkeypatch, {13: [FailedJob("test-macos", id=4)]})
    red_ci = _pull()
    red_ci.number, red_ci.head.ref = 71, "agent/fix/ci-issue-13-346"
    gh = _gh(red_ci, runs=[_run(13, branch=red_ci.head.ref)])

    result = _plan(gh)

    assert result == {"repo": _REPO, "action": "skipped", "reason": "#71: a detector issue's fix, which gets nothing here but a draft marked ready"}
    assert red_ci.ready == [] and red_ci.posted == []


def test_a_ci_fix_that_keeps_failing_is_given_up(monkeypatch):
    """A failed attempt leaves no comment: the plans of earlier runs are the record, as for a backport PR."""
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})
    client = _gh(_pull(), runs=[_run()])
    earlier = _plan(client)

    assert isinstance(_plan(client, prior_plans=(earlier,) * (MAX_FAILED_ATTEMPTS - 1)), FixPlan)
    result = _plan(client, prior_plans=(earlier,) * MAX_FAILED_ATTEMPTS)

    assert result["reason"] == "#77: no-unhandled-actionable-failures"


@pytest.mark.parametrize(("pull", "runs"), [
    (_pull(), [_run(status="in_progress", conclusion=None)]),
    (_pull(), []),
    (_pull(draft=False), [_run(conclusion="success")]),
])
def test_a_pull_request_is_not_marked_ready_before_its_ci_is_green(monkeypatch, pull, runs):
    _jobs(monkeypatch, {})

    result = _plan(_gh(pull, runs=runs))

    assert result["action"] == "skipped" and pull.ready == []


# --- the report ------------------------------------------------------------------------


def _reported(kind, *, rebase=True, **result):
    pull = _pull(mergeable=False)
    gh = _gh(pull)
    plan = _plan(gh)
    assert isinstance(plan, FixPlan) and (plan.task.request is not None) is rebase
    record = upkeep.report_result(gh, plan, FixResult(kind=kind, summary="done", task=plan.task, **result))
    return pull, record


def test_a_change_made_again_is_reported_on_the_pull_request_with_its_marker():
    candidate = FixCandidate(action=CandidateAction.PATCH, root_cause="The value is stale.")

    pull, record = _reported(ResultKind.PUSHED, candidate=candidate, commit_sha="c" * 40)

    assert len(pull.posted) == 1
    assert f"the change was made again on `{_TIP[:12]}` and pushed as {'c' * 40}" in pull.posted[0]
    assert pull.posted[0].endswith(upkeep._REBASE_MARKER.format(head=_HEAD, outcome="pushed"))
    assert (record["action"], record["pr"], record["commit"]) == ("pushed", 77, "c" * 40)
    # The head the answer was for is now answered.
    assert upkeep._REBASE_MARKER_RE.search(pull.posted[0]).group("head") == _HEAD


def test_a_change_made_again_that_could_not_be_run_is_posted_on_the_pull_request_as_such():
    """Not as the issue's "a committer applies it" text: the pull request conflicted, and this is its branch's change."""
    candidate = FixCandidate(action=CandidateAction.PATCH, root_cause="The value is stale.", patch="+right", not_run=True)

    pull, record = _reported(ResultKind.SUGGESTED, candidate=candidate)

    assert len(pull.posted) == 1 and record["action"] == "suggested"
    assert pull.posted[0].startswith(
        f"This pull request conflicted with `unstable`, so the change was made again on `{_TIP[:12]}`. It could not be "
        "run here, so nothing was pushed: a committer applies it on this branch, or not."
    )
    assert "+right" in pull.posted[0] and "no PR was opened" not in pull.posted[0]
    assert pull.posted[0].endswith(upkeep._REBASE_MARKER.format(head=_HEAD, outcome="suggested"))


def test_a_failed_attempt_at_a_conflict_posts_nothing():
    pull, record = _reported(ResultKind.FAILED)

    assert pull.posted == [] and record["action"] == "failed"


def test_a_ci_fix_is_reported_as_the_followup_reports_it(monkeypatch):
    _jobs(monkeypatch, {10: [FailedJob("test-ubuntu-latest", id=3)]})
    plan = _plan(_gh(_pull(), runs=[_run()]))
    seen = []
    monkeypatch.setattr(ci_followup, "report_result", lambda _gh, plan, result: seen.append((plan, result)) or {"action": "pushed"})
    result = FixResult(kind=ResultKind.PUSHED, summary="pushed", task=plan.task)

    assert upkeep.report_result(object(), plan, result) == {"action": "pushed"}
    assert seen == [(plan, result)]
