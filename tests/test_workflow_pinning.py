from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_USE_RE = re.compile(r"uses:\s*([^@\s]+)@([^#\s]+)")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_CLAUDE_CODE_INSTALL_RE = re.compile(r"npm install -g @anthropic-ai/claude-code(?:@([^\s]+))?")
_PIP_INSTALL_RE = r"(?:python -m )?pip install"
_OLD_REQUIREMENTS_INSTALL_RE = re.compile(rf"{_PIP_INSTALL_RE} (?:-r requirements\.txt|pyyaml)")
_DIRECT_AGENT_SETUP_RE = re.compile(
    rf"actions/setup-python@|{_PIP_INSTALL_RE} \.|{_PIP_INSTALL_RE} -e|npm install -g @anthropic-ai/claude-code"
)
_EXPECTED_CLAUDE_CODE_VERSION = "2.1.321"
_TRUSTED_REUSABLE_WORKFLOW_REFS = {
    # Qualification is an organization-owned workflow, not a third-party
    # action. It intentionally follows the automation repository's protected
    # main branch so the two release components can evolve together without a
    # tag-management bootstrap cycle. The called workflow pins all of its
    # implementation checkouts to github.workflow_sha, the exact commit this
    # reference resolved to. It receives no secrets, and candidate-code jobs
    # are constrained to contents:read. Pinning this reference to a SHA would
    # add no security boundary: the production artifacts themselves are built
    # by build-release.yml in that same repository at its own protected refs,
    # so an attacker who controls valkey-release-automation main already
    # controls the release outputs regardless of how qualification is called.
    "valkey-io/valkey-release-automation/.github/workflows/qualify-release.yml@main",
}


def _workflow_files():
    return sorted(Path(".github/workflows").glob("*.yml"))


def _action_files():
    action_dir = Path(".github/actions")
    if not action_dir.exists():
        return []
    return sorted([*action_dir.glob("**/*.yml"), *action_dir.glob("**/*.yaml")])


def _automation_yaml_files():
    return [*_workflow_files(), *_action_files()]


def test_automation_yaml_files_parse():
    for path in _automation_yaml_files():
        assert yaml.safe_load(path.read_text(encoding="utf-8")) is not None


# A key GitHub reads as a mapping or a sequence; left with no value (`env:` and
# nothing under it) GitHub refuses the whole workflow file at parse, and the
# only way to learn that is a run that never starts.
_STRUCTURAL_KEYS = {"env", "with", "inputs", "outputs", "secrets", "permissions", "defaults", "jobs", "steps"}


def _null_structural_keys(node, trail=""):
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{trail}.{key}" if trail else str(key)
            if key in _STRUCTURAL_KEYS and value is None:
                yield here
            yield from _null_structural_keys(value, here)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _null_structural_keys(value, f"{trail}[{index}]")


def test_no_structural_key_is_left_without_a_value():
    offenders = []
    for path in _workflow_files():
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        offenders.extend(f"{path}: {key}" for key in _null_structural_keys(workflow))

    assert offenders == []


def test_external_actions_are_pinned_to_shas():
    offenders = []
    for path in _automation_yaml_files():
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = _USE_RE.search(line)
            if not match:
                continue
            action, ref = match.groups()
            if action.startswith("./"):
                continue
            if f"{action}@{ref}" in _TRUSTED_REUSABLE_WORKFLOW_REFS:
                continue
            if not _SHA_RE.fullmatch(ref):
                offenders.append(f"{path}:{line_no}: {action}@{ref}")

    assert offenders == []


def test_claude_code_is_installed_where_npm_leaves_its_install_script_unrun(tmp_path):
    action = yaml.safe_load(Path(".github/actions/setup-agent/action.yml").read_text(encoding="utf-8"))
    install = next(step for step in action["runs"]["steps"] if step["name"] == "Install Claude Code")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in (
        # npm 12: the package is there, its install script was not run.
        ("npm", 'if [ "$1" = root ]; then echo "${STUB}/root"; fi'),
        ("claude", '[ -e "${STUB}/binary" ] && echo 2.1.321'),
        ("node", 'echo "$1" >> "${STUB}/ran"; [ -n "${STUB_BROKEN:-}" ] || touch "${STUB}/binary"'),
    ):
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (stubs / name).chmod(0o755)

    def run(**env):
        # As GitHub runs a composite action's bash step.
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", install["run"]],
            env={"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "STUB": str(tmp_path), **env},
            capture_output=True, text=True, check=False,
        )

    result = run()
    assert result.returncode == 0, result.stderr
    assert result.stdout == "2.1.321\n"
    assert (tmp_path / "ran").read_text(encoding="utf-8") == f"{tmp_path}/root/@anthropic-ai/claude-code/install.cjs\n"
    # An npm that ran the script left the binary: it is not run again.
    assert run().returncode == 0
    assert (tmp_path / "ran").read_text(encoding="utf-8").count("\n") == 1
    # A binary that is still missing ends the job here, not when the agent is first run.
    (tmp_path / "binary").unlink()
    assert run(STUB_BROKEN="1").returncode != 0


def test_claude_code_install_is_version_pinned_consistently():
    offenders = []
    for path in _automation_yaml_files():
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = _CLAUDE_CODE_INSTALL_RE.search(line)
            if not match:
                continue
            version = match.group(1)
            if version != _EXPECTED_CLAUDE_CODE_VERSION:
                offenders.append(
                    f"{path}:{line_no}: expected claude-code@{_EXPECTED_CLAUDE_CODE_VERSION}, got {version or 'latest'}"
                )

    assert offenders == []


def test_workflows_install_project_metadata_not_duplicate_requirements():
    offenders = []
    for path in _automation_yaml_files():
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _OLD_REQUIREMENTS_INSTALL_RE.search(line):
                offenders.append(f"{path}:{line_no}: {line.strip()}")

    assert offenders == []


def test_workflows_use_shared_agent_setup_action():
    offenders = []
    for path in _workflow_files():
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _DIRECT_AGENT_SETUP_RE.search(line):
                offenders.append(f"{path}:{line_no}: {line.strip()}")

    assert offenders == []


def test_github_app_tokens_request_explicit_permissions():
    offenders = []
    token_action = "uses: actions/create-github-app-token@"
    for path in _workflow_files():
        lines = path.read_text(encoding="utf-8").splitlines()
        for line_no, line in enumerate(lines, start=1):
            if token_action not in line:
                continue
            block = []
            for later in lines[line_no:]:
                if later.startswith("      - name: "):
                    break
                block.append(later)
            if not any("permission-" in later for later in block):
                offenders.append(f"{path}:{line_no}: create-github-app-token has no explicit permissions")

    assert offenders == []


def test_push_capable_app_tokens_can_update_workflows():
    """Push tokens need workflows:write for commits touching .github/workflows."""
    required_steps = {
        ".github/workflows/backport.yml": "Generate GitHub App token",
        ".github/workflows/backport-sweep.yml": "Generate publication token",
        ".github/workflows/manual-revert-commit.yml": "Generate GitHub App token",
    }
    offenders = []
    for workflow, step_name in required_steps.items():
        path = Path(workflow)
        lines = path.read_text(encoding="utf-8").splitlines()
        for line_no, line in enumerate(lines, start=1):
            if line.strip() != f"- name: {step_name}":
                continue
            block = []
            for later in lines[line_no:]:
                if later.startswith("      - name: "):
                    break
                block.append(later)
            if not any("permission-workflows: write" in later for later in block):
                offenders.append(f"{path}:{line_no}: {step_name} lacks permission-workflows: write")
            break
        else:
            offenders.append(f"{path}: missing token step {step_name!r}")

    assert offenders == []


def test_backport_workflows_refresh_credentials_after_validation():
    for filename, job_name in (
        ("backport-sweep.yml", "sweep"),
    ):
        text = (Path(".github/workflows") / filename).read_text(encoding="utf-8")
        assert (
            text.index("- name: Generate preparation token")
            < text.index("- name: Prepare backport sweep")
            < text.index("- name: Generate publication token")
            < text.index("- name: Publish backport sweep")
            < text.index("- name: Clean up prepared sweep")
        )
        assert "TARGET_TOKEN: ${{ steps.prepare-token.outputs.token }}" in text
        assert "TARGET_TOKEN: ${{ steps.publish-token.outputs.token }}" in text
        assert "--target-token" not in text

        workflow = yaml.load(text, Loader=yaml.BaseLoader)
        job = workflow["jobs"][job_name]
        aws_step = next(
            step
            for step in job["steps"]
            if step.get("name") == "Configure AWS credentials"
        )
        assert int(aws_step["with"]["role-duration-seconds"]) >= (
            int(job["timeout-minutes"]) * 60
        )



def test_backport_workflows_remove_container_owned_prepared_worktrees():
    for filename, job_name in (
        ("backport-sweep.yml", "sweep"),
    ):
        workflow = yaml.load(
            (Path(".github/workflows") / filename).read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        cleanup = next(
            step
            for step in workflow["jobs"][job_name]["steps"]
            if step.get("name") == "Clean up prepared sweep"
        )
        assert 'sudo -n rm -rf -- "${RUNNER_TEMP}/backport-sweep"' in cleanup["run"]


def test_backport_branch_mutations_share_one_concurrency_group():
    groups = []
    for filename, job_name in (
        ("backport-sweep.yml", "sweep"),
        ("backport-ci-followup.yml", "follow-up"),
    ):
        workflow = yaml.load(
            (Path(".github/workflows") / filename).read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        concurrency = workflow["jobs"][job_name]["concurrency"]
        groups.append(concurrency["group"])
        assert concurrency["cancel-in-progress"] == "false"
        assert concurrency["queue"] == "max"

    assert groups == [
        "backport-branch-mutation-${{ matrix.repo }}-${{ matrix.branch }}",
        "backport-branch-mutation-${{ matrix.repo }}-${{ matrix.branch }}",
    ]


def test_agent_fix_concurrency_groups_never_drop_a_queued_run():
    expected_groups = {
        "agent-fix.yml": "agent-fix-${{ inputs.repo }}-${{ inputs.pr }}",
        "backport-ci-followup.yml": (
            "backport-branch-mutation-${{ matrix.repo }}-${{ matrix.branch }}"
        ),
        # The whole run of one issue is the unit, not a job of it.
        "agent-fix-ci-issues.yml": "agent-fix-issue-${{ inputs.issue }}",
    }
    for filename, job_name in (
        ("agent-fix.yml", "agent-fix"), ("backport-ci-followup.yml", "follow-up"), ("agent-fix-ci-issues.yml", None),
    ):
        workflow = yaml.load(
            (Path(".github/workflows") / filename).read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        concurrency = workflow["jobs"][job_name]["concurrency"] if job_name else workflow["concurrency"]
        assert concurrency == {
            "group": expected_groups[filename],
            "cancel-in-progress": "false",
            "queue": "max",
        }, filename


def test_backport_sweep_exposes_scoped_req_res_validation_bypass():
    workflow = yaml.load(
        (Path(".github/workflows") / "backport-sweep.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )

    skip_input = workflow["on"]["workflow_dispatch"]["inputs"][
        "skip_req_res_validation"
    ]
    assert skip_input["type"] == "boolean"
    assert skip_input["default"] == "false"
    assert (
        workflow["jobs"]["sweep"]["env"]["BACKPORT_SKIP_REQ_RES_VALIDATION"]
        == "${{ github.event_name == 'workflow_dispatch' && "
        "inputs.skip_req_res_validation == true && '1' || '0' }}"
    )


def test_the_comment_poller_dispatches_with_a_separate_token():
    workflow = yaml.load(Path(".github/workflows/agent-fix-comment-poll.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    steps = {step.get("name"): step for step in next(iter(workflow["jobs"].values()))["steps"]}
    target, dispatch = steps["Generate App token"]["with"], steps["Generate dispatch token"]["with"]
    assert target["repositories"] == "valkey" and "permission-actions" not in target
    assert dispatch["repositories"] == "valkey-ci-agent" and dispatch["permission-actions"] == "write"
    assert set(k for k in dispatch if k.startswith("permission-")) == {"permission-actions", "permission-metadata"}


def test_the_fix_runs_start_only_from_their_front_doors():
    # The poller and the backport follow-up keep main's hourly schedules; the
    # runs they start are dispatched, and the issue dispatcher has its switch.
    for filename, triggers in (
        ("agent-fix-comment-poll.yml", {"schedule", "workflow_dispatch"}),
        ("backport-ci-followup.yml", {"schedule", "workflow_dispatch"}),
        ("agent-fix.yml", {"workflow_dispatch"}),
        ("agent-fix-ci-issues.yml", {"workflow_dispatch"}),
    ):
        workflow = yaml.load(
            (Path(".github/workflows") / filename).read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        assert set(workflow["on"]) == triggers, filename


def test_labelled_issues_are_picked_up_only_while_the_switch_is_on():
    workflow = yaml.load(Path(".github/workflows/agent-fix-labelled-dispatch.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    job = workflow["jobs"]["dispatch"]
    # Off unless the variable says true, as the detector's queue is: one switch, one polarity.
    # A run that another run queued is under the switch like a scheduled one: off, the chain of runs ends.
    assert (
        "((github.event_name == 'workflow_dispatch' && !inputs.sustained) || vars.AGENT_FIX_DISPATCH == 'true')"
    ) in job["if"]
    assert workflow["on"]["schedule"] == [{"cron": "41 * * * *"}]
    steps = {step.get("name"): step for step in job["steps"]}
    # A scheduled run and one another run queued read the labelled issues every five minutes; one started by hand, once.
    sustained = "(github.event_name == 'schedule' || inputs.sustained)"
    assert steps["Dispatch"]["env"]["AGENT_FIX_DISPATCH_INTERVAL_SECONDS"] == f"${{{{ {sustained} && '300' || '0' }}}}"
    assert steps["Dispatch"]["env"]["AGENT_FIX_DISPATCH_DURATION_SECONDS"] == f"${{{{ {sustained} && '3300' || '0' }}}}"
    # The next run waits for this one, and no run that waits takes its place: one started by hand would end the chain.
    assert job["concurrency"] == {
        "group": "agent-fix-labelled-dispatch${{ inputs.dry_run && '-dry-run' || '' }}",
        "cancel-in-progress": "false", "queue": "max",
    }
    # The pull requests are looked after once an hour, not once a run.
    assert "github.event_name == 'schedule'" in workflow["jobs"]["upkeep"]["if"]
    # The bound on runs at once is the code's (issue_dispatch.MAX_RUNS); the input is a hand run's own number.
    assert steps["Dispatch"]["env"]["MAX_RUNS"] == "${{ inputs.max_runs }}"
    assert steps["Dispatch"]["env"]["DRY_RUN"] == "${{ github.event_name == 'workflow_dispatch' && inputs.dry_run }}"
    token = steps["Generate target repository token"]["with"]
    # Issues are written once: a labelling whose attempts are used up is answered, and loses its label.
    assert {k: v for k, v in token.items() if k.startswith("permission-")} == {
        "permission-issues": "write", "permission-pull-requests": "read", "permission-metadata": "read",
    }


def test_a_labelled_run_answers_a_label_only_while_the_switch_is_on_and_takes_the_commit_quoted():
    """A run started by hand writes to Valkey like a dispatched one; a replay writes nothing, and runs either way."""
    workflow = yaml.load(Path(".github/workflows/agent-fix-labelled.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    job = workflow["jobs"]["fix"]
    assert "(inputs.replay != '' || vars.AGENT_FIX_DISPATCH == 'true')" in job["if"]
    # Built with format(), the replay commit is quoted by toJSON: a quote typed into it adds no key to the request.
    assert '"replay":{2}' in job["with"]["request"] and "toJSON(inputs.replay)" in job["with"]["request"]
    assert '"replay":"{2}"' not in job["with"]["request"]


def test_the_issue_dispatcher_schedule_runs_only_while_the_switch_is_on_and_never_writes_valkey():
    workflow = yaml.load(Path(".github/workflows/agent-fix-ci-issue-dispatch.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    job = workflow["jobs"]["dispatch"]
    # The same switch as the labelled queue's, with the same polarity: off unless it says true.
    assert "vars.AGENT_FIX_DISPATCH == 'true'" in job["if"]
    assert "AGENT_FIX_CI_ISSUES_AUTO_DISPATCH" not in job["if"]
    assert "github.event_name == 'workflow_dispatch'" in job["if"]
    steps = {step.get("name"): step for step in job["steps"]}
    token = steps["Generate target repository token"]["with"]
    assert token["repositories"] == "valkey"
    assert {k: v for k, v in token.items() if k.startswith("permission-")} == {
        "permission-issues": "read", "permission-pull-requests": "read", "permission-metadata": "read",
    }


def test_agent_fix_issue_runs_are_named_for_the_dispatcher():
    from scripts.agent_fix.issue_dispatch import RUN_NAME

    workflow = yaml.load(Path(".github/workflows/agent-fix-ci-issues.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    name = workflow["run-name"].replace("${{ inputs.issue }}", "123")
    with_run = name.replace("${{ inputs.run_id && format(' (run {0})', inputs.run_id) || '' }}", " (run 456)")
    without = name.replace("${{ inputs.run_id && format(' (run {0})', inputs.run_id) || '' }}", "")
    assert RUN_NAME.match(with_run).group("issue", "run") == ("123", "456")
    assert RUN_NAME.match(without).group("issue", "run") == ("123", None)


def test_the_weekly_review_publishes_only_while_the_one_dispatch_switch_is_on():
    """The learning run follows AGENT_FIX_DISPATCH like the other agent-fix workflows; it has no switch of its own."""
    text = Path(".github/workflows/learning.yml").read_text(encoding="utf-8")
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert workflow["on"]["schedule"] == [{"cron": "17 5 * * 1"}]
    # A scheduled run reflects and fixes only with the switch on; one started by hand does either way.
    assert workflow["jobs"]["reflect"]["if"] == (
        "github.event_name == 'workflow_dispatch' || vars.AGENT_FIX_DISPATCH == 'true'"
    )
    # It publishes only with the switch on: on the schedule as is, by hand only with dry_run off.
    assert workflow["jobs"]["report"]["env"]["PUBLISH"] == (
        "${{ vars.AGENT_FIX_DISPATCH == 'true' && (github.event_name == 'schedule' || inputs.dry_run == false) }}"
    )
    assert "LEARNING_PUBLISH" not in text


# --- agent-fix-run.yml: every fix is plan -> fix -> [plan-upstream -> fix-upstream] -> publish,
# each fix job one of agent-fix-job.yml's fix-in-job | fix-in-container | fix-local

_RUN = Path(".github/workflows/agent-fix-run.yml")
_JOB = Path(".github/workflows/agent-fix-job.yml")


def _run_jobs():
    return yaml.safe_load(_RUN.read_text(encoding="utf-8"))["jobs"]


def _fix_jobs():
    return yaml.safe_load(_JOB.read_text(encoding="utf-8"))["jobs"]


def test_every_fix_front_door_runs_the_shared_fix():
    from scripts.agent_fix.models import FrontDoor

    doors = set()
    for filename, job_id in (("agent-fix.yml", "agent-fix"), ("backport-ci-followup.yml", "follow-up"),
                             ("agent-fix-ci-issues.yml", "fix"), ("agent-fix-labelled.yml", "fix"),
                             ("agent-fix-labelled-dispatch.yml", "upkeep"), ("agent-fix-review.yml", "review")):
        job = yaml.safe_load((Path(".github/workflows") / filename).read_text(encoding="utf-8"))["jobs"][job_id]
        assert job["uses"] == f"./{_RUN.as_posix()}", filename
        # actions: read lets the plan job read earlier plans, which record
        # the failed attempts no comment does.
        assert job["permissions"] == {"actions": "read", "contents": "read", "id-token": "write"}, filename
        # Exactly what the run declares, not every secret of the repository.
        assert job["secrets"] == {
            name: f"${{{{ secrets.{name} }}}}"
            for name in ("VALKEYRIE_BOT_APP_ID", "VALKEYRIE_BOT_PRIVATE_KEY", "AWS_ROLE_ARN")
        }, filename
        doors.add(job["with"]["front_door"])
    assert doors == {door.value for door in FrontDoor}


def test_the_publish_job_names_the_model_the_fix_job_ran():
    """The session runs in one job and its commit is made in another: both read the model from the same variable."""
    model = "${{ vars.CI_AGENT_CLAUDE_MODEL }}"
    sessions = [
        step for job in _fix_jobs().values() for step in job["steps"] if "CI_AGENT_CLAUDE_MODEL" in step.get("env", {})
    ]
    assert sessions and all(step["env"]["CI_AGENT_CLAUDE_MODEL"] == model for step in sessions)
    publish = next(
        step for step in _run_jobs()["publish"]["steps"] if "scripts.agent_fix.run publish" in step.get("run", "")
    )
    assert publish["env"]["CI_AGENT_CLAUDE_MODEL"] == model


def test_only_the_plan_and_publish_jobs_hold_a_github_token():
    jobs = _run_jobs()
    for job_id, command in (("plan", "python -m scripts.agent_fix.run plan "),
                            ("plan-upstream", "python -m scripts.agent_fix.run plan-upstream"),
                            ("publish", "python -m scripts.agent_fix.run publish")):
        steps = jobs[job_id]["steps"]
        tokens = [step for step in steps if "actions/create-github-app-token@" in step.get("uses", "")]
        # The one session beside a token that writes has no tools (``upstream.same_fault``), and the fix is
        # published, or answered with, whether or not it can be had.
        model = [step for step in steps if "configure-aws-credentials@" in step.get("uses", "")
                 or (step.get("with") or {}).get("install-claude")]
        assert [step["name"] for step in model] == (
            ["Install Claude Code", "Configure AWS credentials"] if job_id == "publish" else []
        ), job_id
        assert all(step["continue-on-error"] is True for step in model)
        assert "\n".join(step.get("run", "") for step in steps).count(command) == 1, job_id
        assert jobs[job_id]["runs-on"] == "ubuntu-24.04", job_id
        if job_id == "plan-upstream":
            # It only reads the default branch: its tip, the test's file and the workflow file.
            assert [token["id"] for token in tokens] == ["target-token"]
            assert {k: v for k, v in tokens[0]["with"].items() if k.startswith("permission-")} == {
                "permission-contents": "read", "permission-metadata": "read",
            }
            assert jobs[job_id]["permissions"] == {"contents": "read"}
            continue
        plan = job_id == "plan"
        assert [token["id"] for token in tokens] == (
            ["target-token"] if plan else ["target-token", "push-token", "ci-token"]
        )
        permissions = {k: v for k, v in tokens[0]["with"].items() if k.startswith("permission-")}
        # The plan only reads and answers (a comment, a reaction, a label taken off); publish pushes and opens
        # PRs. Looking after the bot's own pull requests marks one ready for review from the plan. A labelled
        # issue's branch goes to the bot's fork when it has one, and its publish then cannot write the target's code.
        assert permissions == {
            "permission-actions": "read", "permission-issues": "write", "permission-metadata": "read",
            # Publish writes the target's code only when the plan's push does not go to the bot's fork: the same
            # output that mints the fork's token decides it, and no front door is named.
            "permission-contents": "read" if plan else "${{ needs.plan.outputs.push_repo != '' && 'read' || 'write' }}",
            "permission-pull-requests": (
                "${{ (inputs.front_door == 'upkeep' || inputs.front_door == 'label') && 'write' || 'read' }}"
            ) if plan else "write",
            # The PR command's gate checks team membership.
            **({"permission-members": "read"} if plan else {}),
        }, job_id
        if not plan:
            # Publish mints exactly one of its two target tokens: workflows:write only
            # for a push that may change .github/ (policy.allows_ci_changes).
            plain, fork, ci = tokens
            assert plain["if"] == "needs.plan.outputs.ci_changes != 'true'"
            assert ci["if"] == "needs.plan.outputs.ci_changes == 'true'"
            ci_permissions = {k: v for k, v in ci["with"].items() if k.startswith("permission-")}
            assert ci_permissions == {**permissions, "permission-contents": "write", "permission-workflows": "write"}
            # The fork's token pushes a branch there and nothing else, and only where a fork is named and this
            # run's plan pushes to it (run.pushed_to_fork), whatever the front door.
            assert fork["if"] == "steps.fork.outputs.owner != ''"
            named = next(step for step in steps if step.get("id") == "fork")
            assert named["if"] == "vars.AGENT_FIX_PUSH_REPO != '' && needs.plan.outputs.push_repo == vars.AGENT_FIX_PUSH_REPO"
            assert jobs["plan"]["outputs"]["push_repo"] == "${{ steps.plan.outputs.push_repo }}"
            # workflows: write only so that a fork behind the target takes the target's own workflow files.
            assert {k: v for k, v in fork["with"].items() if k.startswith("permission-")} == {
                "permission-contents": "write", "permission-workflows": "write", "permission-metadata": "read",
            }
            assert (fork["with"]["owner"], fork["with"]["repositories"]) == (
                "${{ steps.fork.outputs.owner }}", "${{ steps.fork.outputs.name }}",
            )
            assert {k: v for k, v in ci["with"].items() if not k.startswith("permission-")} == {
                k: v for k, v in plain["with"].items() if not k.startswith("permission-")
            }
        if job_id == "publish":
            publish_step = next(step for step in steps if command in step.get("run", ""))
            # An issue's fix is a pull request, a detector's and a labelled one's alike: no variable says so.
            assert not {k for k in publish_step["env"] if "PUBLISH" in k}
            assert publish_step["env"]["TARGET_TOKEN"] == (
                "${{ steps.ci-token.outputs.token || steps.target-token.outputs.token }}"
            )
            # No cap on open pull requests and no pause: a labelled issue's change and a failing test's fix are
            # each published once, so nothing turns a pull request into a comment.
            assert not {k for k in publish_step["env"] if "MAX_OPEN" in k or "REVIEWED_THROUGH" in k}
            assert publish_step["env"]["PUSH_TOKEN"] == "${{ steps.push-token.outputs.token }}"
        assert jobs[job_id]["permissions"] == {
            **({"actions": "read"} if job_id == "plan" else {}), "contents": "read",
            # The model's role alone.
            **({"id-token": "write"} if job_id == "publish" else {}),
        }, job_id
    assert _RUN.read_text(encoding="utf-8").count("actions/create-github-app-token@") == 5
    assert "create-github-app-token@" not in _JOB.read_text(encoding="utf-8")
    assert jobs["plan"]["outputs"]["ci_changes"] == "${{ steps.plan.outputs.ci_changes }}"


_FIX_JOBS = ("fix-in-job", "fix-in-container", "fix-local")


def test_the_fix_runs_in_the_failed_job_or_on_the_bots_runner():
    from scripts.agent_fix.engine import PREPARE_BUDGET_S

    jobs = _fix_jobs()
    in_job, in_container, local = (jobs[job_id] for job_id in _FIX_JOBS)
    assert "inputs.container == ''" in in_job["if"] and "container" not in in_job
    assert "inputs.container != ''" in in_container["if"]
    assert in_container["container"] == "${{ inputs.container }}"
    # Without git in the container, job.sh makes the checkout an archive of the commit.
    assert in_container["env"]["AGENT_FIX_REPOSITORY"] == "${{ inputs.use_repo }}"
    assert in_container["env"]["AGENT_FIX_COMMIT"] == "${{ inputs.use_git_ref }}"
    for job in (in_job, in_container):
        assert job["runs-on"] == "${{ inputs.runs_on }}"
        assert job["timeout-minutes"] == "${{ fromJSON(inputs.timeout_minutes) }}"
        assert job["env"]["AGENT_FIX_IN_JOB"] == "1"
        main, extra, download = job["steps"][:3]
        assert main["with"]["repository"] == "${{ inputs.use_repo }}"
        assert main["with"]["ref"] == "${{ inputs.use_git_ref }}"
        assert extra["if"] == "inputs.extra_repository != ''"
        assert extra["with"]["path"] == "${{ inputs.extra_path }}"
        assert download["name"] == "Agent fix: download the plan"
        setup = next(step for step in job["steps"] if step["name"] == "Run the job's own setup and build")
        assert setup["shell"] == "bash"
        assert setup["run"].endswith('scripts/agent_fix/job.sh" setup')
    assert "AGENT_FIX_IN_JOB" not in str(local)
    assert local["runs-on"] == "ubuntu-24.04"
    # The job outlasts the engine's whole budget for a fix, and the setup and the clone that come before it.
    assert local["timeout-minutes"] * 60 >= PREPARE_BUDGET_S + 20 * 60
    for job_id in _FIX_JOBS:
        assert jobs[job_id]["permissions"] == {"contents": "read", "id-token": "write"}, job_id
        steps = jobs[job_id]["steps"]
        download = next(step for step in steps if step.get("name") == "Agent fix: download the plan")
        upload = next(step for step in steps if step.get("name") == "Agent fix: upload the result")
        assert download["with"]["name"] == "${{ inputs.plan }}", job_id
        assert upload["with"]["name"] == "${{ inputs.result }}", job_id


def test_the_publisher_reaches_the_model_that_judges_a_report_and_ends_before_its_tokens_do():
    from scripts.agent_fix.upstream import _JUDGE_SECONDS

    path = Path(".github/workflows/agent-fix-promote.yml")
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["promote"]
    steps = {step["name"]: step for step in job["steps"]}

    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert job["env"]["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert steps["Set up agent dependencies"]["with"] == {"install-claude": "true"}
    assert steps["Configure AWS credentials"]["with"]["role-to-assume"] == "${{ secrets.AWS_ROLE_ARN }}"
    # The open pull requests a report is compared with are read, and nothing of theirs is written.
    token = steps["Generate organisation token"]["with"]
    assert {name: level for name, level in token.items() if name.startswith("permission-")} == {
        "permission-issues": "write", "permission-pull-requests": "read", "permission-metadata": "read",
    }
    # Longer than one session, and shorter than the hour the App's token and the role last: a run that outlived
    # them would stop wherever it was.
    assert _JUDGE_SECONDS < job["timeout-minutes"] * 60 < 3600
    publish = steps["Publish"]
    # The session asks for the model the bot's other sessions are told to ask for.
    assert publish["env"]["CI_AGENT_CLAUDE_MODEL"] == "${{ vars.CI_AGENT_CLAUDE_MODEL }}"
    # A run that fails for a report it could not judge still shows what it did, and which report waits.
    script = publish["run"]
    assert '> promoted.json || status=$?' in script and script.rstrip().endswith('exit "${status}"')
    assert script.index("cat promoted.json") < script.index("GITHUB_STEP_SUMMARY") < script.index('exit "${status}"')
    # What a session wrote about a report that is not public is uploaded nowhere.
    assert not any("upload-artifact@" in step.get("uses", "") for step in job["steps"])


def test_the_eligibility_run_may_write_to_the_backport_projects_and_to_nothing_else():
    path = Path(".github/workflows/backport-eligibility.yml")
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["eligibility"]
    steps = {step["name"]: step for step in job["steps"]}

    # A pull request is put on a project, and nothing is written on the pull request itself.
    token = steps["Generate GitHub App token"]["with"]
    assert {name: level for name, level in token.items() if name.startswith("permission-")} == {
        "permission-contents": "read", "permission-pull-requests": "read", "permission-metadata": "read",
        "permission-organization-projects": "write",
    }
    # It ends while its token and the model's role still last, and in time to upload what a run cut short had written.
    assert steps["Evaluate merged PRs"]["timeout-minutes"] < job["timeout-minutes"] < 60
    # A run started by hand queues nothing unless it is told to.
    assert job["env"]["DRY_RUN"] == (
        "${{ github.event_name == 'workflow_dispatch' && (inputs.dry_run && 'true' || 'false') || 'false' }}"
    )


def test_the_bots_runner_takes_over_a_fix_job_that_stopped_before_the_fix_started():
    jobs = _fix_jobs()
    in_job, in_container, local = (jobs[job_id] for job_id in _FIX_JOBS)
    for job in (in_job, in_container):
        # Not the run's failure: publish fails the run for an attempt that started and failed.
        assert job["continue-on-error"] is True
        assert job["outputs"] == {"started": "${{ steps.fix.outputs.started }}"}
        fix = next(step for step in job["steps"] if step.get("id") == "fix")
        assert fix["run"].endswith('scripts/agent_fix/job.sh" run')
    assert "continue-on-error" not in local and "outputs" not in local
    assert local["needs"] == ["fix-in-job", "fix-in-container"]
    # A lost runner sets no output either. The job that did not run is skipped, and has none.
    assert local["if"] == (
        "${{ !cancelled() && (inputs.mode == 'local' || (inputs.mode == 'job'"
        " && needs.fix-in-job.outputs.started != 'true' && needs.fix-in-container.outputs.started != 'true')) }}"
    )
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    run_fix = script[script.index("run_fix() {"):script.index("\nensure_result() {")]
    started = 'echo "started=true" >> "${GITHUB_OUTPUT}"'
    # After the checks that end the job themselves, and before the engine, which records every attempt it starts.
    assert run_fix.rindex("|| fail ") < run_fix.index(started) < run_fix.index("python -m scripts.agent_fix.run fix")
    assert script.count(started) == 1


def test_a_sweeps_fix_for_a_test_unstable_has_is_made_in_unstables_own_job():
    jobs = _run_jobs()
    outputs = ("mode", "job", "runs_on", "container", "timeout_minutes", "use_repo", "use_git_ref",
               "extra_repository", "extra_ref", "extra_path")
    for job_id, plan_job, artifacts in (("fix", "plan", ("agent-fix-plan", "agent-fix-result")),
                                        ("fix-upstream", "plan-upstream",
                                         ("agent-fix-upstream-plan", "agent-fix-upstream-result"))):
        job = jobs[job_id]
        assert job["uses"] == f"./{_JOB.as_posix()}" and job["needs"] == plan_job
        assert job["permissions"] == {"contents": "read", "id-token": "write"}
        assert job["secrets"] == {"AWS_ROLE_ARN": "${{ secrets.AWS_ROLE_ARN }}"}
        assert job["with"] == {
            "plan": f"{artifacts[0]}-${{{{ inputs.key }}}}",
            "result": f"{artifacts[1]}-${{{{ inputs.key }}}}-${{{{ needs.{plan_job}.outputs.attempt }}}}",
            **{name: f"${{{{ needs.{plan_job}.outputs.{name} }}}}" for name in outputs},
        }
        assert set(jobs[plan_job]["outputs"]) >= set(outputs)
    # In unstable's job, or on the bot's runner when it cannot host the fix, like the release branch's.
    assert jobs["fix-upstream"]["if"] == jobs["fix"]["if"].replace("needs.plan.", "needs.plan-upstream.")
    assert jobs["plan-upstream"]["needs"] == ["plan", "fix"]
    assert "needs.plan.outputs.upstream == 'true'" in jobs["plan-upstream"]["if"]
    assert jobs["plan"]["outputs"]["upstream"] == "${{ steps.plan.outputs.upstream }}"
    assert jobs["publish"]["needs"] == ["plan", "fix", "plan-upstream", "fix-upstream"]
    # A sweep's outcome is the one plan-upstream passed on or unstable's job made, never the release branch's.
    download = next(step for step in jobs["publish"]["steps"] if step.get("name") == "Download the fix")
    assert download["with"]["name"] == (
        "${{ needs.plan.outputs.upstream == 'true'"
        " && format('agent-fix-upstream-result-{0}-{1}', inputs.key, needs.plan.outputs.attempt)"
        " || format('agent-fix-result-{0}-{1}', inputs.key, needs.plan.outputs.attempt) }}"
    )


def test_a_result_is_named_by_the_attempt_its_plan_was_made_in():
    """A run started again makes a new plan. When its fix job then uploads nothing, publish must find no result:
    under one name for every attempt, it found the earlier attempt's, made from another plan."""
    jobs = _run_jobs()
    attempt = "${{ needs.plan.outputs.attempt }}"
    # The plan job's own attempt, which a later attempt that does not run it again still reads.
    assert jobs["plan"]["outputs"]["attempt"] == "${{ github.run_attempt }}"
    assert jobs["plan-upstream"]["outputs"]["attempt"] == attempt
    results = [
        str(step["with"]["name"])
        for job in jobs.values() for step in job.get("steps", ())
        if "-result-" in str(step.get("with", {}).get("name", ""))
    ]
    # plan-upstream reads the fix's and writes its own; publish reads one of the two.
    assert len(results) == 3 and all("needs.plan.outputs.attempt" in name for name in results)
    assert "github.run_attempt" not in _RUN.read_text().replace(jobs["plan"]["outputs"]["attempt"], "")


def test_every_fix_job_uses_the_same_isolated_lifecycle():
    from scripts.agent_fix.engine import PREPARE_BUDGET_S

    jobs = _fix_jobs()
    for job_id in _FIX_JOBS:
        steps = jobs[job_id]["steps"]
        names = [step.get("name") for step in steps]
        for name in (
            "Agent fix: check out the agent",
            "Agent fix: set up the agent",
            "Agent fix: stage the isolated checkout",
            "Agent fix: configure AWS credentials",
            "Agent fix: prepare the fix in this job",
            "Agent fix: ensure the fix has a result",
            "Agent fix: clean up the isolated checkout",
            "Agent fix: upload the result",
        ):
            assert names.count(name) == 1, (job_id, name)
        assert names.index("Agent fix: stage the isolated checkout") < names.index(
            "Agent fix: configure AWS credentials"
        )
        assert names.index("Agent fix: prepare the fix in this job") < names.index(
            "Agent fix: ensure the fix has a result"
        ) < names.index(
            "Agent fix: clean up the isolated checkout"
        ) < names.index("Agent fix: upload the result")
        upload = next(
            step for step in steps
            if "actions/upload-artifact@" in step.get("uses", "")
        )
        assert upload["with"]["if-no-files-found"] == "error"
        # Whatever the fix came to: a result is made for it, the account and its checkout go, the result is kept.
        for name in ("ensure the fix has a result", "clean up the isolated checkout", "upload the result"):
            assert next(step for step in steps if step.get("name") == f"Agent fix: {name}")["if"] == "always()", name
        # The job holds no GitHub token, and no checkout leaves one in the tree a session works in.
        checkouts = [step for step in steps if "actions/checkout@" in step.get("uses", "")]
        assert checkouts and all(step["with"]["persist-credentials"] is False for step in checkouts), job_id
        aws = next(step for step in steps if "configure-aws-credentials@" in step.get("uses", ""))
        # The model's session outlasts the engine's whole budget for a fix, and the steps before the engine starts.
        assert aws["with"]["role-duration-seconds"] >= PREPARE_BUDGET_S + 20 * 60

    container_setup = next(
        step for step in jobs["fix-in-container"]["steps"]
        if step["name"] == "Agent fix: set up the agent"
    )
    assert container_setup["with"]["system-packages"] == "true"


def test_the_job_setup_and_dependencies_run_before_any_credential_and_the_agent_apart():
    for job_id in _FIX_JOBS:
        names = [step.get("name") for step in _fix_jobs()[job_id]["steps"]]
        before = "Install Valkey build and test dependencies" if job_id == "fix-local" else "Run the job's own setup and build"
        assert names.index(before) < names.index("Agent fix: configure AWS credentials"), job_id
        if job_id != "fix-local":
            assert names.index("Agent fix: stage the isolated checkout") < names.index(before)
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    assert script.index("AGENT_FIX_USER=") < script.index("python -m scripts.agent_fix.run fix")
    assert "TOKEN" not in script


def test_the_fix_uses_a_temp_checkout_without_acl_grants():
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    packages = Path(".github/actions/setup-agent/system-packages.sh").read_text(encoding="utf-8")
    assert "setfacl" not in script
    assert "chmod +a" not in script
    assert " acl" not in packages
    assert 'mktemp -d "${temp_root}/valkey-agent-fix.XXXXXX"' in script
    assert "/private/tmp" in script
    assert 'cp -R "${GITHUB_WORKSPACE}/." "${repo}/"' in script


def test_a_job_is_told_of_a_missing_sandbox_by_the_check_a_session_is_refused_a_shell_by(monkeypatch, tmp_path):
    """A session with no process namespace for its commands gets no shell: the job goes on and says what is lost."""
    from scripts.ai import claude_code

    action = yaml.safe_load(Path(".github/actions/setup-agent/action.yml").read_text(encoding="utf-8"))
    step = next(
        step for step in action["runs"]["steps"]
        if step["name"] == "Install what keeps a session's shell from its credentials"
    )
    asked = []
    monkeypatch.setattr(claude_code.sys, "platform", "linux")
    monkeypatch.setattr(claude_code.shutil, "which", lambda _name: "/usr/bin/bwrap")
    monkeypatch.setattr(claude_code, "as_user", lambda _user, _env, argv, **_kwargs: asked.append(argv) or (
        SimpleNamespace(argv=["true"], env={})
    ))
    claude_code._commands_cannot_see_the_session.cache_clear()
    try:
        assert claude_code._commands_cannot_see_the_session("someone")
    finally:
        claude_code._commands_cannot_see_the_session.cache_clear()
    assert shlex.join(asked[0]) in step["run"]
    # Where the check fails, or the package cannot be had, the step passes with a warning.
    for name, exits in (("bwrap", 1), ("sudo", 1)):
        (tmp_path / name).write_text(f"#!/bin/sh\nexit {exits}\n")
        (tmp_path / name).chmod(0o755)
    ran = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]], capture_output=True, text=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, timeout=60,
    )
    assert ran.returncode == 0 and "::warning::" in ran.stdout and "gets no shell" in ran.stdout


def test_the_original_actions_checkout_is_never_handed_to_the_agent():
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    assert 'cp -R "${GITHUB_WORKSPACE}/." "${repo}/"' in script
    assert 'rm -rf -- "${repo}/.agent-fix"' in script
    assert 'config --local --unset-all http.https://github.com/.extraheader' in script
    assert "chown" not in script[script.index("stage() {"):script.index("setup_job() {")]


def _restore_agent(workspace: Path, temp: Path) -> subprocess.CompletedProcess[str]:
    """Run job.sh's own ``restore_agent`` (and ``as_root``) against ``workspace``."""
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    functions = "".join(
        re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", script, re.MULTILINE | re.DOTALL).group(0)
        for name in ("as_root", "restore_agent")
    )
    program = (
        'set -euo pipefail\nsudo() { [[ "$1" == -n ]] && shift; "$@"; }\n' + functions
        + f'agent={temp / "agent-fix"}\nhome={workspace / ".agent-fix"}\nrestore_agent\n'
    )
    return subprocess.run(["bash", "-c", program], capture_output=True, text=True, check=False)


def _agent_code(root: Path) -> Path:
    action = root / ".github" / "actions" / "setup-agent" / "action.yml"
    action.parent.mkdir(parents=True)
    action.write_text("name: the real agent setup\n")
    return action


def test_the_agents_code_is_put_back_for_the_jobs_own_cleanup():
    """Its setup is a composite action of this checkout: the post phase reads it from there."""
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    stage = script[script.index("stage() {"):script.index("setup_job() {")]
    assert stage.index('mv -- "${home}" "${agent}"') < stage.index(
        'cp -R "${GITHUB_WORKSPACE}/." "${repo}/"'
    )


@pytest.mark.parametrize("planted", ["directory", "link"])
def test_what_the_agent_left_at_the_agents_path_is_never_what_the_cleanup_reads(tmp_path, planted):
    workspace, temp, outside = tmp_path / "workspace", tmp_path / "temp", tmp_path / "outside"
    workspace.mkdir()
    _agent_code(temp / "agent-fix")
    home = workspace / ".agent-fix"
    if planted == "directory":
        # The account owns the workspace: it can make the path a directory of
        # its own, which a plain move would move the real code into.
        (_agent_code(home)).write_text("name: the agent's own action\n")
    else:
        _agent_code(outside).write_text("name: the agent's own action\n")
        home.symlink_to(outside)

    result = _restore_agent(workspace, temp)

    assert result.returncode == 0, result.stderr
    assert not home.is_symlink()
    assert (home / ".github/actions/setup-agent/action.yml").read_text() == "name: the real agent setup\n"
    assert not (home / "agent-fix").exists()
    if planted == "link":
        # The link went; what it pointed at was not followed.
        assert (outside / ".github/actions/setup-agent/action.yml").exists()


def test_the_agents_code_is_put_back_where_nothing_was_left(tmp_path):
    workspace, temp = tmp_path / "workspace", tmp_path / "temp"
    workspace.mkdir()
    _agent_code(temp / "agent-fix")

    assert _restore_agent(workspace, temp).returncode == 0
    assert (workspace / ".agent-fix/.github/actions/setup-agent/action.yml").is_file()
    assert not (temp / "agent-fix").exists()


def test_account_cleanup_accepts_userdel_removing_the_private_group(tmp_path):
    script = Path("scripts/agent_fix/job.sh").read_text(encoding="utf-8")
    functions = "".join(
        re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", script, re.MULTILINE | re.DOTALL).group(0)
        for name in ("group_gid", "delete_account")
    )
    calls = tmp_path / "calls"
    program = (
        "set -euo pipefail\n"
        "uname() { echo Linux; }\n"
        "id() { echo 1001; }\n"
        "getent() { return 2; }\n"
        "stop_account() { :; }\n"
        f'as_root() {{ printf "%s\\n" "$*" >> "{calls}"; }}\n'
        + functions
        + "user=agentfix1234567890\nuid=1001\ngid=1001\ndelete_account\n"
    )

    result = subprocess.run(["bash", "-c", program], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["userdel agentfix1234567890"]


def test_a_container_fix_mode_installs_the_agents_tools_from_the_distribution():
    """setup-python's builds do not run on every distribution, and a container has no sudo."""
    steps = yaml.safe_load(Path(".github/actions/setup-agent/action.yml").read_text(encoding="utf-8"))["runs"]["steps"]
    # The first step: the others need bash, which the container may lack.
    assert steps[0]["name"] == "Install Python and Node from the system's packages"
    assert steps[0]["shell"] == "sh" and steps[0]["if"] == "${{ inputs['system-packages'] == 'true' }}"
    assert steps[1]["uses"].startswith("actions/setup-python@")
    assert steps[1]["if"] == "${{ inputs['system-packages'] != 'true' }}"
    packages = Path(".github/actions/setup-agent/system-packages.sh").read_text(encoding="utf-8")
    assert "sys.version_info < (3, 11)" in packages
    assert "install python3.11" in packages
    assert "retry dnf" in packages
    set_up = 0
    for job_id, job in _fix_jobs().items():
        for step in job.get("steps") or []:
            if step.get("name") == "Agent fix: set up the agent":
                set_up += 1
                assert (step["with"].get("system-packages") == "true") == bool(job.get("container")), job_id
    assert set_up == len(_FIX_JOBS)


def test_the_jobs_that_make_a_change_install_the_formatter_valkeys_ci_checks_with():
    """Its release is pinned in one place, and a failed install does not fail the fix."""
    action = yaml.safe_load(Path(".github/actions/setup-agent/action.yml").read_text(encoding="utf-8"))
    [install] = [step for step in action["runs"]["steps"] if step.get("name") == "Install clang-format"]

    assert action["inputs"]["install-clang-format"]["default"] == "false"
    assert install["if"] == "${{ inputs['install-clang-format'] == 'true' }}"
    assert install["run"] == "python -m pip install clang-format==18.1.8" and install["continue-on-error"] is True
    job_text = _JOB.read_text(encoding="utf-8")
    assert "clang-format==" not in job_text and "clang-format==" not in _RUN.read_text(encoding="utf-8")
    # Every fix job: a fix to a failed job may change the server too, and is made in that job's container.
    for job_id, job in yaml.safe_load(job_text)["jobs"].items():
        [setup] = [step for step in job["steps"] if step.get("name") == "Agent fix: set up the agent"]
        assert setup["with"].get("install-clang-format") == "true", job_id


def test_enterprise_linux_container_setup_retries_and_upgrades_python(tmp_path):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    calls = tmp_path / "dnf-calls"
    first_install = tmp_path / "first-install"

    (binaries / "dnf").write_text(
        """#!/bin/sh
printf '%s\\n' "$*" >> "$TEST_DNF_CALLS"
case "$*" in
  *"module enable"*) exit 0 ;;
esac
if [ ! -e "$TEST_FIRST_INSTALL" ]; then
  : > "$TEST_FIRST_INSTALL"
  exit 1
fi
exit 0
""",
        encoding="utf-8",
    )
    (binaries / "python3").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (binaries / "python3.11").write_text(
        """#!/bin/sh
if [ "$1" = "-c" ]; then
  exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  mkdir -p "$3/bin"
  exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    for binary in binaries.iterdir():
        binary.chmod(0o755)

    github_path = tmp_path / "github-path"
    result = subprocess.run(
        ["sh", ".github/actions/setup-agent/system-packages.sh"],
        env={
            **os.environ,
            "PATH": f"{binaries}:/usr/bin:/bin",
            "RUNNER_TEMP": str(tmp_path / "runner"),
            "GITHUB_PATH": str(github_path),
            "TEST_DNF_CALLS": str(calls),
            "TEST_FIRST_INSTALL": str(first_install),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    recorded = calls.read_text(encoding="utf-8").splitlines()
    base_install = next(call for call in recorded if "install bash git python3 " in call)
    assert recorded.count(base_install) == 2
    assert any("install python3.11" in call for call in recorded)
    assert github_path.read_text(encoding="utf-8").strip().endswith("/runner/agent-fix-python/bin")


def test_the_isolation_tests_also_run_as_root_in_a_container():
    job = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["isolation-as-root"]
    setup = next(step for step in job["steps"] if step.get("uses") == "./.github/actions/setup-agent")

    assert job["container"] and setup["with"]["system-packages"] == "true"
    assert job["container"] != "alpine:latest"  # pinned, so the test does not drift with Alpine
    assert any("pytest" in step.get("run", "") and "tests/test_isolation.py" in step["run"] for step in job["steps"])


def test_a_rerun_of_a_fix_replaces_its_artifacts():
    """An artifact name is unique per run: re-running a failed fix run would fail on its upload."""
    uploads = [
        step for jobs in (_run_jobs(), _fix_jobs()) for job in jobs.values() for step in job.get("steps") or []
        if "actions/upload-artifact@" in step.get("uses", "")
    ]
    assert len(uploads) == 7
    assert all(step["with"].get("overwrite") is True for step in uploads)
