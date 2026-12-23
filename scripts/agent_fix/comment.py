"""Render an agent-fix result for a pull request or detector issue."""

from __future__ import annotations

import os
import re

from scripts.agent_fix.models import (
    CandidateAction,
    Failure,
    FailureType,
    FixCandidate,
    FixResult,
    ResultKind,
)
from scripts.agent_fix.verification import without_crash_lines
from scripts.common.text_utils import compact_text, defused, undefused

_MAX_OTHER_JOBS = 10
# A command longer than this goes on its own lines, below the check it backs.
_INLINE_COMMAND_CHARS = 80


def render_result(result: FixResult) -> str:
    """Return the maintainer-facing report for one fix attempt."""
    if result.task.request is not None:
        return render_change(result)
    failure = result.task.failure
    job = _job(failure)

    if result.task.target.fix_branch:
        # A sweep PR is told in a line where its fix went, or why there is
        # none: the fix is explained on the CI-sweep PR, where it is reviewed.
        upstream, base = result.task.target.upstream_branch, failure.base_branch
        made = result.candidate.upstream if result.candidate is not None else None
        if result.open_upstream and result.kind is ResultKind.OPENED and made is not None and made.draft_why:
            # A draft is not yet a fix to backport: what it did not get past is said with it.
            return (
                f"Opened #{result.pr_number} into `{upstream}` as a draft, with a fix for {job} that passed its "
                f"tests there. {sentence(prose(made.draft_why, 600))}"
            )
        if result.open_upstream and result.kind is ResultKind.OPENED:
            return f"Opened #{result.pr_number} into `{upstream}` with a fix for {job}. Backport it to `{base}` once it merges."
        if result.open_upstream and result.same_lines:
            # Not said to fix it: the fix made here rewrites the same lines, and no reviewer has compared them.
            return (
                f"#{result.pr_number}, the bot's open pull request into `{upstream}`, already rewrites lines of "
                f"`{result.same_lines}` that a fix for {job} rewrites, so no second one was opened. Backport it "
                f"to `{base}` once it merges."
            )
        if result.open_upstream:
            return f"#{result.pr_number}, open on `{upstream}`, fixes {job}. Backport it to `{base}` once it merges."
        if result.kind is ResultKind.OPENED:
            return f"Opened #{result.pr_number} with a fix for {job}: {result.commit_sha}."
        if result.kind is ResultKind.PUSHED:
            return f"Pushed a fix for {job} to #{result.pr_number}: {result.commit_sha}."
        if result.kind is ResultKind.REFUSED:
            # Rounds that ended with no fix: what they found, and what the last one was told, folded.
            return "\n".join(refusal_lines(f"No fix for {job}.", result.summary, _found(result.candidate))).rstrip()
        if result.kind is ResultKind.SUGGESTED and result.pr_number and read_not_run(result):
            return (
                f"`{upstream}` does not have the failure of {job} since #{result.pr_number}, which `{base}` lacks. "
                f"That is the agent's reading of `{upstream}`'s code: nothing was run to show it. If it holds, "
                f"backport #{result.pr_number} to `{base}` in place of a fix here."
            )
        if result.kind is ResultKind.SUGGESTED and result.pr_number:
            return f"#{result.pr_number} fixes {job}. Backport it to `{failure.base_branch}`."
        if result.kind is ResultKind.SUGGESTED and result.candidate is not None:
            unpushed = result.candidate.draft_why
            return "\n".join([
                f"A fix for {job} passed its tests and was not pushed. {sentence(prose(unpushed, 600))}" if unpushed else
                f"A fix for {job} could not be run here, so it was not pushed.",
                "",
                "<details><summary>Proposed patch</summary>",
                "",
                _fenced(result.candidate.patch, lang="diff"),
                "",
                "</details>",
            ])

    if result.kind is ResultKind.PUSHED:
        body = [f"Pushed {result.commit_sha} to this branch with a fix for {job}.", ""]
        body += _context(result)
        body += [_footer("This PR's own CI decides whether the fix holds, and the bot never merges.")]
        return "\n".join(body)

    if result.kind is ResultKind.SUGGESTED:
        body = [
            f"A suggested fix for {job}, prepared against `{result.task.target.expected_sha[:12]}`. "
            + ("The bot could not run the failing check, so nothing was pushed to this branch."
               if result.candidate is not None and result.candidate.not_run
               else "Nothing was pushed to this branch."),
            "",
            *(verdict(result.candidate) if result.candidate is not None and result.candidate.draft_why else []),
        ]
        body += _context(result)
        body += candidate_patch(result.candidate)
        body += [_footer("If it looks right, apply it on this branch and let the PR's CI check it.")]
        return "\n".join(body)

    if result.kind is ResultKind.REFUSED:
        body = refusal_lines(f"No fix for {job}.", result.summary, _found(result.candidate))
        body += _context(result, include_reasoning=False)
        return "\n".join(body).rstrip()

    return f"The fix attempt for {job} stopped with an error: {sentence(result.summary)}"


def read_not_run(result: FixResult) -> bool:
    """Whether the pull request ``result`` names to backport is one the agent read as the fix and nothing ran.

    A port, or a patch that adapts one, was applied to the release branch
    and run there. The commit a release branch's fix is held for
    (``FixCandidate.backport_commit``) was only read, on the default branch.
    """
    return result.candidate is not None and bool(result.candidate.backport_commit)


def render_revision(result: FixResult, count: int) -> str:
    """The pull request's report of one attempt to address ``count`` review comments.

    Each thread has its own answer (``scripts/agent_fix/review.py``); this says
    what was pushed and what the bot checked.
    """
    comments = f"{count} review {'comment' if count == 1 else 'comments'}" if count else "what was added to the command"
    candidate = result.candidate
    if result.kind is ResultKind.PUSHED:
        answered = " Each thread has its answer." if count else ""
        body = [f"Pushed {result.commit_sha} to this branch for {comments}.{answered}", ""]
        if result.described:
            body += [result.described, ""]
        checks = check_items(candidate.verification) if candidate is not None else []
        if checks:
            body += ["**What the bot checked**", "", *checks, ""]
        body += [_footer("This PR's own CI decides whether the change holds, and the bot never merges.")]
        return "\n".join(body)
    if result.kind is ResultKind.FAILED:
        # Why stays in the bot's own workflow run, like every failed attempt's.
        return f"The attempt to address {comments} stopped with an error."
    if candidate is not None and candidate.withdrawn:
        # The agent gave the pull request up. Closing it is a maintainer's to do: the bot says what it would do.
        return "\n".join([
            f"No change was made for {comments}: the bot now recommends closing this pull request without merging "
            f"it. {sentence(result.summary)}",
            "",
            f"**Instead:** {sentence(candidate.instead)}",
            "",
            _footer("The bot does not close a pull request: a maintainer decides."),
        ])
    if result.described:
        return result.described
    return f"No change was made for {comments}. {sentence(result.summary)}"


# A sentence of the agent's summary about whether its fix ran: it writes it
# before code runs the test, and code says what ran instead.
_SELF_CHECK_RE = re.compile(r"\b(?:unverified|nothing was (?:run|built)|not (?:been )?(?:run|built|verified))\b", re.I)
_PASSED_RE = re.compile(r"passed (\d+) loop")


def render_ci_sweep_fix(result: FixResult) -> str:
    """The CI-sweep PR's short report of a fix pushed to it; the diagnosis and checks are folded away."""
    failure = result.task.failure
    # A bare SHA, which GitHub links to the commit.
    body = [f"Pushed {result.commit_sha} with a fix for {_job(failure)} on #{failure.pr_number}.", ""]
    candidate = result.candidate
    if candidate is not None:
        sentences = re.split(r"(?<=[.!?])\s+", candidate.summary.strip())
        said = " ".join(part for part in sentences if part and not _SELF_CHECK_RE.search(part))
        if said:
            body += [prose(said, 600), ""]
        passed = _PASSED_RE.search(candidate.verification)
        body += [
            f"The failing test passed {_plural(passed.group(1) + ' loop(s)')} with the fix, "
            "and the bot's review approved it." if passed else "The bot's review approved it.",
            "",
            "<details><summary>Diagnosis and checks</summary>",
            "",
            *candidate_context(candidate, include_reasoning=True, include_failing_check=True),
            "</details>",
            "",
        ]
    body += [_footer(f"#{failure.pr_number}'s CI decides whether the fix holds once this is merged, "
                     "and the bot never merges.")]
    return "\n".join(body)


def render_change(result: FixResult) -> str:
    """The report of a labelled issue's change: on the issue, or on the bot's pull request for it."""
    task, candidate = result.task, result.candidate
    request = task.request
    if request is None:
        raise ValueError("only a labelled issue's result is a change")
    base = task.failure.base_branch
    if result.kind is ResultKind.OPENED:
        link = f"[#{result.pr_number}]({result.pr_url})" if result.pr_url else f"#{result.pr_number}"
        body = [
            f"Opened PR {link} for this issue as a draft, with a change that passed its tests. "
            f"{sentence(prose(candidate.draft_why, 600))}"
            if candidate is not None and candidate.draft_why else
            f"Opened PR {link} for this issue. Its CI and a committer's review decide whether it merges."
        ]
        checks = check_items(candidate.verification) if candidate is not None else []
        if checks:
            # The PR shows them too; here they are for whoever looks at the issue.
            body += ["", "<details><summary>What the bot checked</summary>", "", *checks, "", "</details>"]
        return "\n".join(body)
    if result.kind is ResultKind.PUSHED:
        body = [
            f"This pull request conflicted with `{base}`, so the change was made again on "
            f"`{task.target.expected_sha[:12]}` and pushed as {result.commit_sha}.",
            "",
        ]
        if candidate is not None:
            body += candidate_context(candidate, include_reasoning=True)
        body += [_footer("This PR's own CI decides whether the change holds, and the bot never merges.")]
        return "\n".join(body)
    if result.kind is ResultKind.SUGGESTED:
        body = [
            # A change made again for a conflicting pull request that could not be run here is posted on that pull
            # request, as a pushed one is; a change for the issue, on the issue.
            f"This pull request conflicted with `{base}`, so the change was made again on "
            f"`{task.target.expected_sha[:12]}`. "
            + (f"It passed its tests and was not pushed. {sentence(prose(candidate.draft_why, 600))} A committer "
               "applies it on this branch, or not."
               if candidate is not None and candidate.draft_why else
               "It could not be run here, so nothing was pushed: a committer applies it on this branch, or not.")
            if task.target.replaces else
            f"A change for this issue, prepared and checked on `{base}` at `{task.target.expected_sha[:12]}`. "
            "Nothing was pushed and no PR was opened: a committer applies it, or not.",
            "",
        ]
        if candidate is not None:
            body += candidate_criteria(candidate) + candidate_context(candidate, include_reasoning=True)
        body += candidate_patch(candidate)
        return "\n".join(body).rstrip()
    if candidate is None or candidate.action is not CandidateAction.REFUSE:
        # A change was prepared and not published: the summary says why.
        return sentence(result.summary)
    body = refusal_lines(f"No change was {'pushed' if request.pr_number else 'prepared'}.", result.summary, _found(candidate))
    if candidate.questions:
        body += ["A committer has to answer these first:", "", *(f"- {prose(q, 500)}" for q in candidate.questions), ""]
    body += candidate_criteria(candidate) + candidate_context(candidate, include_reasoning=False)
    if candidate.test_patch:
        # What the next person starts from: the test fails on the unchanged code.
        body += [
            "<details><summary>The test that shows the issue</summary>", "",
            _fenced(candidate.test_patch, lang="diff"), "", "</details>",
        ]
    return "\n".join(body).rstrip()


# What a refusal shows of the output its last round was sent back with: the end, where a failure is.
_MAX_LOG_LINES = 40
# And of each paragraph of what that round was told (a reviewer's grounds run to thousands of characters).
_MAX_TOLD_CHARS = 3_000
# How the engine words a refusal after rounds: why, then " Last: " and what the last round was told.
_LAST = " Last: "
_OUTPUT = "\n\nIts output:\n"


def _found(candidate: FixCandidate | None) -> str:
    """The cause the last patch of rounds that ended with no fix was written for (``engine._fix_loop``)."""
    return candidate.root_cause if candidate is not None and _gave_up(candidate) else ""


def _gave_up(candidate: FixCandidate) -> bool:
    """Whether ``candidate`` is the engine's refusal after its rounds, and not an agent's own."""
    return candidate.action is CandidateAction.REFUSE and _LAST in candidate.summary


def refusal_lines(opening: str, summary: str, found: str = "") -> list[str]:
    """Why there is no change: short, up top, and what the last round was told folded below it.

    Two issues got the reviewer's whole text and the
    build's log run together in one paragraph. The reason (``summary`` up to
    ``_LAST``) and the last round's first sentence stay in view; the rest of
    that round's feedback and the end of its output go in a collapsed
    block, capped, with the run whose ``agent-fix-result`` artifact holds
    every word of it. ``found`` is the cause the last patch was written
    for: no check or review took the patch, so it is given as that and not
    as the root cause.
    """
    reason, _, last = summary.partition(_LAST)
    lines = [f"{opening} {sentence(reason)}", ""]
    told, _, output = last.partition(_OUTPUT)
    paragraphs = [part for part in told.split("\n\n") if part.strip()]
    if not paragraphs:
        return lines
    if found:
        lines += [f"**What the last attempt found:** {sentence(prose(found, 1_000))}", ""]
    first = re.split(r"(?<=[.!?])\s|:\s", paragraphs[0].strip(), maxsplit=1)[0]
    lines += [f"**Last round:** {sentence(prose(first, 300))}", ""]
    folded = [prose(part, _MAX_TOLD_CHARS) for part in paragraphs]
    log = without_crash_lines(output).rstrip().splitlines()
    if log:
        tail = log[-_MAX_LOG_LINES:]
        shown = "Its output" if len(tail) == len(log) else f"The last {len(tail)} of its {len(log)} output lines"
        log_tail = "\n".join(tail)
        folded += [f"{shown}:\n\n{_fenced(log_tail, lang='text')}"]
    run = run_url()
    where = f"[this run]({run})" if run else "this run"
    return lines + [
        "<details><summary>What the last round was told</summary>", "",
        *"\n\n".join(folded).splitlines(), "",
        f"Every word of it is in the `agent-fix-result` artifact of {where}.", "",
        "</details>", "",
    ]


def run_url() -> str:
    """This workflow run's page, from the environment GitHub Actions sets; "" outside a run."""
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not (run_id and repo):
        return ""
    return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo}/actions/runs/{run_id}"


def candidate_criteria(candidate: FixCandidate) -> list[str]:
    """The acceptance criteria a feature's tests were written from, for a reviewer to hold against the issue."""
    if not candidate.criteria:
        return []
    return ["**Acceptance criteria, as read from the issue**", "", *(f"- {prose(item, 500)}" for item in candidate.criteria), ""]


def _job(failure: Failure) -> str:
    """The failed job as a comment names it, with its run."""
    job = f"`{prose(failure.job_name, 300)}`" if failure.job_name else "the failed job"
    return f"{job} ([run]({failure.run_url}))" if failure.run_url else job


def _context(result: FixResult, *, include_reasoning: bool = True) -> list[str]:
    failure = result.task.failure
    lines: list[str] = []
    if result.candidate is not None:
        lines += candidate_context(result.candidate, include_reasoning=include_reasoning, include_failing_check=True)
    if failure.other_failed_jobs:
        visible = failure.other_failed_jobs[:_MAX_OTHER_JOBS]
        lines += [
            "Other jobs also failed in that run:",
            "",
            *[f"- `{prose(name, 300)}`" for name in visible],
        ]
        hidden = len(failure.other_failed_jobs) - len(visible)
        if hidden:
            lines += [f"- and {hidden} more"]
        lines += [""]
    return lines


# The heading a description's opening ends at: below it is what the bot generated for a reviewer.
DETAILS = "## AI generated details"


def opening(candidate: FixCandidate) -> list[str]:
    """The summary's paragraphs, a description's first lines: the description is the squash commit's message."""
    if not candidate.summary:
        return []
    return [line for paragraph in candidate.summary.split("\n\n") for line in (prose(paragraph, 2_000), "")]


# What the bot's checks showed of a fix, by the line of them that says it (``engine._without_fix``,
# ``engine._verify_product_change``, ``change._fails_without``): the test failed without the fix and
# passes with it; it passed either way, which shows nothing; or the two could not be compared.
_VERDICTS = (
    ("Verified", re.compile(
        r"^Without the fix, .*\bfailed \d+ of \d+ loops?\b.*; with it, 0 of \d+\.$"
        r"|^Without the fix, the same \d+ loops? did not pass; with it, they did\.$"
        r"|^(?:A test the patch (?:adds|changes)|The failing test), .* fails without the change to .* and passes with it\.$"
        r"|^Without the product change, .* failed (\d+) of \1 runs\.$"
        # A labelled issue's test, seen failing before the change it was written for.
        r"|^Before any change, on .* failed (\d+) of \2 runs\b"
    )),
    ("Not proven", re.compile(
        r"^Without the fix, the same \d+ loops? did not fail either\b"
        r"|^Without the fix, the same command shows \d+ of its \d+ loops?, and none of them failed\b"
        r"|^Without the fix, the command passed once too\b"
    )),
    ("Not compared", re.compile(
        r"^Without the fix, .*\bso nothing was compared\.$|^No time was left to run the same loops without the fix\.$"
        r"|^The tree no longer holds the fix as it was made\b"
    )),
)


def verdict(candidate: FixCandidate) -> list[str]:
    """What the checks showed of ``candidate``'s fix, as the line a description's details open with; [] when none says.

    A reviewer has to know first whether the fix was shown to work: a fix
    whose test passed with it and without it was listed among checks that
    passed. A fix nothing here could run says that instead.
    """
    if candidate.draft_why:
        # A round that passed its tests and failed after them: its label, then what it did not get past.
        label, _, why = candidate.draft_why.partition(": ")
        return [f"**{label}:** {prose(why, 600)}", ""]
    if candidate.not_run:
        return ["**Not run:** No command here can run the failing check, so this fix was reviewed, not run.", ""]
    # The bot's own checks: a reviewer's words can read like one of them. And a line that lists several
    # tests shows nothing of one that failed no loop without the fix.
    lines = [
        text for text in (_plural(prose(line, 5_000)) for line in candidate.verification.splitlines() if line.strip())
        if not text.startswith(_REVIEW) and not _NO_LOOP_FAILED_RE.search(text)
    ]
    for name, said in _VERDICTS:
        shown = next((line for line in lines if said.search(line)), "")
        if shown:
            return [f"**{name}:** {shown}", ""]
    return []


_NO_LOOP_FAILED_RE = re.compile(r"\bfailed 0 of \d+ loops?\b")
# The line ``verdict`` gives, as a description holds it.
VERDICT_RE = re.compile(
    r"^\*\*(?:Verified|Not proven|Not compared|Not run|Not approved by the bot's reviewer):\*\* .*\n\n?", re.MULTILINE,
)
# The line of a draft opened because its fix passed its tests and not its last round (``FixCandidate.draft_why``).
# "Not proven" alone is also what the checks showed of a fix that was accepted.
UNFINISHED_RE = re.compile(
    r"^\*\*(Not approved by the bot's reviewer):\*\* |^\*\*(Not proven):\*\* no test here fails every run\b",
    re.MULTILINE,
)


def folded(lines: list[str]) -> list[str]:
    """``lines``, a description's diagnosis and checks, folded: a reviewer opens them, and a squash commit loses nothing."""
    return ["<details><summary>Diagnosis and checks</summary>", "", *lines, "</details>", ""] if lines else []


# A check of the bot's that ran a command, which it names in backticks: "`...` passed 40 loop(s)", "`...` failed 3 of 3 runs".
_RAN_RE = re.compile(r"` (?:passed|failed)\b")


def candidate_context(
    candidate: FixCandidate, *, include_reasoning: bool, include_failing_check: bool = False,
) -> list[str]:
    """The diagnosis and checks of ``candidate``, as a PR comment or the PR's body shows them."""
    lines: list[str] = []
    if include_failing_check and candidate.failing_check:
        lines += [f"**What failed:** {prose(candidate.failing_check, 300)}", ""]
    if candidate.root_cause and not _gave_up(candidate):
        cause = prose(candidate.root_cause, 2_000)
        if candidate.failure_type is FailureType.FLAKY:
            cause = f"{sentence(cause)} The failure is flaky."
        lines += [f"**Root cause:** {cause}", ""]
    if include_reasoning and candidate.reasoning:
        lines += [f"**The fix:** {prose(candidate.reasoning, 3_000)}", ""]
    if include_reasoning and candidate.adapts:
        lines += [f"**Adapts upstream:** `{candidate.adapts[:12]}`", ""]
    checks = check_items(candidate.verification)
    if checks:
        lines += ["**What the bot checked**", "", *checks, ""]
    # The reviewer read the agent's notes and wrote its own grounds: what the
    # notes say that the body does not already say is what is left of them.
    notes = own_notes(candidate.validation, " ".join([candidate.root_cause, candidate.reasoning, candidate.verification]))
    if notes:
        lines += [
            # The session builds and runs nothing, and its notes say so: beside checks that passed, they
            # read as if those had not run.
            "<details><summary>The agent's own notes, written before the bot ran the checks above</summary>"
            if any(_RAN_RE.search(line) for line in candidate.verification.splitlines() if not line.startswith(_REVIEW))
            else
            "<details><summary>The agent's own notes</summary>",
            "",
            notes,
            "",
            "</details>",
            "",
        ]
    return lines


_WORD_RE = re.compile(r"[a-z0-9]{4,}")
# The share of a sentence's words the rest of the body has to use for the sentence to repeat it.
_REPEATED = 0.7


def _words(text: str) -> set[str]:
    """``text``'s words of four letters or more, a plural as its singular."""
    return {word.rstrip("s") for word in _WORD_RE.findall(text.lower())}


def own_notes(validation: str, stated: str) -> str:
    """The sentences of the agent's notes that ``stated`` (the body's other text) does not already say."""
    if not validation:
        return ""
    known = _words(stated)
    kept = []
    for part in re.split(r"(?<=[.!?])\s+", prose(validation, 2_000)):
        words = _words(part)
        if words and len(words & known) / len(words) < _REPEATED:
            kept.append(part)
    return " ".join(kept)


def check_items(verification: str) -> list[str]:
    """``verification``'s lines as Markdown.

    Two or more checks that ran a command are one table, with the part every
    command shares stated once above it. A review that examined cases is a
    numbered list, its notes (which are not grounds) on a line of their own.
    Every other line is a list item, a single long command in a block of its own.
    """
    checks: list[tuple[str, str]] = []
    review: list[str] = []
    for line in verification.splitlines():
        if not line.strip():
            continue
        text = _plural(prose(line, 5_000))
        if text.startswith(_REVIEW) and (_CASE_RE.search(text) or _NOTES in text):
            review = _review_section(text[len(_REVIEW):])
            continue
        command = next((match for match in _CODE_RE.finditer(text)
                        if len(match.group(1)) > _INLINE_COMMAND_CHARS), None)
        checks.append((text, command.group(1) if command else ""))
    commands = [(text, command) for text, command in checks if command]
    if len(commands) > 1:
        blocks = [_check_table(commands), [f"- {text}" for text, command in checks if not command]]
    else:
        blocks = [[line for text, command in checks for line in (_check_item(text) if command else [f"- {text}"])]]
    blocks.append(review)
    items: list[str] = []
    for block in blocks:
        if block:
            items += ([""] if items else []) + block
    return items


_REVIEW = "Review: "
_CODE_RE = re.compile(r"`([^`\n]+)`")
# A shell word: runs of plain characters and quoted strings, as one token.
_SHELL_WORD_RE = re.compile(r"""(?:[^\s'"]+|'[^']*'|"[^"]*")+""")
# How many times a command repeats its tests: runtest's option, gtest-parallel's and the unit-test binary's.
_LOOPS_RE = re.compile(r"(?:--loops |--repeat=|--gtest_repeat=)(\d+)")


def _units(command: str) -> list[str]:
    """``command``'s words, an option joined to the value that follows it (``--single unit/acl``).

    Empty when the words do not add up to the command (an unclosed quote).
    """
    words = _SHELL_WORD_RE.findall(command)
    if "".join("".join(words).split()) != "".join(command.split()):
        return []
    units: list[str] = []
    for word in (part for word in words for part in _grouping_apart(word)):
        if (
            units and units[-1].startswith("-") and " " not in units[-1] and not word.startswith("-")
            and word not in _GROUPING
        ):
            units[-1] += f" {word}"
        else:
            units.append(word)
    return units


# The words of a command that group its parts, and are no option's value.
_GROUPING = frozenset({"&&", "||", ";", "(", ")", "{", "}"})


def _joined(units: list[str]) -> str:
    """``units`` as a command again: a space between them, but none inside a parenthesis or before a ``;``."""
    text = ""
    for unit in units:
        text += unit if not text or text.endswith("(") or unit in (")", ";") else f" {unit}"
    return text


def _grouping_apart(word: str) -> list[str]:
    """``word`` with what groups commands, not words, taken off it: the ``(`` before ``(cd``, a closing ``)`` or ``;``.

    Left on, a test's name ends in the parenthesis that closes the whole
    command, and a build's last word differs from the same word elsewhere by
    its ``;``: neither is then shared, and the shared part does not run as
    printed. A parenthesis the word itself opens and closes, as ``$(nproc)``
    does, stays.
    """
    before: list[str] = []
    after: list[str] = []
    while len(word) > 1 and word[0] == "(" and word.count("(") > word.count(")"):
        before, word = [*before, "("], word[1:]
    while len(word) > 1 and (word[-1] == ";" or (word[-1] == ")" and word.count(")") > word.count("("))):
        after, word = [word[-1], *after], word[:-1]
    return [*before, word, *after]


def _check_table(commands: list[tuple[str, str]]) -> list[str]:
    """The checks that ran a command as one table, the words every command shares stated once above it."""
    rows = [_units(command) for _, command in commands]
    shared: list[str] = []
    if all(rows):
        for unit in rows[0]:
            if all(row.count(unit) > shared.count(unit) for row in rows[1:]):
                shared.append(unit)
    if len(shared) < 2:
        shared = []
    cells: list[tuple[str, str, str]] = []
    for (text, command), row in zip(commands, rows):
        left, own, loops = list(shared), [], ""
        for unit in row or [command]:
            repeats = _LOOPS_RE.fullmatch(unit)
            if repeats is not None:
                loops = repeats.group(1)
            elif unit in left:
                left.remove(unit)
            else:
                own.append(unit)
        cells.append((undefused(_joined(own)), loops, _result(text, command)))
    same = bool(shared) and not any(own for own, _, _ in cells)
    lines: list[str] = []
    if shared:
        lines += [
            "Every check ran this command:" if same else
            "Every command is this shared part plus the words in its Command column:",
            "",
            *_fenced(undefused(_joined([unit for unit in shared if not _LOOPS_RE.fullmatch(unit)])), lang="sh").splitlines(),
            "",
        ]
    if same:
        lines += ["| Loops requested | Result |", "|---|---|", *(f"| {loops} | {_cell(result)} |" for _, loops, result in cells)]
    else:
        lines += ["| Command | Loops requested | Result |", "|---|---|---|", *(
            f"| {_cell(f'`{own}`') if own else 'the shared part'} | {loops} | {_cell(result)} |"
            for own, loops, result in cells
        )]
    return lines


def _result(text: str, command: str) -> str:
    """The sentence of a check without its command: what the command showed."""
    before, _, after = text.partition(f"`{command}`")
    before = re.sub(r"\s*(?:\bwith|:|,)\s*$", "", before.strip())
    after = after.strip().rstrip(".")
    if not before:
        return after[:1].upper() + after[1:]
    if not after:
        return before
    return f"{before} {after}" if after.startswith("(") else f"{before}: {after}"


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


_CASE_RE = re.compile(r"\s*\((\d+)\)\s*")
_NOTES = "Notes, not grounds:"


def _review_section(review: str) -> list[str]:
    """The review's cases as a numbered list, and its notes, which are not grounds, on a line of their own."""
    grounds, _, notes = review.partition(_NOTES)
    parts = _CASE_RE.split(grounds)
    lines = ["**Review**", ""]
    if parts[0].strip():
        lines += [parts[0].strip(), ""]
    cases = [case.strip() for case in parts[2::2] if case.strip()]
    if cases:
        lines += [*(f"{index}. {case}" for index, case in enumerate(cases, 1)), ""]
    if notes.strip():
        lines += [f"{_NOTES} {notes.strip()}", ""]
    return lines[:-1]


def _check_item(line: str) -> list[str]:
    text = _plural(prose(line, 5_000))
    command = next((match for match in _CODE_RE.finditer(text)
                    if len(match.group(1)) > _INLINE_COMMAND_CHARS), None)
    if command is None:
        return [f"- {text}"]
    before, after = text[:command.start()], text[command.end():]
    if not before.strip():
        text = "This command" + after
    elif before.rstrip().endswith(","):
        text = before + "this command" + after
    else:
        text = re.sub(r"\s*(?:\bwith|:)\s*$", "", before) + after
    # The command follows the sentence it backs; any later sentence, the block.
    first, _, rest = text.partition(". ")
    # In its own fence the command acts on nothing, and is the one a person pastes: as code ran it.
    block = _fenced(undefused(command.group(1)), lang="sh", indent="  ").splitlines()
    item = [f"- {first.rstrip().rstrip('.:')}:", "", *block]
    if rest.strip():
        item += ["", f"  {rest.strip()}"]
    return item


# An em dash, or an en dash set off by spaces (not one in a range, ``1–3``).
_DASH = r"(?:\s*\u2014\s*|\s+\u2013\s+)"
# Two in one sentence set off an aside: ``a — or b — c``.
_DASH_PAIR_RE = re.compile(_DASH + r"([^.!?\u2014\u2013]+?)" + _DASH)
_DASH_RE = re.compile(_DASH)
_PLURAL_RE = re.compile(r"\b(\d+) (loop|time|attempt)\(s\)")


def prose(text: str, limit: int) -> str:
    """``text`` as one line of at most ``limit`` characters, without dashes.

    An aside set off by two dashes takes commas; a single dash, which joins
    a clause to what explains it, takes a colon. The agent wrote the text:
    nothing in it may act on GitHub (``defused``), which also keeps an HTML
    comment in it from reading as one of the bot's own markers, and no line
    of a server's crash report is posted (``without_crash_lines``).
    """
    text = _DASH_PAIR_RE.sub(r", \1, ", compact_text(without_crash_lines(text), limit))
    return defused(_DASH_RE.sub(": ", text))


def _plural(text: str) -> str:
    return _PLURAL_RE.sub(lambda match: f"{match[1]} {match[2]}{'' if match[1] == '1' else 's'}", text)


def sentence(text: str) -> str:
    """``text`` as one sentence: capitalized, and ended."""
    text = prose(text, 2_000)
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else f"{text}."


def _footer(text: str) -> str:
    return f"<sub>{text}</sub>"


def candidate_patch(candidate: FixCandidate | None) -> list[str]:
    """The candidate's patch as a fenced block, when there is one.

    Every suggested patch is already held to a comment's size, by the engine
    or by publication.
    """
    if candidate is None:
        return []
    if not candidate.patch:
        return []
    return [
        "Proposed patch:",
        "",
        _fenced(candidate.patch, lang="diff"),
        "",
    ]


def _fenced(body: str, *, lang: str = "", indent: str = "") -> str:
    """Fence untrusted text with a delimiter longer than any inside it."""
    longest = max((len(match) for match in re.findall(r"`+", body)), default=0)
    fence = "`" * max(3, longest + 1)
    return "\n".join(f"{indent}{line}" for line in (f"{fence}{lang}", *body.splitlines(), fence))
