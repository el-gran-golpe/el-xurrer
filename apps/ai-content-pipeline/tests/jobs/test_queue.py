import asyncio
import os
import signal
import time

import pytest

from ai_content_pipeline.jobs.queue import Job, Queue
from ai_content_pipeline.jobs.serve import StopSignal


@pytest.mark.asyncio
async def test_concurrency_one_never_runs_two_jobs_of_the_same_type_at_once():
    queue = Queue()
    current = 0
    max_seen = 0

    async def handler(batch: list[Job]) -> None:
        nonlocal current, max_seen
        current += 1
        max_seen = max(max_seen, current)
        await asyncio.sleep(0.02)
        current -= 1

    queue.register("plan", handler, concurrency=1)
    for i in range(3):
        await queue.enqueue("plan", Job(id=f"plan-{i}"))

    await queue.run()

    assert max_seen == 1


@pytest.mark.asyncio
async def test_configured_concurrency_allows_jobs_to_overlap():
    queue = Queue()
    current = 0
    max_seen = 0

    async def handler(batch: list[Job]) -> None:
        nonlocal current, max_seen
        current += 1
        max_seen = max(max_seen, current)
        await asyncio.sleep(0.02)
        current -= 1

    queue.register("schedule", handler, concurrency=2)
    for i in range(4):
        await queue.enqueue("schedule", Job(id=f"schedule-{i}"))

    await queue.run()

    assert max_seen == 2


@pytest.mark.asyncio
async def test_a_failed_job_does_not_block_the_others():
    queue = Queue()
    processed: list[str] = []

    async def handler(batch: list[Job]) -> None:
        (job,) = batch
        if job.id == "boom":
            raise RuntimeError("failure")
        processed.append(job.id)

    queue.register("generate_image", handler, concurrency=1)
    for job_id in ["ok-1", "boom", "ok-2"]:
        await queue.enqueue("generate_image", Job(id=job_id))

    await queue.run()  # must not raise

    assert processed == ["ok-1", "ok-2"]


@pytest.mark.asyncio
async def test_batch_size_groups_already_pending_jobs_of_the_same_type():
    queue = Queue()
    seen_batches: list[list[str]] = []

    async def handler(batch: list[Job]) -> None:
        seen_batches.append([job.id for job in batch])

    queue.register("generate_image", handler, concurrency=1, batch_size=2)
    await queue.enqueue("generate_image", Job(id="a"))
    await queue.enqueue("generate_image", Job(id="b"))

    await queue.run()

    assert seen_batches == [["a", "b"]]


@pytest.mark.asyncio
async def test_run_waits_for_jobs_enqueued_by_a_handler_fan_out():
    queue = Queue()
    generated: list[str] = []

    async def generate_handler(batch: list[Job]) -> None:
        # A real suspension here, like the production backend's network
        # call, lets `run()` race ahead and cancel this worker mid-batch if
        # termination is (wrongly) based on a queue that looked empty
        # before the fan-out ever happened.
        await asyncio.sleep(0.01)
        generated.append(batch[0].id)

    async def plan_handler(batch: list[Job]) -> None:
        # A real suspension before fanning out, like the production
        # `await asyncio.to_thread(...)` planning call, is what exposes the
        # join()-per-queue race this test guards against.
        await asyncio.sleep(0.01)
        for i in range(3):
            await queue.enqueue("generate_image", Job(id=f"image-{i}"))

    queue.register("plan", plan_handler, concurrency=1)
    queue.register("generate_image", generate_handler, concurrency=1)
    await queue.enqueue("plan", Job(id="plan-1"))

    await queue.run()

    assert sorted(generated) == ["image-0", "image-1", "image-2"]


@pytest.mark.asyncio
async def test_once_stop_is_set_queued_jobs_are_left_and_the_running_one_finishes():
    stop = asyncio.Event()
    queue = Queue(stop=stop)
    handled = []

    async def handler(batch: list[Job]) -> None:
        handled.append(batch[0].id)
        stop.set()
        await asyncio.sleep(0.01)
        handled.append(f"{batch[0].id} finished")

    queue.register("plan", handler, concurrency=1)
    for i in range(3):
        await queue.enqueue("plan", Job(id=f"plan-{i}"))

    await asyncio.wait_for(queue.run(), timeout=1)

    assert handled == ["plan-0", "plan-0 finished"]


@pytest.mark.asyncio
async def test_progress_is_reported_when_each_job_starts_and_ends():
    beats = []
    queue = Queue(on_progress=lambda: beats.append("beat"))

    async def handler(batch: list[Job]) -> None:
        beats.append(batch[0].id)

    queue.register("plan", handler)
    await queue.enqueue("plan", Job(id="plan-0"))
    await queue.enqueue("plan", Job(id="plan-1"))

    await queue.run()

    assert beats == ["beat", "plan-0", "beat", "beat", "plan-1", "beat"]


@pytest.mark.asyncio
async def test_a_failing_job_still_reports_progress_when_it_starts_and_ends():
    beats = []
    queue = Queue(on_progress=lambda: beats.append("beat"))

    async def handler(batch: list[Job]) -> None:
        raise RuntimeError("boom")

    queue.register("plan", handler)
    await queue.enqueue("plan", Job(id="plan-0"))

    await queue.run()

    assert beats == ["beat", "beat"]


@pytest.mark.asyncio
async def test_a_stop_signal_during_a_blocking_job_keeps_the_next_job_from_starting():
    """Story and plan jobs block the event loop (synchronous LLM calls), and
    the worker takes the next queued job without handing the loop back, so a
    signal callback registered with the loop would only run too late."""
    stop = StopSignal()
    queue = Queue(stop=stop)
    handled = []

    async def handler(batch: list[Job]) -> None:
        handled.append(batch[0].id)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.01)  # still blocking the loop when the signal arrives

    queue.register("story", handler, concurrency=1)
    for i in range(3):
        await queue.enqueue("story", Job(id=f"story-{i}"))

    with stop.on_signals(signal.SIGTERM):
        await asyncio.wait_for(queue.run(), timeout=1)

    assert handled == ["story-0"]
    assert stop.is_set()
