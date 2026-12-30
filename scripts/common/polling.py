"""Shared helpers for pollers that can run once or on an in-run cadence."""

from __future__ import annotations

import argparse
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeVar

T = TypeVar("T")

# GitHub App installation tokens are short-lived. Sustained polling is capped
# below an hour so a job does not keep sleeping past token expiry.
MAX_POLL_SECONDS = 55 * 60

_logger = logging.getLogger(__name__)


class PollLoopError(RuntimeError):
    """Raised after a sustained poll loop had one or more failed iterations."""

    def __init__(self, *, results: list[Any], last_error: BaseException) -> None:
        super().__init__(f"one or more poll iterations failed; last error: {last_error}")
        self.results = results
        self.last_error = last_error


def nonnegative_int(value: str) -> int:
    """Argparse type for integer knobs where 0 is a meaningful value."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer >= 0") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def env_int(
    name: str,
    default: int,
    *,
    minimum: int = 0,
    maximum: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Parse an environment variable as a bounded integer.

    Invalid or empty values fall back to ``default``. This keeps scheduled
    workflows from failing open because of a typo in an optional tuning knob.
    """
    source = os.environ if environ is None else environ
    raw = source.get(name, "").strip()
    if not raw:
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            _logger.warning("%s=%r is not an integer; using default %d", name, raw, default)
            value = default
    requested = value
    value = max(minimum, value)
    if maximum is not None:
        value = min(value, maximum)
    if value != requested:
        _logger.warning(
            "%s=%d is outside [%d, %s]; using %d",
            name, requested, minimum, "inf" if maximum is None else maximum, value,
        )
    return value


def env_seconds(
    name: str,
    default: int,
    *,
    minimum: int = 0,
    maximum: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Parse an environment variable as bounded seconds."""
    return env_int(
        name,
        default,
        minimum=minimum,
        maximum=maximum,
        environ=environ,
    )


# A workflow run's statuses while it has not finished: waiting for a runner or
# its concurrency group, or running.
WAITING = frozenset({"queued", "pending", "waiting", "requested"})
LIVE = WAITING | {"in_progress"}


def lined_up(live: Iterable[Any], *, successor: bool) -> Any | None:
    """The run among a workflow's ``live`` ones that makes starting another redundant, or None.

    A run that polls for most of an hour queues the next one as it starts
    (``successor=True``). That run waits on the workflow's concurrency group
    and takes over the moment this one ends, so the hour boundary has no gap
    and GitHub's scheduler is never on the critical path. Only a run already
    waiting makes it redundant. Anyone else (``successor=False``) starts one
    only when none is running or waiting.
    """
    return next(
        (run for run in live if not successor or str(getattr(run, "status", "") or "") in WAITING), None,
    )


def run_poll_loop(
    poll_once: Callable[[], T],
    *,
    interval_seconds: int = 0,
    duration_seconds: int = 0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
    until: Callable[[T], bool] | None = None,
) -> list[T]:
    """Run ``poll_once`` once, or repeatedly on a fixed in-process cadence.

    ``interval_seconds <= 0`` or ``duration_seconds <= 0`` preserves one-shot
    behavior. In loop mode, the first poll starts immediately and later polls
    target ``start + N * interval`` until the deadline. If a poll takes longer
    than an interval, missed starts are skipped instead of burst-catching up.
    ``until`` ends the loop early once a pass's result satisfies it, for a
    poller whose subject can go away (a PR that merged) before the deadline.
    """
    if interval_seconds <= 0 or duration_seconds <= 0:
        return [poll_once()]

    start = clock()
    # Elapsed time for logs only; the injected clock drives the schedule.
    loop_started = time.monotonic()
    deadline = start + duration_seconds
    next_start = start
    results: list[T] = []
    iteration = 0
    failures = 0
    last_error: BaseException | None = None

    while True:
        now = clock()
        if results and now > deadline:
            break
        if now < next_start:
            sleep(next_start - now)
            now = clock()
            if results and now > deadline:
                break

        iteration += 1
        if logger is not None:
            logger.info("Poll pass %d started", iteration)
        iteration_started = time.monotonic()
        try:
            results.append(poll_once())
            if logger is not None:
                logger.info(
                    "Poll pass %d finished in %.0fs", iteration, time.monotonic() - iteration_started,
                )
            if until is not None and until(results[-1]):
                if logger is not None:
                    logger.info("Poll pass %d reached the stop condition; polling ends", iteration)
                break
        except Exception as exc:  # noqa: BLE001 - keep sustained polling alive
            failures += 1
            last_error = exc
            if logger is not None:
                logger.exception("Poll pass %d failed; continuing with the next pass", iteration)

        next_start += interval_seconds
        if next_start > deadline:
            break

        now = clock()
        if now > next_start:
            missed = int((now - next_start) // interval_seconds) + 1
            next_start += missed * interval_seconds
            if logger is not None:
                logger.warning("Poll pass ran past its slot; skipping %d interval(s)", missed)
            if next_start > deadline:
                break

    if logger is not None:
        logger.info(
            "Polling finished after %.0fs: %d pass(es), %d failed",
            time.monotonic() - loop_started, iteration, failures,
        )
    if last_error is not None:
        raise PollLoopError(results=results, last_error=last_error) from last_error
    return results


def add_poll_loop_args(parser: argparse.ArgumentParser) -> None:
    """Add standard sustained-poll options to a poller CLI."""
    parser.add_argument(
        "--poll-interval-seconds",
        type=nonnegative_int,
        default=0,
        help="Run repeatedly at this interval (0 = one-shot)",
    )
    parser.add_argument(
        "--poll-duration-seconds",
        type=nonnegative_int,
        default=0,
        help="Maximum sustained polling duration (0 = one-shot)",
    )


def run_poll_loop_from_args(
    poll_once: Callable[[], T],
    args: argparse.Namespace,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
) -> list[T]:
    """Run a poll loop using CLI args added by ``add_poll_loop_args``."""
    return run_poll_loop(
        poll_once,
        interval_seconds=args.poll_interval_seconds,
        duration_seconds=args.poll_duration_seconds,
        clock=clock,
        sleep=sleep,
        logger=logger,
    )


def format_poll_results(results: list[Any]) -> Any:
    """Preserve old one-shot JSON while wrapping sustained runs."""
    return results[0] if len(results) == 1 else {"runs": results}
