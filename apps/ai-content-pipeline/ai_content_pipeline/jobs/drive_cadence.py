"""
When a long-running `jobs serve` syncs `resources/` with Google Drive: a
pull every so often (the startup pull is done by the CLI before the
command runs) and a push only after a tick that changed a synced file,
instead of a pull and a push per run like `jobs run`. The first tick after a
start always pushes once: a process that ended between writing a file and
pushing it (a crash, a stall restart) leaves the file local, and the startup
pull never deletes local files, so that push uploads it. Every later push
only uploads the files that changed locally since the last sync, and deletes
nothing on Drive: a full push would also overwrite every file edited on Drive
since the last pull with its stale local copy, and delete files added there.
"""

import time
from datetime import timedelta
from pathlib import Path
from typing import Callable, Collection, Protocol

from loguru import logger


class ResourceSync(Protocol):
    def pull(self, dest: Path) -> None: ...

    def push(self, src: Path, only: Collection[Path] | None = None) -> None: ...


Fingerprint = frozenset[tuple[str, int, int]]


def resources_fingerprint(resources_dir: Path) -> Fingerprint:
    """
    Path, mtime and size of every file under `resources_dir` except the
    `outputs/` trees, which are local runtime artifacts Drive never gets.
    """
    if not resources_dir.is_dir():
        return frozenset()
    entries = set()
    for path in resources_dir.rglob("*"):
        relative = path.relative_to(resources_dir)
        if "outputs" in relative.parts or not path.is_file():
            continue
        stat = path.stat()
        entries.add((relative.as_posix(), stat.st_mtime_ns, stat.st_size))
    return frozenset(entries)


class DriveCadence:
    def __init__(
        self,
        sync: ResourceSync,
        resources_dir: Path,
        pull_interval: timedelta,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sync = sync
        self._resources_dir = resources_dir
        self._pull_interval = pull_interval.total_seconds()
        self._clock = clock
        # The CLI pulled right before `jobs serve` started. What is on Drive
        # is unknown until the first push (None), so the first tick pushes.
        self._last_pull = clock()
        self._synced: Fingerprint | None = None

    def before_tick(self) -> None:
        """Pulls when the interval has passed. Local changes an earlier push
        failed to upload are pushed first, and while they still cannot be,
        no pull runs: it could overwrite them, or hide them from the next
        push. A failed pull is logged and retried at the next interval; the
        tick goes on with local files."""
        if self._clock() - self._last_pull < self._pull_interval:
            return
        self._last_pull = self._clock()
        if resources_fingerprint(self._resources_dir) != self._synced:
            self.after_tick()
            if resources_fingerprint(self._resources_dir) != self._synced:
                logger.warning(
                    "Skipping the Google Drive pull: local changes are not pushed yet"
                )
                return
        try:
            self._sync.pull(self._resources_dir)
        except Exception as e:
            logger.error("Google Drive pull failed; using local files: {}", e)
            return
        self._synced = resources_fingerprint(self._resources_dir)

    def after_tick(self) -> None:
        """Pushes when the tick changed a synced file. A failed push is
        logged and tried again after the next tick."""
        current = resources_fingerprint(self._resources_dir)
        if current == self._synced:
            return
        only: set[Path] | None = None
        if self._synced is not None:
            only = {Path(path) for path, _, _ in current - self._synced}
            if not only:  # files were only deleted locally: nothing to upload
                self._synced = current
                return
        try:
            if only is None:
                self._sync.push(self._resources_dir)
            else:
                self._sync.push(self._resources_dir, only=only)
        except Exception as e:
            logger.error("Google Drive push failed; retrying next tick: {}", e)
            return
        self._synced = current
