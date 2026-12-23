import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from loguru import logger

Handler = Callable[[list["Job"]], Awaitable[None]]


class StopFlag(Protocol):
    def is_set(self) -> bool: ...


@dataclass
class Job:
    id: str
    payload: Any = field(default=None)


class Queue:
    """
    In-process job dispatcher: one asyncio.Queue per job type, each drained by
    its own fixed-size worker pool, so a job type stuck waiting for a scarce
    resource (e.g. a single local GPU, concurrency=1) never head-of-line
    blocks other types behind it.

    Handlers can enqueue further jobs (including of their own type) while
    `run()` is executing — `run()` only returns once every queue, including
    anything enqueued along the way, is fully drained. This is how fan-out
    (plan -> many generate_image) and fan-in (generate_image -> schedule)
    work: the handler itself calls `enqueue()` for the next step.

    Once `stop` is set, workers finish the jobs already running and drop the
    rest, so a shutdown waits for one job, not for the whole run: every job
    keeps its state in the jobs DB, and the next run picks the dropped ones
    up again. `on_progress` is called whenever a job starts or ends, for a
    caller that watches for a run that stopped moving.
    """

    def __init__(
        self,
        stop: StopFlag | None = None,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        self._stop = stop
        self._on_progress = on_progress
        self._queues: dict[str, asyncio.Queue[Job]] = {}
        self._handlers: dict[str, Handler] = {}
        self._concurrency: dict[str, int] = {}
        self._batch_size: dict[str, int] = {}
        # A per-queue `queue.join()` is racy here: a queue that is still
        # empty when `run()` starts (e.g. generate_image, before `plan` has
        # fanned out into it) reports "drained" immediately and can never
        # un-report it once handlers enqueue into it later. One shared
        # counter across all queues avoids that race.
        self._pending = 0
        self._idle = asyncio.Event()
        self._idle.set()

    def register(
        self,
        job_type: str,
        handler: Handler,
        concurrency: int = 1,
        batch_size: int = 1,
    ) -> None:
        """
        `concurrency` is decided by the caller per job type, not by the
        Queue — e.g. a local ComfyUI backend registers `generate_image` with
        concurrency=1 because it's one GPU; a future backend for a different
        resource could register more. `batch_size` lets a handler receive up
        to N pending jobs of its type per call (unused today, batch_size=1;
        kept for a future backend that wants to group several jobs into one
        external submission).
        """
        self._queues[job_type] = asyncio.Queue()
        self._handlers[job_type] = handler
        self._concurrency[job_type] = concurrency
        self._batch_size[job_type] = batch_size

    async def enqueue(self, job_type: str, job: Job) -> None:
        self._pending += 1
        self._idle.clear()
        await self._queues[job_type].put(job)

    async def run(self) -> None:
        workers = [
            asyncio.create_task(self._worker(job_type))
            for job_type in self._queues
            for _ in range(self._concurrency[job_type])
        ]
        await self._idle.wait()
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    async def _worker(self, job_type: str) -> None:
        queue = self._queues[job_type]
        handler = self._handlers[job_type]
        batch_size = self._batch_size[job_type]
        while True:
            batch = [await queue.get()]
            while len(batch) < batch_size:
                try:
                    batch.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            try:
                if self._stop is not None and self._stop.is_set():
                    continue
                self._progress()
                await handler(batch)
                self._progress()
            except Exception:
                self._progress()
                logger.exception(
                    "Job handler for '{}' failed for batch {}",
                    job_type,
                    [job.id for job in batch],
                )
            finally:
                for _ in batch:
                    queue.task_done()
                self._pending -= len(batch)
                if self._pending == 0:
                    self._idle.set()

    def _progress(self) -> None:
        if self._on_progress is not None:
            self._on_progress()
