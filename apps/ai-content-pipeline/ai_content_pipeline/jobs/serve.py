"""
The long-running `jobs serve` loop and the lock that keeps it from
publishing at the same time as a manual `jobs run` on the same jobs DB.
"""

import asyncio
import fcntl
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Awaitable, Callable, Iterator

from loguru import logger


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
    path = lock_path(db_path)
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


async def serve_loop(
    tick: Callable[[], Awaitable[None]],
    interval: timedelta,
    stop: asyncio.Event,
    max_ticks: int | None = None,
) -> None:
    """
    Runs `tick` every `interval` until `stop` is set (or `max_ticks` ticks
    have run, for tests). A tick that raises is logged and the loop goes on:
    one bad tick never stops the service. `stop` is only checked between
    ticks, so a tick in progress (possibly publishing) is never interrupted.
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
