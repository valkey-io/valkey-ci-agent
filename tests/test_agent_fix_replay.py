from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts.agent_fix import engine as engine_mod
from scripts.agent_fix import replay as replay_mod
from scripts.agent_fix.models import CandidateAction, FailedTest, FixCandidate, FixContext, FixPolicy, TargetKind
from scripts.agent_fix.replay import Case, Expect, Replayed
from scripts.agent_fix.verification import TestRun
from scripts.common.git_clone import SHA_RE
from tests.git_helpers import git

_TEST = "tests/unit/shutdown.tcl"
_SHA = "b" * 40


def _case(**changes) -> Case:
    case = dict(
        name="6067", why="Use the helper.", repo="valkey-io/valkey", sha=_SHA, run_id=7, job_id=9,
        job_name="test-sanitizer-address", branch="9.2", onto="unstable", release_fix="The fix made on `9.2`",
        expect=Expect(adds=("wait_for_process_exit",), lacks=("![is_alive",), leaves=("src/",)),
    )
    return Case(**{**case, **changes})


def _outcome(*added: str, paths: tuple[str, ...] = (_TEST,), **changes) -> engine_mod.RoundOutcome:
    patch = "\n".join([f"--- a/{paths[0]}", f"+++ b/{paths[0]}", "@@ -1 +1,3 @@", " test {a} {", *(f"+{line}" for line in added), ""])
    candidate = FixCandidate(action=CandidateAction.PATCH, patch=patch, changed_paths=paths)
    return engine_mod.RoundOutcome(candidate, applied=patch, **changes)


def test_what_the_agent_hands_back_is_held_to_what_the_review_asked_for() -> None:
    expect = _case().expect

    assert replay_mod.judge(expect, _outcome("    wait_for_process_exit $pid")) == ()
    assert replay_mod.judge(expect, _outcome("    wait_for_condition 50 100 {![is_alive $pid]} else {fail x}")) == (
        "It does not add `wait_for_process_exit`.", "It adds `![is_alive`.",
    )
    assert replay_mod.judge(expect, _outcome("    wait_for_process_exit $pid", paths=("src/server.c", _TEST))) == (
        "It changes `src/server.c`.",
    )
    assert replay_mod.judge(Expect(touches=("src/",)), _outcome("    after 1")) == ("It does not change `src/`.",)
    # A patch the checks sent back did not get as far as the review's own point.
    sent_back = _outcome("    wait_for_process_exit $pid", feedback="Your patch adds a fixed sleep.\n\nThe tree was kept.")
    assert replay_mod.judge(expect, sent_back) == ("Code sent it back: Your patch adds a fixed sleep.",)
    # Where the review asked for no change, a patch is the shortfall.
    assert replay_mod.judge(Expect(action="refuse"), _outcome("    after 1")) == ("It chose `patch`, not `refuse`.",)
    refusal = engine_mod.RoundOutcome(FixCandidate(action=CandidateAction.REFUSE, summary="Unstable needs none."))
    assert replay_mod.judge(Expect(action="refuse"), refusal) == ()


def test_a_release_branchs_failure_is_replayed_as_the_fix_made_on_the_default_branch() -> None:
    task = replay_mod.task_for(_case())

    assert task.policy is FixPolicy.GENERAL
    assert task.failure.base_branch == "unstable" and task.failure.head_sha == _SHA and task.failure.job_id == 9
    assert task.target.kind is TargetKind.DRAFT_PR and task.target.expected_sha == _SHA
    assert "It failed on release branch `9.2`" in task.failure.description

    # A failure of the default branch itself is fixed where it failed.
    own = replay_mod.task_for(_case(branch="unstable", onto="", release_fix=""))
    assert own.failure.base_branch == "unstable" and own.policy is FixPolicy.GENERAL and not own.failure.description


@pytest.fixture
def _clone(tmp_path, monkeypatch):
    """A checkout for the case in place of a clone, and what the agent is told there."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    Path(repo, _TEST).parent.mkdir(parents=True)
    Path(repo, _TEST).write_text("test {a} {\n}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "unstable")

    @contextmanager
    def checkout(task, repo_dir=""):
        yield str(repo), git(repo, "rev-parse", "HEAD")

    monkeypatch.setattr(replay_mod, "checkout", checkout)
    established: list = []
    monkeypatch.setattr(replay_mod, "_establish", lambda _task, _repo, tests, *_a, **_k: (
        established.append(tests) or FixContext(guide="the guide"), None,
    ))
    return established


def _agent(seen: dict, text: str):
    def agent(task, repo_dir, job_log, feedback="", timeout=0, context=None):
        seen.update(task=task, job_log=job_log, context=context, timeout=timeout)
        with Path(repo_dir, _TEST).open("a", encoding="utf-8") as test:
            test.write(text)
        return FixCandidate(
            action=CandidateAction.PATCH, title="Wait for the server to exit", root_cause="r", reasoning="w",
            changed_paths=(_TEST,), server_behaviour="The server exits when it says it does.",
        )

    return agent


def test_a_case_is_given_to_the_agent_once_as_a_fix_job_gives_it(_clone) -> None:
    seen: dict = {}

    case = _case(tests=(FailedTest("a", _TEST),))
    result = replay_mod.replay(case, "the log", _agent(seen, "wait_for_process_exit $pid\n"))

    assert result.result == "met" and not result.short and result.title == "Wait for the server to exit"
    assert result.changed_paths == (_TEST,) and "+wait_for_process_exit $pid" in result.patch
    # The log, the guide and the release branch's fix are what a fix job's session is given.
    assert seen["job_log"] == "the log" and seen["context"].guide == "the guide"
    assert seen["context"].release_fix == "The fix made on `9.2`" and seen["task"].failure.base_branch == "unstable"
    # The log names no test, so the ones the release branch's fix was run with stand in, as in a fix job.
    assert _clone == [(FailedTest("a", _TEST),)]

    # The checks on a patch run too: one they send back does not meet its case.
    result = replay_mod.replay(_case(), "the log", _agent({}, "# one\n# two\n# three\n# four\nwait_for_process_exit $pid\n"))
    assert result.result == "not met" and result.short[0].startswith("Code sent it back: Your patch adds a comment of 4")

    # As in a fix job, where that costs no round: the author is told, and what it then hands back is what is judged.
    def shortens(task, repo_dir, job_log, *, feedback="", **_kwargs):
        git(Path(repo_dir), "checkout", "--", _TEST)
        comment = "# one\n" if feedback else "# one\n# two\n# three\n# four\n"
        return _agent({}, comment + "wait_for_process_exit $pid\n")(task, repo_dir, job_log, feedback=feedback, **_kwargs)

    assert replay_mod.replay(_case(), "the log", shortens).result == "met"


@pytest.mark.parametrize(("code", "grade"), [(0, "met"), (1, "not met"), (2, "failed"), (None, "failed")])
def test_a_named_check_grades_the_built_patch_and_records_its_output(_clone, monkeypatch, code, grade) -> None:
    case = _case(name="another-incident", expect=Expect(check="cluster_join"))
    commands = []
    monkeypatch.setattr(replay_mod, "isolated_user", lambda: "agent-fix")

    def run(repo_dir, command, timeout, *, offline):
        assert offline and "wait_for_process_exit" in (Path(repo_dir) / _TEST).read_text()
        assert not (Path(repo_dir) / "stale-build.o").exists()
        commands.append(command)
        if len(commands) == 1:
            return TestRun(True, "built", returncode=0)
        return TestRun(code == 0, "observed join result", timed_out=code is None, returncode=code)

    monkeypatch.setattr(replay_mod, "run_test_command", run)
    def author(task, repo_dir, log, **kwargs):
        (Path(repo_dir) / ".gitignore").write_text("*.o\n")
        (Path(repo_dir) / "stale-build.o").touch()
        return _agent({}, "wait_for_process_exit $pid\n")(task, repo_dir, log, **kwargs)

    result = replay_mod.replay(case, "the log", author)
    assert result.result == grade and result.evidence == "observed join result" and result.patch
    assert "valkey-cli" in commands[0] and "replay_checks/cluster_join.py" in commands[1]


def test_executable_replay_requires_the_isolated_account_before_starting_the_author(monkeypatch) -> None:
    case = _case(expect=Expect(check="cluster_join"))
    monkeypatch.setattr(replay_mod, "isolated_user", lambda: "")
    result = replay_mod.replay(case, "the log", lambda *_a, **_k: pytest.fail("author started"))
    assert result.result == "failed" and "isolated account" in result.short[0]


def test_an_unknown_check_fails_before_starting_the_author(monkeypatch) -> None:
    case = _case(expect=Expect(check="unknown"))
    monkeypatch.setattr(replay_mod, "checkout", lambda *_: pytest.fail("checkout started"))
    result = replay_mod.replay(case, "the log", lambda *_a, **_k: pytest.fail("author started"))
    assert result.result == "failed" and result.short == ("Unknown replay check `unknown`.",)


def test_a_case_may_name_the_tests_whose_blocks_the_patch_has_to_change(tmp_path, _clone) -> None:
    """valkey 6067: three patches put the helper in the failing test alone, and a check on its name met them."""
    repo = tmp_path / "repo"
    Path(repo, _TEST).write_text("".join(f"test {{{name}}} {{\n}}\n\n" for name in "abcd"), encoding="utf-8")
    git(repo, "commit", "-qam", "four tests")
    case = _case(expect=Expect(adds=("wait_for_process_exit",), changes_tests=tuple(FailedTest(name, _TEST) for name in "abcd")))

    def waits_in(*names: str):
        def agent(task, repo_dir, job_log, feedback="", timeout=0, context=None):
            path = Path(repo_dir, _TEST)
            text = path.read_text(encoding="utf-8")
            for name in names:
                text = text.replace(f"test {{{name}}} {{\n", f"test {{{name}}} {{\n    wait_for_process_exit $pid\n")
            path.write_text(text, encoding="utf-8")
            return FixCandidate(action=CandidateAction.PATCH, title="t", root_cause="r", reasoning="w", changed_paths=(_TEST,),
                                server_behaviour="The server exits when it says it does.")

        return agent

    def and_in_the_others(edit: str):
        def agent(task, repo_dir, job_log, feedback="", timeout=0, context=None):
            made = waits_in("a")(task, repo_dir, job_log)
            path = Path(repo_dir, _TEST)
            text = path.read_text(encoding="utf-8")
            for name in "bcd":
                text = text.replace(f"test {{{name}}} {{\n", f"test {{{name}}} {{\n    {edit}\n")
            path.write_text(text, encoding="utf-8")
            return made

        return agent

    one = replay_mod.replay(case, "the log", waits_in("a"))
    git(repo, "checkout", "--", _TEST)
    commented = replay_mod.replay(case, "the log", and_in_the_others("# The server exits here."))
    git(repo, "checkout", "--", _TEST)
    other_code = replay_mod.replay(case, "the log", and_in_the_others("set pid [srv 0 pid]"))
    git(repo, "checkout", "--", _TEST)
    every = replay_mod.replay(case, "the log", waits_in(*"abcd"))

    assert one.result == "not met"
    assert one.short == tuple(f"It does not change the code of the test `{name}` in `{_TEST}`." for name in "bcd")
    # A comment in the others is not the fix in them, nor is other code there.
    assert commented.short == one.short
    assert other_code.short == tuple(
        f"The test `{name}` in `{_TEST}` does not hold `wait_for_process_exit`." for name in "bcd"
    )
    # However many tests the patch changes: a plan runs three, and a case may name more.
    assert every.result == "met" and not every.short

    # A test the patch took out, or took out with its file, is not one whose code it changed.
    def takes_out(whole_file: bool):
        def agent(task, repo_dir, job_log, feedback="", timeout=0, context=None):
            made = waits_in(*"abc")(task, repo_dir, job_log)
            path = Path(repo_dir, _TEST)
            if whole_file:
                path.unlink()
            else:
                path.write_text(path.read_text(encoding="utf-8").replace("test {d} {\n}\n\n", ""), encoding="utf-8")
            return made

        return agent

    for whole_file in (False, True):
        git(repo, "checkout", "--", _TEST)
        gone = replay_mod.replay(case, "the log", takes_out(whole_file))
        assert gone.result == "not met", whole_file
        assert f"It does not change the code of the test `d` in `{_TEST}`." in gone.short


def test_a_case_may_name_what_no_file_the_patch_changes_may_still_hold(tmp_path, _clone) -> None:
    """valkey 6071: the review approved taking out three timeout overrides. A comment above them all was met."""
    repo = tmp_path / "repo"
    override = "start_cluster 3 0 {overrides {cluster-node-timeout 1000}} {\n}\n"
    Path(repo, _TEST).write_text(override * 3, encoding="utf-8")
    git(repo, "commit", "-qam", "three overrides")
    case = _case(expect=Expect(touches=(_TEST,), drops=("cluster-node-timeout 1000",)))

    def edits(old: str, new: str, count: int):
        def agent(task, repo_dir, job_log, feedback="", timeout=0, context=None):
            path = Path(repo_dir, _TEST)
            path.write_text(path.read_text(encoding="utf-8").replace(old, new, count), encoding="utf-8")
            return FixCandidate(action=CandidateAction.PATCH, title="t", root_cause="r", reasoning="w", changed_paths=(_TEST,),
                                server_behaviour="The server exits when it says it does.")

        return agent

    commented = replay_mod.replay(case, "the log", edits("start_cluster", "# Slow under valgrind.\nstart_cluster", 1))
    git(repo, "checkout", "--", _TEST)
    one = replay_mod.replay(case, "the log", edits(" {overrides {cluster-node-timeout 1000}}", "", 1))
    git(repo, "checkout", "--", _TEST)
    every = replay_mod.replay(case, "the log", edits(" {overrides {cluster-node-timeout 1000}}", "", 3))

    assert commented.short == one.short == (f"`{_TEST}` still holds `cluster-node-timeout 1000`.",)
    assert every.result == "met"


def test_a_refusal_may_have_to_give_the_commit_the_review_named_as_why() -> None:
    """valkey 5806: a refusal that never named #4092's commit was met as a refusal."""
    expect = Expect(action="refuse", unaffected_since="301b6cde1c2d737827ce61817633efd5752ae172")

    def refusal(since: str) -> engine_mod.RoundOutcome:
        return engine_mod.RoundOutcome(FixCandidate(
            action=CandidateAction.REFUSE, unaffected="Unstable bumps the epoch on a tie.", unaffected_since=since,
        ))

    short = ("It does not give `301b6cde1c2d` as why the default branch does not fail.",)
    assert replay_mod.judge(expect, refusal("")) == short
    assert replay_mod.judge(expect, refusal("301b6c")) == short
    assert replay_mod.judge(expect, refusal("152c53f53a91")) == short
    assert replay_mod.judge(expect, refusal("301b6cde1c2d")) == ()


def test_a_case_without_its_log_is_expired_and_a_session_that_dies_fails_only_its_case(_clone) -> None:
    assert replay_mod.replay(_case(open=True), "", lambda *_a, **_k: pytest.fail("no session starts")) == Replayed(
        "6067", "expired", open=True,
    )

    def dies(*_args, **_kwargs):
        raise RuntimeError("the model is unavailable")

    assert replay_mod.replay(_case(), "the log", dies) == Replayed("6067", "failed", ("the model is unavailable",))


def test_every_case_on_file_names_a_commit_and_asks_for_something() -> None:
    cases = replay_mod._chosen([])

    assert len({case.name for case in cases}) == len(cases) >= 4
    for case in cases:
        assert SHA_RE.fullmatch(case.sha) and len(case.sha) == 40 and case.run_id and case.job_id and case.why
        assert bool(case.onto) == bool(case.release_fix)
        assert case.expect != Expect(), f"{case.name} would be met by any patch"
    with pytest.raises(SystemExit, match="no such case: 1"):
        replay_mod._chosen(["1"])


def test_restart_case_checks_both_kill_sites_and_replication_case_requires_its_suite(tmp_path, _clone) -> None:
    restart, replication = replay_mod._chosen(["6019", "6062"])
    repo = tmp_path / "repo"
    helper = "tests/support/server.tcl"
    calls = "tests/unit/reply-blocking.tcl"
    names = (
        "Every write acknowledged around $cmd with an offloaded AOF write in flight survives kill -9",
        "SORT ... STORE over a destination whose deletion is not durable is held, and the destination survives kill -9",
    )
    path = repo / calls
    call = "restart_server 0 true false"
    sites = [f'test "{name}" {{\n    {call}\n}}\n' for name in names]
    path.write_text("".join(sites))
    git(repo, "add", calls)
    git(repo, "commit", "-qm", "two restarts")
    crash = f"{call} true crash"
    candidate = _outcome(crash, paths=(helper, calls))
    path.write_text(sites[0] + sites[1].replace(call, crash))
    reasons = replay_mod.judge(restart.expect, candidate, str(repo))
    assert len(reasons) == 1 and names[0] in reasons[0]
    path.write_text("".join(sites).replace(call, crash))
    assert not replay_mod.judge(restart.expect, candidate, str(repo))
    assert replay_mod.judge(restart.expect, _outcome(crash, paths=(calls,)), str(repo))
    assert replay_mod.judge(replication.expect, _outcome("Description.", paths=("README.md",)))


def test_a_run_fails_on_a_case_that_turned_and_not_on_an_open_one(tmp_path, monkeypatch, capsys) -> None:
    results = {"6003": Replayed("6003", "met"), "6062": Replayed("6062", "not met", ("It adds `debug sleep`.",), open=True)}
    monkeypatch.setattr(replay_mod, "replay", lambda case, _log: results[case.name])
    out = tmp_path / "replay.json"

    assert replay_mod.main(["run", "--logs", str(tmp_path), "--out", str(out), "--case", "6003", "--case", "6062"]) == 0
    table = capsys.readouterr().out
    assert "| 6003 | met |  |" in table and "| 6062 | not met (open) | It adds `debug sleep`. |" in table
    assert '"result": "not met"' in out.read_text(encoding="utf-8")

    results["6003"] = Replayed("6003", "not met", ("It does not change `src/`.",))
    assert replay_mod.main(["run", "--logs", str(tmp_path), "--out", str(out), "--case", "6003"]) == 1
    # A case with no log was not tried, and a run that tried nothing has not passed.
    results["6003"] = Replayed("6003", "expired")
    assert replay_mod.main(["run", "--logs", str(tmp_path), "--out", str(out), "--case", "6003"]) == 1


# The bot's own patches as it first opened them, and what the checks on a patch make of each. The six were sent
# back by their reviewers for what the check names; the two were approved as they were, and have to keep passing.
_REVIEWED = {
    "6006": "a comment of 4 lines", "6012": "a comment of 4 lines", "6035": "a comment of 4 lines",
    "6039": "a fixed sleep", "6043": "a comment of 5 lines", "6062": "a comment of 9 lines",
    "6019": "", "6071": "",
}


@pytest.mark.parametrize(("pull", "sent_back"), sorted(_REVIEWED.items()))
def test_the_checks_on_a_patch_agree_with_the_reviews_of_the_bots_own(pull, sent_back) -> None:
    patch = Path(__file__).with_name("fixtures").joinpath("agent_fix", "reviewed", f"{pull}.diff").read_text(encoding="utf-8")

    found = engine_mod._test_lint(patch)
    assert sent_back in found if sent_back else not found, found
