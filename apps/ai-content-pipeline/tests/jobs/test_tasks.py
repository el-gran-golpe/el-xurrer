import asyncio
import dataclasses
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_content_pipeline.domain.plans import WeekPlan
from ai_content_pipeline.domain.story import Arc
from ai_content_pipeline.domain.types import Platform, Profile
from conftest import (
    make_chapter,
    make_chapter_brief,
    make_week_brief,
    repository_for,
    write_arc,
    write_chapter,
    write_chapter_brief,
    write_week_brief,
    write_persona,
)
from ai_content_pipeline.generation.publications_generator import ImageSpec
from pydantic import SecretStr

from ai_content_pipeline.config import settings
from ai_content_pipeline.publishing.posting_scheduler import read_upload_time
from ai_content_pipeline.jobs import approvals, tasks
from ai_content_pipeline.llm.review import ReviewStatus, Verdict
from ai_content_pipeline.jobs.queue import Job
from ai_content_pipeline.jobs.store import JobStatus, JobType, PublicationStatus
from ai_content_pipeline.llm.utils.utils import planning_week_start
from ai_content_pipeline.planning import planning_manager as planning_manager_module
from ai_content_pipeline.planning.planning_manager import PlanOutcome
from ai_content_pipeline.planning.story_manager import ArcOutcome, ChapterOutcome

# The target week these tests plan for: always several weeks ahead of
# whatever day the suite actually runs on, so a `plan` job already `done`
# is never accidentally "frozen" (see the dedicated frozen-week tests below,
# which use a deliberately past week instead).
WEEK = (planning_week_start(date.today()) + timedelta(weeks=10)).isoformat()

PLANNING_DAYS = [
    {
        "day": 1,
        "posts": [
            {
                "title": "Beach day",
                "caption": "sun",
                "hashtags": "#sun",
                "upload_time": "2026-09-01T10:00:00Z",
                "images": [
                    {"image_description": "a beach"},
                    {"image_description": "a wave"},
                ],
            }
        ],
    },
    {
        "day": 2,
        "posts": [
            {
                "title": "Coffee",
                "caption": "brew",
                "hashtags": "",
                "upload_time": "2026-09-02T10:00:00Z",
                "images": [{"image_description": "a latte"}],
            }
        ],
    },
]


class FakeQueue:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, Job]] = []

    async def enqueue(self, job_type: str, job: Job) -> None:
        self.enqueued.append((job_type, job))

    def ids(self, job_type: JobType) -> list[str]:
        return [job.id for t, job in self.enqueued if t == job_type.value]


class FakeBackend:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.generated: list[Path] = []

    async def generate(self, spec: ImageSpec, output_path: Path) -> None:
        if self.fail:
            raise RuntimeError("comfy exploded")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"jpeg")
        self.generated.append(output_path)


def _fake_outcome(profile: Profile, week: str) -> PlanOutcome:
    """A plausible `PlanOutcome` for test doubles that fake `PlanningManager`
    entirely — these tests exercise `run_plan`'s event recording, not the
    real retry/model-selection logic (covered in `tests/planning`)."""
    return PlanOutcome(
        profile=profile.name,
        week=week,
        attempt=1,
        max_attempts=5,
        model="openrouter/fake-model",
        used_fallback=False,
        pinned_corrections=0,
        invalid_attempts=[],
    )


@pytest.fixture(autouse=True)
def _chapter_for_week(profile: Profile):
    """
    `run_plan`'s `build_previous_storyline` requires a chapter covering the
    target week, and `PlanningManager._ensure_story` (used by the real
    `PlanningManager`, which a couple of tests below exercise directly
    rather than through `_fake_planning_manager`) checks for an arc too
    before it would try to generate one over the network. One 12-week arc
    and one 4-week chapter from `WEEK` cover every week any test in this
    file plans for (`WEEK`, `WEEK + 7d`, `WEEK + 14d`).
    """
    write_arc(profile, WEEK, weeks=12)
    write_chapter(profile, WEEK, weeks=4)


def _plan_job(profile: Profile, week: str = WEEK) -> Job:
    return Job(
        id=tasks.plan_job_id(profile, Platform.META, week),
        payload=tasks.ProfileJob(profile=profile, platform=Platform.META, week=week),
    )


def _fake_planning_manager(
    monkeypatch,
    profile: Profile,
    calls: list,
    review: str | None = None,
    fail_save: bool = False,
) -> None:
    """
    Fakes PlanningManager so these tests exercise run_plan's resume/fan-out
    wiring, not the LLM stack. Writes a plan keyed by the job's target week,
    same as the real PlanningManager overriding whatever key the LLM used;
    with `fail_save`, the write fails after `before_save` ran.
    """

    class FakePlanningManager:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def plan(self) -> list[PlanOutcome]:
            calls.append(self.kwargs)
            week = self.kwargs["target_week"].isoformat()
            plan = WeekPlan.from_planning_dict({week: PLANNING_DAYS})
            outcome = dataclasses.replace(_fake_outcome(profile, week), review=review)
            # Same order as the real one: asked first, then saved.
            if self.kwargs.get("before_save") is not None:
                self.kwargs["before_save"](plan, outcome)
            if fail_save:
                raise OSError("No space left on device")
            repository_for(profile).save_week_plan(profile, Platform.META, plan)
            return [outcome]

    monkeypatch.setattr(tasks, "PlanningManager", FakePlanningManager)


@pytest.mark.asyncio
async def test_run_plan_plans_writes_text_artifacts_and_fans_out_per_image(
    profile, store, monkeypatch
):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    queue = FakeQueue()

    await tasks.run_plan(
        _plan_job(profile),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(calls) == 1
    assert calls[0]["platform_name"] is Platform.META
    assert calls[0]["target_week"].isoformat() == WEEK
    day_1 = tasks._publications_dir(profile, Platform.META) / WEEK / "day_1"
    assert (day_1 / "captions.txt").read_text(encoding="utf-8") == "sun\n#sun"
    assert (day_1 / "upload_times.txt").exists()
    assert queue.ids(JobType.GENERATE_IMAGE) == [
        f"generate_image:haru:meta:{WEEK}/day_1/beach-day_0.jpeg",
        f"generate_image:haru:meta:{WEEK}/day_1/beach-day_1.jpeg",
        f"generate_image:haru:meta:{WEEK}/day_2/coffee_0.jpeg",
    ]
    assert (
        store.status(tasks.plan_job_id(profile, Platform.META, WEEK)) is JobStatus.DONE
    )


@pytest.mark.asyncio
async def test_run_plan_does_not_replan_when_inputs_are_unchanged_but_still_fans_out(
    profile, store, monkeypatch
):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    queue = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(calls) == 1  # not re-planned
    assert len(queue.ids(JobType.GENERATE_IMAGE)) == 3  # children re-enqueued


@pytest.mark.asyncio
async def test_run_plan_replans_when_the_prompt_inputs_changed(
    profile, store, monkeypatch
):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    inputs = Path(profile.platform_info[Platform.META].inputs_path)
    prompts = json.loads((inputs / "haru.json").read_text(encoding="utf-8"))
    prompts["lang"] = "es"
    (inputs / "haru.json").write_text(json.dumps(prompts), encoding="utf-8")
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_run_plan_replans_when_the_target_week_changed(
    profile, store, monkeypatch
):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await tasks.run_plan(
        _plan_job(profile, week=WEEK),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    next_week = (date.fromisoformat(WEEK) + timedelta(days=7)).isoformat()
    await tasks.run_plan(
        _plan_job(profile, week=next_week),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_run_plan_replans_when_the_chapter_slice_for_this_week_changed(
    profile, store, monkeypatch
):
    """
    run_plan hashes exactly what the prompt gets, which now includes this
    week's chapter slice (`build_previous_storyline`). Editing the chapter
    must invalidate the resume hash for the week whose slice changed.
    """
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    assert len(calls) == 1

    # Edit the chapter's situation for this same week.
    write_chapter(profile, WEEK, weeks=4, situation="A completely different thing")

    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_editing_the_persona_does_trigger_a_replan(profile, store, monkeypatch):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    write_persona(profile, "29 now, moved to Lisbon")
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_run_plan_enqueues_schedule_directly_when_every_image_is_already_done(
    profile, store, monkeypatch
):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    queue = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    for job_id in queue.ids(JobType.GENERATE_IMAGE):
        store.mark_done(job_id)

    second = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        second,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert second.ids(JobType.GENERATE_IMAGE) == []
    assert second.ids(JobType.SCHEDULE) == [f"schedule:haru:meta:{WEEK}"]


async def _plan_and_get_image_jobs(profile, store, queue, monkeypatch) -> list[Job]:
    _fake_planning_manager(monkeypatch, profile, [])
    await tasks.run_plan(
        _plan_job(profile),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    return [job for t, job in queue.enqueued if t == JobType.GENERATE_IMAGE.value]


@pytest.mark.asyncio
async def test_the_last_image_of_a_group_enqueues_schedule_and_the_others_do_not(
    profile, store, monkeypatch
):
    queue = FakeQueue()
    image_jobs = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()

    for job in image_jobs[:-1]:
        await tasks.run_generate_image(job, store, queue, backend, "run1")
    assert queue.ids(JobType.SCHEDULE) == []

    await tasks.run_generate_image(image_jobs[-1], store, queue, backend, "run1")

    assert queue.ids(JobType.SCHEDULE) == [f"schedule:haru:meta:{WEEK}"]
    assert len(backend.generated) == 3
    scheduled_payload = [
        job.payload for t, job in queue.enqueued if t == JobType.SCHEDULE.value
    ][0]
    assert scheduled_payload.week == WEEK


@pytest.mark.asyncio
async def test_a_failed_image_leaves_the_job_failed_and_does_not_enqueue_schedule(
    profile, store, monkeypatch
):
    queue = FakeQueue()
    image_jobs = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)

    with pytest.raises(RuntimeError):
        await tasks.run_generate_image(
            image_jobs[0], store, queue, FakeBackend(fail=True), "run1"
        )

    assert store.status(image_jobs[0].id) is JobStatus.FAILED
    assert queue.ids(JobType.SCHEDULE) == []


@pytest.mark.asyncio
async def test_an_existing_image_file_is_not_regenerated(profile, store, monkeypatch):
    queue = FakeQueue()
    image_jobs = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    job = image_jobs[0]
    job.payload.output_path.parent.mkdir(parents=True, exist_ok=True)
    job.payload.output_path.write_bytes(b"already there")
    backend = FakeBackend()

    await tasks.run_generate_image(job, store, queue, backend, "run1")

    assert backend.generated == []
    assert store.status(job.id) is JobStatus.DONE


@pytest.mark.asyncio
async def test_resume_finishes_the_remaining_images_and_still_reaches_schedule(
    profile, store, monkeypatch
):
    # Run 1: two of three images generated, then the process "dies".
    queue = FakeQueue()
    image_jobs = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()
    for job in image_jobs[:2]:
        await tasks.run_generate_image(job, store, queue, backend, "run1")
    assert queue.ids(JobType.SCHEDULE) == []

    # Run 2: same command again — only the unfinished image is re-enqueued,
    # and finishing it must still trip the fan-in counter.
    resumed = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        resumed,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    assert len(resumed.ids(JobType.GENERATE_IMAGE)) == 1

    remaining_job = [
        job for t, job in resumed.enqueued if t == JobType.GENERATE_IMAGE.value
    ][0]
    await tasks.run_generate_image(remaining_job, store, resumed, backend, "run1")

    assert resumed.ids(JobType.SCHEDULE) == [f"schedule:haru:meta:{WEEK}"]
    assert len(backend.generated) == 3


@pytest.mark.asyncio
async def test_frozen_week_is_not_replanned_even_if_its_hash_changed(
    profile, store, monkeypatch
):
    """
    A `plan` job already `done` whose week's Monday has already arrived and
    whose every day is published must never be re-planned, even though
    something that would normally trigger a replan (the chapter slice)
    changed: no day of it can change any more.
    """
    past_week = (planning_week_start(date.today()) - timedelta(weeks=2)).isoformat()
    write_chapter(profile, past_week, weeks=1, situation="original situation")
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await tasks.run_plan(
        _plan_job(profile, week=past_week),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    assert len(calls) == 1
    store.mark_published(profile.name, Platform.META, past_week, "day_1", "ig-1")
    store.mark_publishing(profile.name, Platform.META, past_week, "day_2")

    write_chapter(profile, past_week, weeks=1, situation="a changed situation")
    queue = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile, week=past_week),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(calls) == 1  # not re-planned, despite the changed chapter
    events = _events(store, JobType.PLAN)
    assert [e["kind"] for e in events] == ["plan_done", "plan_frozen"]


@pytest.mark.asyncio
async def test_unchanged_started_week_is_reused_not_frozen(profile, store, monkeypatch):
    """
    A started week whose inputs did not change is plain "reused": "frozen"
    only means a changed hash that was deliberately ignored.
    """
    past_week = (planning_week_start(date.today()) - timedelta(weeks=2)).isoformat()
    write_chapter(profile, past_week, weeks=1, situation="original situation")
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    for _ in range(2):
        await tasks.run_plan(
            _plan_job(profile, week=past_week),
            store,
            FakeQueue(),
            use_initial_conditions=True,
            repository=repository_for(profile),
            run_id="run1",
        )

    assert len(calls) == 1
    events = _events(store, JobType.PLAN)
    assert [e["kind"] for e in events] == ["plan_done", "plan_reused"]


def _planning_manager_writing(profile: Profile, days: list) -> type:
    """A fake `PlanningManager` that saves exactly `days` for whatever week
    it is asked to target, for the tests below that need control over the
    plan's content (titles, descriptions) across two `run_plan` calls."""

    class _Manager:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def plan(self) -> list[PlanOutcome]:
            week = self.kwargs["target_week"].isoformat()
            repository_for(profile).save_week_plan(
                profile,
                self.kwargs["platform_name"],
                WeekPlan.from_planning_dict({week: days}),
            )
            return [_fake_outcome(profile, week)]

    return _Manager


def _force_replan(profile: Profile) -> None:
    """Changes a validated-prompts input so the next `run_plan` call's
    resume hash differs and it actually replans, same trick as
    `test_run_plan_replans_when_the_prompt_inputs_changed`."""
    inputs = Path(profile.platform_info[Platform.META].inputs_path)
    prompts = json.loads((inputs / "haru.json").read_text(encoding="utf-8"))
    prompts["lang"] = "es" if prompts["lang"] != "es" else "en"
    (inputs / "haru.json").write_text(json.dumps(prompts), encoding="utf-8")


@pytest.mark.asyncio
async def test_a_replan_removes_stale_images_with_old_file_names_but_keeps_unchanged_ones(
    profile, store, monkeypatch
):
    """
    New titles produce new file names (`{slug}_{index}.jpeg`); old images
    left behind under the old names must be deleted so `PostingScheduler`
    does not glob and publish them alongside the new ones. A post whose
    slug+index is unchanged keeps its file.
    """
    monkeypatch.setattr(
        tasks, "PlanningManager", _planning_manager_writing(profile, PLANNING_DAYS)
    )
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    day_1 = tasks._publications_dir(profile, Platform.META) / WEEK / "day_1"
    day_2 = tasks._publications_dir(profile, Platform.META) / WEEK / "day_2"
    stale_images = [day_1 / "beach-day_0.jpeg", day_1 / "beach-day_1.jpeg"]
    kept_image = day_2 / "coffee_0.jpeg"
    for path in [*stale_images, kept_image]:
        path.write_bytes(b"previously generated")

    # Day 1's title changes (new slug); day 2's does not.
    renamed_days = [
        {
            "day": 1,
            "posts": [
                {
                    "title": "Sunset",
                    "caption": "sun",
                    "upload_time": "2026-09-01T10:00:00Z",
                    "images": [
                        {"image_description": "a beach"},
                        {"image_description": "a wave"},
                    ],
                }
            ],
        },
        PLANNING_DAYS[1],
    ]
    _force_replan(profile)
    monkeypatch.setattr(
        tasks, "PlanningManager", _planning_manager_writing(profile, renamed_days)
    )

    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    for path in stale_images:
        assert not path.exists()
        # Its job goes too, so `jobs status` stops counting the image.
        assert store.status(tasks._image_job_id(profile, Platform.META, path)) is None
    assert kept_image.exists()
    assert store.status(tasks._image_job_id(profile, Platform.META, kept_image))


@pytest.mark.asyncio
async def test_a_plan_already_done_does_not_remove_any_images(
    profile, store, monkeypatch
):
    """Stale-image cleanup only runs after an actual (re)plan, never on the
    "already done" resume path — nothing changed, so nothing is stale."""
    monkeypatch.setattr(
        tasks, "PlanningManager", _planning_manager_writing(profile, PLANNING_DAYS)
    )
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    day_1 = tasks._publications_dir(profile, Platform.META) / WEEK / "day_1"
    leftover = day_1 / "some-unrelated-file.jpeg"
    leftover.write_bytes(b"not part of the current plan either")

    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert leftover.exists()


@pytest.mark.asyncio
async def test_a_description_change_under_the_same_file_name_deletes_the_stale_image(
    profile, store, monkeypatch
):
    """
    `_remove_stale_images` only catches a changed *file name*. If a re-plan
    keeps the same title (same slug+index) but changes the image
    description, the old file is still sitting at the same path. The image
    job's params_hash changes, so it is not `DONE`; `_fan_out_images` must
    delete that stale file itself so `run_generate_image`'s plain
    `output_path.exists()` check does not skip regenerating it.
    """
    monkeypatch.setattr(
        tasks, "PlanningManager", _planning_manager_writing(profile, PLANNING_DAYS)
    )
    queue = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    image_job = [job for t, job in queue.enqueued if t == JobType.GENERATE_IMAGE.value][
        0
    ]
    backend = FakeBackend()
    await tasks.run_generate_image(image_job, store, FakeQueue(), backend, "run1")
    assert image_job.payload.output_path.exists()

    changed_days = [
        {
            **PLANNING_DAYS[0],
            "posts": [
                {
                    **PLANNING_DAYS[0]["posts"][0],
                    "images": [
                        {"image_description": "a completely different scene"},
                        {"image_description": "a wave"},
                    ],
                }
            ],
        },
        PLANNING_DAYS[1],
    ]
    _force_replan(profile)
    monkeypatch.setattr(
        tasks, "PlanningManager", _planning_manager_writing(profile, changed_days)
    )

    second_queue = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        second_queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    # Same output path, but it must have been deleted (and re-enqueued),
    # not silently left with the stale content from the old description.
    assert image_job.payload.output_path.name.startswith("beach-day_0")
    assert not image_job.payload.output_path.exists()
    reenqueued_ids = second_queue.ids(JobType.GENERATE_IMAGE)
    assert image_job.id in reenqueued_ids

    backend2 = FakeBackend()
    await tasks.run_generate_image(image_job, store, FakeQueue(), backend2, "run1")
    assert image_job.payload.output_path.exists()
    # Actually regenerated (not skipped via the exists() short-circuit): the
    # backend was called for this path.
    assert image_job.payload.output_path in backend2.generated


@pytest.mark.asyncio
async def test_run_schedule_uploads_that_profile_and_platform(
    profile, store, monkeypatch
):
    seen: list[dict] = []
    _write_days(profile, Platform.META, WEEK, 2)

    class FakeScheduler:
        def __init__(self, **kwargs):
            seen.append(kwargs)

        async def upload(self) -> None:
            _publish_all(seen[-1]["job_store"], profile, Platform.META, WEEK)

    monkeypatch.setattr(tasks, "PostingScheduler", FakeScheduler)
    job_id = tasks.schedule_job_id(profile, Platform.META, WEEK)
    store.create(job_id, JobType.SCHEDULE, profile.name, Platform.META)
    job = Job(
        id=job_id,
        payload=tasks.ProfileJob(profile=profile, platform=Platform.META, week=WEEK),
    )

    await tasks.run_schedule(job, store, publisher="publisher-cls", run_id="run1")

    (kwargs,) = seen
    holds = kwargs.pop("holds")
    assert kwargs == {
        "template_profiles": [profile],
        "platform_name": Platform.META,
        "publisher": "publisher-cls",
        "weeks": {WEEK},
        "job_store": store,
        "wait_for_upload_time": True,
    }
    assert not holds(tasks._publications_dir(profile, Platform.META) / WEEK / "day_1")
    assert store.status(job_id) is JobStatus.DONE


class _ContinuityFakeBaseLLM:
    """
    Records what each `PlanningManager.plan()` call constructed it with, and
    replies with a full week keyed to whatever target week it was given —
    close enough to the real LLM reply shape for `WeekPlan.pin_to_week` to
    accept it.
    """

    instances: list["_ContinuityFakeBaseLLM"] = []

    def __init__(
        self, prompts, previous_storyline, platform_name, model_router, week_start
    ):
        self.previous_storyline = previous_storyline
        self.platform_name = platform_name
        self.model_router = model_router
        self.week_start = week_start
        _ContinuityFakeBaseLLM.instances.append(self)

    def generate_dict_from_prompts(self) -> dict:
        week_key = self.week_start.isoformat()
        return {
            week_key: [
                {
                    "day": n,
                    "posts": [
                        {"title": "Beach day", "caption": "sun", "upload_time": ""}
                    ],
                }
                for n in range(1, 8)
            ]
        }


class _NoopModelRouter:
    def __init__(self, **kwargs):
        self.last_model: tuple[str, str] | None = None

    def initialize_model_classifiers(self, **kwargs):
        pass


@pytest.mark.asyncio
async def test_two_weeks_of_the_same_chapter_each_see_their_own_slice_only(
    profile, store, monkeypatch
):
    """
    Two real `run_plan` calls, week 1 then week 2 of the autouse fixture's
    4-week chapter, through the real `PlanningManager`/`build_previous_storyline`
    — only the LLM boundary (`ModelRouter`/`BaseLLM`/`api_keys`) is faked,
    unlike `_fake_planning_manager` above which replaces `PlanningManager`
    itself and would bypass `build_previous_storyline` entirely, proving
    nothing about the chapter slice actually reaching the prompt.
    """
    _ContinuityFakeBaseLLM.instances = []
    monkeypatch.setattr(planning_manager_module, "ModelRouter", _NoopModelRouter)
    monkeypatch.setattr(planning_manager_module, "BaseLLM", _ContinuityFakeBaseLLM)
    monkeypatch.setattr(
        planning_manager_module.api_keys, "extract_openrouter_keys", lambda: ["key"]
    )
    monkeypatch.setattr(
        planning_manager_module.api_keys, "extract_deepseek_key", lambda: "key"
    )

    week1 = WEEK
    week2 = (date.fromisoformat(WEEK) + timedelta(days=7)).isoformat()

    await tasks.run_plan(
        _plan_job(profile, week=week1),
        store,
        FakeQueue(),
        use_initial_conditions=False,
        repository=repository_for(profile),
        run_id="run1",
    )
    await tasks.run_plan(
        _plan_job(profile, week=week2),
        store,
        FakeQueue(),
        use_initial_conditions=False,
        repository=repository_for(profile),
        run_id="run1",
    )

    week1_llm = next(
        inst
        for inst in _ContinuityFakeBaseLLM.instances
        if inst.week_start.isoformat() == week1
    )
    week2_llm = next(
        inst
        for inst in _ContinuityFakeBaseLLM.instances
        if inst.week_start.isoformat() == week2
    )
    # Week 1 (days 1-7 of the chapter) sees only its own days...
    assert "(day 1)" in week1_llm.previous_storyline
    assert "(day 8)" not in week1_llm.previous_storyline
    # ...and week 2 (days 8-14) sees only its own, never week 1's.
    assert "(day 8)" in week2_llm.previous_storyline
    assert "(day 1)" not in week2_llm.previous_storyline


# ---------------- job_events recording ----------------


def _events(store, job_type: JobType | None = None) -> list[dict]:
    events = store.events_for_run("run1")
    if job_type is None:
        return events
    return [e for e in events if e["type"] == job_type.value]


@pytest.mark.asyncio
async def test_run_plan_records_a_plan_done_event_with_outcome_detail(
    profile, store, monkeypatch
):
    _fake_planning_manager(monkeypatch, profile, [])
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    events = _events(store, JobType.PLAN)
    assert [e["kind"] for e in events] == ["plan_done"]
    assert events[0]["detail"] == {
        "attempt": 1,
        "max_attempts": 5,
        "model": "openrouter/fake-model",
        "used_fallback": False,
        "pinned_corrections": 0,
    }


@pytest.mark.asyncio
async def test_a_plan_the_ai_reviewer_doubted_records_why(profile, store, monkeypatch):
    _fake_planning_manager(monkeypatch, profile, [], review="Day 5 may be off-story.")
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    (event,) = _events(store, JobType.PLAN)
    assert event["detail"]["review"] == "Day 5 may be off-story."


@pytest.mark.asyncio
async def test_run_plan_records_a_plan_reused_event_on_resume(
    profile, store, monkeypatch
):
    _fake_planning_manager(monkeypatch, profile, [])
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )

    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run2",
    )

    assert [e["kind"] for e in store.events_for_run("run2")] == ["plan_reused"]


@pytest.mark.asyncio
async def test_run_plan_records_a_plan_failed_event_with_invalid_attempts(
    profile, store, monkeypatch
):
    class FailingPlanningManager:
        def __init__(self, **kwargs):
            pass

        def plan(self):
            raise planning_manager_module.PlanningFailedError(
                "not JSON", ["not JSON", "still not JSON"]
            )

    monkeypatch.setattr(tasks, "PlanningManager", FailingPlanningManager)

    with pytest.raises(ValueError):
        await tasks.run_plan(
            _plan_job(profile),
            store,
            FakeQueue(),
            use_initial_conditions=True,
            repository=repository_for(profile),
            run_id="run1",
        )

    events = _events(store, JobType.PLAN)
    assert [e["kind"] for e in events] == ["plan_failed"]
    assert events[0]["detail"]["invalid_attempts"] == ["not JSON", "still not JSON"]
    assert "not JSON" in events[0]["detail"]["error"]


@pytest.mark.asyncio
async def test_a_replan_records_image_stale_removed_events(profile, store, monkeypatch):
    monkeypatch.setattr(
        tasks, "PlanningManager", _planning_manager_writing(profile, PLANNING_DAYS)
    )
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    day_1 = tasks._publications_dir(profile, Platform.META) / WEEK / "day_1"
    (day_1 / "beach-day_0.jpeg").write_bytes(b"previously generated")
    (day_1 / "beach-day_1.jpeg").write_bytes(b"previously generated")

    renamed_days = [
        {
            "day": 1,
            "posts": [
                {
                    "title": "Sunset",
                    "caption": "sun",
                    "upload_time": "2026-09-01T10:00:00Z",
                    "images": [
                        {"image_description": "a beach"},
                        {"image_description": "a wave"},
                    ],
                }
            ],
        },
        PLANNING_DAYS[1],
    ]
    _force_replan(profile)
    monkeypatch.setattr(
        tasks, "PlanningManager", _planning_manager_writing(profile, renamed_days)
    )

    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run2",
    )

    events = [
        e for e in store.events_for_run("run2") if e["kind"] == "image_stale_removed"
    ]
    assert len(events) == 2


@pytest.mark.asyncio
async def test_run_generate_image_records_an_image_generated_event(
    profile, store, monkeypatch
):
    queue = FakeQueue()
    image_jobs = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()

    await tasks.run_generate_image(image_jobs[0], store, queue, backend, "run1")

    events = _events(store, JobType.GENERATE_IMAGE)
    assert [e["kind"] for e in events] == ["image_generated"]


@pytest.mark.asyncio
async def test_run_generate_image_records_an_image_reused_event_for_an_existing_file(
    profile, store, monkeypatch
):
    queue = FakeQueue()
    image_jobs = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    job = image_jobs[0]
    job.payload.output_path.parent.mkdir(parents=True, exist_ok=True)
    job.payload.output_path.write_bytes(b"already there")

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    events = _events(store, JobType.GENERATE_IMAGE)
    assert [e["kind"] for e in events] == ["image_reused"]


@pytest.mark.asyncio
async def test_run_generate_image_records_an_image_failed_event(
    profile, store, monkeypatch
):
    queue = FakeQueue()
    image_jobs = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)

    with pytest.raises(RuntimeError):
        await tasks.run_generate_image(
            image_jobs[0], store, queue, FakeBackend(fail=True), "run1"
        )

    events = _events(store, JobType.GENERATE_IMAGE)
    assert [e["kind"] for e in events] == ["image_failed"]
    assert "comfy exploded" in events[0]["detail"]["error"]


@pytest.mark.asyncio
async def test_run_schedule_records_a_schedule_done_event(profile, store, monkeypatch):
    _write_days(profile, Platform.META, WEEK, 1)

    class FakeScheduler:
        def __init__(self, **kwargs):
            self.job_store = kwargs["job_store"]

        async def upload(self) -> None:
            _publish_all(self.job_store, profile, Platform.META, WEEK)

    monkeypatch.setattr(tasks, "PostingScheduler", FakeScheduler)
    job_id = tasks.schedule_job_id(profile, Platform.META, WEEK)
    store.create(job_id, JobType.SCHEDULE, profile.name, Platform.META)
    job = Job(
        id=job_id,
        payload=tasks.ProfileJob(profile=profile, platform=Platform.META, week=WEEK),
    )

    await tasks.run_schedule(job, store, publisher="publisher-cls", run_id="run1")

    events = _events(store, JobType.SCHEDULE)
    assert [e["kind"] for e in events] == ["schedule_done"]


@pytest.mark.asyncio
async def test_run_schedule_records_a_schedule_failed_event(
    profile, store, monkeypatch
):
    class FailingScheduler:
        def __init__(self, **kwargs):
            pass

        async def upload(self) -> None:
            raise RuntimeError("fanvue is down")

    monkeypatch.setattr(tasks, "PostingScheduler", FailingScheduler)
    job_id = tasks.schedule_job_id(profile, Platform.META, WEEK)
    store.create(job_id, JobType.SCHEDULE, profile.name, Platform.META)
    job = Job(
        id=job_id,
        payload=tasks.ProfileJob(profile=profile, platform=Platform.META, week=WEEK),
    )

    with pytest.raises(RuntimeError):
        await tasks.run_schedule(job, store, publisher="publisher-cls", run_id="run1")

    events = _events(store, JobType.SCHEDULE)
    assert [e["kind"] for e in events] == ["schedule_failed"]
    assert "fanvue is down" in events[0]["detail"]["error"]


def test_parse_job_id_recovers_week_from_plan_and_schedule_ids(profile):
    plan_id = tasks.plan_job_id(profile, Platform.META, WEEK)
    schedule_id = tasks.schedule_job_id(profile, Platform.META, WEEK)

    assert tasks.parse_job_id(plan_id) == tasks.ParsedJobId(
        type="plan", profile=profile.name, platform="meta", week=WEEK
    )
    assert tasks.parse_job_id(schedule_id) == tasks.ParsedJobId(
        type="schedule", profile=profile.name, platform="meta", week=WEEK
    )


def test_parse_job_id_recovers_week_from_a_generate_image_id(profile):
    output_path = (
        tasks._publications_dir(profile, Platform.META)
        / WEEK
        / "day_1"
        / "beach-day_0.jpeg"
    )
    image_id = tasks._image_job_id(profile, Platform.META, output_path)

    parsed = tasks.parse_job_id(image_id)

    assert parsed.type == "generate_image"
    assert parsed.profile == profile.name
    assert parsed.platform == "meta"
    assert parsed.week == WEEK


def test_parse_job_id_tolerates_a_legacy_schedule_id_with_no_week():
    """`schedule_job_id` grew its week dimension ahead of `--weeks N`; a real
    DB can still hold `schedule:{profile}:{platform}` rows from before that
    (observed against `.cache/jobs/migrated.db`). These must not crash
    `jobs status`."""
    parsed = tasks.parse_job_id("schedule:laura_vigne:fanvue")

    assert parsed.type == "schedule"
    assert parsed.profile == "laura_vigne"
    assert parsed.platform == "fanvue"
    assert parsed.week == "unknown"


def test_parse_job_id_recovers_week_from_a_story_id(profile):
    story_id = tasks.story_job_id(profile, WEEK)

    parsed = tasks.parse_job_id(story_id)

    assert parsed == tasks.ParsedJobId(
        type="story", profile=profile.name, platform="", week=WEEK
    )


# ---------------- run_story ----------------


def _fake_arc_outcome(profile: Profile, start_week: str) -> ArcOutcome:
    return ArcOutcome(
        profile=profile.name,
        start_week=start_week,
        attempt=1,
        max_attempts=5,
        model="openrouter/fake-model",
        used_fallback=False,
        invalid_attempts=[],
    )


def _fake_chapter_outcome(profile: Profile, start_week: str) -> ChapterOutcome:
    return ChapterOutcome(
        profile=profile.name,
        start_week=start_week,
        attempt=1,
        max_attempts=5,
        model="openrouter/fake-model",
        used_fallback=False,
        invalid_attempts=[],
    )


def _story_job(profile: Profile, week: str = WEEK, remaining_weeks: int = 0) -> Job:
    return Job(
        id=tasks.story_job_id(profile, week),
        payload=tasks.StoryJob(
            profile=profile, week=week, remaining_weeks=remaining_weeks
        ),
    )


def _fake_arc(start_week: str) -> Arc:
    return Arc(
        start_week=start_week,
        weeks=12,
        title="t",
        premise="p",
        goal="g",
        conflict="c",
        starting_point="s",
        ending_point="e",
        summary="sum",
    )


class _GeneratingStoryManager:
    """Both the arc and chapter are "missing" and get generated."""

    instances: list["_GeneratingStoryManager"] = []

    def __init__(self, profile, repository, refresh_model_cache=False):
        self.profile = profile
        self.repository = repository
        _GeneratingStoryManager.instances.append(self)

    def ensure_arc(self, week, force=False, before_save=None):
        arc = _fake_arc(week)
        if before_save is not None:
            before_save(arc)
        return arc, True, _fake_arc_outcome(self.profile, week)

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        chapter = make_chapter(week, weeks=4, arc_start_week=arc.start_week)
        return chapter, True, _fake_chapter_outcome(self.profile, week)


class _ReusingStoryManager:
    """Both the arc and chapter already exist and are simply reused."""

    def __init__(self, profile, repository, refresh_model_cache=False):
        self.profile = profile
        self.repository = repository

    def ensure_arc(self, week, force=False, before_save=None):
        return _fake_arc(week), False, None

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        return make_chapter(week, weeks=4, arc_start_week=arc.start_week), False, None


class _FailingArcStoryManager:
    def __init__(self, profile, repository, refresh_model_cache=False):
        pass

    def ensure_arc(self, week, force=False, before_save=None):
        raise ValueError("arc generation blew up")

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        raise AssertionError("must not be reached if the arc failed")


@pytest.mark.asyncio
async def test_run_story_generates_and_enqueues_plan_jobs_for_every_platform(
    profile, store, monkeypatch
):
    monkeypatch.setattr(tasks, "StoryManager", _GeneratingStoryManager)
    queue = FakeQueue()

    await tasks.run_story(
        _story_job(profile),
        store,
        queue,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert sorted(queue.ids(JobType.PLAN)) == sorted(
        tasks.plan_job_id(profile, platform, WEEK) for platform in Platform
    )
    events = _events(store, JobType.STORY)
    assert [e["kind"] for e in events] == ["arc_done", "chapter_done"]


class _ReviewedChapterStoryManager(_GeneratingStoryManager):
    """Generates a chapter one of whose weeks the AI reviewer doubted."""

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        chapter, generated, outcome = super().ensure_chapter(arc, week, force)
        return (
            chapter,
            generated,
            dataclasses.replace(outcome, reviews={week: "Day 3 skips the conflict."}),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manager", "reviews"),
    [
        (_GeneratingStoryManager, None),
        (_ReviewedChapterStoryManager, {WEEK: "Day 3 skips the conflict."}),
    ],
)
async def test_a_generated_chapter_records_its_outcome_and_any_review(
    profile, store, monkeypatch, manager, reviews
):
    monkeypatch.setattr(tasks, "StoryManager", manager)

    await tasks.run_story(
        _story_job(profile),
        store,
        FakeQueue(),
        repository=repository_for(profile),
        run_id="run1",
    )

    (event,) = [e for e in _events(store, JobType.STORY) if e["kind"] == "chapter_done"]
    outcome = _fake_chapter_outcome(profile, WEEK)
    expected = {
        "start_week": WEEK,
        "attempt": outcome.attempt,
        "model": outcome.model,
        "used_fallback": outcome.used_fallback,
    }
    assert event["detail"] == (expected | {"reviews": reviews} if reviews else expected)


@pytest.mark.asyncio
async def test_run_story_reuses_an_existing_arc_and_chapter(
    profile, store, monkeypatch
):
    monkeypatch.setattr(tasks, "StoryManager", _ReusingStoryManager)
    queue = FakeQueue()

    await tasks.run_story(
        _story_job(profile),
        store,
        queue,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    events = _events(store, JobType.STORY)
    assert [e["kind"] for e in events] == ["arc_reused", "chapter_reused"]


@pytest.mark.asyncio
async def test_run_story_enqueues_the_next_week_when_weeks_remain(
    profile, store, monkeypatch
):
    monkeypatch.setattr(tasks, "StoryManager", _GeneratingStoryManager)
    queue = FakeQueue()

    await tasks.run_story(
        _story_job(profile, remaining_weeks=2),
        store,
        queue,
        repository=repository_for(profile),
        run_id="run1",
    )

    next_week = (date.fromisoformat(WEEK) + timedelta(days=7)).isoformat()
    assert queue.ids(JobType.STORY) == [tasks.story_job_id(profile, next_week)]
    enqueued_payload = [
        j.payload for t, j in queue.enqueued if t == JobType.STORY.value
    ][0]
    assert enqueued_payload.week == next_week
    assert enqueued_payload.remaining_weeks == 1


@pytest.mark.asyncio
async def test_run_story_does_not_enqueue_a_next_week_when_none_remain(
    profile, store, monkeypatch
):
    monkeypatch.setattr(tasks, "StoryManager", _GeneratingStoryManager)
    queue = FakeQueue()

    await tasks.run_story(
        _story_job(profile),  # remaining_weeks defaults to 0
        store,
        queue,
        repository=repository_for(profile),
        run_id="run1",
    )

    assert queue.ids(JobType.STORY) == []


@pytest.mark.asyncio
async def test_a_failed_story_enqueues_no_plan_jobs_and_no_next_week(
    profile, store, monkeypatch
):
    """
    If ensuring the arc (or chapter) fails, nothing below it runs for this
    week: no `plan` jobs for any platform, and no next week's `story` job —
    the same "a failed step blocks what depends on it" rule `--weeks N`
    always had, now enforced at the story level instead of at `plan`.
    """
    monkeypatch.setattr(tasks, "StoryManager", _FailingArcStoryManager)
    queue = FakeQueue()

    with pytest.raises(ValueError, match="arc generation blew up"):
        await tasks.run_story(
            _story_job(profile, remaining_weeks=2),
            store,
            queue,
            repository=repository_for(profile),
            run_id="run1",
        )

    assert queue.ids(JobType.PLAN) == []
    assert queue.ids(JobType.STORY) == []
    events = _events(store, JobType.STORY)
    kinds = [e["kind"] for e in events]
    assert "story_failed" in kinds
    assert "week_not_enqueued" in kinds
    not_enqueued = next(e for e in events if e["kind"] == "week_not_enqueued")
    next_week = (date.fromisoformat(WEEK) + timedelta(days=7)).isoformat()
    assert not_enqueued["detail"]["next_week"] == next_week


@pytest.mark.asyncio
async def test_run_story_job_status_is_done_after_a_successful_run(
    profile, store, monkeypatch
):
    monkeypatch.setattr(tasks, "StoryManager", _GeneratingStoryManager)

    await tasks.run_story(
        _story_job(profile),
        store,
        FakeQueue(),
        repository=repository_for(profile),
        run_id="run1",
    )

    assert store.status(tasks.story_job_id(profile, WEEK)) is JobStatus.DONE


# ---------------- run_schedule + the per-day publications record ----------------


def _write_days(profile, platform, week, days, upload_time="2000-01-01T10:00:00Z"):
    """Lays out publications/{week}/day_N the way `DirectoryManager` does."""
    for day in range(1, days + 1):
        folder = tasks._publications_dir(profile, platform) / week / f"day_{day}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "captions.txt").write_text(f"caption {day}", encoding="utf-8")
        (folder / "upload_times.txt").write_text(upload_time, encoding="utf-8")
        (folder / "pic.jpeg").write_bytes(b"jpeg")


def _publish_all(job_store, profile, platform, week):
    for folder in (tasks._publications_dir(profile, platform) / week).glob("day_*"):
        job_store.mark_published(profile.name, platform, week, folder.name)


class FakeMetaPublisher:
    """Stands in for MetaPublisher: records captions, never touches the network."""

    captions: list[str] = []

    def __init__(self, profile):
        pass

    async def upload_publication(self, image_paths, caption, upload_time):
        FakeMetaPublisher.captions.append(caption)
        return {"instagram": {"id": f"ig-{caption}"}}


def _schedule_job(profile, platform=Platform.META):
    return Job(
        id=tasks.schedule_job_id(profile, platform, WEEK),
        payload=tasks.ProfileJob(profile=profile, platform=platform, week=WEEK),
    )


@pytest.mark.asyncio
async def test_run_schedule_fails_and_names_the_days_left_unpublished(
    profile, store, monkeypatch
):
    _write_days(profile, Platform.META, WEEK, 3)

    class HalfScheduler:
        def __init__(self, **kwargs):
            self.job_store = kwargs["job_store"]

        async def upload(self) -> None:
            self.job_store.mark_published(profile.name, Platform.META, WEEK, "day_1")
            self.job_store.mark_publishing(profile.name, Platform.META, WEEK, "day_2")
            self.job_store.mark_publication_failed(
                profile.name, Platform.META, WEEK, "day_2", "meta is down"
            )

    monkeypatch.setattr(tasks, "PostingScheduler", HalfScheduler)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    with pytest.raises(tasks.PublicationIncomplete):
        await tasks.run_schedule(job, store, publisher="publisher-cls", run_id="run1")

    assert store.status(job.id) is JobStatus.FAILED
    events = _events(store, JobType.SCHEDULE)
    assert [e["kind"] for e in events] == ["schedule_failed"]
    assert "day_2, day_3" in events[0]["detail"]["error"]


@pytest.mark.asyncio
async def test_run_schedule_fails_when_the_week_has_no_day_folders(profile, store):
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    with pytest.raises(tasks.PublicationIncomplete):
        await tasks.run_schedule(job, store, publisher=FakeMetaPublisher, run_id="run1")

    assert store.status(job.id) is JobStatus.FAILED


@pytest.mark.asyncio
async def test_a_schedule_killed_mid_week_does_not_publish_its_days_again(
    profile, store
):
    """The restart bug this record exists for: a `schedule` left `running`
    is enqueued again by the next `jobs run`; it must only publish the days
    that had not gone out yet."""
    FakeMetaPublisher.captions = []
    _write_days(profile, Platform.META, WEEK, 3)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)
    store.mark_running(job.id)
    store.mark_published(profile.name, Platform.META, WEEK, "day_1", "ig-1")
    store.mark_published(profile.name, Platform.META, WEEK, "day_2", "ig-2")

    assert (
        store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)
        is JobStatus.RUNNING
    )
    await tasks.run_schedule(job, store, publisher=FakeMetaPublisher, run_id="run1")

    assert FakeMetaPublisher.captions == ["caption 3"]
    assert store.status(job.id) is JobStatus.DONE
    assert store.published_days(profile.name, Platform.META, WEEK) == {
        "day_1",
        "day_2",
        "day_3",
    }


@pytest.mark.asyncio
async def test_a_replanned_week_skips_the_days_it_already_published(profile, store):
    """A re-plan changes the planning hash, so `create` resets the `schedule`
    to pending; the days already published are still skipped because the
    record's key has no hash in it."""
    FakeMetaPublisher.captions = []
    _write_days(profile, Platform.META, WEEK, 2)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    store.mark_done(job.id)
    store.mark_published(profile.name, Platform.META, WEEK, "day_1", "ig-1")

    assert (
        store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META, "plan-b")
        is JobStatus.PENDING
    )
    await tasks.run_schedule(job, store, publisher=FakeMetaPublisher, run_id="run1")

    assert FakeMetaPublisher.captions == ["caption 2"]


# ---------------- schedule without waiting for future days ----------------

FUTURE = "2999-01-01T10:00:00Z"
PAST = "2000-01-01T10:00:00Z"


def _set_upload_time(profile, platform, week, day, upload_time):
    folder = tasks._publications_dir(profile, platform) / week / f"day_{day}"
    (folder / "upload_times.txt").write_text(upload_time, encoding="utf-8")


def _never_sleep_until_a_future_day(monkeypatch):
    async def never_sleep(self, scheduled):
        assert scheduled <= datetime.now(scheduled.tzinfo), "slept for a future day"

    monkeypatch.setattr(tasks.PostingScheduler, "_wait_for_time", never_sleep)


@pytest.mark.asyncio
async def test_without_waiting_a_schedule_publishes_due_days_and_stays_pending(
    profile, store, monkeypatch
):
    FakeMetaPublisher.captions = []
    _never_sleep_until_a_future_day(monkeypatch)
    _write_days(profile, Platform.META, WEEK, 3)
    _set_upload_time(profile, Platform.META, WEEK, 3, FUTURE)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(
        job,
        store,
        publisher=FakeMetaPublisher,
        run_id="run1",
        wait_for_upload_time=False,
    )

    assert FakeMetaPublisher.captions == ["caption 1", "caption 2"]
    assert store.status(job.id) is JobStatus.PENDING
    assert store.publication_status(profile.name, Platform.META, WEEK, "day_3") is None
    assert _events(store, JobType.SCHEDULE) == []

    # A later run, once the last day is due, publishes only that day.
    _set_upload_time(profile, Platform.META, WEEK, 3, PAST)
    await tasks.run_schedule(
        job,
        store,
        publisher=FakeMetaPublisher,
        run_id="run2",
        wait_for_upload_time=False,
    )

    assert FakeMetaPublisher.captions == ["caption 1", "caption 2", "caption 3"]
    assert store.status(job.id) is JobStatus.DONE
    assert [e["kind"] for e in store.events_for_run("run2")] == ["schedule_done"]


@pytest.mark.asyncio
async def test_without_waiting_a_failed_due_day_still_fails_the_schedule(
    profile, store, monkeypatch
):
    class FailingMetaPublisher:
        def __init__(self, profile):
            pass

        async def upload_publication(self, image_paths, caption, upload_time):
            raise RuntimeError("meta is down")

    _never_sleep_until_a_future_day(monkeypatch)
    _write_days(profile, Platform.META, WEEK, 2)
    _set_upload_time(profile, Platform.META, WEEK, 2, FUTURE)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    with pytest.raises(tasks.PublicationIncomplete):
        await tasks.run_schedule(
            job,
            store,
            publisher=FailingMetaPublisher,
            run_id="run1",
            wait_for_upload_time=False,
        )

    assert store.status(job.id) is JobStatus.FAILED
    events = _events(store, JobType.SCHEDULE)
    assert [e["kind"] for e in events] == ["schedule_failed"]
    assert "day_1, day_2" in events[0]["detail"]["error"]


@pytest.mark.asyncio
async def test_by_default_a_schedule_still_waits_for_each_upload_time(
    profile, store, monkeypatch
):
    FakeMetaPublisher.captions = []
    waited: list[datetime] = []

    async def record_wait(self, scheduled):
        waited.append(scheduled)

    monkeypatch.setattr(tasks.PostingScheduler, "_wait_for_time", record_wait)
    _write_days(profile, Platform.META, WEEK, 2)
    _set_upload_time(profile, Platform.META, WEEK, 2, FUTURE)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(job, store, publisher=FakeMetaPublisher, run_id="run1")

    assert FakeMetaPublisher.captions == ["caption 1", "caption 2"]
    assert [w.year for w in waited] == [2000, 2999]
    assert store.status(job.id) is JobStatus.DONE


@pytest.mark.asyncio
async def test_without_waiting_a_failed_fanvue_week_still_fails(
    profile, store, monkeypatch
):
    """Fanvue sends the whole week at once, so its future days missing means
    the upload failed, not that they are waiting for their time."""

    class BrokenScheduler:
        def __init__(self, **kwargs):
            pass

        async def upload(self) -> None:
            pass  # e.g. the Fanvue API was down: nothing got published

    monkeypatch.setattr(tasks, "PostingScheduler", BrokenScheduler)
    _write_days(profile, Platform.FANVUE, WEEK, 2, upload_time=FUTURE)
    job = _schedule_job(profile, Platform.FANVUE)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.FANVUE)

    with pytest.raises(tasks.PublicationIncomplete):
        await tasks.run_schedule(
            job,
            store,
            publisher="publisher-cls",
            run_id="run1",
            wait_for_upload_time=False,
        )

    assert store.status(job.id) is JobStatus.FAILED
    assert [e["kind"] for e in _events(store, JobType.SCHEDULE)] == ["schedule_failed"]


@pytest.mark.asyncio
async def test_a_day_that_becomes_due_during_the_run_waits_instead_of_failing(
    profile, store, monkeypatch
):
    """The run decides what is due once, when it starts: a day whose time
    arrives while earlier days upload is left for the next run, not
    counted as a failure."""
    _write_days(profile, Platform.META, WEEK, 1)
    soon = datetime.now(timezone.utc) + timedelta(seconds=1)
    _set_upload_time(profile, Platform.META, WEEK, 1, soon.isoformat())

    class SlowScheduler:
        def __init__(self, **kwargs):
            pass

        async def upload(self) -> None:
            # Day 1 was not due when the run started, so nothing is posted;
            # by the time the run checks the week, it is.
            while datetime.now(timezone.utc) <= soon:
                await asyncio.sleep(0.05)

    monkeypatch.setattr(tasks, "PostingScheduler", SlowScheduler)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(
        job,
        store,
        publisher="publisher-cls",
        run_id="run1",
        wait_for_upload_time=False,
    )

    assert store.status(job.id) is JobStatus.PENDING
    assert _events(store, JobType.SCHEDULE) == []


# ---------------- re-enqueueing the in-progress week's schedule ----------------

WEDNESDAY = date(2026, 12, 16)
THIS_MONDAY = "2026-12-14"
LAST_MONDAY = "2026-12-07"


@pytest.mark.asyncio
async def test_unfinished_schedules_of_the_week_in_progress_are_enqueued_again(
    profile, store
):
    meta_id = tasks.schedule_job_id(profile, Platform.META, THIS_MONDAY)
    fanvue_id = tasks.schedule_job_id(profile, Platform.FANVUE, THIS_MONDAY)
    last_week_id = tasks.schedule_job_id(profile, Platform.META, LAST_MONDAY)
    store.create(meta_id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    store.mark_failed(meta_id, "meta is down")
    store.create(fanvue_id, JobType.SCHEDULE, profile.name, Platform.FANVUE, "plan-b")
    store.mark_running(fanvue_id)
    store.create(last_week_id, JobType.SCHEDULE, profile.name, Platform.META, "x")
    store.mark_failed(last_week_id, "old failure")
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules([profile], store, queue, WEDNESDAY)

    assert sorted(queue.ids(JobType.SCHEDULE)) == sorted([meta_id, fanvue_id])
    payloads = [job.payload for _, job in queue.enqueued]
    assert {(p.platform, p.week) for p in payloads} == {
        (Platform.META, THIS_MONDAY),
        (Platform.FANVUE, THIS_MONDAY),
    }
    assert store.status(meta_id) is JobStatus.PENDING
    assert store.params_hash(meta_id) == "plan-a"
    assert store.status(last_week_id) is JobStatus.FAILED


@pytest.mark.asyncio
async def test_done_or_never_planned_schedules_are_not_enqueued_again(profile, store):
    meta_id = tasks.schedule_job_id(profile, Platform.META, THIS_MONDAY)
    store.create(meta_id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    store.mark_done(meta_id)
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules([profile], store, queue, WEDNESDAY)

    assert queue.enqueued == []
    assert store.status(meta_id) is JobStatus.DONE


@pytest.mark.asyncio
async def test_on_a_monday_the_week_in_progress_is_left_to_the_planning_chain(
    profile, store
):
    """On Monday the planning target week is the week that starts today, so
    its `schedule` is enqueued by its own story -> plan -> images chain;
    enqueueing it here too would run two `schedule` jobs for one week."""
    meta_id = tasks.schedule_job_id(profile, Platform.META, THIS_MONDAY)
    store.create(meta_id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    store.mark_failed(meta_id, "meta is down")
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules(
        [profile], store, queue, date.fromisoformat(THIS_MONDAY)
    )

    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_planned_week_in_progress_without_a_schedule_resumes_its_images(
    profile, store
):
    """ComfyUI down through Monday: the week was planned the week before but
    its images never finished, so its `schedule` (enqueued only once every
    image exists) has no row yet, and from Tuesday on the planning chain
    targets the next week. Enqueueing its `plan` again reuses the saved plan
    (a started week is never re-planned) and fans out only the missing
    images. A week never planned, or whose plan failed, is left alone."""
    meta_plan = tasks.plan_job_id(profile, Platform.META, THIS_MONDAY)
    fanvue_plan = tasks.plan_job_id(profile, Platform.FANVUE, THIS_MONDAY)
    store.create(meta_plan, JobType.PLAN, profile.name, Platform.META, "plan-a")
    store.mark_done(meta_plan)
    store.create(fanvue_plan, JobType.PLAN, profile.name, Platform.FANVUE, "plan-b")
    store.mark_failed(fanvue_plan, "model said no")
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules([profile], store, queue, WEDNESDAY)

    assert queue.ids(JobType.PLAN) == [meta_plan]
    assert queue.ids(JobType.SCHEDULE) == []
    (job,) = [job for _, job in queue.enqueued]
    assert (job.payload.platform, job.payload.week) == (Platform.META, THIS_MONDAY)
    assert store.status(meta_plan) is JobStatus.DONE


# ---------------- seed_publications (temporary, removed after the first deploy) ----------------

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def _write_upload_times(profile, platform, week, upload_times):
    for day, upload_time in enumerate(upload_times, start=1):
        folder = tasks._publications_dir(profile, platform) / week / f"day_{day}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "upload_times.txt").write_text(upload_time, encoding="utf-8")


def _schedule_with_status(store, profile, platform, week, status):
    job_id = tasks.schedule_job_id(profile, platform, week)
    store.create(job_id, JobType.SCHEDULE, profile.name, platform)
    if status is JobStatus.RUNNING:
        store.mark_running(job_id)
    elif status is JobStatus.DONE:
        store.mark_done(job_id)


def test_seed_publications_records_past_due_days_of_started_schedules(profile, store):
    week = "2026-11-23"
    _write_upload_times(
        profile,
        Platform.META,
        week,
        ["2026-11-23T18:00:00Z", "2026-11-26T18:00:00Z", "2026-11-28T18:00:00Z"],
    )
    _schedule_with_status(store, profile, Platform.META, week, JobStatus.RUNNING)

    seeded = tasks.seed_publications(store, [profile], now=NOW)

    assert seeded == [
        ("haru", Platform.META, week, "day_1"),
        ("haru", Platform.META, week, "day_2"),
    ]
    assert store.published_days("haru", Platform.META, week) == {"day_1", "day_2"}
    row = store.publication("haru", Platform.META, week, "day_1")
    assert row["note"] == "seeded"
    assert row["platform_post_id"] is None
    assert store.publication_status("haru", Platform.META, week, "day_3") is None


def test_seed_publications_ignores_weeks_whose_schedule_never_started(profile, store):
    """A pending `schedule` (e.g. after `--skip-schedule`) never published
    anything: marking its past days would lose them."""
    week = "2026-11-23"
    _write_upload_times(profile, Platform.FANVUE, week, ["2026-11-23T18:00:00Z"])
    _schedule_with_status(store, profile, Platform.FANVUE, week, JobStatus.PENDING)

    assert tasks.seed_publications(store, [profile], now=NOW) == []
    assert store.published_days("haru", Platform.FANVUE, week) == set()


def test_seed_publications_never_overwrites_a_day_that_already_has_a_row(
    profile, store
):
    week = "2026-11-23"
    _write_upload_times(
        profile, Platform.META, week, ["2026-11-23T18:00:00Z", "2026-11-24T18:00:00Z"]
    )
    _schedule_with_status(store, profile, Platform.META, week, JobStatus.DONE)
    store.mark_publishing("haru", Platform.META, week, "day_1")

    first = tasks.seed_publications(store, [profile], now=NOW)
    second = tasks.seed_publications(store, [profile], now=NOW)

    assert first == [("haru", Platform.META, week, "day_2")]
    assert second == []
    assert (
        store.publication_status("haru", Platform.META, week, "day_1")
        is PublicationStatus.PUBLISHING
    )


def test_seed_publications_marks_every_fanvue_day_already_scheduled(profile, store):
    """The old code sent the whole Fanvue week at once (future days with
    `publishAt`), so a started Fanvue schedule has every day already on
    Fanvue: seeding only the past days would schedule the future ones twice."""
    week = "2026-11-23"
    _write_upload_times(
        profile,
        Platform.FANVUE,
        week,
        ["2026-11-23T18:00:00Z", "2026-11-28T18:00:00Z"],
    )
    _schedule_with_status(store, profile, Platform.FANVUE, week, JobStatus.DONE)

    seeded = tasks.seed_publications(store, [profile], now=NOW)

    assert seeded == [
        ("haru", Platform.FANVUE, week, "day_1"),
        ("haru", Platform.FANVUE, week, "day_2"),
    ]
    assert store.publication("haru", Platform.FANVUE, week, "day_2")["note"] == (
        "seeded"
    )


# ---------------- arc approval gate ----------------


@pytest.fixture
def gate_on(monkeypatch):
    monkeypatch.setattr(settings, "story_approval_required", True)
    monkeypatch.setattr(settings, "story_approval_lead_weeks", 2)


def _week(offset: int) -> str:
    return (date.fromisoformat(WEEK) + timedelta(weeks=offset)).isoformat()


class _RecordingStoryManager:
    """Reuses the 12-week arc from `WEEK` the autouse fixture writes, unless
    forced (a regeneration); the arc after it is generated."""

    calls: list[tuple[str, bool]] = []
    fail_ahead = False
    fail_save = False
    saved: list[str] = []

    def __init__(self, profile, repository, refresh_model_cache=False):
        self.profile = profile

    def ensure_arc(self, week, force=False, before_save=None):
        _RecordingStoryManager.calls.append((week, force))
        if _RecordingStoryManager.fail_ahead and week >= _week(12):
            raise ValueError("model said no")
        if force or week >= _week(12):
            start = WEEK if week < _week(12) else _week(12)
            arc = _fake_arc(start)
            if before_save is not None:
                before_save(arc)
            if _RecordingStoryManager.fail_save:
                raise OSError("No space left on device")
            _RecordingStoryManager.saved.append(arc.start_week)
            return arc, True, _fake_arc_outcome(self.profile, week)
        return _fake_arc(WEEK), False, None

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        return make_chapter(week, weeks=4, arc_start_week=arc.start_week), False, None


@pytest.fixture
def recording_manager(monkeypatch, profile):
    # Chapters cover every week of the arc, so only arcs are asked ahead.
    write_chapter(profile, _week(4), weeks=4)
    write_chapter(profile, _week(8), weeks=4)
    _RecordingStoryManager.calls = []
    _RecordingStoryManager.fail_ahead = False
    _RecordingStoryManager.fail_save = False
    _RecordingStoryManager.saved = []
    monkeypatch.setattr(tasks, "StoryManager", _RecordingStoryManager)
    return _RecordingStoryManager


async def _story(profile, store, queue, week=WEEK, remaining_weeks=0, retry_after=None):
    await tasks.run_story(
        _story_job(profile, week=week, remaining_weeks=remaining_weeks),
        store,
        queue,
        repository=repository_for(profile),
        run_id="run1",
        llm_retry_after=retry_after,
    )


@pytest.mark.asyncio
async def test_a_generated_arc_holds_its_week_until_it_is_approved(
    profile, store, monkeypatch, gate_on
):
    monkeypatch.setattr(tasks, "StoryManager", _GeneratingStoryManager)
    queue = FakeQueue()

    await _story(profile, store, queue, remaining_weeks=1)

    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["profile"], pending["subject"]) == (
        "arc",
        profile.name,
        WEEK,
    )
    assert queue.enqueued == []  # no plans, no next week
    assert store.status(tasks.story_job_id(profile, WEEK)) is JobStatus.PENDING
    assert [e["kind"] for e in _events(store, JobType.STORY)] == ["arc_done"]

    approvals.decide(store, pending["id"], approve=True, by="cli")
    monkeypatch.setattr(tasks, "StoryManager", _ReusingStoryManager)
    await _story(profile, store, queue, remaining_weeks=1)

    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    assert queue.ids(JobType.STORY) == [
        tasks.story_job_id(
            profile, (date.fromisoformat(WEEK) + timedelta(weeks=1)).isoformat()
        )
    ]
    assert store.status(tasks.story_job_id(profile, WEEK)) is JobStatus.DONE


@pytest.mark.asyncio
async def test_a_rejected_arc_is_generated_again_and_asked_again(
    profile, store, monkeypatch, gate_on, recording_manager
):
    first = approvals.request_arc_approval(store, profile.name, _fake_arc(WEEK))
    approvals.decide(store, first, approve=False, by="telegram")
    queue = FakeQueue()

    await _story(profile, store, queue)

    assert recording_manager.calls == [(WEEK, False), (WEEK, True)]
    assert queue.enqueued == []
    (pending,) = store.pending_approvals()
    assert pending["id"] != first


@pytest.mark.asyncio
async def test_an_arc_nobody_was_asked_about_goes_through_the_gate(
    profile, store, monkeypatch, gate_on
):
    monkeypatch.setattr(tasks, "StoryManager", _ReusingStoryManager)
    queue = FakeQueue()

    await _story(profile, store, queue)

    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    assert store.pending_approvals() == []


@pytest.mark.asyncio
async def test_near_the_end_of_an_arc_the_next_one_is_generated_and_asked_ahead(
    profile, store, gate_on, recording_manager
):
    """With STORY_APPROVAL_LEAD_WEEKS=2, planning one of the arc's last two
    weeks also generates the next arc, so its approval is asked weeks before
    its first week has to be planned. The current week is not held."""
    next_week = _week(12)
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(10))

    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    assert recording_manager.calls == [(_week(10), False), (next_week, False)]
    (pending,) = store.pending_approvals()
    assert pending["subject"] == next_week
    ahead = [
        e
        for e in _events(store)
        if e["job_id"] == tasks.story_job_id(profile, next_week)
    ]
    assert [e["kind"] for e in ahead] == ["arc_done"]


@pytest.mark.asyncio
async def test_the_next_arc_is_not_generated_while_the_current_one_has_weeks_left(
    profile, store, gate_on, recording_manager
):
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(9))

    assert recording_manager.calls == [(_week(9), False)]


@pytest.mark.asyncio
async def test_a_failed_next_arc_is_notified_and_retried_only_after_the_retry_wait(
    profile, store, gate_on, recording_manager
):
    recording_manager.fail_ahead = True
    next_week = _week(12)
    queue = FakeQueue()

    for _ in range(2):
        await _story(
            profile, store, queue, week=_week(11), retry_after=timedelta(hours=1)
        )

    assert len(queue.ids(JobType.PLAN)) == 2 * len(list(Platform))
    assert recording_manager.calls.count((next_week, False)) == 1
    failures = [e for e in _events(store) if e["kind"] == "story_failed"]
    assert [e["job_id"] for e in failures] == [tasks.story_job_id(profile, next_week)]
    assert store.status(tasks.story_job_id(profile, _week(11))) is JobStatus.DONE


@pytest.mark.asyncio
async def test_an_arc_whose_approval_request_fails_is_not_written(
    profile, store, gate_on, recording_manager, monkeypatch
):
    """The approval is requested before the arc is written, so an arc on
    disk always has its request: a failing request never leaves an arc that
    the next run would reuse and take as approved."""
    first = approvals.request_arc_approval(store, profile.name, _fake_arc(WEEK))
    approvals.decide(store, first, approve=False, by="cli")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(approvals, "request_arc_approval", locked)
    queue = FakeQueue()

    with pytest.raises(sqlite3.OperationalError):
        await _story(profile, store, queue)

    assert recording_manager.saved == []
    assert queue.enqueued == []


def _undone(store, kind: str, profile: str, subject: str) -> dict:
    """The latest request of a slot, checked to be one the pipeline took back
    because what it asked about was never saved: rejected by `pipeline`,
    nothing waiting, and no notice left to send."""
    latest = store.latest_approval(kind, profile, subject)
    assert latest is not None
    assert (latest["status"], latest["decided_by"]) == ("rejected", "pipeline")
    assert store.pending_approvals() == []
    assert store.unsent_notices() == []
    return latest


@pytest.mark.asyncio
async def test_a_regenerated_arc_whose_save_fails_keeps_the_rejection(
    profile, store, gate_on, recording_manager
):
    """The request is made before the arc is written; when the write then
    fails, the request is taken back, so approving it could never release
    the rejected arc still on disk."""
    first = approvals.request_arc_approval(store, profile.name, _fake_arc(WEEK))
    approvals.decide(store, first, approve=False, by="telegram")
    recording_manager.fail_save = True
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _story(profile, store, queue)

    assert recording_manager.calls == [(WEEK, False), (WEEK, True)]
    assert recording_manager.saved == []
    assert _undone(store, "arc", profile.name, WEEK)["id"] != first
    assert approvals.is_rejected(store, approvals.ARC, profile.name, WEEK)
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_next_arc_whose_save_fails_is_not_left_waiting(
    profile, store, gate_on, recording_manager
):
    recording_manager.fail_save = True
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(11))

    assert recording_manager.calls == [(_week(11), False), (_week(12), False)]
    _undone(store, "arc", profile.name, _week(12))
    assert approvals.is_rejected(store, approvals.ARC, profile.name, _week(12))
    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))


@pytest.mark.asyncio
async def test_a_rejected_next_arc_is_generated_again_ahead(
    profile, store, gate_on, recording_manager
):
    write_arc(profile, _week(12), weeks=12)
    rejected = approvals.request_arc_approval(store, profile.name, _fake_arc(_week(12)))
    approvals.decide(store, rejected, approve=False, by="telegram")
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(11))

    assert recording_manager.calls == [(_week(11), False), (_week(12), True)]
    (pending,) = store.pending_approvals()
    assert pending["subject"] == _week(12) and pending["id"] != rejected


@pytest.mark.asyncio
async def test_a_next_arc_still_waiting_is_not_asked_again(
    profile, store, gate_on, recording_manager
):
    write_arc(profile, _week(12), weeks=12)
    waiting = approvals.request_arc_approval(store, profile.name, _fake_arc(_week(12)))
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(11))

    assert recording_manager.calls == [(_week(11), False)]
    assert [row["id"] for row in store.pending_approvals()] == [waiting]


@pytest.mark.asyncio
async def test_an_unreadable_next_arc_never_fails_the_week_being_planned(
    profile, store, gate_on, recording_manager, monkeypatch
):
    queue = FakeQueue()
    repository = repository_for(profile)

    def broken(profile, week):
        if week >= _week(12):
            raise ValueError("bad arc file")
        return _fake_arc(WEEK)

    monkeypatch.setattr(repository, "get_arc_covering", broken)

    await tasks.run_story(
        _story_job(profile, week=_week(11)),
        store,
        queue,
        repository=repository,
        run_id="run1",
    )

    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    assert [e["kind"] for e in _events(store) if e["kind"] == "story_failed"] == [
        "story_failed"
    ]


# ---------------- chapter brief approval ----------------


class _BriefStoryManager:
    """Reuses the arc from `WEEK`; writes chapter briefs through the real
    repository and pretends to write chapters."""

    calls: list[tuple[str, str, bool]] = []
    fail_briefs = False
    fail_save = False

    def __init__(self, profile, repository, refresh_model_cache=False):
        self.profile = profile
        self.repository = repository

    def ensure_arc(self, week, force=False, before_save=None):
        return _fake_arc(WEEK), False, None

    def ensure_chapter_brief(self, arc, week, force=False, before_save=None):
        _BriefStoryManager.calls.append(("brief", week, force))
        if _BriefStoryManager.fail_briefs:
            raise RuntimeError("model down")
        existing = self.repository.get_chapter_brief_covering(self.profile, week)
        if existing is not None and not force:
            return existing, False, None
        start = existing.start_week if existing is not None else week
        brief = make_chapter_brief(start, weeks=4, arc_start_week=arc.start_week)
        if before_save is not None:
            before_save(brief)
        if _BriefStoryManager.fail_save:
            raise OSError("No space left on device")
        self.repository.save_chapter_brief(self.profile, brief, replace=force)
        return brief, True, _fake_chapter_outcome(self.profile, start)

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        existing = self.repository.get_chapter_covering(self.profile, week)
        if existing is not None and existing.has_week(week) and not force:
            return existing, False, None
        _BriefStoryManager.calls.append(("chapter", week, force))
        chapter = make_chapter(week, weeks=4, arc_start_week=arc.start_week)
        return chapter, True, _fake_chapter_outcome(self.profile, week)

    def ensure_week_brief(self, arc, week, force=False, before_save=None):
        _BriefStoryManager.calls.append(("week_brief", week, force))
        if _BriefStoryManager.fail_briefs:
            raise RuntimeError("model down")
        existing = self.repository.get_week_brief(self.profile, week)
        if existing is not None and not force:
            return existing, False, None
        chapter_brief = self.repository.get_chapter_brief_covering(self.profile, week)
        brief = make_week_brief(
            week,
            chapter_start_week=chapter_brief.start_week,
            arc_start_week=arc.start_week,
        )
        if before_save is not None:
            before_save(brief)
        if _BriefStoryManager.fail_save:
            raise OSError("No space left on device")
        self.repository.save_week_brief(self.profile, brief, replace=force)
        return brief, True, _fake_chapter_outcome(self.profile, week)

    def write_chapter_week(self, arc, week, before_save=None, rewrite=False):
        _BriefStoryManager.calls.append(("week", week, False))
        brief = self.repository.get_chapter_brief_covering(self.profile, week)
        existing = self.repository.get_chapter_covering(self.profile, week)
        written = existing.written_weeks if existing is not None else 0
        full = make_chapter(brief.start_week, weeks=4, arc_start_week=arc.start_week)
        chapter = full.model_copy(update={"days": full.days[: (written + 1) * 7]})
        assert chapter.days[-7].date == week
        self.repository.save_chapter(self.profile, chapter)
        return chapter, _fake_chapter_outcome(self.profile, week)


@pytest.fixture
def brief_manager(monkeypatch):
    _BriefStoryManager.calls = []
    _BriefStoryManager.fail_briefs = False
    _BriefStoryManager.fail_save = False
    monkeypatch.setattr(tasks, "StoryManager", _BriefStoryManager)
    return _BriefStoryManager


@pytest.mark.asyncio
async def test_a_generated_chapter_brief_holds_its_week_until_it_is_approved(
    profile, store, gate_on, brief_manager
):
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(4))

    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("chapter_brief", _week(4))
    assert brief_manager.calls == [("brief", _week(4), False)]
    assert queue.enqueued == []
    assert store.status(tasks.story_job_id(profile, _week(4))) is JobStatus.PENDING
    brief_events = [e for e in _events(store) if e["kind"] == "chapter_done"]
    assert [e["detail"]["stage"] for e in brief_events] == ["brief"]

    approvals.decide(store, pending["id"], approve=True, by="cli")
    await _story(profile, store, queue, week=_week(4))

    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("week_brief", _week(4))
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_rejected_chapter_brief_is_generated_again_and_asked_again(
    profile, store, gate_on, brief_manager
):
    brief = write_chapter_brief(profile, _week(4), weeks=4)
    rejected = approvals.request_chapter_brief_approval(store, profile.name, brief)
    approvals.decide(store, rejected, approve=False, by="telegram")
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(4))

    assert brief_manager.calls == [
        ("brief", _week(4), False),
        ("brief", _week(4), True),
    ]
    (pending,) = store.pending_approvals()
    assert pending["kind"] == "chapter_brief" and pending["id"] != rejected
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_regenerated_chapter_brief_whose_save_fails_keeps_the_rejection(
    profile, store, gate_on, brief_manager
):
    """Approving a request whose brief was never saved would let the next
    run write the days from the rejected brief still on disk."""
    brief = write_chapter_brief(profile, _week(4), weeks=4)
    rejected = approvals.request_chapter_brief_approval(store, profile.name, brief)
    approvals.decide(store, rejected, approve=False, by="telegram")
    brief_manager.fail_save = True
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _story(profile, store, queue, week=_week(4))

    assert _undone(store, "chapter_brief", profile.name, _week(4))["id"] != rejected
    assert approvals.is_rejected(store, approvals.CHAPTER_BRIEF, profile.name, _week(4))
    assert ("chapter", _week(4), False) not in brief_manager.calls
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_rejected_chapter_brief_ahead_whose_save_fails_keeps_the_rejection(
    profile, store, gate_on, brief_manager
):
    brief = write_chapter_brief(profile, _week(4), weeks=4)
    rejected = approvals.request_chapter_brief_approval(store, profile.name, brief)
    approvals.decide(store, rejected, approve=False, by="telegram")
    brief_manager.fail_save = True
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(2))

    assert ("brief", _week(4), True) in brief_manager.calls
    assert _undone(store, "chapter_brief", profile.name, _week(4))["id"] != rejected
    assert approvals.is_rejected(store, approvals.CHAPTER_BRIEF, profile.name, _week(4))
    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))


@pytest.mark.asyncio
async def test_the_next_chapter_brief_is_generated_and_asked_ahead(
    profile, store, gate_on, brief_manager
):
    """The autouse chapter covers `WEEK` to `WEEK + 3`: planning `WEEK + 2`
    asks for the brief of the chapter starting `WEEK + 4` ahead of time."""
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(2))

    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    assert ("brief", _week(4), False) in brief_manager.calls
    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("chapter_brief", _week(4))


@pytest.mark.asyncio
async def test_a_rejected_chapter_brief_ahead_is_generated_again_and_asked_again(
    profile, store, gate_on, brief_manager
):
    brief = write_chapter_brief(profile, _week(4), weeks=4)
    rejected = approvals.request_chapter_brief_approval(store, profile.name, brief)
    approvals.decide(store, rejected, approve=False, by="telegram")
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(2))

    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    assert ("brief", _week(4), True) in brief_manager.calls
    (pending,) = store.pending_approvals()
    assert pending["kind"] == "chapter_brief" and pending["id"] != rejected


@pytest.mark.asyncio
async def test_a_failed_chapter_brief_ahead_is_notified_and_retried_only_after_the_wait(
    profile, store, gate_on, brief_manager
):
    brief_manager.fail_briefs = True
    queue = FakeQueue()

    for _ in range(2):
        await _story(
            profile, store, queue, week=_week(2), retry_after=timedelta(hours=1)
        )

    assert len(queue.ids(JobType.PLAN)) == 2 * len(list(Platform))
    assert brief_manager.calls.count(("brief", _week(4), False)) == 1
    failures = [e for e in _events(store) if e["kind"] == "story_failed"]
    assert [e["job_id"] for e in failures] == [tasks.story_job_id(profile, _week(4))]
    assert store.status(tasks.story_job_id(profile, _week(2))) is JobStatus.DONE


@pytest.mark.asyncio
async def test_with_the_gate_off_a_chapter_is_written_without_a_separate_brief_step(
    profile, store, brief_manager
):
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(4))

    assert brief_manager.calls == [("chapter", _week(4), False)]
    assert store.pending_approvals() == []


# ---------------- week brief approval ----------------


@pytest.mark.asyncio
async def test_a_week_waits_for_its_week_brief_and_is_written_once_approved(
    profile, store, gate_on, brief_manager
):
    write_chapter_brief(profile, _week(4), weeks=4)  # nobody asked: approved
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(4))

    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("week_brief", _week(4))
    assert ("week", _week(4), False) not in brief_manager.calls
    assert queue.enqueued == []
    stages = [e["detail"].get("stage") for e in _events(store)]
    assert stages.count("week_brief") == 1

    approvals.decide(store, pending["id"], approve=True, by="telegram")
    await _story(profile, store, queue, week=_week(4))

    assert ("week", _week(4), False) in brief_manager.calls
    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))
    chapter = repository_for(profile).get_chapter_covering(profile, _week(4))
    assert chapter.written_weeks == 1
    written = [e for e in _events(store) if e["detail"].get("stage") == "week"]
    assert [e["detail"]["week"] for e in written] == [_week(4)]
    reused = [e for e in _events(store) if e["kind"] == "chapter_reused"]
    assert reused == []
    # The next week's brief is asked ahead.
    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("week_brief", _week(5))


@pytest.mark.asyncio
async def test_a_rejected_week_brief_is_generated_again_and_asked_again(
    profile, store, gate_on, brief_manager
):
    write_chapter_brief(profile, _week(4), weeks=4)
    brief = write_week_brief(profile, _week(4), chapter_start_week=_week(4))
    rejected = approvals.request_week_brief_approval(store, profile.name, brief)
    approvals.decide(store, rejected, approve=False, by="telegram")
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(4))

    assert ("week_brief", _week(4), True) in brief_manager.calls
    (pending,) = store.pending_approvals()
    assert pending["kind"] == "week_brief" and pending["id"] != rejected
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_regenerated_week_brief_whose_save_fails_keeps_the_rejection(
    profile, store, gate_on, brief_manager
):
    write_chapter_brief(profile, _week(4), weeks=4)
    brief = write_week_brief(profile, _week(4), chapter_start_week=_week(4))
    rejected = approvals.request_week_brief_approval(store, profile.name, brief)
    approvals.decide(store, rejected, approve=False, by="telegram")
    brief_manager.fail_save = True
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _story(profile, store, queue, week=_week(4))

    assert _undone(store, "week_brief", profile.name, _week(4))["id"] != rejected
    assert approvals.is_rejected(store, approvals.WEEK_BRIEF, profile.name, _week(4))
    assert ("week", _week(4), False) not in brief_manager.calls
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_next_week_brief_whose_save_fails_is_not_left_waiting(
    profile, store, gate_on, brief_manager
):
    write_chapter_brief(profile, _week(4), weeks=4)
    write_week_brief(profile, _week(4), chapter_start_week=_week(4))
    brief_manager.fail_save = True
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(4))

    assert ("week_brief", _week(5), False) in brief_manager.calls
    _undone(store, "week_brief", profile.name, _week(5))
    assert approvals.is_rejected(store, approvals.WEEK_BRIEF, profile.name, _week(5))
    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))


@pytest.mark.asyncio
async def test_a_week_in_the_middle_of_a_new_chapter_writes_the_earlier_weeks_first(
    profile, store, gate_on, brief_manager
):
    """Days are whole weeks from the start of the chapter: planning its
    third week first asks for, and writes, its first two."""
    write_chapter_brief(profile, _week(4), weeks=4)
    for week in (_week(4), _week(5)):
        write_week_brief(profile, week, chapter_start_week=_week(4))
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(6))

    weeks_written = [w for kind, w, _ in brief_manager.calls if kind == "week"]
    assert weeks_written == [_week(4), _week(5)]
    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("week_brief", _week(6))
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_a_failed_week_brief_ahead_is_notified_and_retried_only_after_the_wait(
    profile, store, gate_on, brief_manager
):
    write_chapter_brief(profile, _week(4), weeks=4)
    brief = write_week_brief(profile, _week(4), chapter_start_week=_week(4))
    approvals.decide(
        store,
        approvals.request_week_brief_approval(store, profile.name, brief),
        approve=True,
        by="cli",
    )
    queue = FakeQueue()
    await _story(profile, store, queue, week=_week(4))
    for approval in store.pending_approvals():  # the brief of week 5, asked ahead
        approvals.decide(store, approval["id"], approve=False, by="cli")
    brief_manager.fail_briefs = True

    for _ in range(2):
        await _story(
            profile, store, queue, week=_week(4), retry_after=timedelta(hours=1)
        )

    assert brief_manager.calls.count(("week_brief", _week(5), True)) == 1
    failures = [e for e in _events(store) if e["kind"] == "story_failed"]
    assert [e["job_id"] for e in failures] == [tasks.story_job_id(profile, _week(5))]


@pytest.mark.asyncio
async def test_a_week_write_that_adds_no_days_fails_instead_of_looping(
    profile, store, gate_on, brief_manager, monkeypatch
):
    """Writing a week whose days then do not show up stops the story job
    (one failure, retried later) instead of calling the model forever."""
    write_chapter_brief(profile, _week(4), weeks=4)
    brief = write_week_brief(profile, _week(4), chapter_start_week=_week(4))
    approvals.decide(
        store,
        approvals.request_week_brief_approval(store, profile.name, brief),
        approve=True,
        by="cli",
    )

    def write_nothing(self, arc, week, before_save=None, rewrite=False):
        _BriefStoryManager.calls.append(("week", week, False))
        return make_chapter(week, weeks=4, arc_start_week=arc.start_week), None

    monkeypatch.setattr(_BriefStoryManager, "write_chapter_week", write_nothing)
    queue = FakeQueue()

    with pytest.raises(RuntimeError, match="still has no days for week"):
        await _story(profile, store, queue, week=_week(4))

    assert brief_manager.calls.count(("week", _week(4), False)) == 1
    assert store.status(tasks.story_job_id(profile, _week(4))) is JobStatus.FAILED
    (failure,) = [e for e in _events(store) if e["kind"] == "story_failed"]
    assert "still has no days for week" in failure["detail"]["error"]
    assert queue.enqueued == []


@pytest.mark.asyncio
async def test_weeks_already_written_need_no_week_brief(
    profile, store, gate_on, brief_manager
):
    """The autouse chapter has every day: nothing is asked for its weeks."""
    queue = FakeQueue()

    await _story(profile, store, queue, week=_week(1))

    assert all(kind != "week_brief" for kind, _, _ in brief_manager.calls)
    assert store.pending_approvals() == []
    assert len(queue.ids(JobType.PLAN)) == len(list(Platform))


# ---------------- days and plans the AI reviewer flagged ----------------


async def _run_plan(profile, store, queue) -> None:
    await tasks.run_plan(
        _plan_job(profile),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )


@pytest.mark.asyncio
async def test_a_flagged_plan_holds_its_images_until_a_human_approves_it(
    profile, store, monkeypatch
):
    # The story gate is off (conftest): this hold does not depend on it.
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls, review="Day 5 is off-story.")
    queue = FakeQueue()

    await _run_plan(profile, store, queue)

    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("plan", f"meta {WEEK}")
    assert queue.ids(JobType.GENERATE_IMAGE) == []
    assert (
        store.status(tasks.plan_job_id(profile, Platform.META, WEEK)) is JobStatus.DONE
    )

    approvals.decide(store, pending["id"], approve=True, by="cli")
    queue = FakeQueue()
    await _run_plan(profile, store, queue)

    assert len(calls) == 1  # the approved plan is the one used
    assert queue.ids(JobType.GENERATE_IMAGE) != []


@pytest.mark.asyncio
async def test_a_rejected_plan_is_planned_again_and_asked_again(
    profile, store, monkeypatch
):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls, review="Day 5 is off-story.")
    await _run_plan(profile, store, FakeQueue())
    (pending,) = store.pending_approvals()
    approvals.decide(store, pending["id"], approve=False, by="cli")
    # The new plan passes the AI reviewer, but a human rejected the last one.
    _fake_planning_manager(monkeypatch, profile, calls, review=None)
    queue = FakeQueue()

    await _run_plan(profile, store, queue)

    assert len(calls) == 2
    (pending,) = store.pending_approvals()
    assert pending["kind"] == "plan"
    assert any(
        "You rejected the previous plan of this week" in notice["text"]
        for notice in store.unsent_notices()
    )
    assert queue.ids(JobType.GENERATE_IMAGE) == []


@pytest.mark.asyncio
async def test_a_replanned_week_whose_save_fails_keeps_the_rejection(
    profile, store, monkeypatch
):
    """The request is made on the event loop while the worker thread waits,
    and taken back there when the worker's save then fails: approving it
    would release the rejected plan still on disk."""
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls, review="Day 5 is off-story.")
    await _run_plan(profile, store, FakeQueue())
    (rejected,) = store.pending_approvals()
    approvals.decide(store, rejected["id"], approve=False, by="cli")
    _fake_planning_manager(monkeypatch, profile, calls, fail_save=True)
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _run_plan(profile, store, queue)

    subject = f"meta {WEEK}"
    assert _undone(store, "plan", profile.name, subject)["id"] != rejected["id"]
    assert approvals.is_rejected(store, approvals.PLAN, profile.name, subject)
    assert queue.ids(JobType.GENERATE_IMAGE) == []


@pytest.mark.asyncio
async def test_a_plan_nobody_flagged_is_not_held(profile, store, monkeypatch):
    _fake_planning_manager(monkeypatch, profile, [])
    queue = FakeQueue()

    await _run_plan(profile, store, queue)

    assert store.pending_approvals() == []
    assert queue.ids(JobType.GENERATE_IMAGE) != []


class _FlaggedDaysStoryManager(_GeneratingStoryManager):
    """Writes the chapter once, with the target week flagged by the AI
    reviewer; later calls reuse it. Rewrites go through
    `write_chapter_week(rewrite=True)`."""

    written: list = []
    fail_save = False

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        chapter = make_chapter(week, weeks=4, arc_start_week=arc.start_week)
        if _FlaggedDaysStoryManager.written:
            return chapter, False, None
        outcome = dataclasses.replace(
            _fake_chapter_outcome(self.profile, week),
            reviews={week: "Day 3 skips the conflict."},
        )
        if before_save is not None:
            before_save(chapter, outcome)
        if _FlaggedDaysStoryManager.fail_save:
            raise OSError("No space left on device")
        _FlaggedDaysStoryManager.written.append(("chapter", week))
        return chapter, True, outcome

    def write_chapter_week(self, arc, week, before_save=None, rewrite=False):
        chapter = make_chapter(week, weeks=4, arc_start_week=arc.start_week)
        outcome = _fake_chapter_outcome(self.profile, week)
        if before_save is not None:
            before_save(chapter, outcome)
        if _FlaggedDaysStoryManager.fail_save:
            raise OSError("No space left on device")
        _FlaggedDaysStoryManager.written.append(("week", week, rewrite))
        return chapter, outcome


@pytest.fixture
def flagged_days(monkeypatch):
    _FlaggedDaysStoryManager.written = []
    _FlaggedDaysStoryManager.fail_save = False
    monkeypatch.setattr(tasks, "StoryManager", _FlaggedDaysStoryManager)
    return _FlaggedDaysStoryManager


async def _run_story(profile, store, queue) -> None:
    await tasks.run_story(
        _story_job(profile),
        store,
        queue,
        repository=repository_for(profile),
        run_id="run1",
    )


@pytest.mark.asyncio
async def test_flagged_days_hold_their_plans_until_a_human_approves_them(
    profile, store, flagged_days
):
    queue = FakeQueue()

    await _run_story(profile, store, queue)

    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("chapter_week", WEEK)
    assert queue.ids(JobType.PLAN) == []
    assert store.status(tasks.story_job_id(profile, WEEK)) is JobStatus.PENDING

    approvals.decide(store, pending["id"], approve=True, by="cli")
    queue = FakeQueue()
    await _run_story(profile, store, queue)

    assert sorted(queue.ids(JobType.PLAN)) == sorted(
        tasks.plan_job_id(profile, platform, WEEK) for platform in Platform
    )


@pytest.mark.asyncio
async def test_rejected_days_are_written_again_and_asked_again(
    profile, store, flagged_days
):
    await _run_story(profile, store, FakeQueue())
    (pending,) = store.pending_approvals()
    approvals.decide(store, pending["id"], approve=False, by="cli")
    queue = FakeQueue()

    await _run_story(profile, store, queue)

    assert flagged_days.written[-1] == ("week", WEEK, True)
    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("chapter_week", WEEK)
    assert any(
        "You rejected the previous days of this week" in notice["text"]
        for notice in store.unsent_notices()
    )
    rewritten = [
        e for e in _events(store, JobType.STORY) if e["detail"].get("rewritten")
    ]
    assert [e["detail"]["week"] for e in rewritten] == [WEEK]
    assert queue.ids(JobType.PLAN) == []


@pytest.mark.asyncio
async def test_flagged_days_whose_save_fails_are_not_left_waiting(
    profile, store, flagged_days
):
    flagged_days.fail_save = True
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _run_story(profile, store, queue)

    _undone(store, "chapter_week", profile.name, WEEK)
    assert approvals.is_rejected(store, approvals.CHAPTER_WEEK, profile.name, WEEK)
    assert queue.ids(JobType.PLAN) == []


@pytest.mark.asyncio
async def test_rewritten_days_whose_save_fails_keep_the_rejection(
    profile, store, flagged_days
):
    await _run_story(profile, store, FakeQueue())
    (rejected,) = store.pending_approvals()
    approvals.decide(store, rejected["id"], approve=False, by="cli")
    flagged_days.fail_save = True
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _run_story(profile, store, queue)

    latest = _undone(store, "chapter_week", profile.name, WEEK)
    assert latest["id"] != rejected["id"]
    assert approvals.is_rejected(store, approvals.CHAPTER_WEEK, profile.name, WEEK)
    assert flagged_days.written == [("chapter", WEEK)]
    assert queue.ids(JobType.PLAN) == []


@pytest.mark.asyncio
async def test_rejecting_days_before_later_written_weeks_drops_and_withdraws_them(
    profile, store, flagged_days
):
    """With the story gate off a chapter is written whole, so a rejected week
    can have later weeks written after it. They continued the rejected
    days, so they are written again later and nobody is asked about their
    old days anymore."""
    write_chapter(profile, WEEK, weeks=4)
    later = (date.fromisoformat(WEEK) + timedelta(weeks=1)).isoformat()
    days = make_chapter(WEEK, weeks=4).days
    rejected = approvals.request_chapter_week_approval(
        store, profile.name, WEEK, days[:7], "Flat."
    )
    approvals.request_chapter_week_approval(
        store, profile.name, later, days[7:14], "Also flat."
    )
    approvals.decide(store, rejected, approve=False, by="cli")
    flagged_days.written = [("chapter", WEEK)]  # the chapter is reused as it is

    await _run_story(profile, store, FakeQueue())

    assert flagged_days.written[-1] == ("week", WEEK, True)
    assert [(row["subject"]) for row in store.pending_approvals()] == [WEEK]
    assert approvals.is_approved(store, approvals.CHAPTER_WEEK, profile.name, later)


@pytest.mark.asyncio
async def test_a_rejected_plan_is_planned_again_even_in_a_started_week(
    profile, store, monkeypatch
):
    """Frozen weeks are never re-planned, but a held plan never got its
    images, so nothing of it was published and a rejection replaces it."""
    past_week = (planning_week_start(date.today()) - timedelta(weeks=2)).isoformat()
    write_chapter(profile, past_week, weeks=1, situation="original situation")
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls, review="Unsafe for work.")
    await _run_plan_week(profile, store, FakeQueue(), past_week)
    (pending,) = store.pending_approvals()
    approvals.decide(store, pending["id"], approve=False, by="cli")
    write_chapter(profile, past_week, weeks=1, situation="a changed situation")
    _fake_planning_manager(monkeypatch, profile, calls, review=None)

    await _run_plan_week(profile, store, FakeQueue(), past_week)

    assert len(calls) == 2
    kinds = [e["kind"] for e in _events(store, JobType.PLAN)]
    assert "plan_frozen" not in kinds
    (pending,) = store.pending_approvals()
    assert pending["subject"] == f"meta {past_week}"


async def _run_plan_week(profile, store, queue, week) -> None:
    await tasks.run_plan(
        _plan_job(profile, week=week),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )


# ---------------- AI review of generated images ----------------


class _FakeImageReviewer:
    def __init__(self, *verdicts) -> None:
        self.verdicts = list(verdicts)
        self.calls: list = []

    def review(self, description, image, checks):
        """The scripted verdicts in order, then passes."""
        self.calls.append((description, image, checks))
        return self.verdicts.pop(0) if self.verdicts else _pass()


@pytest.fixture
def image_reviewer(monkeypatch):
    def install(*verdicts) -> _FakeImageReviewer:
        reviewer = _FakeImageReviewer(*verdicts)
        monkeypatch.setattr(settings, "image_review_enabled", True)
        monkeypatch.setattr(tasks, "_image_reviewer", lambda platform: reviewer)
        return reviewer

    return install


def _pass():
    return Verdict(ReviewStatus.PASS, "")


def _reviewing(job: Job) -> Path:
    """Where a reviewed image is generated before it is judged."""
    return job.payload.output_path.parent / ".reviewing" / job.payload.output_path.name


@pytest.mark.asyncio
async def test_a_meta_image_the_ai_reviewer_passes_is_not_held(
    profile, store, monkeypatch, image_reviewer
):
    reviewer = image_reviewer(_pass())
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    ((description, image, checks),) = reviewer.calls
    assert description == job.payload.spec.description
    assert image == _reviewing(job)
    assert any("safe for work" in check for check in checks)
    assert store.pending_approvals() == []
    (event,) = _events(store, JobType.GENERATE_IMAGE)
    assert event["detail"] == {"attempt": 1, "review": "pass"}


@pytest.mark.asyncio
async def test_an_image_the_reviewer_fails_is_generated_again_until_it_passes(
    profile, store, monkeypatch, image_reviewer
):
    image_reviewer(Verdict(ReviewStatus.FAIL, "Six fingers."), _pass())
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()

    await tasks.run_generate_image(job, store, queue, backend, "run1")

    assert backend.generated == [_reviewing(job)] * 2
    assert store.pending_approvals() == []
    assert store.status(job.id) is JobStatus.DONE
    details = [e["detail"] for e in _events(store, JobType.GENERATE_IMAGE)]
    assert details == [
        {"attempt": 1, "review": "fail", "feedback": "Six fingers."},
        {"attempt": 2, "review": "pass"},
    ]


@pytest.mark.asyncio
async def test_an_image_failed_on_every_attempt_is_kept_and_held(
    profile, store, monkeypatch, image_reviewer
):
    monkeypatch.setattr(settings, "image_review_attempts", 2)
    fail = Verdict(ReviewStatus.FAIL, "Six fingers.")
    image_reviewer(fail, fail)
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()

    await tasks.run_generate_image(job, store, queue, backend, "run1")

    assert len(backend.generated) == 2
    assert job.payload.output_path.exists()
    (pending,) = store.pending_approvals()
    assert pending["kind"] == "image"
    assert pending["subject"] == approvals.image_subject(
        Platform.META, WEEK, job.payload.output_path
    )
    (notice,) = store.unsent_notices()
    assert notice["photo"] == job.payload.output_path
    assert (
        "Rejected by the AI reviewer on every attempt: Six fingers." in (notice["text"])
    )
    assert store.status(job.id) is JobStatus.DONE


@pytest.mark.asyncio
async def test_a_doubted_image_is_held_without_another_attempt(
    profile, store, monkeypatch, image_reviewer
):
    image_reviewer(Verdict(ReviewStatus.DOUBT, "Maybe too much skin."))
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()

    await tasks.run_generate_image(job, store, queue, backend, "run1")

    assert len(backend.generated) == 1
    (pending,) = store.pending_approvals()
    assert pending["kind"] == "image"


def test_only_meta_images_are_reviewed_and_only_with_the_review_on(monkeypatch):
    assert tasks._image_reviewer(Platform.META) is None  # off in tests
    monkeypatch.setattr(settings, "image_review_enabled", True)
    assert tasks._image_reviewer(Platform.FANVUE) is None


@pytest.mark.asyncio
async def test_a_rejected_image_is_generated_again_and_asked_about_again(
    profile, store, monkeypatch, image_reviewer
):
    image_reviewer(Verdict(ReviewStatus.DOUBT, "Maybe too much skin."))
    queue = FakeQueue()
    (job, *others) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()
    for image_job in (job, *others):
        await tasks.run_generate_image(image_job, store, queue, backend, "run1")
    (pending,) = store.pending_approvals()
    approvals.decide(store, pending["id"], approve=False, by="cli")

    again = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        again,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run2",
    )

    assert again.ids(JobType.GENERATE_IMAGE) == [job.id]
    assert not job.payload.output_path.exists()
    (removed,) = [
        e for e in store.events_for_run("run2") if e["kind"] == "image_stale_removed"
    ]
    assert removed["detail"]["reason"] == "a human rejected it"
    await tasks.run_generate_image(job, store, again, backend, "run2")
    (pending,) = store.pending_approvals()
    assert "You rejected the previous image" in store.unsent_notices()[-1]["text"]

    # Asked again, the same image is not generated a third time.
    third = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile),
        store,
        third,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run3",
    )
    assert third.ids(JobType.GENERATE_IMAGE) == []


@pytest.mark.asyncio
async def test_a_held_day_says_whether_it_waits_for_a_human_or_for_its_images(
    profile, store
):
    from loguru import logger

    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="INFO")
    FakeMetaPublisher.captions = []
    _write_days(profile, Platform.META, WEEK, 3)
    store.create(
        f"generate_image:haru:meta:{WEEK}/day_2/tea_0.jpeg",
        JobType.GENERATE_IMAGE,
        profile.name,
        Platform.META,
    )
    held = tasks._publications_dir(profile, Platform.META) / WEEK / "day_3" / "pic.jpeg"
    approvals.request_image_approval(
        store, profile.name, Platform.META, WEEK, held, "A run", "Doubtful."
    )
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    try:
        await tasks.run_schedule(
            job,
            store,
            publisher=FakeMetaPublisher,
            run_id="run1",
            wait_for_upload_time=False,
        )
    finally:
        logger.remove(sink)

    assert FakeMetaPublisher.captions == ["caption 1"]
    assert (
        f"[{Platform.META}] haru {WEEK}/day_3 waits for an image approval; "
        "not publishing it yet"
    ) in messages
    assert (
        f"[{Platform.META}] haru {WEEK}/day_2 waits for its images; "
        "not publishing it yet"
    ) in messages
    assert any(
        m.endswith("day_3 wait for an image approval; day_2 wait for their images")
        for m in messages
    ), messages


@pytest.mark.asyncio
async def test_a_day_with_a_held_image_waits_and_goes_out_once_approved(profile, store):
    FakeMetaPublisher.captions = []
    _write_days(profile, Platform.META, WEEK, 2)
    held = tasks._publications_dir(profile, Platform.META) / WEEK / "day_2" / "pic.jpeg"
    approval_id = approvals.request_image_approval(
        store, profile.name, Platform.META, WEEK, held, "A run", "Doubtful."
    )
    (notice,) = store.unsent_notices()
    store.mark_notice_sent(notice["id"], 77)
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(
        job,
        store,
        publisher=FakeMetaPublisher,
        run_id="run1",
        wait_for_upload_time=False,
    )

    assert FakeMetaPublisher.captions == ["caption 1"]
    assert store.status(job.id) is JobStatus.PENDING
    assert store.notices_to_delete() == []

    approvals.decide(store, approval_id, approve=True, by="cli")
    await tasks.run_schedule(
        job,
        store,
        publisher=FakeMetaPublisher,
        run_id="run2",
        wait_for_upload_time=False,
    )

    assert FakeMetaPublisher.captions == ["caption 1", "caption 2"]
    assert store.status(job.id) is JobStatus.DONE
    assert [n["message_id"] for n in store.notices_to_delete()] == [77]


@pytest.mark.asyncio
async def test_the_week_in_progress_gets_a_rejected_image_again_through_its_plan(
    profile, store
):
    _write_days(profile, Platform.META, THIS_MONDAY, 1)
    image = (
        tasks._publications_dir(profile, Platform.META)
        / THIS_MONDAY
        / "day_1"
        / "pic.jpeg"
    )
    approval_id = approvals.request_image_approval(
        store, profile.name, Platform.META, THIS_MONDAY, image, "A run", "Doubtful."
    )
    approvals.decide(store, approval_id, approve=False, by="cli")
    schedule_id = tasks.schedule_job_id(profile, Platform.META, THIS_MONDAY)
    store.create(schedule_id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules([profile], store, queue, WEDNESDAY)

    assert queue.ids(JobType.PLAN) == [
        tasks.plan_job_id(profile, Platform.META, THIS_MONDAY)
    ]
    # Only the rejected image's day is held: the other due days still go out.
    assert queue.ids(JobType.SCHEDULE) == [schedule_id]


@pytest.mark.asyncio
async def test_the_week_in_progress_gets_its_missing_images_through_its_plan(
    profile, store
):
    """A re-plan of the week in progress fans out the new images, but only
    the plan's fan-out enqueues them: when they are not generated in that
    run (ComfyUI down), later runs must enqueue the plan again, or the days
    waiting for them never go out."""
    _write_days(profile, Platform.META, THIS_MONDAY, 2)
    store.create(
        f"generate_image:haru:meta:{THIS_MONDAY}/day_2/tea_0.jpeg",
        JobType.GENERATE_IMAGE,
        profile.name,
        Platform.META,
    )
    schedule_id = tasks.schedule_job_id(profile, Platform.META, THIS_MONDAY)
    store.create(schedule_id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules([profile], store, queue, WEDNESDAY)

    assert queue.ids(JobType.PLAN) == [
        tasks.plan_job_id(profile, Platform.META, THIS_MONDAY)
    ]
    assert queue.ids(JobType.SCHEDULE) == [schedule_id]


@pytest.mark.asyncio
async def test_the_week_in_progress_with_every_image_done_gets_only_its_schedule(
    profile, store
):
    _write_days(profile, Platform.META, THIS_MONDAY, 1)
    image_id = f"generate_image:haru:meta:{THIS_MONDAY}/day_1/pic_0.jpeg"
    store.create(image_id, JobType.GENERATE_IMAGE, profile.name, Platform.META)
    store.mark_done(image_id)
    schedule_id = tasks.schedule_job_id(profile, Platform.META, THIS_MONDAY)
    store.create(schedule_id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules([profile], store, queue, WEDNESDAY)

    assert queue.ids(JobType.PLAN) == []
    assert queue.ids(JobType.SCHEDULE) == [schedule_id]


@pytest.mark.asyncio
async def test_a_reviewer_that_cannot_be_set_up_leaves_the_image_to_a_human(
    profile, store, monkeypatch
):
    """The image is still generated (the GPU may only be on for a while);
    being unreviewed, it waits for a human instead of going out."""
    monkeypatch.setattr(settings, "image_review_enabled", True)

    def no_catalog(refresh_model_cache=False):
        raise ConnectionError("openrouter.ai is down")

    monkeypatch.setattr(tasks, "build_router", no_catalog)
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    backend = FakeBackend()

    await tasks.run_generate_image(job, store, queue, backend, "run1")

    assert backend.generated == [_reviewing(job)]
    assert job.payload.output_path.exists()
    assert store.status(job.id) is JobStatus.DONE
    (notice,) = store.unsent_notices()
    assert "The AI reviewer could not be set up (ConnectionError" in notice["text"]


async def _plan_generate_and_reject_the_first_image(
    profile, store, monkeypatch, week: str = WEEK
) -> list[Job]:
    """Plans `week`, generates its images (the reviewer doubts the first one)
    and rejects that one; returns the image jobs, the rejected one first."""
    _fake_planning_manager(monkeypatch, profile, [])
    queue = FakeQueue()
    await tasks.run_plan(
        _plan_job(profile, week=week),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )
    jobs = [job for t, job in queue.enqueued if t == JobType.GENERATE_IMAGE.value]
    backend = FakeBackend()
    for job in jobs:
        await tasks.run_generate_image(job, store, queue, backend, "run1")
    (pending,) = store.pending_approvals()
    approvals.decide(store, pending["id"], approve=False, by="cli")
    return jobs


@pytest.mark.asyncio
async def test_a_replan_that_drops_a_rejected_image_releases_its_day(
    profile, store, monkeypatch, image_reviewer
):
    image_reviewer(Verdict(ReviewStatus.DOUBT, "Maybe too much skin."))
    (rejected, *_) = await _plan_generate_and_reject_the_first_image(
        profile, store, monkeypatch
    )
    # The fan-out removes the rejected file first ...
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run2",
    )
    assert not rejected.payload.output_path.exists()
    week_folder = tasks._publications_dir(profile, Platform.META) / WEEK
    assert approvals.held_image_days(
        store, profile.name, Platform.META, week_folder
    ) == {"day_1"}

    # ... then a re-plan renames day 1's images: nothing of it is held.
    renamed_day = {**PLANNING_DAYS[0]}
    renamed_day["posts"] = [{**PLANNING_DAYS[0]["posts"][0], "title": "Sunset"}]
    _force_replan(profile)
    monkeypatch.setattr(
        tasks,
        "PlanningManager",
        _planning_manager_writing(profile, [renamed_day, *PLANNING_DAYS[1:]]),
    )
    await tasks.run_plan(
        _plan_job(profile),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run3",
    )

    assert (
        approvals.held_image_days(store, profile.name, Platform.META, week_folder)
        == set()
    )
    subject = approvals.image_subject(Platform.META, WEEK, rejected.payload.output_path)
    assert (
        store.latest_approval(approvals.IMAGE, profile.name, subject)["status"]
        == "replaced"
    )


@pytest.mark.asyncio
async def test_a_rejected_image_of_a_started_week_is_generated_again_by_its_plan(
    profile, store, monkeypatch, image_reviewer
):
    image_reviewer(Verdict(ReviewStatus.DOUBT, "Maybe too much skin."))
    started = (date.today() - timedelta(days=date.today().weekday())).isoformat()
    write_chapter(profile, started, weeks=1, situation="original situation")
    (rejected, *_) = await _plan_generate_and_reject_the_first_image(
        profile, store, monkeypatch, week=started
    )
    again = FakeQueue()

    await tasks.run_plan(
        _plan_job(profile, week=started),
        store,
        again,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run2",
    )

    assert again.ids(JobType.GENERATE_IMAGE) == [rejected.id]
    assert not rejected.payload.output_path.exists()


@pytest.mark.asyncio
async def test_a_meta_image_stays_out_of_its_day_folder_until_it_is_reviewed(
    profile, store, monkeypatch, image_reviewer
):
    """A schedule running meanwhile, or a crash before the verdict, must
    never find an unreviewed image where `PostingScheduler` looks."""
    reviewer = image_reviewer(Verdict(ReviewStatus.FAIL, "Six fingers."), _pass())
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    output_path = job.payload.output_path
    seen: list = []
    review = reviewer.review

    def watching(description, image, checks):
        seen.append((image, image.exists(), output_path.exists()))
        return review(description, image, checks)

    reviewer.review = watching

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    assert [(exists, published) for _, exists, published in seen] == [
        (True, False),
        (True, False),
    ]
    assert all(image != output_path for image, _, _ in seen)
    assert output_path.read_bytes() == b"jpeg"
    assert [p for p in output_path.parent.iterdir() if p.is_dir()] == []


@pytest.mark.asyncio
async def test_a_day_held_while_the_schedule_runs_is_not_published(profile, store):
    """`jobs run` may wait hours between two days: an image asked about
    meanwhile holds its day even though it was not held when it started."""
    FakeMetaPublisher.captions = []
    _write_days(profile, Platform.META, WEEK, 2)
    later = (
        tasks._publications_dir(profile, Platform.META) / WEEK / "day_2" / "pic.jpeg"
    )

    class AskingMetaPublisher(FakeMetaPublisher):
        async def upload_publication(self, image_paths, caption, upload_time):
            approvals.request_image_approval(
                store, profile.name, Platform.META, WEEK, later, "A run", "Doubtful."
            )
            return await super().upload_publication(image_paths, caption, upload_time)

    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(
        job,
        store,
        publisher=AskingMetaPublisher,
        run_id="run1",
        wait_for_upload_time=False,
    )

    assert FakeMetaPublisher.captions == ["caption 1"]
    assert store.status(job.id) is JobStatus.PENDING


@pytest.mark.asyncio
async def test_a_rejected_image_whose_replacement_failed_keeps_its_plan_enqueued(
    profile, store
):
    """The fan-out removed the rejected file and its new image could not be
    generated yet (ComfyUI down): the plan still re-enqueues its job."""
    _write_days(profile, Platform.META, THIS_MONDAY, 1)
    image = (
        tasks._publications_dir(profile, Platform.META)
        / THIS_MONDAY
        / "day_1"
        / "pic.jpeg"
    )
    approval_id = approvals.request_image_approval(
        store, profile.name, Platform.META, THIS_MONDAY, image, "A run", "Doubtful."
    )
    approvals.decide(store, approval_id, approve=False, by="cli")
    image.unlink(missing_ok=True)
    schedule_id = tasks.schedule_job_id(profile, Platform.META, THIS_MONDAY)
    store.create(schedule_id, JobType.SCHEDULE, profile.name, Platform.META, "plan-a")
    queue = FakeQueue()

    await tasks.enqueue_current_week_schedules([profile], store, queue, WEDNESDAY)

    assert queue.ids(JobType.PLAN) == [
        tasks.plan_job_id(profile, Platform.META, THIS_MONDAY)
    ]


@pytest.mark.asyncio
async def test_an_image_is_in_place_before_its_photo_can_be_sent(
    profile, store, monkeypatch, image_reviewer
):
    """The Telegram bot runs on its own thread in `jobs serve`: a photo
    queued before its file is in place would be dropped as missing."""
    image_reviewer(Verdict(ReviewStatus.DOUBT, "Maybe too much skin."))
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    queued: list = []
    add_notice = store.add_notice

    def watching(text, *args, photo=None, **kwargs):
        queued.append(photo is not None and photo.exists())
        return add_notice(text, *args, photo=photo, **kwargs)

    monkeypatch.setattr(store, "add_notice", watching)

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    assert queued == [True]


def _image_vetoes(store) -> list:
    """The open vetoes of images (the plan that made them has its own)."""
    return [row for row in store.open_vetoes() if row["kind"] == "image"]


@pytest.fixture
def veto_on(monkeypatch):
    """The veto on, with a Telegram chat to send it to (nothing is sent:
    no test starts the bot)."""
    monkeypatch.setattr(settings, "veto_enabled", True)
    monkeypatch.setattr(settings, "telegram_bot_token", SecretStr("test-token"))
    monkeypatch.setattr(settings, "telegram_chat_id", 1)


@pytest.mark.asyncio
async def test_an_image_the_reviewer_passes_is_open_to_a_veto_until_its_deadline(
    profile, store, monkeypatch, image_reviewer, veto_on
):
    image_reviewer(_pass())
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    (veto,) = _image_vetoes(store)
    assert veto["subject"] == approvals.image_subject(
        Platform.META, WEEK, job.payload.output_path
    )
    assert datetime.fromisoformat(veto["veto_until"]) == approvals.veto_deadline(WEEK)
    (notice,) = [n for n in store.unsent_notices() if n["photo"] is not None]
    assert notice["photo"] == job.payload.output_path
    assert job.payload.output_path.exists()
    assert store.pending_approvals() == []


@pytest.mark.asyncio
async def test_a_fanvue_image_is_open_to_a_veto_too(
    profile, store, monkeypatch, veto_on
):
    queue = FakeQueue()
    (meta_job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    output = (
        tasks._publications_dir(profile, Platform.FANVUE)
        / WEEK
        / "day_1"
        / meta_job.payload.output_path.name
    )
    payload = dataclasses.replace(
        meta_job.payload, platform=Platform.FANVUE, output_path=output
    )
    job = Job(id=tasks._image_job_id(profile, Platform.FANVUE, output), payload=payload)
    store.create(job.id, JobType.GENERATE_IMAGE, profile.name, Platform.FANVUE)
    store.init_counter(
        tasks._group_key(profile, Platform.FANVUE, payload.planning_hash), 2
    )

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    (veto,) = _image_vetoes(store)
    assert veto["subject"] == approvals.image_subject(Platform.FANVUE, WEEK, output)
    assert [n["photo"] for n in store.unsent_notices() if n["photo"]] == [output]


@pytest.mark.asyncio
async def test_no_veto_is_asked_once_its_week_deadline_has_passed(
    profile, store, monkeypatch, image_reviewer, veto_on
):
    image_reviewer(_pass())
    # A margin wider than the weeks to WEEK puts its deadline in the past.
    monkeypatch.setattr(settings, "veto_deadline_margin_hours", 24 * 7 * 20)
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    assert store.open_vetoes() == []
    assert store.unsent_notices() == []
    assert job.payload.output_path.exists()


def _fanvue_scheduler(monkeypatch, profile, seen: list) -> None:
    class FakeScheduler:
        def __init__(self, **kwargs):
            seen.append(kwargs)

        async def upload(self) -> None:
            _publish_all(seen[-1]["job_store"], profile, Platform.FANVUE, WEEK)

    monkeypatch.setattr(tasks, "PostingScheduler", FakeScheduler)


def _fanvue_veto(store, profile) -> int:
    _write_days(profile, Platform.FANVUE, WEEK, 2)
    image = (
        tasks._publications_dir(profile, Platform.FANVUE) / WEEK / "day_1" / "a.jpeg"
    )
    return approvals.request_image_veto(
        store,
        profile.name,
        Platform.FANVUE,
        WEEK,
        image,
        "A run",
        approvals.veto_deadline(WEEK),
    )


@pytest.mark.asyncio
async def test_jobs_serve_schedules_fanvue_only_once_no_veto_is_open(
    profile, store, monkeypatch, veto_on
):
    """Fanvue gets the whole week at once: once scheduled, a veto could no
    longer change it, so `jobs serve` waits for the week's deadline."""
    seen: list = []
    _fanvue_scheduler(monkeypatch, profile, seen)
    veto = _fanvue_veto(store, profile)
    job = _schedule_job(profile, Platform.FANVUE)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.FANVUE)

    await tasks.run_schedule(
        job, store, publisher="cls", run_id="run1", wait_for_upload_time=False
    )

    assert seen == []
    assert store.status(job.id) is JobStatus.PENDING

    approvals.decide(store, veto, approve=True, by="cli")
    await tasks.run_schedule(
        job, store, publisher="cls", run_id="run2", wait_for_upload_time=False
    )

    assert len(seen) == 1
    assert store.status(job.id) is JobStatus.DONE


@pytest.mark.asyncio
async def test_a_fanvue_week_scheduled_by_hand_closes_its_vetoes(
    profile, store, monkeypatch, veto_on
):
    """`jobs run` does not wait (running it is the go-ahead), and a veto
    after the week went to Fanvue would no longer change it."""
    seen: list = []
    _fanvue_scheduler(monkeypatch, profile, seen)
    veto = _fanvue_veto(store, profile)
    job = _schedule_job(profile, Platform.FANVUE)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.FANVUE)

    await tasks.run_schedule(job, store, publisher="cls", run_id="run1")

    assert len(seen) == 1
    assert store.open_vetoes() == []
    decision = approvals.decide(store, veto, approve=False, by="telegram")
    assert not decision.changed


@pytest.mark.asyncio
async def test_no_veto_is_asked_without_a_telegram_chat_to_send_it_to(
    profile, store, monkeypatch, image_reviewer, veto_on
):
    """Nobody would see it, and a Fanvue week would wait for it for nothing."""
    monkeypatch.setattr(settings, "telegram_bot_token", None)
    image_reviewer(_pass())
    queue = FakeQueue()
    (job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")

    assert store.open_vetoes() == []
    assert job.payload.output_path.exists()


@pytest.mark.asyncio
async def test_a_vetoed_fanvue_image_is_generated_again_and_holds_its_day(
    profile, store, monkeypatch, veto_on
):
    queue = FakeQueue()
    (meta_job, *_) = await _plan_and_get_image_jobs(profile, store, queue, monkeypatch)
    output = (
        tasks._publications_dir(profile, Platform.FANVUE)
        / WEEK
        / "day_1"
        / meta_job.payload.output_path.name
    )
    payload = dataclasses.replace(
        meta_job.payload, platform=Platform.FANVUE, output_path=output
    )
    job = Job(id=tasks._image_job_id(profile, Platform.FANVUE, output), payload=payload)
    store.create(job.id, JobType.GENERATE_IMAGE, profile.name, Platform.FANVUE)
    group = tasks._group_key(profile, Platform.FANVUE, payload.planning_hash)
    store.init_counter(group, 2)
    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run1")
    (veto,) = _image_vetoes(store)
    approvals.decide(store, veto["id"], approve=False, by="telegram")

    await tasks.run_generate_image(job, store, queue, FakeBackend(), "run2")

    (request,) = store.pending_approvals()
    assert request["subject"] == veto["subject"]
    assert output.exists()
    week_folder = output.parents[1]
    assert approvals.held_image_days(
        store, profile.name, Platform.FANVUE, week_folder
    ) == {"day_1"}


@pytest.mark.asyncio
async def test_a_fanvue_upload_that_fails_reopens_the_vetoes_it_closed(
    profile, store, monkeypatch, veto_on
):
    """Nothing reached Fanvue, so its week can still be vetoed."""

    class FailingScheduler:
        def __init__(self, **kwargs):
            pass

        async def upload(self) -> None:
            raise RuntimeError("Fanvue is down")

    monkeypatch.setattr(tasks, "PostingScheduler", FailingScheduler)
    veto = _fanvue_veto(store, profile)
    job = _schedule_job(profile, Platform.FANVUE)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.FANVUE)

    with pytest.raises(RuntimeError):
        await tasks.run_schedule(job, store, publisher="cls", run_id="run1")

    assert [row["id"] for row in store.open_vetoes()] == [veto]
    assert approvals.decide(store, veto, approve=False, by="telegram").changed


# ---------------- vetoes of days and plans nobody flagged ----------------


@pytest.mark.asyncio
async def test_a_plan_nobody_flagged_goes_ahead_open_to_a_veto(
    profile, store, monkeypatch, veto_on
):
    _fake_planning_manager(monkeypatch, profile, [])
    queue = FakeQueue()

    await _run_plan(profile, store, queue)

    (veto,) = store.open_vetoes()
    assert (veto["kind"], veto["subject"]) == ("plan", f"meta {WEEK}")
    assert datetime.fromisoformat(veto["veto_until"]) == approvals.veto_deadline(WEEK)
    assert store.pending_approvals() == []
    assert queue.ids(JobType.GENERATE_IMAGE) != []
    (notice,) = store.unsent_notices()
    (buttons,) = notice["reply_markup"]["inline_keyboard"]
    assert [button["text"] for button in buttons] == ["OK", "Veto"]


@pytest.mark.asyncio
async def test_a_vetoed_plan_is_planned_again_and_waits_for_an_approval(
    profile, store, monkeypatch, veto_on
):
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await _run_plan(profile, store, FakeQueue())
    (veto,) = store.open_vetoes()
    assert approvals.decide(store, veto["id"], approve=False, by="telegram").changed
    queue = FakeQueue()

    await _run_plan(profile, store, queue)

    assert len(calls) == 2
    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("plan", f"meta {WEEK}")
    assert store.open_vetoes() == []
    assert queue.ids(JobType.GENERATE_IMAGE) == []


@pytest.mark.asyncio
async def test_a_plan_open_to_a_veto_whose_save_fails_is_not_left_open(
    profile, store, monkeypatch, veto_on
):
    _fake_planning_manager(monkeypatch, profile, [], fail_save=True)
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _run_plan(profile, store, queue)

    subject = f"meta {WEEK}"
    assert _undone(store, "plan", profile.name, subject)["veto_until"] is not None
    assert store.open_vetoes() == []
    assert approvals.is_rejected(store, approvals.PLAN, profile.name, subject)
    assert queue.ids(JobType.GENERATE_IMAGE) == []


class _PassedDaysStoryManager(_FlaggedDaysStoryManager):
    """Writes the chapter once, nothing flagged by the AI reviewer."""

    def ensure_chapter(self, arc, week, force=False, before_save=None):
        chapter = make_chapter(week, weeks=4, arc_start_week=arc.start_week)
        if _FlaggedDaysStoryManager.written:
            return chapter, False, None
        outcome = dataclasses.replace(
            _fake_chapter_outcome(self.profile, week), written_weeks=[week]
        )
        if before_save is not None:
            before_save(chapter, outcome)
        if _FlaggedDaysStoryManager.fail_save:
            raise OSError("No space left on device")
        _FlaggedDaysStoryManager.written.append(("chapter", week))
        return chapter, True, outcome


@pytest.fixture
def passed_days(monkeypatch):
    _FlaggedDaysStoryManager.written = []
    _FlaggedDaysStoryManager.fail_save = False
    monkeypatch.setattr(tasks, "StoryManager", _PassedDaysStoryManager)
    return _PassedDaysStoryManager


@pytest.mark.asyncio
async def test_days_nobody_flagged_go_ahead_open_to_a_veto(
    profile, store, passed_days, veto_on
):
    queue = FakeQueue()

    await _run_story(profile, store, queue)

    (veto,) = store.open_vetoes()
    assert (veto["kind"], veto["subject"]) == ("chapter_week", WEEK)
    assert store.pending_approvals() == []
    assert sorted(queue.ids(JobType.PLAN)) == sorted(
        tasks.plan_job_id(profile, platform, WEEK) for platform in Platform
    )


@pytest.mark.asyncio
async def test_days_open_to_a_veto_whose_save_fails_are_not_left_open(
    profile, store, passed_days, veto_on
):
    _FlaggedDaysStoryManager.fail_save = True  # the flag both fakes read
    queue = FakeQueue()

    with pytest.raises(OSError):
        await _run_story(profile, store, queue)

    assert _undone(store, "chapter_week", profile.name, WEEK)["veto_until"]
    assert store.open_vetoes() == []
    assert approvals.is_rejected(store, approvals.CHAPTER_WEEK, profile.name, WEEK)
    assert queue.ids(JobType.PLAN) == []


@pytest.mark.asyncio
async def test_vetoed_days_are_written_again_and_wait_for_an_approval(
    profile, store, passed_days, veto_on
):
    await _run_story(profile, store, FakeQueue())
    (veto,) = store.open_vetoes()
    approvals.decide(store, veto["id"], approve=False, by="telegram")
    queue = FakeQueue()

    await _run_story(profile, store, queue)

    assert passed_days.written[-1] == ("week", WEEK, True)
    (pending,) = store.pending_approvals()
    assert (pending["kind"], pending["subject"]) == ("chapter_week", WEEK)
    assert queue.ids(JobType.PLAN) == []


@pytest.mark.asyncio
async def test_jobs_serve_schedules_fanvue_only_once_its_plan_and_days_are_settled(
    profile, store, monkeypatch, veto_on
):
    seen: list = []
    _fanvue_scheduler(monkeypatch, profile, seen)
    _write_days(profile, Platform.FANVUE, WEEK, 2)
    plan = WeekPlan.from_planning_dict({WEEK: PLANNING_DAYS})
    deadline = approvals.veto_deadline(WEEK)
    plan_veto = approvals.request_plan_veto(
        store, profile.name, Platform.FANVUE, plan, deadline
    )
    days_veto = approvals.request_chapter_week_veto(
        store, profile.name, WEEK, make_chapter(WEEK, weeks=1).days, deadline
    )
    job = _schedule_job(profile, Platform.FANVUE)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.FANVUE)

    await tasks.run_schedule(
        job, store, publisher="cls", run_id="run1", wait_for_upload_time=False
    )
    approvals.decide(store, plan_veto, approve=True, by="cli")
    await tasks.run_schedule(
        job, store, publisher="cls", run_id="run2", wait_for_upload_time=False
    )

    assert seen == []
    approvals.decide(store, days_veto, approve=True, by="cli")
    await tasks.run_schedule(
        job, store, publisher="cls", run_id="run3", wait_for_upload_time=False
    )
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_a_fanvue_week_scheduled_by_hand_closes_the_vetoes_of_its_plan_and_days(
    profile, store, monkeypatch, veto_on
):
    seen: list = []
    _fanvue_scheduler(monkeypatch, profile, seen)
    _write_days(profile, Platform.FANVUE, WEEK, 2)
    plan = WeekPlan.from_planning_dict({WEEK: PLANNING_DAYS})
    deadline = approvals.veto_deadline(WEEK)
    approvals.request_plan_veto(store, profile.name, Platform.FANVUE, plan, deadline)
    approvals.request_plan_veto(store, profile.name, Platform.META, plan, deadline)
    approvals.request_chapter_week_veto(
        store, profile.name, WEEK, make_chapter(WEEK, weeks=1).days, deadline
    )
    job = _schedule_job(profile, Platform.FANVUE)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.FANVUE)

    await tasks.run_schedule(job, store, publisher="cls", run_id="run1")

    assert len(seen) == 1
    # The Meta plan was not sent anywhere: it can still be vetoed.
    assert [(row["kind"], row["subject"]) for row in store.open_vetoes()] == [
        ("plan", f"meta {WEEK}")
    ]


@pytest.mark.parametrize("vetoed", ["plan", "days"])
@pytest.mark.asyncio
async def test_a_week_whose_plan_or_days_were_vetoed_is_not_published(
    profile, store, monkeypatch, veto_on, vetoed
):
    """Its day folders still hold what was planned from what the human
    turned down, until the replacement is approved."""
    seen: list = []

    class FakeScheduler:
        def __init__(self, **kwargs):
            seen.append(kwargs)

        async def upload(self) -> None:
            pass

    monkeypatch.setattr(tasks, "PostingScheduler", FakeScheduler)
    _write_days(profile, Platform.META, WEEK, 2)
    deadline = approvals.veto_deadline(WEEK)
    if vetoed == "plan":
        plan = WeekPlan.from_planning_dict({WEEK: PLANNING_DAYS})
        veto = approvals.request_plan_veto(
            store, profile.name, Platform.META, plan, deadline
        )
    else:
        veto = approvals.request_chapter_week_veto(
            store, profile.name, WEEK, make_chapter(WEEK, weeks=1).days, deadline
        )
    approvals.decide(store, veto, approve=False, by="telegram")
    job = _schedule_job(profile, Platform.META)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(
        job, store, publisher="cls", run_id="run1", wait_for_upload_time=False
    )

    assert seen == []
    assert store.status(job.id) is JobStatus.PENDING


async def _plan_past_week(profile, store, calls, week) -> None:
    await tasks.run_plan(
        _plan_job(profile, week=week),
        store,
        FakeQueue(),
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.asyncio
async def test_a_started_week_whose_days_were_replaced_is_planned_again_from_them(
    profile, store, monkeypatch, published
):
    """Its posts were held while the new days waited (`run_schedule`), so
    nothing came from the old plan and the whole week is planned again from
    the new days; a day already out is kept as it is."""
    past_week = (planning_week_start(date.today()) - timedelta(weeks=2)).isoformat()
    write_chapter(profile, past_week, weeks=1, situation="original situation")
    calls: list = []
    _fake_planning_manager(monkeypatch, profile, calls)
    await _plan_past_week(profile, store, calls, past_week)
    days = make_chapter(past_week, weeks=1).days
    vetoed = approvals.request_chapter_week_approval(
        store, profile.name, past_week, days, "Flat."
    )
    approvals.decide(store, vetoed, approve=False, by="telegram")
    write_chapter(profile, past_week, weeks=1, situation="the rewritten days")
    rewritten = approvals.request_chapter_week_approval(
        store, profile.name, past_week, days, "You rejected the previous days."
    )
    approvals.decide(store, rewritten, approve=True, by="telegram")
    if published:
        store.mark_published(profile.name, Platform.META, past_week, "day_1")

    await _plan_past_week(profile, store, calls, past_week)

    assert len(calls) == 2
    old_day_1 = WeekPlan.from_planning_dict({past_week: PLANNING_DAYS}).days[0]
    assert (calls[1].get("kept_days") or []) == ([old_day_1] if published else [])


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.asyncio
async def test_a_failed_fanvue_upload_reopens_its_plan_and_days_vetoes_unless_a_day_went_out(
    profile, store, monkeypatch, veto_on, published
):
    class FailingScheduler:
        def __init__(self, **kwargs):
            self.store = kwargs["job_store"]

        async def upload(self) -> None:
            if published:
                self.store.mark_published(profile.name, Platform.FANVUE, WEEK, "day_1")
            raise RuntimeError("Fanvue is down")

    monkeypatch.setattr(tasks, "PostingScheduler", FailingScheduler)
    _write_days(profile, Platform.FANVUE, WEEK, 2)
    deadline = approvals.veto_deadline(WEEK)
    plan = WeekPlan.from_planning_dict({WEEK: PLANNING_DAYS})
    plan_veto = approvals.request_plan_veto(
        store, profile.name, Platform.FANVUE, plan, deadline
    )
    days_veto = approvals.request_chapter_week_veto(
        store, profile.name, WEEK, make_chapter(WEEK, weeks=1).days, deadline
    )
    job = _schedule_job(profile, Platform.FANVUE)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.FANVUE)

    with pytest.raises(RuntimeError):
        await tasks.run_schedule(job, store, publisher="cls", run_id="run1")

    reopened = [row["id"] for row in store.open_vetoes()]
    assert reopened == ([] if published else [plan_veto, days_veto])


# ---------------- a started week is planned again for the days that can change ----------------

STARTED = (planning_week_start(date.today()) - timedelta(weeks=2)).isoformat()

REPLANNED_DAYS = [
    {
        "day": 1,
        "posts": [
            {
                "title": "Rewritten",
                "caption": "never used: day 1 is out",
                "upload_time": "2026-09-01T10:00:00Z",
                "images": [{"image_description": "something else"}],
            }
        ],
    },
    {
        "day": 2,
        "posts": [
            {
                "title": "Tea",
                "caption": "steep",
                "upload_time": "2026-09-02T10:00:00Z",
                "images": [{"image_description": "a cup of tea"}],
            }
        ],
    },
]


def _day(day: int, title: str, upload_time: str) -> dict:
    return {
        "day": day,
        "posts": [
            {
                "title": title,
                "caption": title.lower(),
                "upload_time": upload_time,
                "images": [{"image_description": f"a picture of {title}"}],
            }
        ],
    }


def _keeping_manager(monkeypatch, profile, calls, days, review=None) -> None:
    """A fake `PlanningManager` that, like the real one, saves the kept days
    it is given as they are and `days` for every other day."""

    class _Manager:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def plan(self) -> list[PlanOutcome]:
            calls.append(self.kwargs)
            week = self.kwargs["target_week"].isoformat()
            kept = {day.day: day for day in self.kwargs.get("kept_days") or []}
            plan = WeekPlan.from_planning_dict({week: days})
            plan.days = sorted(
                [*kept.values(), *(d for d in plan.days if d.day not in kept)],
                key=lambda d: d.day,
            )
            outcome = dataclasses.replace(_fake_outcome(profile, week), review=review)
            if self.kwargs.get("before_save") is not None:
                self.kwargs["before_save"](plan, outcome)
            repository_for(profile).save_week_plan(
                profile, self.kwargs["platform_name"], plan
            )
            return [outcome]

    monkeypatch.setattr(tasks, "PlanningManager", _Manager)


async def _plan_started(profile, store, queue, platform=Platform.META, week=STARTED):
    await tasks.run_plan(
        Job(
            id=tasks.plan_job_id(profile, platform, week),
            payload=tasks.ProfileJob(profile=profile, platform=platform, week=week),
        ),
        store,
        queue,
        use_initial_conditions=True,
        repository=repository_for(profile),
        run_id="run1",
    )


def _images_generated(store, queue) -> None:
    """Stands in for the generation of every image the fan-out enqueued."""
    for job_type, job in queue.enqueued:
        if job_type == JobType.GENERATE_IMAGE.value:
            job.payload.output_path.write_bytes(b"generated")
            store.mark_done(job.id)


def _folder(profile, platform, day, week=STARTED) -> Path:
    return tasks._publications_dir(profile, platform) / week / f"day_{day}"


@pytest.mark.asyncio
async def test_a_started_meta_week_is_planned_again_only_for_its_unpublished_days(
    profile, store, monkeypatch
):
    write_chapter(profile, STARTED, weeks=1, situation="original situation")
    calls: list = []
    _keeping_manager(monkeypatch, profile, calls, PLANNING_DAYS)
    first = FakeQueue()
    await _plan_started(profile, store, first)
    _images_generated(store, first)
    store.mark_published(profile.name, Platform.META, STARTED, "day_1", "ig-1")
    day_1 = _folder(profile, Platform.META, 1)
    (day_1 / "captions.txt").write_text("edited by hand", encoding="utf-8")
    day_1_before = {p.name: p.read_bytes() for p in day_1.iterdir()}
    write_chapter(profile, STARTED, weeks=1, situation="a changed situation")
    _keeping_manager(monkeypatch, profile, calls, REPLANNED_DAYS)
    queue = FakeQueue()

    await _plan_started(profile, store, queue)

    old_day_1 = WeekPlan.from_planning_dict({STARTED: PLANNING_DAYS}).days[0]
    assert calls[1]["kept_days"] == [old_day_1]
    saved = repository_for(profile).get_week_plan(profile, Platform.META, STARTED)
    assert saved.days[0] == old_day_1
    assert saved.days[1].posts[0].title == "Tea"
    # Day 1's folder is never touched; day 2 is rewritten and regenerated.
    assert {p.name: p.read_bytes() for p in day_1.iterdir()} == day_1_before
    day_2 = _folder(profile, Platform.META, 2)
    assert (day_2 / "captions.txt").read_text(encoding="utf-8") == "steep"
    assert list(day_2.glob("*.jpeg")) == []
    assert queue.ids(JobType.GENERATE_IMAGE) == [
        f"generate_image:haru:meta:{STARTED}/day_2/tea_0.jpeg"
    ]
    for name in ("beach-day_0.jpeg", "beach-day_1.jpeg"):
        image_job = f"generate_image:haru:meta:{STARTED}/day_1/{name}"
        assert store.status(image_job) is JobStatus.DONE
    plan_events = _events(store, JobType.PLAN)
    assert [e["kind"] for e in plan_events] == ["plan_done", "plan_partial"]
    assert plan_events[1]["detail"]["kept_days"] == [1]
    assert plan_events[1]["detail"]["replanned_days"] == [2]
    assert plan_events[1]["detail"]["model"] == "openrouter/fake-model"
    assert store.publication_status(profile.name, Platform.META, STARTED, "day_1") is (
        PublicationStatus.PUBLISHED
    )
    # Once its new image exists, the week's schedule runs again.
    ((_, image_job_to_run),) = [
        item for item in queue.enqueued if item[0] == JobType.GENERATE_IMAGE.value
    ]
    await tasks.run_generate_image(
        image_job_to_run, store, queue, FakeBackend(), "run1"
    )
    assert queue.ids(JobType.SCHEDULE) == [
        tasks.schedule_job_id(profile, Platform.META, STARTED)
    ]


@pytest.mark.asyncio
async def test_a_started_fanvue_week_keeps_the_days_out_or_due_and_updates_the_rest(
    profile, store, monkeypatch
):
    soon = (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    later = "2999-01-01T10:00:00Z"
    days = [
        _day(1, "Past", "2000-01-01T10:00:00Z"),
        _day(2, "Soon", soon),
        _day(3, "Later", later),
        _day(4, "Seeded", later),
        _day(5, "Failed", later),
    ]
    write_chapter(profile, STARTED, weeks=1, situation="original situation")
    calls: list = []
    _keeping_manager(monkeypatch, profile, calls, days)
    first = FakeQueue()
    await _plan_started(profile, store, first, Platform.FANVUE)
    _images_generated(store, first)
    week = (profile.name, Platform.FANVUE, STARTED)
    for day in (1, 2, 3):
        store.mark_published(*week, f"day_{day}", f"fv-{day}")
    store.mark_published(*week, "day_4", note="seeded")  # its post id is unknown
    store.mark_publication_failed(*week, "day_5", "fanvue is down")
    write_chapter(profile, STARTED, weeks=1, situation="a changed situation")
    _keeping_manager(
        monkeypatch,
        profile,
        calls,
        [_day(n, f"New {n}", later) for n in range(1, 6)],
    )

    await _plan_started(profile, store, FakeQueue(), Platform.FANVUE)

    assert [day.day for day in calls[1]["kept_days"]] == [1, 2, 4]
    (partial,) = [
        e for e in _events(store, JobType.PLAN) if e["kind"] == "plan_partial"
    ]
    assert partial["detail"]["kept_days"] == [1, 2, 4]
    assert partial["detail"]["replanned_days"] == [3, 5]
    statuses = {day: store.publication(*week, f"day_{day}") for day in (1, 2, 3, 4, 5)}
    assert {day: row["status"] for day, row in statuses.items()} == {
        1: "published",
        2: "published",
        3: "outdated",
        4: "published",
        5: "failed",
    }
    assert statuses[3]["platform_post_id"] == "fv-3"
    assert store.published_days(*week) == {"day_1", "day_2", "day_4"}


@pytest.mark.asyncio
async def test_replanning_a_week_already_sent_to_fanvue_updates_its_posts(
    profile, store, monkeypatch
):
    """A week that has not started yet is planned again whole, as before; its
    days already scheduled on Fanvue get their posts updated, not skipped."""
    write_chapter(profile, WEEK, weeks=1, situation="original situation")
    calls: list = []
    _keeping_manager(monkeypatch, profile, calls, PLANNING_DAYS)
    await _plan_started(profile, store, FakeQueue(), Platform.FANVUE, week=WEEK)
    store.mark_published(profile.name, Platform.FANVUE, WEEK, "day_1", "fv-1")
    day_1 = tasks._publications_dir(profile, Platform.FANVUE) / WEEK / "day_1"
    old_post_time = read_upload_time(day_1)
    write_chapter(profile, WEEK, weeks=1, situation="a changed situation")

    await _plan_started(profile, store, FakeQueue(), Platform.FANVUE, week=WEEK)

    assert len(calls) == 2
    assert not calls[1].get("kept_days")
    assert [e["kind"] for e in _events(store, JobType.PLAN)] == [
        "plan_done",
        "plan_done",
    ]
    row = store.publication(profile.name, Platform.FANVUE, WEEK, "day_1")
    assert (row["status"], row["platform_post_id"]) == ("outdated", "fv-1")
    # When the existing post goes out, read before the fan-out rewrote it.
    assert datetime.fromisoformat(row["goes_out_at"]) == old_post_time.astimezone(
        timezone.utc
    )


def test_a_fanvue_day_whose_old_post_went_out_before_its_replacement_is_kept(
    profile, store
):
    """A day whose old post went out before its replacement was ready keeps
    the new content in its folder, with a later time than the post's: a
    later re-plan keeps it by the post's time, so that post is never edited.
    A day whose post is still ahead is planned again."""
    now = datetime.now(timezone.utc)
    _write_days(profile, Platform.FANVUE, WEEK, 2, upload_time="2099-01-01T18:00:00Z")
    for day, post in (("day_1", "fv-1"), ("day_2", "fv-2")):
        store.mark_published(profile.name, Platform.FANVUE, WEEK, day, post)
    store.mark_outdated(
        profile.name, Platform.FANVUE, WEEK, "day_1", now - timedelta(hours=2)
    )
    store.mark_published(profile.name, Platform.FANVUE, WEEK, "day_1", "fv-1")
    store.mark_outdated(
        profile.name, Platform.FANVUE, WEEK, "day_2", now + timedelta(days=2)
    )
    store.mark_published(profile.name, Platform.FANVUE, WEEK, "day_2", "fv-2")

    kept = tasks.kept_days(store, profile, Platform.FANVUE, WEEK, [1, 2], now)

    assert kept == {1}


def test_a_fanvue_day_still_outdated_whose_old_post_went_out_is_kept(profile, store):
    """Re-planned twice before its schedule ran: its old post went out
    meanwhile, so it is out, though the schedule has not recorded it yet."""
    now = datetime.now(timezone.utc)
    _write_days(profile, Platform.FANVUE, WEEK, 2, upload_time="2099-01-01T18:00:00Z")
    for day, post in (("day_1", "fv-1"), ("day_2", "fv-2")):
        store.mark_published(profile.name, Platform.FANVUE, WEEK, day, post)
    store.mark_outdated(
        profile.name, Platform.FANVUE, WEEK, "day_1", now - timedelta(hours=2)
    )
    store.mark_outdated(
        profile.name, Platform.FANVUE, WEEK, "day_2", now + timedelta(days=2)
    )

    kept = tasks.kept_days(store, profile, Platform.FANVUE, WEEK, [1, 2], now)

    assert kept == {1}


@pytest.mark.asyncio
async def test_a_rejected_partial_plan_is_planned_again_around_the_same_days(
    profile, store, monkeypatch
):
    """A plan a human rejected is planned again, but the days of it already
    published stay: they are out."""
    write_chapter(profile, STARTED, weeks=1, situation="original situation")
    calls: list = []
    _keeping_manager(monkeypatch, profile, calls, PLANNING_DAYS)
    first = FakeQueue()
    await _plan_started(profile, store, first)
    _images_generated(store, first)
    store.mark_published(profile.name, Platform.META, STARTED, "day_1", "ig-1")
    write_chapter(profile, STARTED, weeks=1, situation="a changed situation")
    _keeping_manager(monkeypatch, profile, calls, REPLANNED_DAYS, review="Doubtful.")
    await _plan_started(profile, store, FakeQueue())
    (pending,) = store.pending_approvals()
    approvals.decide(store, pending["id"], approve=False, by="cli")
    _keeping_manager(monkeypatch, profile, calls, REPLANNED_DAYS)

    await _plan_started(profile, store, FakeQueue())

    old_day_1 = WeekPlan.from_planning_dict({STARTED: PLANNING_DAYS}).days[0]
    assert len(calls) == 3
    assert calls[2]["kept_days"] == [old_day_1]
    (asked_again,) = store.pending_approvals()
    assert asked_again["subject"] == f"meta {STARTED}"


@pytest.mark.asyncio
async def test_a_day_whose_images_are_still_being_generated_is_not_published(
    profile, store
):
    """After a re-plan, a week in progress keeps publishing its other days
    while a re-planned day's new images are generated; that day waits."""
    FakeMetaPublisher.captions = []
    _write_days(profile, Platform.META, WEEK, 2)
    store.create(
        f"generate_image:haru:meta:{WEEK}/day_2/tea_0.jpeg",
        JobType.GENERATE_IMAGE,
        profile.name,
        Platform.META,
    )
    job = _schedule_job(profile)
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(
        job,
        store,
        publisher=FakeMetaPublisher,
        run_id="run1",
        wait_for_upload_time=False,
    )

    assert FakeMetaPublisher.captions == ["caption 1"]
    assert store.status(job.id) is JobStatus.PENDING
    assert _events(store, JobType.SCHEDULE) == []


@pytest.mark.asyncio
async def test_a_replan_forgets_the_unfinished_jobs_of_images_it_drops(
    profile, store, monkeypatch
):
    """An image a re-plan renames before it was generated leaves no job
    behind: nothing would ever generate it, and it would keep holding its
    day and asking for the GPU."""
    write_chapter(profile, WEEK, weeks=1, situation="original situation")
    _keeping_manager(monkeypatch, profile, [], PLANNING_DAYS)
    first = FakeQueue()
    await _plan_started(profile, store, first, week=WEEK)
    store.mark_failed(first.ids(JobType.GENERATE_IMAGE)[0], "ComfyUI is down")
    write_chapter(profile, WEEK, weeks=1, situation="a changed situation")
    _keeping_manager(monkeypatch, profile, [], REPLANNED_DAYS)
    second = FakeQueue()

    await _plan_started(profile, store, second, week=WEEK)

    assert set(first.ids(JobType.GENERATE_IMAGE)).isdisjoint(
        second.ids(JobType.GENERATE_IMAGE)
    )
    assert store.unfinished_jobs(f"generate_image:haru:meta:{WEEK}/") == sorted(
        second.ids(JobType.GENERATE_IMAGE)
    )


@pytest.mark.asyncio
async def test_only_the_images_the_current_plan_calls_for_hold_a_day(
    profile, store, monkeypatch
):
    """A re-plan that renames an image leaves the old image's job unfinished
    for good: nothing generates an image no plan calls for. It must not hold
    its day; an image of the current plan still to generate does."""
    FakeMetaPublisher.captions = []
    write_chapter(profile, STARTED, weeks=1, situation="original situation")
    _keeping_manager(monkeypatch, profile, [], PLANNING_DAYS)
    queue = FakeQueue()
    await _plan_started(profile, store, queue)
    _images_generated(store, queue)
    (day_2_image,) = [
        job
        for job_type, job in queue.enqueued
        if job_type == JobType.GENERATE_IMAGE.value
        and job.payload.output_path.parent.name == "day_2"
    ]
    store.mark_failed(day_2_image.id, "ComfyUI is down")
    store.create(
        f"generate_image:haru:meta:{STARTED}/day_1/an_old_title_0.jpeg",
        JobType.GENERATE_IMAGE,
        profile.name,
        Platform.META,
    )
    job = Job(
        id=tasks.schedule_job_id(profile, Platform.META, STARTED),
        payload=tasks.ProfileJob(profile=profile, platform=Platform.META, week=STARTED),
    )
    store.create(job.id, JobType.SCHEDULE, profile.name, Platform.META)

    await tasks.run_schedule(
        job,
        store,
        publisher=FakeMetaPublisher,
        run_id="run1",
        wait_for_upload_time=False,
        repository=repository_for(profile),
    )

    assert store.published_days(profile.name, Platform.META, STARTED) == {"day_1"}
    assert store.status(job.id) is JobStatus.PENDING


@pytest.mark.parametrize("left", [JobStatus.FAILED, JobStatus.RUNNING])
@pytest.mark.asyncio
async def test_a_partial_replan_that_failed_or_was_cut_off_still_keeps_its_days(
    profile, store, monkeypatch, left
):
    """The retry of a re-plan that failed (or whose process died) finds its
    job not `done`; the days already out are still kept."""
    write_chapter(profile, STARTED, weeks=1, situation="original situation")
    calls: list = []
    _keeping_manager(monkeypatch, profile, calls, PLANNING_DAYS)
    first = FakeQueue()
    await _plan_started(profile, store, first)
    _images_generated(store, first)
    store.mark_published(profile.name, Platform.META, STARTED, "day_1", "ig-1")
    write_chapter(profile, STARTED, weeks=1, situation="a changed situation")
    job_id = tasks.plan_job_id(profile, Platform.META, STARTED)
    store.create(job_id, JobType.PLAN, profile.name, Platform.META, "new inputs")
    store.mark_running(job_id)
    if left is JobStatus.FAILED:
        store.mark_failed(job_id, "PlanningFailedError: every attempt failed")
    _keeping_manager(monkeypatch, profile, calls, REPLANNED_DAYS)

    await _plan_started(profile, store, FakeQueue())

    old_day_1 = WeekPlan.from_planning_dict({STARTED: PLANNING_DAYS}).days[0]
    assert calls[1]["kept_days"] == [old_day_1]
    assert store.status(job_id) is JobStatus.DONE


@pytest.mark.asyncio
async def test_a_started_week_left_failed_with_every_day_out_is_frozen_and_done(
    profile, store, monkeypatch
):
    write_chapter(profile, STARTED, weeks=1, situation="original situation")
    calls: list = []
    _keeping_manager(monkeypatch, profile, calls, PLANNING_DAYS)
    first = FakeQueue()
    await _plan_started(profile, store, first)
    _images_generated(store, first)
    for day in ("day_1", "day_2"):
        store.mark_published(profile.name, Platform.META, STARTED, day, "ig")
    job_id = tasks.plan_job_id(profile, Platform.META, STARTED)
    store.mark_failed(job_id, "PlanningFailedError: every attempt failed")

    await _plan_started(profile, store, FakeQueue())

    assert len(calls) == 1
    assert store.status(job_id) is JobStatus.DONE
    assert _events(store, JobType.PLAN)[-1]["kind"] == "plan_frozen"
