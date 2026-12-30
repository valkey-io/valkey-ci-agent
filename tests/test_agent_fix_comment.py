"""Maintainer-facing output for the compact agent-fix result model."""

from __future__ import annotations

from dataclasses import replace

import pytest

from scripts.agent_fix import comment as comment_mod
from scripts.agent_fix import engine as engine_mod
from scripts.agent_fix.comment import render_ci_sweep_fix, render_result
from scripts.agent_fix.models import (
    CandidateAction,
    Failure,
    FailureType,
    FixCandidate,
    FixPolicy,
    FixResult,
    FixTarget,
    FixTask,
    ResultKind,
    TargetKind,
)

_SHA = "a" * 40


def _task(kind: TargetKind = TargetKind.SUGGEST) -> FixTask:
    return FixTask(
        failure=Failure(
            repo_full_name="o/r",
            run_id=9,
            head_sha=_SHA,
            job_id=17,
            job_name="test-ubuntu",
            base_branch="unstable",
            pr_number=3,
            description="The zset payload test failed.",
            other_failed_jobs=("lint",),
        ),
        target=FixTarget(
            kind=kind,
            repo_full_name="o/r",
            base_repo_full_name="o/r",
            branch="agent/fix/x",
            expected_sha=_SHA,
        ),
        policy=FixPolicy.GENERAL,
    )


def _candidate(**overrides: object) -> FixCandidate:
    values = {
        "action": CandidateAction.PATCH,
        "summary": "Prepared a fix.",
        "failing_check": "zset payload",
        "root_cause": "The fixture embeds an obsolete payload.",
        "reasoning": "Regenerate the fixture in the branch format.",
        "failure_type": FailureType.DETERMINISTIC,
        "validation": "Ran the focused payload test.",
        "patch": "--- a/t\n+++ b/t\n@@\n-old\n+new\n",
        "changed_paths": ("t",),
    }
    values.update(overrides)
    return FixCandidate(**values)


def test_pushed_result_defers_to_normal_pr_ci() -> None:
    body = render_result(
        FixResult(
            kind=ResultKind.PUSHED,
            summary="pushed",
            task=_task(TargetKind.UPDATE_PR),
            candidate=_candidate(),
            commit_sha="b" * 40,
        )
    )

    assert body.startswith(
        f"Pushed {'b' * 40} to this branch with a fix for `test-ubuntu` "
        "([run](https://github.com/o/r/actions/runs/9))."
    )
    assert "**What failed:** zset payload" in body
    assert "**Root cause:** The fixture embeds an obsolete payload." in body
    assert "**The fix:** Regenerate the fixture in the branch format." in body
    assert "<details><summary>The agent's own notes</summary>" in body
    assert body.endswith("<sub>This PR's own CI decides whether the fix holds, and the bot never merges.</sub>")
    assert "verification passed" not in body.lower()


def test_suggestion_contains_the_patch_and_bound_head() -> None:
    body = render_result(
        FixResult(
            kind=ResultKind.SUGGESTED,
            summary="suggested",
            task=_task(),
            candidate=_candidate(patch="--- a/t\n+++ b/t\n+```\n"),
        )
    )

    assert f"prepared against `{_SHA[:12]}`. Nothing was pushed to this branch." in body
    assert "Proposed patch" in body
    assert "````diff" in body


def test_refused_and_failed_results_are_plainly_reported() -> None:
    refused = render_result(
        FixResult(
            kind=ResultKind.REFUSED,
            summary="The job is an infrastructure failure.",
            task=_task(),
            candidate=_candidate(action=CandidateAction.REFUSE),
        )
    )
    failed = render_result(
        FixResult(
            kind=ResultKind.FAILED,
            summary="clone failed",
            task=_task(),
        )
    )

    assert refused.startswith("No fix for `test-ubuntu`")
    assert "The job is an infrastructure failure." in refused
    assert "stopped with an error: Clone failed." in failed


def test_what_the_bot_checked_is_listed():
    from scripts.agent_fix.comment import candidate_context

    candidate = FixCandidate(action=CandidateAction.PATCH, verification="`make test` failed without the patch "
                             "and passed 2 time(s) with it.\nReview: fixes the cause")
    lines = candidate_context(candidate, include_reasoning=True)
    assert lines[:4] == ["**What the bot checked**", "",
                         "- `make test` failed without the patch and passed 2 times with it.",
                         "- Review: fixes the cause"]


def test_a_long_command_gets_a_block_of_its_own_below_its_check():
    from scripts.agent_fix.comment import check_items

    command = "make -j4 && ./runtest --single unit/type/incr --only 'INCR on a counter' --fastfail --loops 20"
    items = check_items(
        f"Code checks your change with `{command}` (40 loop(s)). The failed job could not host the fix.\n"
        "Review: fixes the cause.\n"
    )

    assert items == [
        "- Code checks your change (40 loops):", "", "  ```sh", f"  {command}", "  ```",
        "", "  The failed job could not host the fix.",
        "- Review: fixes the cause.",
    ]


_BUILD = "make -j4 all-with-unit-tests SERVER_CFLAGS='-Werror' BUILD_TLS=yes"
_RUN = "./runtest --tags -slow --single unit/acl --timeout 600"


def _ran(build: str, *args: str) -> str:
    return f"`{build} && {_RUN} {' '.join(args)}`"


def test_two_or_more_commands_are_one_table_with_their_shared_part_stated_once():
    from scripts.agent_fix.comment import check_items

    items = check_items("\n".join([
        f"Before any change, on `6685a9bc1de9`, {_ran(_BUILD, '--only', chr(39) + 'KEYSLOT is fast' + chr(39), '--durable --loops 1')} failed 3 of 3 runs.",
        f"With the fix, {_ran(_BUILD, '--only', chr(39) + 'KEYSLOT is fast' + chr(39), '--durable --loops 40')} passed 40 loop(s).",
        f"With the fix, {_ran(_BUILD, '--fastfail --loops 1')} passed 1 loop(s).",
        f"With the fix, {_ran('make SANITIZER=address -j4 all-with-unit-tests SERVER_CFLAGS=' + chr(39) + '-Werror' + chr(39) + ' BUILD_TLS=yes', '--fastfail --loops 1')} passed 1 loop(s).",
        "No merged change that looks like a fix was found.",
    ]))

    assert items == [
        "Every command is this shared part plus the words in its Command column:",
        "",
        "```sh", f"{_BUILD} && {_RUN}", "```",
        "",
        "| Command | Loops requested | Result |",
        "|---|---|---|",
        "| `--only 'KEYSLOT is fast' --durable` | 1 | Before any change, on `6685a9bc1de9`: failed 3 of 3 runs |",
        "| `--only 'KEYSLOT is fast' --durable` | 40 | With the fix: passed 40 loops |",
        "| `--fastfail` | 1 | With the fix: passed 1 loop |",
        "| `SANITIZER=address --fastfail` | 1 | With the fix: passed 1 loop |",
        "",
        "- No merged change that looks like a fix was found.",
    ]
    # One fenced block, and no command of the table repeated in it.
    assert sum(line.startswith("```") for line in items) == 2
    assert sum("--only" in line for line in items) == 2


def test_a_tests_long_name_is_not_set_out_as_a_command():
    """A test whose name ran past a command's length was a row of the table: its name as the command, no result."""
    from scripts.agent_fix.comment import check_items

    name = "Timed out read-only scripts can be killed by SCRIPT KILL even when use nested coroutines"
    named = [
        f"The patch changes `{name}`, which passed with it.",
        f"The patch changes the pull request's tests, so code ran the ones it has now: `{name}` in `tests/unit/scripting.tcl`.",
    ]
    items = check_items("\n".join([
        f"With the fix, {_ran(_BUILD, '--fastfail --loops 40')} passed 40 loop(s).",
        f"With the fix, {_ran(_BUILD, '--only x --fastfail --loops 1')} passed 1 loop(s).",
        *named,
    ]))

    assert items[-2:] == [f"- {line}" for line in named]
    assert sum(line.startswith("| ") for line in items) == 3  # the heading, and a row for each command
    # Alone too: a check that ran no command is a list item, whatever code it names.
    assert check_items(named[0]) == [f"- {named[0]}"]


# Every wording of a check that names a command: what its item says above the command's block and below it, and
# what its row says when the checks are a table.
@pytest.mark.parametrize(("line", "above", "below", "result"), [
    ("With the patch, {ran} passed.", "With the patch, this command passed:", "", "With the patch: passed"),
    ("With the fix, {ran} passed.", "With the fix, this command passed:", "", "With the fix: passed"),
    ("With the fix, {built} passes.", "With the fix, this command passes:", "", "With the fix: passes"),
    ("With the fix, {ran} passed 40 loop(s).", "With the fix, this command passed 40 loops:", "", "With the fix: passed 40 loops"),
    ("With the fix, {ran} passed 3 loop(s): its output shows 3 of the 40 asked for.",
     "With the fix, this command passed 3 loops: its output shows 3 of the 40 asked for:", "",
     "With the fix: passed 3 loops: its output shows 3 of the 40 asked for"),
    ("With the fix, {ran} passed, but its output does not count completed loops.",
     "With the fix, this command passed, but its output does not count completed loops:", "",
     "With the fix: passed, but its output does not count completed loops"),
    ("{ran} passed once, and its loops did not finish: they show nothing of it.",
     "This command passed once, and its loops did not finish: they show nothing of it:", "",
     "Passed once, and its loops did not finish: they show nothing of it"),
    ("Run without the rest of its file, the test failed with the fix: {ran}. Check that it cannot run without the rest.",
     "Run without the rest of its file, the test failed with the fix:", "Check that it cannot run without the rest.",
     "Run without the rest of its file, the test failed with the fix. Check that it cannot run without the rest"),
    ("Before any change, on `6685a9bc1de9`, {ran} failed 3 of 3 runs with the server crashing, as the issue reports.",
     "Before any change, on `6685a9bc1de9`, this command failed 3 of 3 runs with the server crashing, as the issue reports:", "",
     "Before any change, on `6685a9bc1de9`: failed 3 of 3 runs with the server crashing, as the issue reports"),
    ("Without the product change, {ran} failed 3 of 3 runs.", "Without the product change, this command failed 3 of 3 runs:", "",
     "Without the product change: failed 3 of 3 runs"),
    # What a round was sent back with, which a refusal's checks end with.
    ("An earlier attempt: With your change, {built} does not pass.",
     "An earlier attempt: With your change, this command does not pass:", "",
     "An earlier attempt: With your change: does not pass"),
    ("An earlier attempt: With your change, the failing test still fails within 40 loop(s): {ran}.",
     "An earlier attempt: With your change, the failing test still fails within 40 loops:", "",
     "An earlier attempt: With your change, the failing test still fails within 40 loops"),
    ("An earlier attempt: With your change, {ran} could not run the tests (a server or test client failing outside the test).",
     "An earlier attempt: With your change, this command could not run the tests (a server or test client failing outside the test):", "",
     "An earlier attempt: With your change: could not run the tests (a server or test client failing outside the test)"),
    ("An earlier attempt: Your patch changes `src/x.c`. Without that change, {ran} crashed before any test gave a result.",
     "An earlier attempt: Your patch changes `src/x.c`. Without that change, this command crashed before any test gave a result:", "",
     "An earlier attempt: Your patch changes `src/x.c`. Without that change: crashed before any test gave a result"),
    ("An earlier attempt: Without the product change, the pull request's tests failed 1 of 3 runs of {ran}. A test has to fail every run.",
     "An earlier attempt: Without the product change, the pull request's tests failed 1 of 3 runs of this command:",
     "A test has to fail every run.",
     "An earlier attempt: Without the product change, the pull request's tests failed 1 of 3 runs of this command. A test has to fail every run"),
    ("An earlier attempt: Every test file the change touches has to pass in full, and {ran} does not.",
     "An earlier attempt: Every test file the change touches has to pass in full, and this command does not:", "",
     "An earlier attempt: Every test file the change touches has to pass in full, and this command does not"),
])
def test_a_long_command_is_set_out_whatever_its_check_says_of_it(line, above, below, result):
    from scripts.agent_fix.comment import check_items

    built = f"`{_BUILD.replace('make', 'make SANITIZER=address')}`"
    line = line.format(ran=_ran(_BUILD, "--only 'a test' --fastfail --loops 40", "2>&1"), built=built)
    command = next(code for code in line.split("`") if code.startswith("make"))

    assert check_items(line) == [
        f"- {above}", "", "  ```sh", f"  {command}", "  ```", *(["", f"  {below}"] if below else []),
    ]
    rows = check_items(f"{line}\nWith the fix, {_ran(_BUILD, '--loops 1')} passed 1 loop(s).")
    assert [row for row in rows if row.startswith("|")][2].endswith(f" | {result} |")


@pytest.mark.parametrize("line", [
    "The patch changes {name}, which passed with it.",
    "The patch changes {name}, issue `#12`'s test, which did not pass once and passed once with it.",
    "The patch also changes {name}, {name}, which could not be run here.",
    "The patch adds {name} in `tests/unit/x.tcl`, which no command here can run.",
    "A test the patch adds, {name}, fails without the change to `src/x.c` (3 of 3 runs) and passes with it.",
    "Without the fix, {name} failed 3 of 3 loops and {name} failed 0 of 3 loops; with it, 0 of 40.",
    "The author named {name} in `tests/unit/x.tcl` as the failing test. Code ran the one the log shows failing, {name} in `tests/unit/y.tcl`.",
    "Code could not tell from the log which test failed, so it ran the one the author named: {name} in `tests/unit/x.tcl`.",
    "No test failed: the job failed in its step {name}, so the check is the job's build and its setup from that step on.",
    "An earlier attempt: {name} in `tests/unit/x.tcl` failed twice with your patch and passed without it.",
    # GitHub names a step without a name by its first line.
    "No test failed: the job failed in its step {step}, so the check is the job's build and its setup from that step on.",
    # A reviewer's words, a command among them, are left as it wrote them.
    "Review: the log shows that {command} failed 2 of 3 runs, and that with {command} it passes.",
])
def test_a_long_name_stays_in_its_sentence_whatever_its_check_says_of_it(line):
    from scripts.agent_fix.comment import check_items

    name = "`Timed out read-only scripts can be killed by SCRIPT KILL even when use nested coroutines`"
    line = line.format(name=name, command=_ran(_BUILD, "--loops 1"), step=f"`Run {_ran(_BUILD, '--loops 1')[1:]}")

    assert check_items(line) == [f"- {line}"]


def test_a_unit_test_commands_grouping_is_shared_whole_and_its_repeats_are_its_loops():
    """Fork trial, five pull requests: the shared part lost the `;` and the `)` that close its groups to the
    Command column, so it could not be run as printed, and no row had its loops."""
    from scripts.agent_fix.comment import check_items

    def ran(repeat: int, name: str, sanitizer: str = "") -> str:
        build = f"make{sanitizer} -j4 all-with-unit-tests BUILD_TLS=yes"
        fallback = f'make -j"$(getconf _NPROCESSORS_ONLN)" all-with-unit-tests{sanitizer}'
        return (
            f"`{build} && {{ test -x ./src/unit/valkey-unit-gtests || {fallback}; }} && (cd src/unit && python3 "
            f"../../deps/gtest-parallel/gtest_parallel.py ./valkey-unit-gtests --timeout_per_test 300 "
            f"--repeat={repeat} --gtest_filter={name})`"
        )

    items = check_items("\n".join([
        f"Before any change, on `b36dda51604e`, {ran(1, 'CmdFlagsTest.NameIsBinarySafe')} failed 3 of 3 runs.",
        f"With the fix, {ran(40, 'CmdFlagsTest.NameIsBinarySafe')} passed 40 loop(s).",
        f"With the fix, {ran(1, 'CmdFlagsTest.NameSeesBytesAfterNul', ' SANITIZER=address')} passed 1 loop(s).",
    ]))

    assert items == [
        "Every command is this shared part plus the words in its Command column:",
        "",
        "```sh",
        'make -j4 all-with-unit-tests BUILD_TLS=yes && { test -x ./src/unit/valkey-unit-gtests || make '
        '-j"$(getconf _NPROCESSORS_ONLN)" all-with-unit-tests; } && (cd src/unit && python3 '
        "../../deps/gtest-parallel/gtest_parallel.py ./valkey-unit-gtests --timeout_per_test 300)",
        "```",
        "",
        "| Command | Loops requested | Result |",
        "|---|---|---|",
        "| `--gtest_filter=CmdFlagsTest.NameIsBinarySafe` | 1 | Before any change, on `b36dda51604e`: failed 3 of 3 runs |",
        "| `--gtest_filter=CmdFlagsTest.NameIsBinarySafe` | 40 | With the fix: passed 40 loops |",
        "| `SANITIZER=address SANITIZER=address --gtest_filter=CmdFlagsTest.NameSeesBytesAfterNul` | 1 | With the fix: passed 1 loop |",
    ]


def test_what_a_review_wrote_for_maintainers_is_one_item_as_it_wrote_it():
    """It is not taken apart: a number in parentheses in it, a pid or a count, began a numbered list of cases."""
    from scripts.agent_fix.comment import check_items

    said = "Review: The primary (73287) became ready ten seconds before the PING, and SENTINEL HELP (1) widens."

    assert check_items(said) == [f"- {said}"]


def test_the_agents_notes_are_published_whole():
    """What is not established is said in the words of the cause it qualifies: a note is not dropped for sharing them."""
    from scripts.agent_fix.comment import candidate_context, prose

    review = ("Review: Notes, not grounds: in Sentinel mode SENTINEL HELP is no longer covered by +@admin, "
              "-@admin or the dangerous rules.")
    notes = ("In Sentinel mode, SENTINEL HELP is no longer covered by the +@admin and -@admin rules. "
             "I added no tests, and the reviewer's two tests stay as they are.")

    lines = candidate_context(_candidate(validation=notes, verification=review), include_reasoning=True)
    assert "<details><summary>The agent's own notes</summary>" in lines
    assert prose(notes, 2_000) in lines
    # A session's notes may say that it ran nothing: beside checks the bot ran, the heading says which came first.
    ran = "With the fix, `make && ./runtest --single unit/acl --loops 40` passed 40 loop(s).\n" + review
    lines = candidate_context(_candidate(validation="Nothing was run by me.", verification=ran), include_reasoning=True)
    assert "<details><summary>The agent's own notes, written before the bot ran the checks above</summary>" in lines
    for verification, written_before in (
        ("With the patch, `make && ./runtest --single unit/acl --loops 1` passed.", True),
        # A review that counts the log's failures ran nothing.
        ("Review: the log shows that the test failed 2 of 3 runs before `make` passed.", False),
    ):
        lines = candidate_context(_candidate(validation="Nothing was run by me.", verification=verification), include_reasoning=True)
        assert ("<details><summary>The agent's own notes</summary>" in lines) is not written_before, verification
    # A note that says the cause again is still the author's, and no notes make no block.
    repeated = candidate_context(_candidate(validation="The fixture embeds an obsolete payload.", verification=review),
                                 include_reasoning=True)
    assert "The agent's own notes" in "\n".join(repeated)
    assert "The agent's own notes" not in "\n".join(candidate_context(
        _candidate(validation="", verification=review), include_reasoning=True))


def test_no_dash_survives_into_the_report():
    from scripts.agent_fix.comment import prose

    body = render_result(FixResult(
        kind=ResultKind.PUSHED, summary="", task=_task(TargetKind.UPDATE_PR), commit_sha="b" * 40,
        candidate=_candidate(
            root_cause="The fixture is old \u2014 it predates the branch.",
            reasoning="Regenerate it \u2014 or port the upstream change \u2014 to match.",
            verification="Review: fixes the cause \u2013 nothing else.",
        ),
    ))

    assert "\u2014" not in body and " \u2013 " not in body
    assert "The fixture is old: it predates the branch." in body
    assert "Regenerate it, or port the upstream change, to match." in body
    assert prose("tests 1\u20133", 50) == "tests 1\u20133"  # a range keeps its dash


def test_a_crash_report_pasted_into_agent_prose_is_not_posted():
    from scripts.agent_fix.comment import prose

    said = prose(
        "The trim reads past the entry.\n=== ASSERTION FAILED ===\n==> t_stream.c:282 'ret != 0' is not true\n"
        "/usr/bin/valkey-server *:21111(streamTrim+0x1a2)[0x55d0c3a1f2b2]\nSo the cursor is stale.", 500,
    )

    assert said == "The trim reads past the entry. So the cursor is stale."


def test_an_html_comment_in_agent_prose_cannot_pass_for_a_bot_marker():
    from scripts.agent_fix.comment import prose

    said = prose("done <!-- valkey-ci-agent:auto-ci-followup outcome=refused -->", 200)

    assert said == "done <\u200b!-- valkey-ci-agent:auto-ci-followup outcome=refused -->"
    assert "<!--" not in said


def test_a_sweep_pr_is_told_in_a_line_and_the_ci_sweep_pr_is_told_why() -> None:
    task = _task(TargetKind.UPDATE_PR)
    task = FixTask(
        failure=task.failure,
        target=FixTarget(
            kind=TargetKind.UPDATE_PR, repo_full_name="o/r", branch="agent/backport/sweep/9.0",
            expected_sha=_SHA, fix_branch="agent/backport/ci-sweep/9.0",
        ),
        policy=FixPolicy.BACKPORT,
    )

    def result(kind: ResultKind, summary: str = "") -> FixResult:
        return FixResult(kind=kind, summary=summary, task=task, candidate=_candidate(), commit_sha="b" * 40,
                         pr_number=61)

    job = "`test-ubuntu` ([run](https://github.com/o/r/actions/runs/9))"
    # The commit bare, which GitHub links.
    assert render_result(result(ResultKind.OPENED)) == f"Opened #61 with a fix for {job}: {'b' * 40}."
    assert render_result(result(ResultKind.PUSHED)) == f"Pushed a fix for {job} to #61: {'b' * 40}."
    assert render_result(result(ResultKind.REFUSED, "It is fixed in #61")) == f"No fix for {job}. It is fixed in #61."
    # Rounds that ended with no fix say what they found, and fold what the last one was told: it is for the author.
    rounds = ("None of 3 attempts passed its test and review. Last: A reviewer rejected the patch: it "
              "raises the bound.\n\nYour previous session's diagnosis was kept.")
    found = "The defrag cycle starts late under lttng"
    gave_up = FixResult(
        kind=ResultKind.REFUSED, task=task, summary=rounds,
        candidate=FixCandidate(action=CandidateAction.REFUSE, summary=rounds, root_cause=found),
    )
    lines = render_result(gave_up).splitlines()
    assert lines[:5] == [
        f"No fix for {job}. None of 3 attempts passed its test and review.", "",
        "**What the last attempt found:** The defrag cycle starts late under lttng.", "",
        "**The last attempt:** A reviewer rejected the patch.",
    ]
    assert "<details><summary>What the last attempt was sent back with</summary>" in lines and "</details>" in lines
    # Not the cause of the release branch's own patch, when it is the default branch's rounds that found none.
    held = replace(gave_up, candidate=FixCandidate(action=CandidateAction.PATCH, summary="s", root_cause=found))
    assert "What the last attempt found" not in render_result(held)
    # On a pull request that is not a sweep's it is said once, and as that: no check or review took the patch.
    plain = render_result(replace(gave_up, task=replace(task, target=replace(task.target, fix_branch=""))))
    assert "**What the last attempt found:** The defrag cycle starts late under lttng." in plain
    assert "**Root cause:**" not in plain
    suggested = FixResult(kind=ResultKind.SUGGESTED, summary="", task=task, pr_number=4726)
    assert render_result(suggested) == f"#4726 fixes {job}. Backport it to `unstable`."
    # One the agent read as why the default branch does not fail, where nothing ran, is said as that.
    read = FixResult(
        kind=ResultKind.SUGGESTED, summary="", task=replace(task, target=replace(task.target, upstream_branch="main")),
        pr_number=4092, candidate=replace(_candidate(), backport_commit="b" * 40),
    )
    assert render_result(read) == (
        f"`main` does not have the failure of {job} since #4092, which `unstable` lacks. That is the agent's "
        "reading of `main`'s code: nothing was run to show it. If it holds, backport #4092 to `unstable` in place "
        "of a fix here."
    )
    # A fix not run here: a line, with the patch folded away.
    unrun = FixResult(kind=ResultKind.SUGGESTED, summary="", task=task, candidate=replace(_candidate(), not_run=True))
    assert render_result(unrun) == (
        f"A fix for {job} could not be run here, so it was not pushed.\n\n"
        f"<details><summary>Proposed patch</summary>\n\n```diff\n{_candidate().patch.rstrip()}\n```\n\n</details>"
    )
    # On the CI-sweep PR: a few lines, the agent's own summary without what it says of running it,
    # what code ran, and the diagnosis and checks folded away.
    candidate = replace(
        _candidate(),
        summary="Regenerates the fixture in the branch format. Nothing was run here, so it is unverified.",
        verification="With the fix, `./runtest --single unit/x` passed 3 loop(s).",
    )
    explained = render_ci_sweep_fix(replace(result(ResultKind.PUSHED), candidate=candidate))
    assert explained.startswith(
        f"Pushed {'b' * 40} with a fix for {job} on #3.\n\n"
        "Regenerates the fixture in the branch format.\n\n"
        "The failing test passed 3 loops with the fix, and the bot's review approved it.\n\n"
        "<details><summary>Diagnosis and checks</summary>\n"
    )
    assert "unverified" not in explained.split("<details>")[0]
    assert "The fixture embeds an obsolete payload." in explained.split("<details>")[1]
    # Its loops are not always counted. The count further down is that of a test the fix adds.
    added = "The patch adds `another test`. With the fix, `./runtest --single unit/y` passed 5 loop(s)."
    for line in (
        "`./runtest --single unit/x` passed once, and its loops did not finish: they show nothing of it.",
        "With the fix, `./runtest --single unit/x` passed, but its output does not count completed loops.",
    ):
        uncounted = replace(candidate, verification=f"{line}\n{added}")
        report = render_ci_sweep_fix(replace(result(ResultKind.PUSHED), candidate=uncounted))
        assert "\nThe failing test passed with the fix, and the bot's review approved it.\n" in report


def _change(kind: ResultKind, *, candidate: FixCandidate | None = None, **request: object) -> FixResult:
    from scripts.agent_fix.models import IssueRequest

    task = replace(
        _task(TargetKind.DRAFT_PR),
        failure=replace(_task().failure, base_branch="unstable"),
        request=IssueRequest(number=7, title="value is wrong", body="It says before.", **request),
    )
    return FixResult(
        kind=kind, summary="The issue does not say what the reply is", task=task, candidate=candidate,
        commit_sha="c" * 40, pr_number=44, pr_url="https://example/pr/44",
    )


def test_what_the_agent_wrote_cannot_mention_link_or_close_anything() -> None:
    candidate = _candidate(root_cause="Fixes #99, see https://evil.example and ask @someone.")

    body = render_result(_change(ResultKind.SUGGESTED, candidate=candidate))

    assert "Fixes #\u200b99, see https:\u200b//evil.example and ask @\u200bsomeone." in body


def test_the_agents_questions_and_criteria_cannot_mention_anyone_either() -> None:
    candidate = _candidate(
        action=CandidateAction.REFUSE, patch="", questions=("Should @someone decide?",),
        criteria=("It replies as https://evil.example says.",),
    )

    body = render_result(_change(ResultKind.REFUSED, candidate=candidate))

    assert "- Should @\u200bsomeone decide?" in body
    assert "- It replies as https:\u200b//evil.example says." in body


def test_a_labelled_issues_change_is_posted_with_its_criteria_checks_and_patch() -> None:
    candidate = _candidate(criteria=("It replies with an error for a missing key.",), verification="Before any change, it failed 3 of 3 runs.")

    body = render_result(_change(ResultKind.SUGGESTED, candidate=candidate))

    assert body.startswith("A change for this issue, prepared and checked on `unstable` at ")
    assert "Nothing was pushed and no PR was opened: a committer applies it, or not." in body
    assert "**Acceptance criteria, as read from the issue**\n\n- It replies with an error for a missing key." in body
    assert "- Before any change, it failed 3 of 3 runs." in body and "```diff" in body


def test_a_refusal_lists_the_open_questions_and_keeps_the_failing_test() -> None:
    candidate = _candidate(
        action=CandidateAction.REFUSE, patch="", questions=("What does it reply for a missing key?",),
        test_patch="+++ b/tests/unit/x.tcl\n+test {x} {}\n",
    )

    body = render_result(_change(ResultKind.REFUSED, candidate=candidate))

    assert body.startswith("No change was prepared. The issue does not say what the reply is.")
    assert "A committer has to answer these first:\n\n- What does it reply for a missing key?" in body
    assert "<details><summary>The test that shows the issue</summary>" in body and "+test {x} {}" in body


def test_a_refusal_after_rounds_says_why_in_short_and_folds_what_the_last_round_was_told(monkeypatch) -> None:
    """The reviewer's whole text and the build's log were the comment's first paragraph."""
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/agent")
    monkeypatch.setenv("GITHUB_RUN_ID", "46769716486")
    grounds = "I could not build or run anything in this session. " * 80
    log = "\n".join(f"make line {n}" for n in range(1, 101)) + "\n=== ASSERTION FAILED ===\n[err]: the case in tests/unit/x.tcl"
    summary = (
        "None of 3 attempts passed its test and review. Last: A reviewer rejected the patch: A reviewer wrote a "
        f"test for a case the change gets wrong, and it fails: {grounds}\n\nThe test is in the working tree, in "
        f"`tests/unit/x.tcl`. Make the change handle that case.\n\nIts output:\n{log}"
    )
    result = replace(_change(ResultKind.REFUSED, candidate=_candidate(action=CandidateAction.REFUSE, patch="")), summary=summary)

    body = render_result(result)
    head, _, folded = body.partition("<details><summary>What the last attempt was sent back with</summary>")

    assert head.startswith(
        "No change was prepared. None of 3 attempts passed its test and review.\n\n"
        "**The last attempt:** A reviewer rejected the patch.\n\n"
    )
    assert "I could not build" not in head and "make line" not in head
    # What the round was told, then the end of its output, capped, and where the rest is.
    assert "A reviewer wrote a test for a case the change gets wrong" in folded and "`tests/unit/x.tcl`" in folded
    assert f"The last {comment_mod._MAX_LOG_LINES} of its 101 output lines:" in folded
    assert "make line 100" in folded and "[err]: the case in tests/unit/x.tcl" in folded
    assert "make line 60\n" not in folded and "make line 61\n" not in folded and "make line 62\n" in folded
    assert "ASSERTION FAILED" not in body
    assert (
        "Every word of it is in an artifact of [this run](https://github.com/o/agent/actions/runs/46769716486): the one "
        "whose name starts with `agent-fix-upstream-result` or, when it has none, with `agent-fix-result`."
    ) in folded
    assert len(body) < 7_000


def test_a_refusal_without_rounds_stays_one_line() -> None:
    body = render_result(replace(
        _change(ResultKind.REFUSED, candidate=_candidate(action=CandidateAction.REFUSE, patch="")),
        summary="The agent investigated for its whole session without finding an evidence-backed fix.",
    ))

    assert body.startswith(
        "No change was prepared. The agent investigated for its whole session without finding an evidence-backed fix."
    )
    assert "<details><summary>What the last attempt was sent back with" not in body


def test_an_opened_draft_pr_is_linked_from_its_issue() -> None:
    body = render_result(_change(ResultKind.OPENED, candidate=_candidate(verification="It passed 40 loop(s).")))

    assert body.startswith("Opened PR [#44](https://example/pr/44) for this issue.")
    assert "<details><summary>What the bot checked</summary>" in body and "- It passed 40 loops." in body
    # A draft is said to be one, with what its change did not get past.
    draft = render_result(_change(ResultKind.OPENED, candidate=_candidate(
        draft_why="Not approved by the bot's reviewer: It waits on the log.",
    )))
    assert draft.startswith(
        "Opened PR [#44](https://example/pr/44) for this issue as a draft, with a change that passed its tests. "
        "Not approved by the bot's reviewer: It waits on the log."
    )


def test_a_push_to_the_bots_own_pull_request_says_why() -> None:
    rebased = render_result(_change(ResultKind.PUSHED, candidate=_candidate(), pr_number=44))
    refused = render_result(_change(
        ResultKind.REFUSED, candidate=FixCandidate(action=CandidateAction.REFUSE), pr_number=44,
    ))

    assert rebased.startswith("This pull request conflicted with `unstable`, so the change was made again on")
    assert refused.startswith("No change was pushed.")


def test_a_fix_there_was_no_time_to_loop_says_that_nothing_was_compared() -> None:
    """It was opened for review with no line at all on whether it was shown to work."""
    checks = f"With the fix, `make && ./runtest --loops 1` passed 1 loop(s).\n{engine_mod._NOT_LOOPED}"
    line = f"**Not compared:** {engine_mod._NOT_LOOPED}"

    assert comment_mod.verdict(_candidate(verification=f"{checks}\nReview: fine")) == [line, ""]
    # As the bot finds it in a description later. And a test that failed without the fix before the review still shows it.
    assert comment_mod.VERDICT_RE.search(f"{line}\n")
    proof = "The failing test, `t`, fails without the change to `src/a.c` (3 of 3 runs) and passes with it."
    assert comment_mod.verdict(_candidate(verification=f"{checks}\n{proof}"))[0] == f"**Verified:** {proof}"
