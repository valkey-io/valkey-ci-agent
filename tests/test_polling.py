from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from scripts.common.polling import (
    PollLoopError,
    add_poll_loop_args,
    env_int,
    env_seconds,
    format_poll_results,
    lined_up,
    nonnegative_int,
    run_poll_loop,
    run_poll_loop_from_args,
)


def test_nonnegative_int_for_argparse():
    assert nonnegative_int("0") == 0
    assert nonnegative_int("3") == 3
    with pytest.raises(argparse.ArgumentTypeError):
        nonnegative_int("-1")
    with pytest.raises(argparse.ArgumentTypeError):
        nonnegative_int("bad")


def test_env_int_defaults_and_bounds():
    env = {
        "EMPTY": "",
        "BAD": "garbage",
        "LOW": "-5",
        "HIGH": "999",
        "OK": "30",
    }
    assert env_int("MISSING", 7, environ=env) == 7
    assert env_int("EMPTY", 7, environ=env) == 7
    assert env_int("BAD", 7, environ=env) == 7
    assert env_int("LOW", 7, minimum=1, environ=env) == 1
    assert env_int("HIGH", 7, maximum=60, environ=env) == 60
    assert env_int("OK", 7, environ=env) == 30


def test_env_seconds_uses_same_bounds():
    assert env_seconds("INTERVAL", 5, minimum=1, maximum=10, environ={"INTERVAL": "30"}) == 10


def test_run_poll_loop_single_when_not_configured():
    calls = []

    def poll():
        calls.append("poll")
        return len(calls)

    assert run_poll_loop(poll) == [1]
    assert calls == ["poll"]


def test_run_poll_loop_single_propagates_exception_when_not_configured():
    def poll():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_poll_loop(poll)


def test_add_poll_loop_args_and_run_from_args():
    parser = argparse.ArgumentParser()
    add_poll_loop_args(parser)
    args = parser.parse_args(["--poll-interval-seconds", "5", "--poll-duration-seconds", "10"])
    assert args.poll_interval_seconds == 5
    assert args.poll_duration_seconds == 10

    calls = []

    def poll():
        calls.append("poll")
        return len(calls)

    assert run_poll_loop_from_args(
        poll,
        args,
        clock=lambda: 0,
        sleep=lambda _seconds: None,
    ) == [1, 2, 3]


def test_run_poll_loop_runs_on_interval_until_deadline():
    now = 0.0
    starts = []
    sleeps = []

    def clock():
        return now

    def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    def poll():
        starts.append(now)
        return int(now)

    result = run_poll_loop(
        poll, interval_seconds=10, duration_seconds=25,
        clock=clock, sleep=sleep,
    )
    assert result == [0, 10, 20]
    assert starts == [0, 10, 20]
    assert sleeps == [10, 10]


def test_run_poll_loop_continues_after_iteration_exception():
    now = 0.0
    attempts = []
    sleeps = []

    def clock():
        return now

    def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    def poll():
        attempts.append(now)
        if len(attempts) == 1:
            raise RuntimeError("transient")
        return int(now)

    with pytest.raises(PollLoopError) as raised:
        run_poll_loop(
            poll, interval_seconds=10, duration_seconds=25,
            clock=clock, sleep=sleep,
        )
    assert str(raised.value.last_error) == "transient"
    assert raised.value.results == [10, 20]
    assert attempts == [0, 10, 20]
    assert sleeps == [10, 10]


def test_run_poll_loop_reraises_when_every_iteration_fails():
    now = 0.0
    attempts = []

    def clock():
        return now

    def sleep(seconds):
        nonlocal now
        now += seconds

    def poll():
        attempts.append(now)
        raise RuntimeError(f"boom at {now:g}")

    with pytest.raises(PollLoopError) as raised:
        run_poll_loop(
            poll, interval_seconds=10, duration_seconds=25,
            clock=clock, sleep=sleep,
        )
    assert str(raised.value.last_error) == "boom at 20"
    assert raised.value.results == []
    assert attempts == [0, 10, 20]


def test_run_poll_loop_skips_missed_intervals_instead_of_bursting():
    now = 0.0
    starts = []

    def clock():
        return now

    def sleep(seconds):
        nonlocal now
        now += seconds

    def poll():
        nonlocal now
        starts.append(now)
        now += 13
        return int(now)

    run_poll_loop(
        poll, interval_seconds=10, duration_seconds=25,
        clock=clock, sleep=sleep,
    )
    assert starts == [0, 20]


def test_format_poll_results_preserves_one_shot_shape():
    assert format_poll_results([{"action": "swept"}]) == {"action": "swept"}
    assert format_poll_results([{"n": 1}, {"n": 2}]) == {"runs": [{"n": 1}, {"n": 2}]}


def test_env_int_warns_when_value_is_invalid_or_clamped(caplog):
    assert env_int("KNOB", 5, environ={"KNOB": "abc"}) == 5
    assert env_int("KNOB", 5, minimum=1, maximum=10, environ={"KNOB": "99"}) == 10
    messages = [r.getMessage() for r in caplog.records]
    assert any("KNOB='abc' is not an integer; using default 5" in m for m in messages)
    assert any("KNOB=99 is outside [1, 10]; using 10" in m for m in messages)


def test_run_poll_loop_logs_iteration_completion_and_totals(caplog):
    import logging

    now = 0.0

    def clock():
        return now

    def sleep(seconds):
        nonlocal now
        now += seconds

    calls = []

    def poll():
        calls.append(now)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return 1

    log = logging.getLogger("test.poll")
    with caplog.at_level(logging.INFO, logger="test.poll"), pytest.raises(PollLoopError):
        run_poll_loop(poll, interval_seconds=10, duration_seconds=25,
                      clock=clock, sleep=sleep, logger=log)
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Poll pass 1 finished in") for m in messages)
    assert any("3 pass(es), 1 failed" in m for m in messages)


def test_run_poll_loop_stops_early_when_until_is_met():
    # A watcher whose subject goes away (the PR merged) must not keep polling
    # until the deadline.
    times = iter([0.0, 0.0, 10.0, 10.0, 20.0, 20.0, 30.0, 30.0, 40.0, 40.0, 50.0, 50.0])
    produced = iter([1, 2, 3, 4])
    slept: list[float] = []
    results = run_poll_loop(
        lambda: next(produced),
        interval_seconds=10,
        duration_seconds=1000,
        clock=lambda: next(times),
        sleep=slept.append,
        until=lambda result: result == 2,
    )
    assert results == [1, 2]


def test_a_successor_is_redundant_only_while_one_already_waits() -> None:
    running, waiting = SimpleNamespace(status="in_progress"), SimpleNamespace(status="queued")

    # A run queueing its own successor: it is itself running, and that does not count.
    assert lined_up([running], successor=True) is None
    assert lined_up([waiting, running], successor=True) is waiting
    # Anyone else starts one only when none is running or waiting.
    assert lined_up([running], successor=False) is running
    assert lined_up([], successor=False) is None
