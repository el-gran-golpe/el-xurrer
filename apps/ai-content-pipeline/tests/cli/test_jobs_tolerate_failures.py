"""
A long-running `jobs serve` must survive what `jobs run` treats as fatal:
ComfyUI being down (the GPU machine is off) and one profile's Meta token
failing. These pin the building blocks `jobs serve` uses, and that `jobs
run` keeps failing fast on both.
"""

from types import SimpleNamespace

import pytest

from ai_content_pipeline.cli.commands import jobs as jobs_cli
from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.jobs import queue as queue_module
from ai_content_pipeline.jobs.queue import Job, Queue
from ai_content_pipeline.jobs.store import JobStore, JobType


class _DownComfy:
    def __init__(self, **kwargs):
        pass

    def check_connection(self) -> None:
        raise RuntimeError("Cannot reach ComfyUI")


def _profile(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name)


def test_build_backends_still_raises_when_comfyui_is_down_by_default(monkeypatch):
    monkeypatch.setattr(jobs_cli, "ComfyLocal", _DownComfy)

    with pytest.raises(RuntimeError, match="Cannot reach ComfyUI"):
        jobs_cli.build_backends([_profile("haru")])


def test_build_backends_returns_no_backend_when_comfyui_is_down_and_not_required(
    monkeypatch,
):
    monkeypatch.setattr(jobs_cli, "ComfyLocal", _DownComfy)

    assert jobs_cli.build_backends([_profile("haru")], require_connection=False) == {}


async def _run_handlers(tmp_path, monkeypatch, jobs, **register_kwargs):
    calls: list[tuple[str, str]] = []
    # The queue swallows handler exceptions and logs them; a crashing
    # handler must count as a failure here, not as "nothing was called".
    monkeypatch.setattr(
        queue_module,
        "logger",
        SimpleNamespace(
            exception=lambda message, *args: calls.append(("crashed", message))
        ),
    )

    async def fake_generate(job, store, queue, backend, run_id):
        calls.append(("generate_image", job.id))

    async def fake_schedule(job, store, publisher, run_id, **kwargs):
        calls.append(("schedule", job.id))
        if kwargs.get("repository") is not None:
            calls.append(("schedule_repository", kwargs["repository"]))

    monkeypatch.setattr(jobs_cli, "run_generate_image", fake_generate)
    monkeypatch.setattr(jobs_cli, "run_schedule", fake_schedule)
    store = JobStore(tmp_path / "state.db")
    queue = Queue()
    jobs_cli.register_handlers(
        queue,
        store,
        register_kwargs.pop("backends", {}),
        repository=register_kwargs.pop("repository", None),
        use_initial_conditions=True,
        refresh_model_cache=False,
        schedule_concurrency=1,
        run_id="run1",
        **register_kwargs,
    )
    for job_type, job in jobs:
        await queue.enqueue(job_type.value, job)
    await queue.run()
    store.close()
    return calls


@pytest.mark.asyncio
async def test_without_a_backend_image_jobs_are_left_for_a_later_run(
    tmp_path, monkeypatch
):
    image = Job(id="img1", payload=SimpleNamespace(profile=_profile("haru")))

    calls = await _run_handlers(
        tmp_path, monkeypatch, [(JobType.GENERATE_IMAGE, image)], backends={}
    )

    assert calls == []


@pytest.mark.asyncio
async def test_a_profile_whose_meta_token_failed_is_not_published_on_meta_only(
    tmp_path, monkeypatch
):
    def schedule(platform):
        return Job(
            id=f"schedule:haru:{platform.value}",
            payload=SimpleNamespace(
                profile=_profile("haru"), platform=platform, week="2026-12-14"
            ),
        )

    calls = await _run_handlers(
        tmp_path,
        monkeypatch,
        [
            (JobType.SCHEDULE, schedule(Platform.META)),
            (JobType.SCHEDULE, schedule(Platform.FANVUE)),
        ],
        meta_unavailable=frozenset({"haru"}),
    )

    assert calls == [("schedule", "schedule:haru:fanvue")]


def test_meta_auth_failures_names_the_failing_profiles_without_raising(monkeypatch):
    def validate(profile):
        if profile.name == "bad":
            raise RuntimeError("token expired")

    monkeypatch.setattr(jobs_cli, "validate_meta_profile_auth", validate)

    failing = jobs_cli.meta_auth_failures([_profile("good"), _profile("bad")])

    assert failing == frozenset({"bad"})


@pytest.mark.asyncio
async def test_a_schedule_gets_the_repository_to_read_its_week_plan(
    tmp_path, monkeypatch
):
    """`run_schedule` reads the week's plan, so that only the images it calls
    for hold a day (see `tasks._days_generating`)."""
    repository = SimpleNamespace(name="repository")
    job = Job(
        id="schedule:haru:fanvue",
        payload=SimpleNamespace(
            profile=_profile("haru"), platform=Platform.FANVUE, week="2026-12-14"
        ),
    )

    calls = await _run_handlers(
        tmp_path, monkeypatch, [(JobType.SCHEDULE, job)], repository=repository
    )

    assert calls == [
        ("schedule", "schedule:haru:fanvue"),
        ("schedule_repository", repository),
    ]
