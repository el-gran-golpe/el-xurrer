"""
The long-running `jobs serve` loop, the lock that keeps it from publishing
at the same time as a manual `jobs run` on the same jobs DB, and the
watchdog that restarts a tick that stopped making progress.
"""

import asyncio
import faulthandler
import fcntl
import os
import signal
import sys
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Awaitable, Callable, Iterator, Protocol

from loguru import logger

from ai_content_pipeline.jobs.queue import StopFlag


def lock_path(db_path: Path) -> Path:
    return Path(db_path).parent / "serve.lock"


@contextmanager
def tick_lock(db_path: Path) -> Iterator[bool]:
    """
    Tries to take the exclusive lock of the jobs DB at `db_path` and yields
    whether it got it, without waiting. `jobs serve` holds it during each
    tick, and `jobs run`/`jobs seed-publications` for their whole run, so
    two processes never publish the same day at once: the per-day record is
    written after the platform call, so both could see a day as unpublished.

    It is an `flock` on a file next to the DB. The kernel keeps the lock,
    not the file, and releases it when the holder closes the file or dies,
    so a crash never leaves a stale lock. Every container that mounts the
    same directory on the same machine sees it; other machines do not, but
    each machine has its own jobs DB.

    Temporary: it goes away together with the manual commands that publish
    (`jobs run`), once `jobs serve` is the only publisher.
    """
    with _try_flock(lock_path(db_path)) as acquired:
        yield acquired


@contextmanager
def notice_sender_lock(db_path: Path) -> Iterator[bool]:
    """
    Same kind of lock as `tick_lock`, held by the Telegram bot of a `jobs
    serve` for its whole life: two processes on the same jobs DB would both
    read the same unsent notices and send them twice. Separate from the tick
    lock, so a manual `jobs run` still runs while the service's bot sends.
    """
    with _try_flock(Path(db_path).parent / "notices.lock") as acquired:
        yield acquired


@contextmanager
def _try_flock(path: Path) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class StopSignal:
    """
    The stop request of `jobs serve` (SIGTERM, or Ctrl+C). `is_set()` turns
    true as soon as the signal arrives, even while a job keeps the event loop
    busy with blocking work (story and plan jobs make synchronous LLM
    calls). A callback registered with `loop.add_signal_handler` would only
    run once the loop is free, and `Queue` workers take the next queued job
    without handing the loop back, so every queued job would start before
    the stop is seen. `wait()` wakes whoever waits between ticks.

    Create it inside the running event loop.
    """

    def __init__(self) -> None:
        self._requested = threading.Event()
        self._event = asyncio.Event()
        self._loop = asyncio.get_running_loop()

    def set(self) -> None:
        self._requested.set()
        # Safe from a signal handler: it only queues the callback and wakes
        # the loop up if it is waiting.
        self._loop.call_soon_threadsafe(self._event.set)

    def is_set(self) -> bool:
        return self._requested.is_set()

    async def wait(self) -> None:
        await self._event.wait()

    @contextmanager
    def on_signals(self, *signals: signal.Signals) -> Iterator["StopSignal"]:
        """Sets this on any of `signals` while the block runs, then puts the
        previous handlers back."""
        previous = {sig: signal.signal(sig, self._on_signal) for sig in signals}
        try:
            yield self
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _on_signal(self, signum: int, frame: Any) -> None:
        self.set()


class Stop(StopFlag, Protocol):
    async def wait(self) -> Any: ...


async def serve_loop(
    tick: Callable[[], Awaitable[None]],
    interval: timedelta,
    stop: Stop,
    max_ticks: int | None = None,
) -> None:
    """
    Runs `tick` every `interval` until `stop` is set (or `max_ticks` ticks
    have run, for tests). A tick that raises is logged and the loop goes on:
    one bad tick never stops the service. `stop` ends the loop between
    ticks; the tick itself also receives it and stops between jobs, never in
    the middle of one (possibly publishing).
    """
    ticks = 0
    while not stop.is_set():
        try:
            await tick()
        except Exception:
            logger.exception("jobs serve tick failed; trying again next tick")
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval.total_seconds())
        except asyncio.TimeoutError:
            pass


def _flush_logs() -> None:
    # os._exit skips interpreter shutdown, which is what normally flushes
    # and closes the log sinks (the files under logs/).
    logger.complete()
    logger.remove()


def exit_for_restart(idle: timedelta) -> None:
    """
    Ends the whole process at once, from the watchdog thread: a call that
    never returns cannot be cancelled from Python, so this is the only way
    out. The container restart policy starts a fresh `jobs serve`, and every
    job resumes from its state in the jobs DB (a day caught between the
    platform call and its record is published again: at least once).
    """
    logger.error(
        "jobs serve tick made no progress for {}; exiting so the container "
        "restarts it. Stacks of every thread follow.",
        idle,
    )
    _flush_logs()
    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
    os._exit(1)


class StallWatchdog:
    """
    Watches one `jobs serve` tick from a background thread and calls
    `on_stall` once when nothing moved for `timeout`. `beat()` marks
    progress (the tick starting, every job starting or ending). A long job
    is fine as long as it ends within `timeout`; a hung one is not.
    """

    def __init__(
        self,
        timeout: timedelta,
        on_stall: Callable[[timedelta], None] = exit_for_restart,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = 30.0,
    ) -> None:
        self._timeout = timeout.total_seconds()
        self._on_stall = on_stall
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._last_beat = clock()
        self._fired = False
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def beat(self) -> None:
        self._last_beat = self._clock()

    def check(self) -> bool:
        """Calls `on_stall` and returns True the first time the timeout is hit."""
        idle = self._clock() - self._last_beat
        if self._fired or idle < self._timeout:
            return False
        self._fired = True
        self._on_stall(timedelta(seconds=idle))
        return True

    def _watch(self) -> None:
        while not self._done.wait(self._poll_seconds):
            if self.check():
                return

    def __enter__(self) -> "StallWatchdog":
        self.beat()
        self._thread = threading.Thread(
            target=self._watch, name="jobs-serve-watchdog", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join()
