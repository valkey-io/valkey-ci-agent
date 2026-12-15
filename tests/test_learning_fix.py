from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from scripts.agent_fix import engine
from scripts.agent_fix.verification import TestRun
from scripts.ai.runtime import AgentRunResult
from scripts.common import isolation
from scripts.learning import fix
from scripts.learning.models import (
    CI_FIXES,
    KEEP,
    NEEDS_CODE,
    NEEDS_DECISION,
    PROPOSE,
    Attempt,
    Collection,
    Feedback,
    FiledPoint,
    Item,
    LearningPull,
    Point,
    Reflection,
)
from tests.git_helpers import commit, git

_PR = "https://github.com/valkey-io/valkey/pull"
_A, _B, _C = f"{_PR}/4717#discussion_r1", f"{_PR}/5278#discussion_r2", f"{_PR}/5437#discussion_r3"
_THING = "def answer() -> int:\n    return 41\n"
_TEST = "from scripts.thing import answer\n\n\ndef test_answer_is_positive():\n    assert answer() > 0\n"


def _item(number: int, *urls: str) -> Item:
    return Item(
        repo="valkey-io/valkey", number=number, url=f"{_PR}/{number}", title=f"PR {number}", is_pull_request=True,
        workflow=CI_FIXES, opened_by_bot=True, created_at="2026-11-02", outcome="merged", closed_at="",
        feedback=tuple(Feedback(kind="review comment", url=url, author="madolson", created_at="2026-11-02T10:00:00Z",
                                text=f"The answer must be 42 ({url[-2:]}).") for url in urls),
    )


_COLLECTION = Collection(since="2026-09-14", collected_at="2026-12-07T05:17:00+00:00",
                         items=(_item(4717, _A), _item(5278, _B), _item(5437, _C)))


def _point(key: str, answer: str = NEEDS_CODE, evidence: tuple[str, ...] = (_A, _B)) -> Point:
    return Point(workflow=CI_FIXES, key=key, title="The answer is 42", answer=answer, summary="Committers want 42.",
                 change="Return 42", where="scripts/thing.py", evidence=evidence)


def test_the_points_that_ask_for_a_change_are_tried_the_best_supported_first() -> None:
    filed = (
        FiledPoint(CI_FIXES, "open-pr-news", "t", "u", open=True, cited=(_A,), pull_request=True, head="b" * 40),
        FiledPoint(CI_FIXES, "open-pr-nothing-new", "t", "u", open=True, cited=(_A, _B), pull_request=True,
                   head="c" * 40),
        # Filed after the week's feedback was written: what it does not cite is not news to it.
        FiledPoint(CI_FIXES, "open-pr-old-news", "t", "u", open=True, pull_request=True, head="d" * 40,
                   filed_at="2026-11-03T00:00:00Z"),
        FiledPoint(CI_FIXES, "moved-pr", "t", "u", open=True, pull_request=True),
        FiledPoint(CI_FIXES, "an-issue", "t", "u", open=True),
        FiledPoint(CI_FIXES, "closed", "t", "u", open=False, pull_request=True),
    )
    collection = Collection(**{**_COLLECTION.__dict__, "filed": filed})
    reflection = Reflection(since="", collected_at="", points=(
        _point("one-item", evidence=(_C,)),
        _point("a-line", PROPOSE, (_A, _B, _C)),
        _point("open-pr-news"), _point("open-pr-nothing-new"), _point("open-pr-old-news"), _point("moved-pr"),
        _point("an-issue"),
        _point("closed"), _point("a-decision", NEEDS_DECISION), _point("a-preference", KEEP),
    ))

    chosen = fix.chosen(collection, reflection)

    # A point never tried comes before one in the open pull request that came back with news, however well
    # supported; one filed after all its feedback has no news, and is not tried.
    assert [point.key for point in chosen] == ["a-line", "one-item", "open-pr-news"]


def _session(stdout: str, returncode: int = 0) -> AgentRunResult:
    return AgentRunResult(profile="learning_fix_edit", stdout=stdout, stderr="" if returncode == 0 else "boom",
                          returncode=returncode, prompt_sha256="", cwd="", allowed_tools="", model="", started_at="",
                          finished_at="")


def _answer(**fields: Any) -> str:
    return json.dumps({"type": "result", "result": json.dumps(fields)}) + "\n"


Edit = Callable[[Path], dict[str, Any]]


class _Sessions:
    """The edit sessions, each editing the checkout and answering, then the review."""

    def __init__(self, edits: list[Edit], verdict: dict[str, Any] | None = None) -> None:
        self.edits, self.verdict = edits, verdict or {"approved": True, "reasoning": "Small, tested, in place."}
        self.prompts: list[tuple[str, str]] = []

    def __call__(self, profile: str, prompt: str, *, cwd: str, extra_dirs: tuple[str, ...]) -> AgentRunResult:
        self.prompts.append((profile, prompt))
        if profile == "learning_fix_review":
            return _session(_answer(**self.verdict))
        return _session(_answer(**self.edits.pop(0)(Path(cwd))))


def _change(thing: str | None = "def answer() -> int:\n    return 42\n", test: str | None = None,
            **files: str) -> Edit:
    def edit(repo: Path) -> dict[str, Any]:
        if thing is not None:
            (repo / "scripts/thing.py").write_text(thing, encoding="utf-8")
        if test is not None:
            (repo / "tests/test_thing.py").write_text(_TEST + test, encoding="utf-8")
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        return {"action": "change", "title": "Make the answer 42", "summary": "Committers asked for 42 twice."}
    return edit


_FAILS_WITHOUT = "\n\ndef test_answer_is_42():\n    assert answer() == 42\n"
_PASSES_ANYWAY = "\n\ndef test_answer_is_an_int():\n    assert isinstance(answer(), int)\n"


@pytest.fixture
def origin(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    commit(repo, "scripts/__init__.py", "", "scripts")
    commit(repo, "scripts/thing.py", _THING, "thing")
    return repo, commit(repo, "tests/test_thing.py", _TEST, "test")


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str]) -> list[tuple[str, bool]]:
    """The checks code ran: ruff and mypy are taken as passing, and the tests are run for real."""
    ran: list[tuple[str, bool]] = []

    def clone(_repo: str, dest: Path, sha: str) -> bool:
        git(dest.parent, "clone", "-q", str(origin[0]), str(dest))
        git(dest, "checkout", "-q", "--detach", sha)
        return True

    def run_test_command(repo_dir: str, command: str, _timeout: int, *, offline: bool = False) -> TestRun:
        ran.append((command, offline))
        for part in command.split(" && "):
            argv = shlex.split(part)
            if argv[:4] == [sys.executable, "-B", "-m", "pytest"]:
                done = subprocess.run(argv, cwd=repo_dir, capture_output=True, text=True)
                if done.returncode != 0:
                    return TestRun(passed=False, output=done.stdout[-500:])
        return TestRun(passed=True, output="")

    monkeypatch.setattr(fix, "shallow_clone_at_sha", clone)
    monkeypatch.setattr(fix, "run_test_command", run_test_command)
    return ran


def _attempt(tmp_path: Path, base: str, point: Point | None = None) -> Attempt:
    work = tmp_path / "work"
    work.mkdir(parents=True)
    return fix.attempt(point or _point("answer-42"), _COLLECTION, repo="valkey-io/valkey-ci-agent", base=base,
                       work_dir=work)


def test_a_change_is_kept_when_its_test_fails_without_it_the_checks_pass_and_the_review_approves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    sessions = _Sessions([_change(test=_FAILS_WITHOUT)])
    monkeypatch.setattr(fix, "run_agent", sessions)

    attempt = _attempt(tmp_path, origin[1])

    assert (attempt.workflow, attempt.key, attempt.base) == (CI_FIXES, "answer-42", origin[1])
    assert (attempt.refused, attempt.failed) == ("", "")
    assert "+    return 42" in attempt.patch and "+def test_answer_is_42():" in attempt.patch
    assert attempt.tests == ("tests/test_thing.py",)
    assert (attempt.title, attempt.summary, attempt.review) == (
        "Make the answer 42", "Committers asked for 42 twice.", "Small, tested, in place.",
    )
    # The test is run without the change first, then the checks with it, every time off the network, and by the
    # interpreter's path: switching accounts may replace PATH.
    python = shlex.quote(sys.executable)
    assert runs == [
        (f"{python} -B -m pytest -q -p no:cacheprovider tests/test_thing.py", True),
        (f"{python} -m ruff check scripts/ tests/ && {python} -m mypy scripts/ && "
         f"{python} -B -m pytest -q -p no:cacheprovider tests/test_thing.py", True),
    ]
    # The session reads the point and its feedback; the review, the change it judges.
    (_, edit_prompt), (review, review_prompt) = sessions.prompts
    brief = Path(edit_prompt.split(" has the point")[0].rsplit(" ", 1)[1])
    assert "Committers want 42." in brief.read_text() and "The answer must be 42 (r1)." in brief.read_text()
    assert "stated it as a rule" not in brief.read_text()
    assert f"A committer stated it as a rule: {_A}\n" in fix._brief(
        Point(**{**_point("answer-42").__dict__, "rule": _A}), _COLLECTION)
    diff = Path(review_prompt.split(" is the change")[0].rsplit(" ", 1)[1])
    assert review == "learning_fix_review" and diff.read_text() == attempt.patch
    assert "tests/test_thing.py fail without the change to scripts/ and pass with it" in review_prompt


def test_a_test_that_passes_without_the_change_goes_back_to_the_session_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    sessions = _Sessions([_change(test=_PASSES_ANYWAY), _change(test=_FAILS_WITHOUT)])
    monkeypatch.setattr(fix, "run_agent", sessions)

    attempt = _attempt(tmp_path, origin[1])

    assert attempt.patch and "test_answer_is_42" in attempt.patch
    retry = sessions.prompts[1][1]
    assert "tests/test_thing.py pass without the change to scripts/: a test must fail without it" in retry


def test_a_test_must_fail_without_the_change_to_the_code_and_not_without_its_own_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    reads_its_fixture = ("\n\ndef test_the_fixture():\n    from pathlib import Path\n"
                         "    assert Path('tests/fixtures/x.txt').read_text() == 'ok'\n")
    cosmetic = _THING.replace("int:", "int:  # the answer")
    edit = _change(thing=cosmetic, test=reads_its_fixture, **{"tests/fixtures/x.txt": "ok"})
    monkeypatch.setattr(fix, "run_agent", _Sessions([edit, edit]))

    attempt = _attempt(tmp_path, origin[1])

    assert attempt.refused.startswith("tests/test_thing.py pass without the change to scripts/")


def test_python_code_with_no_test_is_refused_after_the_session_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    sessions = _Sessions([_change(), _change()])
    monkeypatch.setattr(fix, "run_agent", sessions)

    attempt = _attempt(tmp_path, origin[1])

    assert attempt.patch == "" and attempt.refused == "It changes Python code under scripts/ and no test under tests/."
    assert [profile for profile, _ in sessions.prompts] == ["learning_fix_edit", "learning_fix_edit"]
    assert runs == []


def test_a_change_outside_what_the_bot_may_change_is_refused_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    sessions = _Sessions([_change(test=_FAILS_WITHOUT, **{".github/workflows/ci.yml": "on: push\n"})])
    monkeypatch.setattr(fix, "run_agent", sessions)

    attempt = _attempt(tmp_path, origin[1])

    assert attempt.refused == "It changes .github/workflows/ci.yml: a change goes only in scripts/, tests/, docs/."
    assert len(sessions.prompts) == 1 and runs == []


def test_a_change_to_the_reviews_own_gates_or_one_that_deletes_a_test_is_refused_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    gates = _change(test=_FAILS_WITHOUT, **{"scripts/learning/models.py": "CHANGEABLE = ('.github/',)\n",
                                             "scripts/ai/runtime.py": "x = 1\n",
                                             "scripts/agent_fix/gate.py": "x = 1\n",
                                             "scripts/common/text_utils.py": "x = 1\n"})
    monkeypatch.setattr(fix, "run_agent", _Sessions([gates]))
    attempt = _attempt(tmp_path, origin[1])
    assert attempt.refused == (
        "It changes scripts/agent_fix/gate.py, scripts/ai/runtime.py, scripts/common/text_utils.py, "
        "scripts/learning/models.py: the weekly review's own code, and the code that keeps the bot safe, are a "
        "person's to change."
    )

    def deletes_the_test(repo: Path) -> dict[str, Any]:
        (repo / "scripts/thing.py").write_text("def answer() -> int:\n    return 42\n", encoding="utf-8")
        (repo / "tests/test_thing.py").unlink()
        (repo / "tests/test_other.py").write_text(_TEST + _FAILS_WITHOUT, encoding="utf-8")
        return {"action": "change", "title": "t", "summary": "s"}

    monkeypatch.setattr(fix, "run_agent", _Sessions([deletes_the_test]))
    attempt = _attempt(tmp_path / "again", origin[1])
    assert attempt.refused == "It deletes tests/test_thing.py: a test may be changed, not removed."
    assert runs == []


def test_a_test_that_errors_without_the_change_is_not_one_that_fails_on_the_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    """A test that imports a name the change adds fails without it for that reason alone."""
    imports_the_new_name = _change(thing=_THING.replace("41", "42") + "\n\nANSWER = 42\n",
                                   test="from scripts.thing import ANSWER\n\n\ndef test_answer():\n    assert ANSWER == 42\n")
    sessions = _Sessions([imports_the_new_name, _change(test=_FAILS_WITHOUT)])
    monkeypatch.setattr(fix, "run_agent", sessions)

    attempt = _attempt(tmp_path, origin[1])

    # The error goes back to the session once, with pytest's output; its second change is a test that fails.
    assert attempt.patch and "test_answer_is_42" in attempt.patch
    retry = sessions.prompts[1][1]
    assert "tests/test_thing.py did not fail as a test but errored, in an import or a fixture" in retry
    assert "ImportError" in retry or "cannot import name" in retry
    assert fix._failed_as_a_test("F\n1 failed, 2 passed in 0.10s") and not fix._failed_as_a_test("E\n1 error in 0.1s")
    assert not fix._failed_as_a_test("1 failed, 1 error in 0.1s")


def test_a_plain_test_of_a_function_the_change_adds_errors_without_it_in_the_import_and_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    """A test of a new function imports it, which is how it fails without the change; a new value is not tested so."""
    tests_the_new_function = _change(
        thing=_THING + "\n\ndef twice() -> int:\n    return 2 * answer()\n",
        test="from scripts.thing import twice\n\n\ndef test_twice():\n    assert twice() == 82\n",
    )
    sessions = _Sessions([tests_the_new_function])
    monkeypatch.setattr(fix, "run_agent", sessions)

    attempt = _attempt(tmp_path, origin[1])

    assert attempt.patch and "+def twice()" in attempt.patch and attempt.refused == ""
    assert [profile for profile, _ in sessions.prompts] == ["learning_fix_edit", "learning_fix_review"]

    missing = "E   ImportError: cannot import name 'twice' from 'scripts.thing' (/r/scripts/thing.py)\n1 error in 0.1s"
    assert fix._failed_as_a_test(missing, "+def twice() -> int:\n") and not fix._failed_as_a_test(missing, "+TWICE = 82\n")
    assert fix._failed_as_a_test(missing.replace("1 error", "1 failed, 1 error"), "+class twice:\n")
    # What a test says is not pytest's count: an assertion that mentions errors still failed as a test.
    assert fix._failed_as_a_test("E   AssertionError: expected 2 errors in the summary\n1 failed in 0.1s")
    # Every error must be such an import: a fixture that errors beside one is still an error.
    assert not fix._failed_as_a_test(missing.replace("1 error", "2 errors"), "+def twice() -> int:\n")
    assert fix._failed_as_a_test("E   ModuleNotFoundError: No module named 'scripts.twice'\n1 error in 0.1s",
                                 "--- /dev/null\n+++ b/scripts/twice.py\n")
    assert not fix._failed_as_a_test("E   ModuleNotFoundError: No module named 'scripts.twice'\n1 error in 0.1s",
                                     "--- a/scripts/twice.py\n+++ b/scripts/twice.py\n")


def test_what_the_sessions_turn_down_is_refused_and_what_breaks_is_tried_again_next_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    def nothing(_repo: Path) -> dict[str, Any]:
        return {"action": "none", "reason": "scripts/thing.py returns 42 already."}

    monkeypatch.setattr(fix, "run_agent", _Sessions([nothing]))
    refused = _attempt(tmp_path / "a", origin[1]).refused
    assert refused == "the session made no change: scripts/thing.py returns 42 already."

    rejected = _Sessions([_change(test=_FAILS_WITHOUT)], verdict={"approved": False, "reasoning": "Too broad."})
    monkeypatch.setattr(fix, "run_agent", rejected)
    assert _attempt(tmp_path / "b", origin[1]).refused == "the review turned it down: Too broad."

    monkeypatch.setattr(fix, "run_agent", lambda *_args, **_kwargs: _session("", returncode=1))
    crashed = _attempt(tmp_path / "c", origin[1])
    assert (crashed.refused, crashed.failed) == ("", "the session exited 1: boom")


def test_each_attempt_is_saved_as_it_is_made_and_one_that_breaks_does_not_stop_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reflection = Reflection(since="", collected_at="", points=(
        _point("breaks", evidence=(_A, _B, _C)), _point("works"), _point("on-top", evidence=(_C,)),
    ))
    seen: list[tuple[str, str, tuple[str, ...]]] = []

    def attempt(point: Point, _collection: Collection, *, repo: str, base: str, work_dir: Path,
                stacked: tuple[str, ...] = ()) -> Attempt:
        assert work_dir.stat().st_mode & 0o777 == 0o755
        seen.append((point.key, base, stacked))
        if point.key == "breaks":
            raise OSError("no space left on device")
        return Attempt(point.workflow, point.key, base, patch=f"diff-{point.key}")

    saved: list[int] = []
    monkeypatch.setattr(fix, "attempt", attempt)

    fixes = fix.make_fixes(_COLLECTION, reflection, repo="valkey-io/valkey-ci-agent", base="a" * 40,
                           done=lambda so_far: saved.append(len(so_far.attempts)))

    assert [(one.key, one.patch, one.failed) for one in fixes.attempts] == [
        ("breaks", "", "OSError: no space left on device"), ("works", "diff-works", ""), ("on-top", "diff-on-top", ""),
    ]
    assert saved == [1, 2, 3]
    # Each change is made on top of the week's changes that passed before it, and on the open pull request's head.
    assert seen == [("breaks", "a" * 40, ()), ("works", "a" * 40, ()), ("on-top", "a" * 40, ("diff-works",))]
    seen.clear()
    on_pull = Collection(**{**_COLLECTION.__dict__, "pull": LearningPull(number=7, url="u", open=True, head="b" * 40)})
    fix.make_fixes(on_pull, reflection, repo="valkey-io/valkey-ci-agent", base="a" * 40)
    assert [base for _, base, _ in seen] == ["b" * 40] * 3
    seen.clear()
    merged = Collection(**{**_COLLECTION.__dict__, "pull": LearningPull(number=7, url="u", open=False)})
    fix.make_fixes(merged, reflection, repo="valkey-io/valkey-ci-agent", base="a" * 40)
    assert [base for _, base, _ in seen] == ["a" * 40] * 3


def test_a_change_is_made_and_checked_on_top_of_the_weeks_earlier_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: tuple[Path, str], runs: list[tuple[str, bool]],
) -> None:
    earlier = "--- /dev/null\n+++ b/scripts/earlier.py\n@@ -0,0 +1 @@\n+EARLIER = 1\n"
    found: list[bool] = []

    def edit(repo: Path) -> dict[str, Any]:
        found.append((repo / "scripts/earlier.py").exists())
        return _change(test=_FAILS_WITHOUT)(repo)

    monkeypatch.setattr(fix, "run_agent", _Sessions([edit]))
    work = tmp_path / "work"
    work.mkdir()

    attempt = fix.attempt(_point("answer-42"), _COLLECTION, repo="valkey-io/valkey-ci-agent", base=origin[1],
                          work_dir=work, stacked=(earlier,))

    # The session saw the earlier change in place; the change is its own only, on the base it was given.
    assert found == [True] and attempt.base == origin[1]
    assert "+    return 42" in attempt.patch and "earlier.py" not in attempt.patch
    assert (attempt.refused, attempt.failed) == ("", "")


def test_no_more_changes_are_tried_in_a_run_than_the_repository_variable_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The best supported first: the rest wait for the next run, as a point the step never reached does."""
    from scripts.agent_fix.state import save
    reflection = Reflection(since="", collected_at="", points=(
        _point("third", evidence=(_C,)), _point("first", evidence=(_A, _B, _C)), _point("second"),
    ))
    monkeypatch.setattr(fix, "attempt", lambda point, _collection, *, base, **_kwargs: Attempt(
        point.workflow, point.key, base, patch=f"diff-{point.key}"))

    fixes = fix.make_fixes(_COLLECTION, reflection, repo="valkey-io/valkey-ci-agent", base="a" * 40, limit=2)

    assert [one.key for one in fixes.attempts] == ["first", "second"]
    # The run is given the one number for everything the bot starts on its own: five when the variable is unset.
    given: list[int] = []
    save(tmp_path / "collection.json", _COLLECTION)
    save(tmp_path / "reflection.json", reflection)
    monkeypatch.setattr(fix, "agent_commit", lambda: "a" * 40)
    monkeypatch.setattr(fix, "make_fixes", lambda *_args, **kwargs: given.append(kwargs["limit"]) or fix.Fixes())
    monkeypatch.setenv("GITHUB_REPOSITORY", "valkey-io/valkey-ci-agent")
    arguments = ["--collection", str(tmp_path / "collection.json"), "--reflection",
                 str(tmp_path / "reflection.json"), "--out", str(tmp_path / "fixes.json")]
    monkeypatch.delenv("AGENT_FIX_MAX_PER_DAY", raising=False)
    fix.main(arguments)
    monkeypatch.setenv("AGENT_FIX_MAX_PER_DAY", "2")
    fix.main(arguments)
    assert given == [5, 2]


def test_a_reflection_that_saved_nothing_leaves_no_change_to_make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.agent_fix.state import load, save
    save(tmp_path / "collection.json", _COLLECTION)
    monkeypatch.setattr(fix, "make_fixes", lambda *_args, **_kwargs: pytest.fail("there is nothing to make"))

    assert fix.main(["--collection", str(tmp_path / "collection.json"), "--reflection",
                     str(tmp_path / "reflection.json"), "--out", str(tmp_path / "fixes.json")]) == 0
    assert load(tmp_path / "fixes.json", fix.Fixes) == fix.Fixes()


@pytest.mark.skipif(not os.environ.get("AGENT_FIX_TEST_USER") or sys.platform != "linux",
                    reason="AGENT_FIX_TEST_USER names no account this test can switch to")
def test_the_checks_run_as_the_isolated_account_off_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """ruff, mypy and pytest are found as the account sees them: through sudo, whose PATH may be its own."""
    monkeypatch.setenv("AGENT_FIX_USER", os.environ["AGENT_FIX_TEST_USER"])
    work = Path(tempfile.mkdtemp(prefix="learning-fix-test-", dir="/tmp"))
    work.chmod(0o755)
    repo = work / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for path, text in {"scripts/__init__.py": "", "scripts/thing.py": _THING, "tests/__init__.py": "",
                       "tests/test_thing.py": _TEST}.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    try:
        run = engine.run_test_command(str(repo), fix._checks(("tests/test_thing.py",)), 600, offline=True)
    finally:
        subprocess.run([*isolation._root(), "rm", "-rf", str(work)], check=False)

    assert run.passed, run.output
