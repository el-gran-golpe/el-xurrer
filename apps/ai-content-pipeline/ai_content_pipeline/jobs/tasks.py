import asyncio
import contextlib
import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Type,
    Union,
)

from loguru import logger

from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.plans import WeekPlan
from ai_content_pipeline.domain.story import (
    Arc,
    Chapter,
    ChapterBrief,
    WeekBrief,
    chapter_boundaries_for_week,
    determine_new_arc_start,
)
from ai_content_pipeline.domain.types import Platform, Profile
from ai_content_pipeline.generation.publications_generator import (
    DirectoryManager,
    ImageSpec,
    _parse_day,
)
from ai_content_pipeline.integrations.fanvue.publisher import FanvueAPIPublisher
from ai_content_pipeline.integrations.meta.graph_api import MetaPublisher
from ai_content_pipeline.jobs import approvals
from ai_content_pipeline.jobs.generation_backend import GenerationBackend
from ai_content_pipeline.jobs.queue import Job, Queue
from ai_content_pipeline.jobs.store import (
    JobEventKind,
    JobStatus,
    JobStore,
    JobType,
    PublicationStatus,
)
from ai_content_pipeline.llm.review import ImageReviewer, ReviewStatus, Verdict
from ai_content_pipeline.llm.utils.utils import planning_week_start
from ai_content_pipeline.planning.planning_manager import (
    PlanningManager,
    PlanOutcome,
    build_previous_storyline,
)
from ai_content_pipeline.planning.story_manager import (
    ArcOutcome,
    ChapterOutcome,
    StoryManager,
    build_router,
)
from ai_content_pipeline.profiles.repository import ProfileRepository
from ai_content_pipeline.publishing.posting_scheduler import (
    FANVUE_EDIT_MARGIN,
    PostingScheduler,
    is_due,
    read_upload_time,
)

Publisher = Union[Type[MetaPublisher], Type[FanvueAPIPublisher]]


@dataclass(frozen=True)
class ProfileJob:
    """Payload of a `plan` or a `schedule` node: one profile+platform+week."""

    profile: Profile
    platform: Platform
    week: str


@dataclass(frozen=True)
class StoryJob:
    """
    Payload of a `story` node: one profile+week (no platform — the arc and
    chapter are platform-blind/platform-aware-but-shared, never owned by one
    platform). `remaining_weeks` is how many more weeks follow this one in
    a `--weeks N` chain; `run_story` enqueues week+1's own `story` job
    (decremented) only once this week's arc+chapter are secured and this
    week's `plan` jobs are enqueued.
    """

    profile: Profile
    week: str
    remaining_weeks: int = 0


@dataclass(frozen=True)
class ImageJob:
    """Payload of a `generate_image` node: one image."""

    profile: Profile
    platform: Platform
    week: str
    spec: ImageSpec
    output_path: Path
    planning_hash: str


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _outputs_dir(profile: Profile, platform: Platform) -> Path:
    return Path(profile.platform_info[platform].outputs_path)


def _publications_dir(profile: Profile, platform: Platform) -> Path:
    return _outputs_dir(profile, platform) / "publications"


def story_job_id(profile: Profile, week: str) -> str:
    return f"{JobType.STORY.value}:{profile.name}:{week}"


def plan_job_id(profile: Profile, platform: Platform, week: str) -> str:
    return f"{JobType.PLAN.value}:{profile.name}:{platform.value}:{week}"


def schedule_job_id(profile: Profile, platform: Platform, week: str) -> str:
    # Has a week dimension, unlike before `--weeks N`: with several weeks
    # planned in one `jobs run`, each week's images must fan in to their own
    # `schedule` job. One id per profile+platform (no week) would make the
    # second week's `_enqueue_schedule` reset the first week's params hash
    # (and fan-in group) through the same job id, instead of each week
    # getting its own resumable node.
    return f"{JobType.SCHEDULE.value}:{profile.name}:{platform.value}:{week}"


def _image_job_id(profile: Profile, platform: Platform, output_path: Path) -> str:
    # Relative to the publications folder so the id (and therefore resume)
    # survives the repo living at a different absolute path.
    rel = output_path.relative_to(_publications_dir(profile, platform))
    return f"{JobType.GENERATE_IMAGE.value}:{profile.name}:{platform.value}:{rel.as_posix()}"


@dataclass(frozen=True)
class ParsedJobId:
    type: str
    profile: str
    platform: str
    week: str


def parse_job_id(job_id: str) -> ParsedJobId:
    """
    Recovers (type, profile, platform, week) from a job id built by
    `story_job_id`/`plan_job_id`/`schedule_job_id`/`_image_job_id`. Used only
    by `jobs status`'s overview, to group the long-lived `jobs` table by week
    even for nodes created before `job_events` existed — the `jobs` table
    itself has no week column.

    `story` ids are `{type}:{profile}:{week}` (no platform segment at all —
    a story job covers a whole profile+week). `plan`/`schedule` ids are
    `{type}:{profile}:{platform}:{week}`, so the 4th colon-split segment is
    the week verbatim. `generate_image` ids are
    `{type}:{profile}:{platform}:{week}/day_N/{slug}_{index}.jpeg` — the
    week is the first path segment of that same 4th part. Profile names and
    `Platform` values never contain a colon or a slash, so splitting is
    unambiguous either way.

    Real DBs created before `schedule_job_id` grew a week dimension (ahead
    of `--weeks N`) still have `schedule:{profile}:{platform}` rows with no
    4th segment at all — observed against `.cache/jobs/migrated.db`. Those
    parse to `week="unknown"` instead of raising, so `jobs status` can still
    show the rest of the DB.
    """
    if job_id.startswith(f"{JobType.STORY.value}:"):
        parts = job_id.split(":", 2)
        profile = parts[1] if len(parts) > 1 else ""
        week = parts[2] if len(parts) > 2 else "unknown"
        return ParsedJobId(
            type=JobType.STORY.value, profile=profile, platform="", week=week
        )

    parts = job_id.split(":", 3)
    job_type = parts[0] if len(parts) > 0 else ""
    profile = parts[1] if len(parts) > 1 else ""
    platform = parts[2] if len(parts) > 2 else ""
    week = parts[3].split("/", 1)[0] if len(parts) > 3 else "unknown"
    return ParsedJobId(type=job_type, profile=profile, platform=platform, week=week)


def _group_key(profile: Profile, platform: Platform, planning_hash: str) -> str:
    """
    Fan-in group for the `schedule` node. The planning hash is part of the key
    so a re-planned week gets a fresh counter instead of reusing the old one,
    whose total was the previous week's image count.
    """
    return f"{profile.name}:{platform.value}:{planning_hash}"


class JobWaiting(Exception):
    """Not a failure: the job cannot finish yet and goes back to `pending`
    for a later run, with no failure recorded."""


class ScheduleWaiting(JobWaiting):
    """A `schedule` job published every day already due; the remaining days
    of its week are still in the future, so a later run must finish it."""


class StoryWaiting(JobWaiting):
    """The arc covering a `story` job's week waits for a human approval
    (`jobs/approvals.py`), so its chapter and plans are not written yet."""


@contextmanager
def _running(store: JobStore, job_id: str) -> Iterator[None]:
    store.mark_running(job_id)
    try:
        yield
    except JobWaiting:
        store.mark_pending(job_id)
        raise
    except Exception as e:
        # httpx/transport errors often have an empty str(); keep the type name.
        store.mark_failed(job_id, f"{type(e).__name__}: {e}")
        raise
    store.mark_done(job_id)


# A Fanvue day whose upload time is past or this close is kept as it is by a
# re-plan of its week: its post is out, or about to go out, and is not edited.
def kept_days(
    store: JobStore,
    profile: Profile,
    platform: Platform,
    week: str,
    days: Iterable[int],
    now: datetime,
) -> set[int]:
    """
    The days (numbers, out of `days`) of a started week that a re-plan keeps
    as they are, because they are already out: the planner writes only the
    others, around them, and the fan-out never touches their folders.

    On Meta, which posts each day at its time, a day published or being
    published. On Fanvue, which gets the whole week at once, a day published
    whose upload time is past or less than `FANVUE_EDIT_MARGIN` away (later
    ones are only scheduled, and their posts are updated), whose existing
    post is that close (it went out before its replacement was ready, so the
    day folder's time is not the post's), or published without a known post
    id, which could not be updated.
    """
    week_folder = _publications_dir(profile, platform) / week
    kept: set[int] = set()
    for day in days:
        row = store.publication(profile.name, platform, week, f"day_{day}")
        if row is None:
            continue
        status = PublicationStatus(row["status"])
        if platform is Platform.META:
            if status in (PublicationStatus.PUBLISHED, PublicationStatus.PUBLISHING):
                kept.add(day)
        elif (
            status is PublicationStatus.PUBLISHED
            and (
                row["platform_post_id"] is None
                or _goes_out_by(week_folder / f"day_{day}", now + FANVUE_EDIT_MARGIN)
            )
        ) or (
            # Whatever its status: a day outdated again before its schedule
            # ran is out once its old post went out.
            row["platform_post_id"] is not None
            and row["goes_out_at"] is not None
            and datetime.fromisoformat(row["goes_out_at"])
            <= now.astimezone(timezone.utc) + FANVUE_EDIT_MARGIN
        ):
            kept.add(day)
    return kept


def _goes_out_by(day_folder: Path, when: datetime) -> bool:
    try:
        return is_due(read_upload_time(day_folder), when)
    except (OSError, ValueError):
        # An unknown time may be past: never edit a post that may be out.
        return True


def _outdate_replanned_posts(
    store: JobStore, profile: Profile, week: str, days: Iterable[int]
) -> None:
    """Re-planned Fanvue days already sent to Fanvue: the next `schedule`
    updates their posts with the new plan (`JobStore.mark_outdated`). Meta
    has nothing to update: a re-plan keeps every Meta day already out.
    Each records when its existing post goes out, read before the fan-out
    rewrites the day folder, so the post is left alone once that comes."""
    week_folder = _publications_dir(profile, Platform.FANVUE) / week
    for day in days:
        try:
            goes_out_at: datetime | None = read_upload_time(week_folder / f"day_{day}")
        except (OSError, ValueError):
            goes_out_at = None
        if store.mark_outdated(
            profile.name, Platform.FANVUE, week, f"day_{day}", goes_out_at
        ):
            logger.info(
                "{} fanvue {} day_{} was planned again; its post will be updated",
                profile.name,
                week,
                day,
            )


async def run_plan(
    job: Job,
    store: JobStore,
    queue: Queue,
    *,
    use_initial_conditions: bool,
    refresh_model_cache: bool = False,
    repository: ProfileRepository,
    run_id: str,
) -> None:
    """
    Plans one profile+platform, then fans out one `generate_image` per image.

    A `plan` already `done` with unchanged inputs is not re-planned, but the
    fan-out still runs: that is what makes a resumed run re-enqueue only the
    images it never finished. In a week that has started, a re-plan keeps
    the days already out (`kept_days`) and plans only the others.

    Week chaining (`--weeks N`) is no longer this function's job: the
    "story" step (`run_story`) owns the chain of weeks per profile and only
    enqueues this week's `plan` jobs (one per platform) once its arc+chapter
    are secured. `run_plan` just plans the one week it was asked for.

    `run_id` (from `JobStore.start_run`, created once per `jobs run`
    invocation) tags every `job_events` row this call records, so the
    end-of-run summary and `jobs status` can group events by run.
    """
    payload: ProfileJob = job.payload
    profile, platform, week = payload.profile, payload.platform, payload.week

    # Hash exactly what the prompt gets: the previous-storyline text (persona
    # + platform notes + this week's chapter slice) plus the validated
    # prompts JSON plus the target week. That way editing the chapter slice
    # correctly invalidates this one, and nothing else does.
    platform_profile = repository.get_platform_profile(profile, platform)
    previous_storyline = build_previous_storyline(
        repository, profile, platform, platform_profile, use_initial_conditions, week
    )
    inputs = platform_profile.model_dump_json(include={"lang", "prompts"})
    inputs += previous_storyline
    inputs += week

    # A plan held for the AI reviewer's doubt and then rejected is planned
    # again, even in a week that has started: being held, it never got its
    # images, so none of it was published (days an earlier plan of the week
    # already published are kept, see below).
    plan_slot = approvals.plan_subject(platform, week)
    rejected = approvals.is_rejected(store, approvals.PLAN, profile.name, plan_slot)
    # Days rejected (or vetoed) and written again: `run_schedule` held the
    # whole week while the new days waited, so a plan made before they were
    # approved is planned again from them, even once started, while none of
    # the week is out. Once planned from them, a later change of its inputs
    # plans again only the days not out yet, as for any started week.
    days = store.latest_approval(approvals.CHAPTER_WEEK, profile.name, week)
    planned_at = store.last_event_at(
        job.id, [JobEventKind.PLAN_DONE, JobEventKind.PLAN_PARTIAL]
    )
    days_replaced = (
        days is not None
        and days["status"] == approvals.ApprovalStatus.APPROVED.value
        and store.last_rejected_approval_id(approvals.CHAPTER_WEEK, profile.name, week)
        is not None
        and planned_at is not None
        and planned_at < datetime.fromisoformat(days["decided_at"])
        and not store.published_days(profile.name, platform, week)
    )

    # A week that has started keeps what is already out: when it is planned
    # again (its inputs changed, a human rejected its plan, or an earlier
    # re-plan failed or was cut off), only the days that can still change
    # are planned, around the others (`kept_days`); when none can, the week
    # is frozen as it is. Checked *before* `store.create()`, which would
    # otherwise reset the job and lose that distinction. An unchanged hash
    # of a `done` plan is not a re-plan, just reused like any other done
    # week; a week whose days were replaced published nothing, so it is
    # planned again whole, and so is one never planned before.
    status_before = store.status(job.id)
    old_plan: WeekPlan | None = None
    kept: set[int] = set()
    if (
        not days_replaced
        and (
            rejected
            or status_before is not JobStatus.DONE
            or store.params_hash(job.id) != _hash(inputs)
        )
        and date.fromisoformat(week) <= date.today()
    ):
        with contextlib.suppress(FileNotFoundError):
            old_plan = repository.get_week_plan(profile, platform, week)
    if old_plan is not None:
        kept = kept_days(
            store,
            profile,
            platform,
            week,
            (day.day for day in old_plan.days),
            datetime.now(timezone.utc),
        )
    frozen = old_plan is not None and kept == {day.day for day in old_plan.days}
    new_plan: WeekPlan | None = None

    if frozen:
        logger.warning(
            "Week {} for {} {} is frozen (already started); not re-planning "
            "despite changed inputs",
            week,
            profile.name,
            platform.value,
        )
        store.record_event(
            run_id,
            job.id,
            JobType.PLAN,
            profile.name,
            platform,
            week,
            JobEventKind.PLAN_FROZEN,
        )
        if status_before is not JobStatus.DONE:
            # An earlier re-plan failed or was cut off, and nothing of the
            # week is left to plan: its saved plan is the one that stays.
            store.create(job.id, JobType.PLAN, profile.name, platform, _hash(inputs))
            store.mark_done(job.id)
        replanned = False
    else:
        status = store.create(
            job.id, JobType.PLAN, profile.name, platform, _hash(inputs)
        )
        replanned = status is not JobStatus.DONE or rejected
        if rejected:
            logger.info("Plan {} was rejected; planning it again", job.id)

        if replanned and kept:
            logger.info(
                "Week {} for {} {} has started: planning again all but days {}, "
                "which are already out",
                week,
                profile.name,
                platform.value,
                sorted(kept),
            )

        if not replanned:
            logger.info(
                "Plan already done for {} {} week {}, reusing it",
                profile.name,
                platform.value,
                week,
            )
            store.record_event(
                run_id,
                job.id,
                JobType.PLAN,
                profile.name,
                platform,
                week,
                JobEventKind.PLAN_REUSED,
            )
        else:
            try:
                with (
                    _running(store, job.id),
                    approvals.undone_unless_saved(store) as requests,
                ):
                    outcomes = await asyncio.to_thread(
                        PlanningManager(
                            template_profiles=[profile],
                            platform_name=platform,
                            use_initial_conditions=use_initial_conditions,
                            refresh_model_cache=refresh_model_cache,
                            repository=repository,
                            target_week=date.fromisoformat(week),
                            before_save=_plan_approval_request(
                                store,
                                profile,
                                platform,
                                forced=rejected,
                                loop=asyncio.get_running_loop(),
                                requests=requests,
                            ),
                            kept_days=[
                                day
                                for day in (old_plan.days if old_plan else [])
                                if day.day in kept
                            ],
                        ).plan
                    )
            except Exception as e:
                store.record_event(
                    run_id,
                    job.id,
                    JobType.PLAN,
                    profile.name,
                    platform,
                    week,
                    JobEventKind.PLAN_FAILED,
                    detail={
                        "error": f"{type(e).__name__}: {e}",
                        "invalid_attempts": getattr(e, "invalid_attempts", []),
                    },
                )
                raise
            logger.success(
                "{} planning done for {} week {}.", platform.name, profile.name, week
            )
            outcome = outcomes[0]
            new_plan = repository.get_week_plan(profile, platform, week)
            store.record_event(
                run_id,
                job.id,
                JobType.PLAN,
                profile.name,
                platform,
                week,
                JobEventKind.PLAN_PARTIAL if kept else JobEventKind.PLAN_DONE,
                detail={
                    "attempt": outcome.attempt,
                    "max_attempts": outcome.max_attempts,
                    "model": outcome.model,
                    "used_fallback": outcome.used_fallback,
                    "pinned_corrections": outcome.pinned_corrections,
                }
                # Why the AI reviewer doubted it or rejected it every time.
                | ({"review": outcome.review} if outcome.review else {})
                | (
                    {
                        "kept_days": sorted(kept),
                        "replanned_days": sorted(
                            day.day for day in new_plan.days if day.day not in kept
                        ),
                    }
                    if kept
                    else {}
                ),
            )
            for invalid_error in outcome.invalid_attempts:
                store.record_event(
                    run_id,
                    job.id,
                    JobType.PLAN,
                    profile.name,
                    platform,
                    week,
                    JobEventKind.PLAN_ATTEMPT_INVALID,
                    detail={"error": invalid_error},
                )

    if new_plan is not None:
        _remove_stale_images(profile, platform, new_plan, store, run_id, kept)
        if platform is Platform.FANVUE:
            _outdate_replanned_posts(
                store,
                profile,
                week,
                (day.day for day in new_plan.days if day.day not in kept),
            )

    if not approvals.is_approved(store, approvals.PLAN, profile.name, plan_slot):
        # No images, so no `schedule` either: nothing of it is published.
        logger.info("Plan {} waits for approval; its images wait too", job.id)
        return

    await _fan_out_images(
        profile, platform, week, store, queue, repository, run_id, kept
    )


_REPLANNED_REASON = (
    "You rejected the previous plan of this week; here is a new one "
    "(the AI reviewer passed it)."
)
_REWRITTEN_REASON = (
    "You rejected the previous days of this week; here are new ones "
    "(the AI reviewer passed them)."
)


def _plan_approval_request(
    store: JobStore,
    profile: Profile,
    platform: Platform,
    forced: bool,
    loop: asyncio.AbstractEventLoop,
    requests: list[int],
) -> Callable[[WeekPlan, PlanOutcome], None]:
    """Asks for a plan's approval before it is saved when the AI reviewer
    doubted it or rejected it on every attempt, and always after a human
    rejected the previous one (`forced`); any other plan is sent open to a
    veto until its week's deadline (`approvals.veto_window`). Asking first
    means a plan on disk always has its request: if asking fails, nothing is
    saved. Each request is added to `requests` (`approvals.undone_unless_saved`,
    which takes it back if the save fails).

    `PlanningManager.plan` runs in a worker thread (`asyncio.to_thread`)
    and `JobStore`'s SQLite connection belongs to the event loop's thread,
    so the request runs there while the worker waits for it."""

    async def request(plan: WeekPlan, reason: str) -> int:
        return approvals.request_plan_approval(
            store, profile.name, platform, plan, reason
        )

    async def veto(plan: WeekPlan, deadline: datetime) -> int:
        return approvals.request_plan_veto(
            store, profile.name, platform, plan, deadline
        )

    def ask(plan: WeekPlan, outcome: PlanOutcome) -> None:
        reason = outcome.review or (_REPLANNED_REASON if forced else None)
        if reason is not None:
            requests.append(
                asyncio.run_coroutine_threadsafe(request(plan, reason), loop).result()
            )
        elif (deadline := approvals.veto_window(plan.week)) is not None:
            requests.append(
                asyncio.run_coroutine_threadsafe(veto(plan, deadline), loop).result()
            )

    return ask


def _days_approval_request(
    store: JobStore,
    profile: Profile,
    requests: list[int],
    forced_week: str | None = None,
) -> Callable[[Chapter, ChapterOutcome], None]:
    """Same as `_plan_approval_request`, for the weeks of chapter days the
    AI reviewer flagged, and the vetoes of the other weeks the call wrote;
    `forced_week` was written again after a human rejected its previous
    days."""

    def ask(chapter: Chapter, outcome: ChapterOutcome) -> None:
        reviews = dict(outcome.reviews)
        if forced_week is not None:
            reviews.setdefault(forced_week, _REWRITTEN_REASON)
        for week, reason in reviews.items():
            requests.append(
                approvals.request_chapter_week_approval(
                    store, profile.name, week, chapter.week_slice(week), reason
                )
            )
        for week in outcome.written_weeks:
            deadline = approvals.veto_window(week)
            if week not in reviews and deadline is not None:
                requests.append(
                    approvals.request_chapter_week_veto(
                        store, profile.name, week, chapter.week_slice(week), deadline
                    )
                )

    return ask


def _weeks_written_after(
    repository: ProfileRepository, profile: Profile, week: str
) -> list[str]:
    chapter = repository.get_chapter_covering(profile, week)
    if chapter is None:
        return []
    start = date.fromisoformat(chapter.start_week)
    written = (
        (start + timedelta(weeks=i)).isoformat() for i in range(chapter.written_weeks)
    )
    return [later for later in written if later > week]


def _gate_week_days(
    manager: StoryManager,
    store: JobStore,
    repository: ProfileRepository,
    profile: Profile,
    week: str,
    job_id: str,
    run_id: str,
) -> None:
    """Holds what builds on `week`'s days (its plans, the next week's days)
    while a human has not approved days the AI reviewer flagged. Rejected
    days are written again (`chapter_done` with `stage: week` and
    `rewritten: true`) and asked about again. Weeks written after them
    (a chapter written whole, with the story gate off) are dropped with
    them, and their requests withdrawn: they continued the rejected days."""
    if approvals.is_rejected(store, approvals.CHAPTER_WEEK, profile.name, week):
        arc = repository.get_arc_covering(profile, week)
        if arc is None:
            raise RuntimeError(f"No arc covers week {week}, whose days were rejected")
        logger.info(
            "Days of {} {} were rejected; writing them again", profile.name, week
        )
        dropped = _weeks_written_after(repository, profile, week)
        with approvals.undone_unless_saved(store) as requests:
            chapter, outcome = manager.write_chapter_week(
                arc,
                week,
                before_save=_days_approval_request(
                    store, profile, requests, forced_week=week
                ),
                rewrite=True,
            )
        for later in dropped:
            approvals.withdraw(store, approvals.CHAPTER_WEEK, profile.name, later)
        store.record_event(
            run_id,
            job_id,
            JobType.STORY,
            profile.name,
            None,
            week,
            JobEventKind.CHAPTER_DONE,
            detail=_story_detail(chapter.start_week, outcome)
            | {"stage": "week", "week": week, "rewritten": True},
        )
    if not approvals.is_approved(store, approvals.CHAPTER_WEEK, profile.name, week):
        raise StoryWaiting(f"days of {profile.name} {week} wait for approval")


async def run_story(
    job: Job,
    store: JobStore,
    queue: Queue,
    *,
    repository: ProfileRepository,
    refresh_model_cache: bool = False,
    run_id: str,
    llm_retry_after: timedelta | None = None,
) -> None:
    """
    The "story" step: for one profile+week, ensures the arc and chapter
    covering that week exist (generating whichever is missing), enqueues
    that week's `plan` job for every platform, and — if more weeks remain in
    a `--weeks N` chain — enqueues week+1's own `story` job.

    An arc/chapter file that already exists is always reused, never
    regenerated: both are user-editable. If generating a missing one fails,
    nothing below it runs for this week (no `plan` jobs, no next-week
    `story` job) — same "a failed step blocks what depends on it" rule
    `run_plan` used to apply to `--weeks N` itself.

    Arc approval (`STORY_APPROVAL_REQUIRED`, see `jobs/approvals.py`): an arc
    generated here is held until a human approves it. Until then the job
    goes back to `pending` with nothing below it written, and a later run
    tries again; a rejected arc is generated again in the same slot and
    asked again. The request is made before the arc is written, so an arc on
    disk always has one, and taken back when the write fails
    (`approvals.undone_unless_saved`). A missing chapter goes through the
    same gate as its brief (`_gate_chapter_brief`) before its days are
    written. The arcs and chapter briefs of the next
    `STORY_APPROVAL_LEAD_WEEKS` weeks are generated and asked ahead, so the
    answer can come before their weeks are due (`_ask_ahead`).
    """
    payload: StoryJob = job.payload
    profile, week = payload.profile, payload.week

    store.create(job.id, JobType.STORY, profile.name, None)
    manager = StoryManager(profile, repository, refresh_model_cache=refresh_model_cache)

    try:
        with _running(store, job.id):
            with approvals.undone_unless_saved(store) as requests:
                arc, arc_generated, arc_outcome = manager.ensure_arc(
                    week, before_save=_approval_request(store, profile, requests)
                )
            if approvals.is_rejected(
                store, approvals.ARC, profile.name, arc.start_week
            ):
                logger.info(
                    "Arc {} {} was rejected; generating a new one",
                    profile.name,
                    arc.start_week,
                )
                with approvals.undone_unless_saved(store) as requests:
                    arc, arc_generated, arc_outcome = manager.ensure_arc(
                        week,
                        force=True,
                        before_save=_approval_request(store, profile, requests),
                    )
            store.record_event(
                run_id,
                job.id,
                JobType.STORY,
                profile.name,
                None,
                week,
                JobEventKind.ARC_DONE if arc_generated else JobEventKind.ARC_REUSED,
                detail=(
                    {
                        "start_week": arc.start_week,
                        "attempt": arc_outcome.attempt,
                        "model": arc_outcome.model,
                        "used_fallback": arc_outcome.used_fallback,
                    }
                    if arc_outcome is not None
                    else {"start_week": arc.start_week}
                ),
            )
            if not approvals.is_approved(
                store, approvals.ARC, profile.name, arc.start_week
            ):
                raise StoryWaiting(
                    f"arc {profile.name} {arc.start_week} waits for approval"
                )
            covering = repository.get_chapter_covering(profile, week)
            wrote_weeks = False
            if settings.story_approval_required and (
                covering is None or not covering.has_week(week)
            ):
                _gate_chapter_brief(manager, store, profile, arc, week, job.id, run_id)
                wrote_weeks = _write_weeks_through(
                    manager, store, repository, profile, arc, week, job.id, run_id
                )

            # A chapter that has W's days is reused as it is, even if only its
            # first weeks are written, so the later weeks keep their gate.
            with approvals.undone_unless_saved(store) as requests:
                chapter, chapter_generated, chapter_outcome = manager.ensure_chapter(
                    arc,
                    week,
                    before_save=_days_approval_request(store, profile, requests),
                )
            if not wrote_weeks:
                store.record_event(
                    run_id,
                    job.id,
                    JobType.STORY,
                    profile.name,
                    None,
                    week,
                    JobEventKind.CHAPTER_DONE
                    if chapter_generated
                    else JobEventKind.CHAPTER_REUSED,
                    detail=_story_detail(chapter.start_week, chapter_outcome),
                )
            _gate_week_days(manager, store, repository, profile, week, job.id, run_id)
    except StoryWaiting as e:
        logger.info("{} not planned yet: {}", job.id, e)
        return
    except Exception as e:
        store.record_event(
            run_id,
            job.id,
            JobType.STORY,
            profile.name,
            None,
            week,
            JobEventKind.STORY_FAILED,
            detail={"error": f"{type(e).__name__}: {e}"},
        )
        if payload.remaining_weeks > 0:
            next_week = (date.fromisoformat(week) + timedelta(days=7)).isoformat()
            logger.warning(
                "Week {} for {} not enqueued: week {} story generation failed",
                next_week,
                profile.name,
                week,
            )
            store.record_event(
                run_id,
                job.id,
                JobType.STORY,
                profile.name,
                None,
                week,
                JobEventKind.WEEK_NOT_ENQUEUED,
                detail={"next_week": next_week},
            )
        raise

    for platform in profile.platform_info:
        await queue.enqueue(
            JobType.PLAN.value,
            Job(
                id=plan_job_id(profile, platform, week),
                payload=ProfileJob(profile=profile, platform=platform, week=week),
            ),
        )

    if payload.remaining_weeks > 0:
        next_week = (date.fromisoformat(week) + timedelta(days=7)).isoformat()
        await queue.enqueue(
            JobType.STORY.value,
            Job(
                id=story_job_id(profile, next_week),
                payload=StoryJob(
                    profile=profile,
                    week=next_week,
                    remaining_weeks=payload.remaining_weeks - 1,
                ),
            ),
        )

    _ask_ahead(manager, store, repository, profile, week, run_id, llm_retry_after)


def _approval_request(
    store: JobStore, profile: Profile, requests: list[int]
) -> Callable[[Arc], object] | None:
    """What `ensure_arc` runs on a generated arc before writing it: ask for
    its approval, when the gate is on, adding the request to `requests`
    (`approvals.undone_unless_saved`, which takes it back if the write
    fails)."""
    if not settings.story_approval_required:
        return None
    return lambda arc: requests.append(
        approvals.request_arc_approval(store, profile.name, arc)
    )


def _brief_approval_request(
    store: JobStore, profile: Profile, requests: list[int]
) -> Callable[[ChapterBrief], object] | None:
    """Same as `_approval_request`, for a generated chapter brief."""
    if not settings.story_approval_required:
        return None
    return lambda brief: requests.append(
        approvals.request_chapter_brief_approval(store, profile.name, brief)
    )


def _week_brief_approval_request(
    store: JobStore, profile: Profile, requests: list[int]
) -> Callable[[WeekBrief], object] | None:
    """Same as `_approval_request`, for a generated week brief."""
    if not settings.story_approval_required:
        return None
    return lambda brief: requests.append(
        approvals.request_week_brief_approval(store, profile.name, brief)
    )


def _write_weeks_through(
    manager: StoryManager,
    store: JobStore,
    repository: ProfileRepository,
    profile: Profile,
    arc: Arc,
    week: str,
    job_id: str,
    run_id: str,
) -> bool:
    """
    With the gate on, writes the missing weeks of the chapter covering
    `week` up to it, in order, each once its week brief is approved
    (`_gate_week_brief`); raises `StoryWaiting` at the first one that is
    not. Each written week is a `chapter_done` event with `stage: week`.
    Returns whether it wrote any. A write after which the chapter still
    lacks that week raises, so a chapter that does not grow can never call
    the model again and again within one job.
    """
    wrote = False
    last_written: str | None = None
    while True:
        chapter = repository.get_chapter_covering(profile, week)
        if chapter is not None and chapter.has_week(week):
            return wrote
        if chapter is None:
            next_week = manager.ensure_chapter_brief(arc, week)[0].start_week
        elif chapter.next_week is not None:
            next_week = chapter.next_week
        else:
            raise RuntimeError(
                f"Chapter {chapter.start_week} is complete but has no days for "
                f"week {week}"
            )
        if next_week == last_written:
            raise RuntimeError(
                f"Week {next_week} was written, but the chapter covering week "
                f"{week} still has no days for week {next_week}"
            )
        # Each week continues the one before: flagged days hold the next.
        previous = (date.fromisoformat(next_week) - timedelta(weeks=1)).isoformat()
        _gate_week_days(manager, store, repository, profile, previous, job_id, run_id)
        _gate_week_brief(manager, store, profile, arc, next_week, job_id, run_id)
        with approvals.undone_unless_saved(store) as requests:
            chapter, outcome = manager.write_chapter_week(
                arc,
                next_week,
                before_save=_days_approval_request(store, profile, requests),
            )
        store.record_event(
            run_id,
            job_id,
            JobType.STORY,
            profile.name,
            None,
            week,
            JobEventKind.CHAPTER_DONE,
            detail=_story_detail(chapter.start_week, outcome)
            | {"stage": "week", "week": next_week},
        )
        wrote = True
        last_written = next_week


def _gate_week_brief(
    manager: StoryManager,
    store: JobStore,
    profile: Profile,
    arc: Arc,
    week: str,
    job_id: str,
    run_id: str,
) -> None:
    """Same as `_gate_chapter_brief`, for the brief of one week: generated
    (or regenerated after a rejection) and asked about before it is
    written, a `chapter_done` event with `stage: week_brief`, and
    `StoryWaiting` until it is approved."""
    with approvals.undone_unless_saved(store) as requests:
        brief, generated, outcome = manager.ensure_week_brief(
            arc,
            week,
            before_save=_week_brief_approval_request(store, profile, requests),
        )
    if approvals.is_rejected(store, approvals.WEEK_BRIEF, profile.name, week):
        logger.info(
            "Week brief {} {} was rejected; generating a new one", profile.name, week
        )
        with approvals.undone_unless_saved(store) as requests:
            brief, generated, outcome = manager.ensure_week_brief(
                arc,
                week,
                force=True,
                before_save=_week_brief_approval_request(store, profile, requests),
            )
    if generated:
        store.record_event(
            run_id,
            job_id,
            JobType.STORY,
            profile.name,
            None,
            week,
            JobEventKind.CHAPTER_DONE,
            detail=_story_detail(brief.chapter_start_week, outcome)
            | {"stage": "week_brief", "week": week},
        )
    if not approvals.is_approved(store, approvals.WEEK_BRIEF, profile.name, week):
        raise StoryWaiting(f"week brief {profile.name} {week} waits for approval")


def _gate_chapter_brief(
    manager: StoryManager,
    store: JobStore,
    profile: Profile,
    arc: Arc,
    week: str,
    job_id: str,
    run_id: str,
) -> None:
    """
    For a week whose days are not written yet: ensures the brief of the
    chapter covering it exists (generating it, or a new one in place of a rejected
    one, and asking for its approval before it is written) and raises
    `StoryWaiting` until it is approved. A generated brief is recorded as a
    `chapter_done` event with `stage: brief`.
    """
    with approvals.undone_unless_saved(store) as requests:
        brief, generated, outcome = manager.ensure_chapter_brief(
            arc, week, before_save=_brief_approval_request(store, profile, requests)
        )
    if approvals.is_rejected(
        store, approvals.CHAPTER_BRIEF, profile.name, brief.start_week
    ):
        logger.info(
            "Chapter brief {} {} was rejected; generating a new one",
            profile.name,
            brief.start_week,
        )
        with approvals.undone_unless_saved(store) as requests:
            brief, generated, outcome = manager.ensure_chapter_brief(
                arc,
                week,
                force=True,
                before_save=_brief_approval_request(store, profile, requests),
            )
    if generated:
        store.record_event(
            run_id,
            job_id,
            JobType.STORY,
            profile.name,
            None,
            week,
            JobEventKind.CHAPTER_DONE,
            detail=_story_detail(brief.start_week, outcome) | {"stage": "brief"},
        )
    if not approvals.is_approved(
        store, approvals.CHAPTER_BRIEF, profile.name, brief.start_week
    ):
        raise StoryWaiting(
            f"chapter brief {profile.name} {brief.start_week} waits for approval"
        )


def _story_detail(
    start_week: str, outcome: ArcOutcome | ChapterOutcome | None
) -> dict[str, object]:
    detail: dict[str, object] = {"start_week": start_week}
    if outcome is not None:
        detail |= {
            "attempt": outcome.attempt,
            "model": outcome.model,
            "used_fallback": outcome.used_fallback,
        }
    if isinstance(outcome, ChapterOutcome) and outcome.reviews:
        # Weeks the AI reviewer doubted or rejected on every attempt.
        detail["reviews"] = outcome.reviews
    return detail


def _failed_within(store: JobStore, job_id: str, retry_after: timedelta | None) -> bool:
    if retry_after is None:
        return False
    failed_at = store.last_event_at(job_id, [JobEventKind.STORY_FAILED])
    return failed_at is not None and (
        datetime.now(timezone.utc) - failed_at < retry_after
    )


def _ask_ahead(
    manager: StoryManager,
    store: JobStore,
    repository: ProfileRepository,
    profile: Profile,
    week: str,
    run_id: str,
    llm_retry_after: timedelta | None,
) -> None:
    """
    With the approval gate on, makes sure the arc and the chapter brief
    covering each of the `STORY_APPROVAL_LEAD_WEEKS` weeks after `week`
    exist and were asked about, so their answers can come before that week
    has to be planned. Goes week by week, arc before brief, and stops at the
    first one that is not approved yet: each builds on the one before it.
    """
    if not settings.story_approval_required:
        return
    start = date.fromisoformat(week)
    for offset in range(1, settings.story_approval_lead_weeks + 1):
        future = (start + timedelta(weeks=offset)).isoformat()
        if not _ask_arc_ahead(
            manager, store, repository, profile, future, run_id, llm_retry_after
        ):
            return
        if not _ask_chapter_brief_ahead(
            manager, store, repository, profile, future, run_id, llm_retry_after
        ):
            return
        if not _ask_week_brief_ahead(
            manager, store, repository, profile, future, run_id, llm_retry_after
        ):
            return


def _ask_arc_ahead(
    manager: StoryManager,
    store: JobStore,
    repository: ProfileRepository,
    profile: Profile,
    future: str,
    run_id: str,
    llm_retry_after: timedelta | None,
) -> bool:
    """
    True when the arc covering `future` is approved. Otherwise generates it
    when it is missing or rejected (asking for its approval) and returns
    False. Its events are recorded under the `story` job id of that arc's
    first week (no job row), so a failure is notified like any failed story
    job, once per error until a chapter brief or chapter is recorded for
    that week.
    Never raises: the week
    being planned does not depend on it. A failure is tried again on a later
    run, not before `llm_retry_after` (`jobs serve`); `jobs run` tries again
    right away.
    """
    slot = future
    try:
        existing = repository.get_arc_covering(profile, future)
        if existing is not None:
            slot = existing.start_week
            if approvals.is_approved(store, approvals.ARC, profile.name, slot):
                return True
            if not approvals.is_rejected(store, approvals.ARC, profile.name, slot):
                return False  # still waiting for an answer
        else:
            slot = determine_new_arc_start(
                repository.get_previous_arc(profile, before=future), future
            )
        if _failed_within(store, story_job_id(profile, slot), llm_retry_after):
            return False
        with approvals.undone_unless_saved(store) as requests:
            arc, _generated, outcome = manager.ensure_arc(
                future,
                force=existing is not None,
                before_save=_approval_request(store, profile, requests),
            )
        _record_ahead(
            store,
            profile,
            slot,
            run_id,
            JobEventKind.ARC_DONE,
            _story_detail(arc.start_week, outcome) | {"generated_ahead_for": future},
        )
    except Exception as e:
        _record_ahead_failure(store, profile, slot, future, run_id, "arc", e)
    return False


def _ask_chapter_brief_ahead(
    manager: StoryManager,
    store: JobStore,
    repository: ProfileRepository,
    profile: Profile,
    future: str,
    run_id: str,
    llm_retry_after: timedelta | None,
) -> bool:
    """
    True when `future` already has a chapter, or the brief of the chapter
    covering it is approved. Otherwise generates that brief when it is
    missing or rejected (asking for its approval) and returns False. Same
    events, failure handling and retry wait as `_ask_arc_ahead`; only runs
    once the arc covering `future` is approved.
    """
    slot = future
    try:
        if repository.get_chapter_covering(profile, future) is not None:
            return True
        arc = repository.get_arc_covering(profile, future)
        if arc is None:
            return False
        existing = repository.get_chapter_brief_covering(profile, future)
        if existing is not None:
            slot = existing.start_week
            kind = approvals.CHAPTER_BRIEF
            if approvals.is_approved(store, kind, profile.name, slot):
                return True
            if not approvals.is_rejected(store, kind, profile.name, slot):
                return False  # still waiting for an answer
        else:
            config = repository.get_story_config(profile)
            slot, _weeks = chapter_boundaries_for_week(
                arc, config.chapter_weeks, future
            )
        if _failed_within(store, story_job_id(profile, slot), llm_retry_after):
            return False
        with approvals.undone_unless_saved(store) as requests:
            brief, _generated, outcome = manager.ensure_chapter_brief(
                arc,
                future,
                force=existing is not None,
                before_save=_brief_approval_request(store, profile, requests),
            )
        _record_ahead(
            store,
            profile,
            slot,
            run_id,
            JobEventKind.CHAPTER_DONE,
            _story_detail(brief.start_week, outcome)
            | {"stage": "brief", "generated_ahead_for": future},
        )
    except Exception as e:
        _record_ahead_failure(store, profile, slot, future, run_id, "chapter brief", e)
    return False


def _ask_week_brief_ahead(
    manager: StoryManager,
    store: JobStore,
    repository: ProfileRepository,
    profile: Profile,
    future: str,
    run_id: str,
    llm_retry_after: timedelta | None,
) -> bool:
    """
    True when the days of `future` are written, or its week brief is
    approved. Otherwise, once the brief of its chapter is approved,
    generates its week brief when it is missing or rejected (asking for its
    approval) and returns False. Events go under `future`'s own `story` job
    id; same failure handling and retry wait as `_ask_arc_ahead`.
    """
    try:
        chapter = repository.get_chapter_covering(profile, future)
        if chapter is not None and chapter.has_week(future):
            return True
        arc = repository.get_arc_covering(profile, future)
        brief = repository.get_chapter_brief_covering(profile, future)
        if (
            arc is None
            or brief is None
            or not approvals.is_approved(
                store, approvals.CHAPTER_BRIEF, profile.name, brief.start_week
            )
        ):
            return False
        existing = repository.get_week_brief(profile, future)
        if existing is not None:
            kind = approvals.WEEK_BRIEF
            if approvals.is_approved(store, kind, profile.name, future):
                return True
            if not approvals.is_rejected(store, kind, profile.name, future):
                return False  # still waiting for an answer
        if _failed_within(store, story_job_id(profile, future), llm_retry_after):
            return False
        with approvals.undone_unless_saved(store) as requests:
            week_brief, _generated, outcome = manager.ensure_week_brief(
                arc,
                future,
                force=existing is not None,
                before_save=_week_brief_approval_request(store, profile, requests),
            )
        _record_ahead(
            store,
            profile,
            future,
            run_id,
            JobEventKind.CHAPTER_DONE,
            _story_detail(week_brief.chapter_start_week, outcome)
            | {"stage": "week_brief", "generated_ahead_for": future},
        )
    except Exception as e:
        _record_ahead_failure(store, profile, future, future, run_id, "week brief", e)
    return False


def _record_ahead(
    store: JobStore,
    profile: Profile,
    slot: str,
    run_id: str,
    kind: JobEventKind,
    detail: dict[str, object],
) -> None:
    store.record_event(
        run_id,
        story_job_id(profile, slot),
        JobType.STORY,
        profile.name,
        None,
        slot,
        kind,
        detail=detail,
    )


def _record_ahead_failure(
    store: JobStore,
    profile: Profile,
    slot: str,
    future: str,
    run_id: str,
    what: str,
    error: Exception,
) -> None:
    """Logs and records (as `story_failed` under the slot's story job id) a
    failure to prepare something ahead; never raises."""
    logger.warning(
        "Could not prepare the {} covering {} for {}: {}: {}",
        what,
        future,
        profile.name,
        type(error).__name__,
        error,
    )
    try:
        _record_ahead(
            store,
            profile,
            slot,
            run_id,
            JobEventKind.STORY_FAILED,
            {"error": f"{type(error).__name__}: {error}"},
        )
    except Exception:
        logger.exception("Could not record that failure either")


def _planned_images(
    profile: Profile,
    platform: Platform,
    plan: WeekPlan,
    skip_days: Collection[int] = (),
) -> list[tuple[Path, ImageSpec]]:
    """Every image this plan calls for, as (output_path, spec) pairs, leaving
    out the days in `skip_days`."""
    week_folder = _publications_dir(profile, platform) / plan.week
    images: list[tuple[Path, ImageSpec]] = []
    for day in plan.days:
        if day.day in skip_days:
            continue
        day_folder = week_folder / f"day_{day.day}"
        for publication in _parse_day(day):
            for spec in publication.images:
                images.append(
                    (day_folder / f"{publication.slug}_{spec.index}.jpeg", spec)
                )
    return images


def _forget_dropped_image_jobs(
    profile: Profile,
    platform: Platform,
    week: str,
    plan: WeekPlan,
    store: JobStore,
    run_id: str,
) -> None:
    """Forgets the unfinished image jobs of `week` that `plan` no longer
    calls for: an image a re-plan renamed before it was generated. Nothing
    would ever generate it, so its job would hold its day and ask for the
    GPU for good (`_remove_stale_images` only forgets the job of an image
    whose file exists)."""
    planned = {
        _image_job_id(profile, platform, path)
        for path, _ in _planned_images(profile, platform, plan)
    }
    for job_id in store.unfinished_jobs(_image_jobs_prefix(profile, platform, week)):
        if job_id in planned:
            continue
        logger.info("Forgetting {}: the plan of week {} dropped it", job_id, week)
        store.forget(job_id)
        store.record_event(
            run_id,
            job_id,
            JobType.GENERATE_IMAGE,
            profile.name,
            platform,
            week,
            JobEventKind.IMAGE_STALE_REMOVED,
            detail={"reason": "the plan no longer calls for it"},
        )


def _remove_stale_images(
    profile: Profile,
    platform: Platform,
    plan: WeekPlan,
    store: JobStore,
    run_id: str,
    kept: Collection[int] = (),
) -> None:
    """
    Called right after a week was actually (re)planned (not the "already
    done" path), before fan-out. New titles produce new file names
    (`{slug}_{index}.jpeg`), so a re-plan can leave old images sitting in
    `publications/{week}/day_*/` that `PostingScheduler` would otherwise glob
    and publish alongside the new ones. Only this week's own day folders are
    touched; `captions.txt`/`upload_times.txt` are untouched (`DirectoryManager`
    rewrites those) and so are other weeks' folders and the folders of the
    `kept` days, which a partial re-plan leaves as they are.
    """
    week_folder = _publications_dir(profile, platform) / plan.week
    if not week_folder.is_dir():
        return
    expected = {path for path, _ in _planned_images(profile, platform, plan)}
    kept_folders = {f"day_{day}" for day in kept}
    for day_folder in sorted(
        p
        for p in week_folder.glob("day_*")
        if p.is_dir() and p.name not in kept_folders
    ):
        images = (
            list(day_folder.glob("*.jpeg"))
            + list(day_folder.glob("*.jpg"))
            + list(day_folder.glob("*.png"))
        )
        for image_path in sorted(images):
            if image_path not in expected:
                logger.info(
                    "Removing stale image {} (week {} was re-planned)",
                    image_path,
                    plan.week,
                )
                image_path.unlink()
                # The image no longer belongs to the plan, so neither does
                # its job: without this, `jobs status` would keep counting it.
                stale_job_id = _image_job_id(profile, platform, image_path)
                store.forget(stale_job_id)
                store.record_event(
                    run_id,
                    stale_job_id,
                    JobType.GENERATE_IMAGE,
                    profile.name,
                    platform,
                    plan.week,
                    JobEventKind.IMAGE_STALE_REMOVED,
                    detail={"path": str(image_path), "reason": "week was re-planned"},
                )
    # A request about an image the new plan dropped holds nothing anymore,
    # including one whose file is already gone (a rejected image waiting
    # for its replacement).
    for image_path in approvals.withdraw_dropped_images(
        store, profile.name, platform, week_folder, expected
    ):
        logger.info("Withdrawing the approval request about {}", image_path)
        store.forget(_image_job_id(profile, platform, image_path))


async def _fan_out_images(
    profile: Profile,
    platform: Platform,
    week: str,
    store: JobStore,
    queue: Queue,
    repository: ProfileRepository,
    run_id: str,
    kept: Collection[int] = (),
) -> None:
    """Writes the week's day folders and enqueues the images still missing.
    The `kept` days of a partial re-plan are left alone: their folders,
    captions, upload times and images, and their image jobs."""
    plan = repository.get_week_plan(profile, platform, week)
    planning_hash = _hash(plan.model_dump_json())
    publications_dir = _publications_dir(profile, platform)
    _forget_dropped_image_jobs(profile, platform, week, plan, store, run_id)

    # captions.txt / upload_times.txt belong to the plan node, not to any
    # image: schedule reads them, so they must exist before any child runs.
    DirectoryManager(publications_dir).create_structure(plan, skip_days=kept)

    children: list[ImageJob] = [
        ImageJob(
            profile=profile,
            platform=platform,
            week=week,
            spec=spec,
            output_path=output_path,
            planning_hash=planning_hash,
        )
        for output_path, spec in _planned_images(profile, platform, plan, kept)
    ]

    pending: list[tuple[str, ImageJob]] = []
    for child in children:
        job_id = _image_job_id(profile, platform, child.output_path)
        subject = approvals.image_subject(platform, week, child.output_path)
        rejection = store.last_rejected_approval_id(
            approvals.IMAGE, profile.name, subject
        )
        # A human rejection is part of the image's inputs: its id changes the
        # hash once, so the image is generated again exactly once per
        # rejection, like a changed description.
        new_hash = _hash(
            child.spec.description
            if rejection is None
            else f"{child.spec.description}\nrejected #{rejection}"
        )
        # Read the stored hash *before* `store.create` overwrites it, so a
        # description change hiding behind an unchanged file name (same
        # slug+index, different image_description — `_remove_stale_images`
        # only catches a changed *name*) can be detected here: delete the
        # stale file so `run_generate_image`'s `output_path.exists()` check
        # does not short-circuit into skipping a regeneration it should do.
        previous_hash = store.params_hash(job_id)
        status = store.create(
            job_id,
            JobType.GENERATE_IMAGE,
            profile.name,
            platform,
            new_hash,
        )
        if status is not JobStatus.DONE:
            if (
                previous_hash is not None
                and previous_hash != new_hash
                and child.output_path.exists()
            ):
                reason = (
                    "a human rejected it"
                    if approvals.is_rejected(
                        store, approvals.IMAGE, profile.name, subject
                    )
                    else "description changed for the same file name"
                )
                logger.info("Removing stale image {} ({})", child.output_path, reason)
                child.output_path.unlink()
                if reason != "a human rejected it":
                    # A request still waiting was about the old image. A
                    # rejected one stays: it holds the day until the new
                    # image is asked about.
                    approvals.withdraw(store, approvals.IMAGE, profile.name, subject)
                store.record_event(
                    run_id,
                    job_id,
                    JobType.GENERATE_IMAGE,
                    profile.name,
                    platform,
                    week,
                    JobEventKind.IMAGE_STALE_REMOVED,
                    detail={"path": str(child.output_path), "reason": reason},
                )
            pending.append((job_id, child))

    # Only the images still to generate count down: one already done (left
    # as it was by a re-plan) never decrements, and would otherwise keep the
    # `schedule` from being enqueued until a later run.
    store.init_counter(_group_key(profile, platform, planning_hash), len(pending))

    logger.info(
        "{} {}: {}/{} images to generate",
        profile.name,
        platform.value,
        len(pending),
        len(children),
    )

    if not pending:
        # Nothing left to wait for, so the fan-in counter will never reach 0
        # on its own — enqueue schedule directly.
        await _enqueue_schedule(profile, platform, week, planning_hash, store, queue)
        return
    for job_id, child in pending:
        await queue.enqueue(JobType.GENERATE_IMAGE.value, Job(id=job_id, payload=child))


async def run_generate_image(
    job: Job,
    store: JobStore,
    queue: Queue,
    backend: GenerationBackend,
    run_id: str,
) -> None:
    """
    Generates one image, then enqueues `schedule` if it was the last one
    outstanding for its profile+platform (fan-in). A failure raises, so the
    counter is not decremented and `schedule` cannot start with a missing
    image; the retry happens on the next run.
    """
    payload: ImageJob = job.payload
    profile, platform = payload.profile, payload.platform
    subject = approvals.image_subject(platform, payload.week, payload.output_path)
    # The fan-out already removed a rejected image; this only guards a file
    # left behind by a run that died before generating its replacement.
    forced = approvals.is_rejected(store, approvals.IMAGE, profile.name, subject)
    if forced and payload.output_path.exists():
        payload.output_path.unlink()
    # An image nobody has to approve is open to a veto until its week's
    # deadline; after a rejection, the new image is always asked about.
    veto_until = None if forced else approvals.veto_window(payload.week)

    if payload.output_path.exists():
        # Same skip-if-exists as ImageGeneratorService today: cheaper than
        # trusting the store alone when the file is already on disk.
        logger.info("Skipping existing image: {}", payload.output_path)
        store.mark_done(job.id)
        store.record_event(
            run_id,
            job.id,
            JobType.GENERATE_IMAGE,
            profile.name,
            platform,
            payload.week,
            JobEventKind.IMAGE_REUSED,
        )
    else:
        # A reviewed image, or one open to a veto, is generated out of its
        # day folder and moved in only once judged and its request recorded:
        # neither a schedule running meanwhile nor a crash before the
        # verdict leaves an image nobody was asked about where
        # `PostingScheduler` looks (a rerun would take it as done).
        target = payload.output_path
        if _reviews_images(platform) or veto_until is not None:
            target = target.parent / ".reviewing" / target.name
            target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with _running(store, job.id):
                verdict = await _generate_reviewed(
                    payload, target, store, backend, job.id, run_id
                )
                reason = _image_hold_reason(verdict, forced)

                def move_into_place() -> None:
                    if target != payload.output_path:
                        target.replace(payload.output_path)
                        with contextlib.suppress(OSError):
                            target.parent.rmdir()

                if reason is None and veto_until is not None:
                    approvals.request_image_veto(
                        store,
                        profile.name,
                        platform,
                        payload.week,
                        payload.output_path,
                        payload.spec.description,
                        veto_until,
                        before_notice=move_into_place,
                    )
                elif reason is None:
                    move_into_place()
                else:
                    approvals.request_image_approval(
                        store,
                        profile.name,
                        platform,
                        payload.week,
                        payload.output_path,
                        payload.spec.description,
                        reason,
                        before_notice=move_into_place,
                    )
                logger.success("Image saved at: {}", payload.output_path)
        except Exception as e:
            store.record_event(
                run_id,
                job.id,
                JobType.GENERATE_IMAGE,
                profile.name,
                platform,
                payload.week,
                JobEventKind.IMAGE_FAILED,
                detail={"error": f"{type(e).__name__}: {e}"},
            )
            raise

    remaining = store.decrement_counter(
        _group_key(profile, platform, payload.planning_hash)
    )
    if remaining <= 0:
        await _enqueue_schedule(
            profile, platform, payload.week, payload.planning_hash, store, queue
        )


_META_IMAGE_CHECKS = [
    "is safe for work: no nudity, no exposed or see-through intimate areas, "
    "no sexual pose or act, nothing explicit or graphic;",
    "shows what the description asks for (setting, action, clothing, mood);",
    "has no visible defects: deformed hands, faces or bodies, extra or "
    "missing limbs, garbled text or watermarks.",
]
_REGENERATED_IMAGE_REASON = (
    "You rejected the previous image; here is a new one (the AI reviewer "
    "passed it, or it is not reviewed)."
)


def _reviews_images(platform: Platform) -> bool:
    """Whether `platform`'s images are reviewed. Only Meta's are: being safe
    for work is what matters there, while Fanvue images are explicit by
    design and no vision model that would look at them is available
    (DeepSeek, the only uncensored route, takes no images)."""
    return settings.image_review_enabled and platform is Platform.META


def _image_reviewer(platform: Platform) -> ImageReviewer | None:
    """The vision reviewer for `platform`'s images, or None when they are
    not reviewed (`_reviews_images`)."""
    if not _reviews_images(platform):
        return None
    return ImageReviewer(build_router(), sensitive=False)


async def _generate_reviewed(
    payload: ImageJob,
    path: Path,
    store: JobStore,
    backend: GenerationBackend,
    job_id: str,
    run_id: str,
) -> Verdict | None:
    """Generates the image at `path` and, when its platform's images are reviewed,
    generates it again while the reviewer fails it, up to
    `IMAGE_REVIEW_ATTEMPTS`. Returns the last verdict (None without a
    review); the last image is always kept, so one failed on every attempt
    is left to a human instead of leaving the day without it. Each attempt
    records `image_generated`, with the attempt and verdict in its detail
    when reviewed. A reviewer that cannot be set up (no model catalog) does
    not stop the image: it is generated once and left to a human."""
    setup_error: Verdict | None = None
    try:
        reviewer = _image_reviewer(payload.platform)
    except Exception as e:  # noqa: BLE001 - any failure to build the router
        logger.warning("AI image reviewer could not be set up: {}", e)
        reviewer = None
        setup_error = Verdict(
            ReviewStatus.DOUBT,
            f"The AI reviewer could not be set up ({type(e).__name__}: {e}).",
        )
    attempts = settings.image_review_attempts if reviewer is not None else 1
    verdict: Verdict | None = None
    for attempt in range(1, attempts + 1):
        await backend.generate(payload.spec, path)
        detail: dict[str, Any] | None = None
        if reviewer is not None:
            # The router makes blocking HTTP calls.
            verdict = await asyncio.to_thread(
                reviewer.review,
                payload.spec.description,
                path,
                _META_IMAGE_CHECKS,
            )
            detail = {"attempt": attempt, "review": verdict.status.value}
            if verdict.feedback:
                detail["feedback"] = verdict.feedback
        store.record_event(
            run_id,
            job_id,
            JobType.GENERATE_IMAGE,
            payload.profile.name,
            payload.platform,
            payload.week,
            JobEventKind.IMAGE_GENERATED,
            detail=detail,
        )
        if verdict is None or verdict.status is not ReviewStatus.FAIL:
            break
        if attempt < attempts:
            logger.info(
                "AI reviewer failed {} ({}); generating it again",
                payload.output_path,
                verdict.feedback,
            )
            path.unlink(missing_ok=True)
    return verdict or setup_error


def _image_hold_reason(verdict: Verdict | None, forced: bool) -> str | None:
    """Why a generated image waits for a human, or None when it does not:
    the reviewer doubted it, failed it on every attempt, or a human
    rejected the image it replaces (then it is always asked about)."""
    if verdict is not None and verdict.status is ReviewStatus.DOUBT:
        return verdict.feedback
    if verdict is not None and verdict.status is ReviewStatus.FAIL:
        return f"Rejected by the AI reviewer on every attempt: {verdict.feedback}"
    return _REGENERATED_IMAGE_REASON if forced else None


async def _enqueue_schedule(
    profile: Profile,
    platform: Platform,
    week: str,
    planning_hash: str,
    store: JobStore,
    queue: Queue,
) -> None:
    # One `schedule` per profile+platform+week (see schedule_job_id). Its
    # params hash is the planning hash, so a re-planned week resets it to
    # pending, and the payload's week limits what it publishes.
    job_id = schedule_job_id(profile, platform, week)
    status = store.create(
        job_id, JobType.SCHEDULE, profile.name, platform, planning_hash
    )
    if status is JobStatus.DONE:
        logger.info(
            "Schedule already done for {} {} week {}",
            profile.name,
            platform.value,
            week,
        )
        return
    await queue.enqueue(
        JobType.SCHEDULE.value,
        Job(
            id=job_id,
            payload=ProfileJob(profile=profile, platform=platform, week=week),
        ),
    )


async def enqueue_current_week_schedules(
    profiles: list[Profile], store: JobStore, queue: Queue, today: date
) -> None:
    """
    Resumes the week in progress, which no planning chain covers any more:
    each run's story -> plan -> images chain starts at
    `planning_week_start(today)`, the next Monday, so after a restart (or
    any run after Monday) nothing else would come back to it.

    - Its unfinished `schedule` jobs (`pending`, `running` or `failed`) are
      enqueued again: its days are published by several runs over the week.
      Its `plan` is enqueued too while an image of the week was rejected or
      is still to generate (a re-plan of the week in progress left some to
      generate): only the plan's fan-out enqueues images.
    - A platform whose `plan` is `done` but has no `schedule` row yet (its
      images never all finished, e.g. ComfyUI was down through Monday) gets
      its `plan` enqueued again instead, since its `schedule` cannot start
      before its images exist: that reuses the saved plan (or, if its inputs
      changed, plans again only the days not out yet, see `kept_days`) and
      fans out only the missing images, whose fan-in then enqueues the
      `schedule`.

    On a Monday the week in progress is the planning target itself, and its
    own chain does all this; doing it here too would run two jobs for one
    week, so it does nothing. Earlier weeks are left alone: their days are
    past and must not go out late. A week never planned, or whose plan
    failed, is skipped.
    """
    week_start = today - timedelta(days=today.weekday())
    if week_start == planning_week_start(today):
        return
    week = week_start.isoformat()
    for profile in profiles:
        for platform in Platform:
            payload = ProfileJob(profile=profile, platform=platform, week=week)
            job_id = schedule_job_id(profile, platform, week)
            status = store.status(job_id)
            if status is None:
                plan_id = plan_job_id(profile, platform, week)
                if store.status(plan_id) is JobStatus.DONE:
                    logger.info("Resuming the images of {}", plan_id)
                    await queue.enqueue(
                        JobType.PLAN.value, Job(id=plan_id, payload=payload)
                    )
                continue
            if status is JobStatus.DONE:
                continue
            week_folder = _publications_dir(profile, platform) / week
            # Only the plan's fan-out enqueues an image: a rejected one, or
            # one a re-plan of this week left to generate. The schedule still
            # publishes the days it does not hold.
            if approvals.rejected_images(store, profile.name, platform, week_folder):
                logger.info("Generating rejected images of {} again", job_id)
                regenerate = True
            elif store.unfinished_jobs(_image_jobs_prefix(profile, platform, week)):
                logger.info("Generating the missing images of {}", job_id)
                regenerate = True
            else:
                regenerate = False
            if regenerate:
                await queue.enqueue(
                    JobType.PLAN.value,
                    Job(id=plan_job_id(profile, platform, week), payload=payload),
                )
            # The stored hash keeps `create` from treating it as a re-plan.
            store.create(
                job_id,
                JobType.SCHEDULE,
                profile.name,
                platform,
                store.params_hash(job_id),
            )
            logger.info("Enqueueing {} again (was {})", job_id, status.value)
            await queue.enqueue(JobType.SCHEDULE.value, Job(id=job_id, payload=payload))


class PublicationIncomplete(Exception):
    """A `schedule` job ended with days of its week not published."""


# Why a `schedule` holds a day: an image of it waits for a human, or is still
# to generate. Each says it for one day, then for several.
_APPROVAL = "approval"
_IMAGES = "images"
_WAITS_FOR = {
    _APPROVAL: ("waits for an image approval", "wait for an image approval"),
    _IMAGES: ("waits for its images", "wait for their images"),
}


def _not_yet_due(day_folder: Path, now: datetime) -> bool:
    try:
        return not is_due(read_upload_time(day_folder), now)
    except (OSError, ValueError):
        # An unreadable upload time is a broken day, never a waiting one.
        return False


def _raise_if_unpublished(
    store: JobStore,
    payload: ProfileJob,
    wait_for_upload_time: bool = True,
    started_at: datetime | None = None,
    held: Mapping[str, str] | None = None,
) -> None:
    """
    Fails the `schedule` job unless every `day_N` folder of its week is
    `published` in the store, or `held` (day folder name -> why: an image of
    it waits for a human approval or is still being generated, see
    `_WAITS_FOR`; the job waits for it, like a day
    not due yet). `PostingScheduler` logs and moves on when a day
    fails (or its folder is invalid), so without this check the job would
    end `done` with posts missing; `failed` makes the next `jobs run` retry
    it (`JobStore.create` resets `failed` to `pending`), and the store skips
    the days already out.

    Without `wait_for_upload_time`, Meta days whose `upload_time` was still
    in the future when the run started (`started_at`) are expected to be
    unpublished: when they are the only ones missing, it raises
    `ScheduleWaiting` instead, which leaves the job `pending` for a later
    run. Deciding against the start time, not the time of this check, keeps
    a day that became due while earlier days uploaded from counting as a
    failure. Fanvue gets the whole week at once, so its missing days are
    always a failure.
    """
    week_folder = _publications_dir(payload.profile, payload.platform) / payload.week
    days = (
        {p.name for p in week_folder.glob("day_*") if p.is_dir()}
        if week_folder.is_dir()
        else set()
    )
    if not days:
        raise PublicationIncomplete(f"No day folders to publish under {week_folder}")
    unpublished = days - store.published_days(
        payload.profile.name, payload.platform, payload.week
    )
    held = held or {}
    missing = sorted(unpublished - set(held))
    if unpublished and not missing:
        reasons = "; ".join(
            f"{', '.join(waiting)} {plural}"
            for reason, (_, plural) in _WAITS_FOR.items()
            if (waiting := sorted(d for d in unpublished if held[d] == reason))
        )
        raise ScheduleWaiting(
            f"{payload.profile.name} {payload.platform.value} week {payload.week}: "
            f"{reasons}"
        )
    if (
        missing
        and not wait_for_upload_time
        and payload.platform is Platform.META
        and all(
            _not_yet_due(week_folder / day, started_at or datetime.now(timezone.utc))
            for day in missing
        )
    ):
        raise ScheduleWaiting(
            f"{payload.profile.name} {payload.platform.value} week {payload.week}: "
            f"{', '.join(missing)} not due yet"
        )
    if missing:
        raise PublicationIncomplete(
            f"Not published for {payload.profile.name} {payload.platform.value} "
            f"week {payload.week}: {', '.join(missing)}"
        )


async def run_schedule(
    job: Job,
    store: JobStore,
    publisher: Publisher,
    run_id: str,
    wait_for_upload_time: bool = True,
    repository: ProfileRepository | None = None,
) -> None:
    """
    Uploads/schedules one profile+platform, same call as pipeline.schedule,
    but restricted to the week this job was planned for — `jobs run` never
    clears `outputs/`, so older week folders (including a legacy `week_1`)
    can still be sitting under `publications/` with past-due upload times
    that `PostingScheduler` would otherwise publish again immediately.

    It passes `store` as the `PostingScheduler`'s `job_store`, so a day
    already published is never published again: not when a `schedule` left
    `running` by a killed process is enqueued again, and not when a re-plan
    resets the job to `pending`. The job only ends `done` once every day of
    its week is published (`_raise_if_unpublished`).

    `wait_for_upload_time=False` publishes only the days already due (see
    `PostingScheduler`) and, when only future days are left, returns with
    the job back to `pending` and no event recorded, so a periodic caller
    runs it again later without counting a failure.

    Nothing of the week is published while its plan or chapter days wait
    for an approval or were rejected (`_wait_for_week_approvals`). Fanvue
    gets the whole week at once, after which a veto of its images, plan or
    days could no longer change it: `jobs serve` (`wait_for_upload_time=False`)
    leaves the job `pending` while one is open, and `jobs run`, which a
    human starts, closes them and goes ahead.
    """
    payload: ProfileJob = job.payload
    started_at = datetime.now(timezone.utc)
    week_folder = _publications_dir(payload.profile, payload.platform) / payload.week

    def held() -> dict[str, str]:
        """Each held day folder name, and why it waits (`_WAITS_FOR`)."""
        days = dict.fromkeys(_days_generating(store, payload, repository), _IMAGES)
        days.update(
            dict.fromkeys(
                approvals.held_image_days(
                    store, payload.profile.name, payload.platform, week_folder
                ),
                _APPROVAL,
            )
        )
        return days

    def holds(day_folder: Path) -> str | None:
        reason = held().get(day_folder.name)
        return _WAITS_FOR[reason][0] if reason is not None else None

    try:
        with _running(store, job.id):
            _wait_for_week_approvals(store, payload)
            closed = (
                _settle_week_vetoes(
                    store, payload, wait_for_vetoes=not wait_for_upload_time
                )
                if payload.platform is Platform.FANVUE
                else []
            )
            try:
                await PostingScheduler(
                    template_profiles=[payload.profile],
                    platform_name=payload.platform,
                    publisher=publisher,
                    weeks={payload.week},
                    job_store=store,
                    wait_for_upload_time=wait_for_upload_time,
                    holds=holds,
                ).upload()
            except BaseException:
                approvals.reopen_vetoes(
                    store,
                    closed,
                    store.published_days(
                        payload.profile.name, payload.platform, payload.week
                    ),
                )
                raise
            approvals.release_published_photos(
                store,
                payload.profile.name,
                payload.platform,
                week_folder,
                store.published_days(
                    payload.profile.name, payload.platform, payload.week
                ),
            )
            _raise_if_unpublished(
                store, payload, wait_for_upload_time, started_at, held()
            )
    except ScheduleWaiting as waiting:
        logger.info("Schedule waiting: {}", waiting)
        return
    except Exception as e:
        store.record_event(
            run_id,
            job.id,
            JobType.SCHEDULE,
            payload.profile.name,
            payload.platform,
            payload.week,
            JobEventKind.SCHEDULE_FAILED,
            detail={"error": f"{type(e).__name__}: {e}"},
        )
        raise
    store.record_event(
        run_id,
        job.id,
        JobType.SCHEDULE,
        payload.profile.name,
        payload.platform,
        payload.week,
        JobEventKind.SCHEDULE_DONE,
    )


def _image_jobs_prefix(profile: Profile, platform: Platform, week: str) -> str:
    """The prefix of every `generate_image` job id of one week."""
    return f"{JobType.GENERATE_IMAGE.value}:{profile.name}:{platform.value}:{week}/"


def _days_generating(
    store: JobStore, payload: ProfileJob, repository: ProfileRepository | None
) -> set[str]:
    """The day folders of a `schedule`'s week with an image still to
    generate: a re-plan of a week in progress regenerates some days while
    the others keep publishing, and such a day waits for its images like one
    waiting for an image approval.

    Only the images the week's current plan calls for count: a re-plan that
    renames an image leaves the old one's job unfinished for good, since
    nothing generates an image no plan calls for. Without a `repository`, or
    a plan to read, every unfinished image job of the week counts."""
    profile, platform, week = payload.profile, payload.platform, payload.week
    prefix = _image_jobs_prefix(profile, platform, week)
    unfinished = store.unfinished_jobs(prefix)
    if unfinished and repository is not None:
        try:
            plan = repository.get_week_plan(profile, platform, week)
        except (OSError, ValueError) as e:
            logger.warning(
                "Could not read the plan of {} {} {} ({}); every unfinished "
                "image job holds its day",
                profile.name,
                platform.value,
                week,
                e,
            )
        else:
            planned = {
                _image_job_id(profile, platform, path)
                for path, _ in _planned_images(profile, platform, plan)
            }
            unfinished = [job_id for job_id in unfinished if job_id in planned]
    return {job_id[len(prefix) :].split("/", 1)[0] for job_id in unfinished}


def _wait_for_week_approvals(store: JobStore, payload: ProfileJob) -> None:
    """Publishes nothing of a week whose plan or chapter days wait for an
    approval or were rejected (`ScheduleWaiting`): after a veto, its day
    folders still hold what was planned from what the human turned down,
    until the replacement is approved."""
    name, platform, week = payload.profile.name, payload.platform, payload.week
    subject = approvals.plan_subject(platform, week)
    if not approvals.is_approved(store, approvals.PLAN, name, subject):
        raise ScheduleWaiting(f"{name} {platform.value} {week}: its plan waits")
    if not approvals.is_approved(store, approvals.CHAPTER_WEEK, name, week):
        raise ScheduleWaiting(f"{name} {platform.value} {week}: its days wait")


def _settle_week_vetoes(
    store: JobStore, payload: ProfileJob, wait_for_vetoes: bool
) -> list[dict[str, Any]]:
    """Before Fanvue gets a week: waits for its open vetoes
    (`ScheduleWaiting`) unless `wait_for_vetoes` is False, which closes
    them instead and returns them, so a failed upload can reopen them."""
    name, platform, week = payload.profile.name, payload.platform, payload.week
    if not wait_for_vetoes:
        return approvals.close_week_vetoes(store, name, platform, week)
    vetoes = approvals.open_week_vetoes(store, name, platform, week)
    if vetoes:
        until = max(datetime.fromisoformat(row["veto_until"]) for row in vetoes)
        raise ScheduleWaiting(
            f"{name} {platform.value} {week}: {len(vetoes)} veto(es) open "
            f"until {until.astimezone():%a %d %b %H:%M}"
        )
    return []


def seed_publications(
    store: JobStore, profiles: list[Profile], now: datetime
) -> list[tuple[str, Platform, str, str]]:
    """
    TEMPORARY — remove once the first deploy of the per-day publications
    record is verified on the NAS (see the `jobs seed-publications`
    command).

    The publications table starts empty on the first deploy, so a `schedule`
    left `running` by the old code would publish its past days again. This
    marks those days as `published` (note `seeded`, no platform id) without
    calling any API: for every `schedule` job `running` or `done` (weeks the
    old code already started publishing), each `day_N` that has no row yet
    and is already on the platform — on Meta, whose old `schedule` slept
    until each `upload_time`, the days whose `upload_time` is before `now`;
    on Fanvue, whose old `schedule` sent the whole week at once (future days
    with `publishAt`), every day. A `pending` schedule never published
    anything, so its weeks are left alone. Returns what it seeded.
    """
    by_name = {p.name: p for p in profiles}
    seeded: list[tuple[str, Platform, str, str]] = []
    for job in store.all_jobs():
        if job["type"] != JobType.SCHEDULE.value or job["status"] not in (
            JobStatus.RUNNING.value,
            JobStatus.DONE.value,
        ):
            continue
        parsed = parse_job_id(job["id"])
        profile = by_name.get(parsed.profile)
        if profile is None or parsed.week == "unknown":
            logger.warning("Not seeding {}: unknown profile or week", job["id"])
            continue
        platform = Platform(parsed.platform)
        week_folder = _publications_dir(profile, platform) / parsed.week
        for day_folder in sorted(p for p in week_folder.glob("day_*") if p.is_dir()):
            if (
                store.publication_status(
                    profile.name, platform, parsed.week, day_folder.name
                )
                is not None
            ):
                continue
            try:
                upload_time = datetime.fromisoformat(
                    (day_folder / "upload_times.txt")
                    .read_text(encoding="utf-8")
                    .strip()
                    .replace("Z", "+00:00")
                )
            except (OSError, ValueError) as err:
                logger.warning("Not seeding {}: {}", day_folder, err)
                continue
            if upload_time.tzinfo is None:
                # Naive times are local, as in `PostingScheduler`.
                upload_time = upload_time.astimezone()
            if platform is Platform.META and upload_time >= now:
                continue
            store.mark_published(
                profile.name, platform, parsed.week, day_folder.name, note="seeded"
            )
            seeded.append((profile.name, platform, parsed.week, day_folder.name))
    return seeded
