import asyncio
import contextlib
import signal
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import typer
from loguru import logger

from ai_content_pipeline.cli.commands.utils import (
    profile_repository,
    get_gdrive_sync,
    resolve_profiles,
)
from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.types import Platform, Profile
from ai_content_pipeline.integrations.comfyui.local import ComfyLocal
from ai_content_pipeline.integrations.fanvue.publisher import FanvueAPIPublisher
from ai_content_pipeline.integrations.meta.graph_api import (
    MetaPublisher,
    validate_meta_profile_auth,
)
from ai_content_pipeline.jobs import approvals, gpu, report
from ai_content_pipeline.jobs.generation_backend import (
    GenerationBackend,
    LocalComfyBackend,
)
from ai_content_pipeline.integrations.telegram.bot_api import TelegramBotAPI
from ai_content_pipeline.jobs.notices import (
    error_digest,
    record_meta_auth_notices,
    record_run_notices,
    redact_secrets,
)
from ai_content_pipeline.jobs.queue import Job, Queue, StopFlag
from ai_content_pipeline.jobs.drive_cadence import DriveCadence
from ai_content_pipeline.jobs.telegram_bot import TelegramBot
from ai_content_pipeline.jobs.serve import (
    StallWatchdog,
    StopSignal,
    exit_for_restart,
    notice_sender_lock,
    serve_loop,
    tick_lock,
)
from ai_content_pipeline.jobs.store import (
    ROUTINE_EVENT_KINDS,
    JobEventKind,
    JobStatus,
    JobStore,
    JobType,
)
from ai_content_pipeline.jobs.tasks import (
    ProfileJob,
    Publisher,
    StoryJob,
    enqueue_current_week_schedules,
    parse_job_id,
    run_generate_image,
    run_plan,
    run_schedule,
    run_story,
    seed_publications,
    story_job_id,
)
from ai_content_pipeline.llm.utils.utils import (
    planning_week_start,
    validate_start_week,
)
from ai_content_pipeline.profiles.repository import ProfileRepository
from ai_content_pipeline.paths import RESOURCES_DIR

app = typer.Typer(help="Run the plan -> generate -> schedule DAG with resume support")

PUBLISHERS: dict[Platform, Publisher] = {
    Platform.META: MetaPublisher,
    Platform.FANVUE: FanvueAPIPublisher,
}


def register_handlers(
    queue: Queue,
    store: JobStore,
    backends: dict[str, GenerationBackend],
    *,
    repository: ProfileRepository,
    use_initial_conditions: bool,
    refresh_model_cache: bool,
    schedule_concurrency: int,
    run_id: str,
    skip_schedule: bool = False,
    meta_unavailable: frozenset[str] = frozenset(),
    wait_for_upload_time: bool = True,
    llm_retry_after: timedelta | None = None,
    may_generate: Callable[[], bool] | None = None,
) -> None:
    """
    Wires the 4 job types onto the queue. `may_generate`, when given, is
    asked before each image (a paused GPU session leaves the rest pending). Concurrency is decided here, per
    type, because it is a property of the resource each type contends for:

    - story: 1, same reasoning as `plan` below — it builds its own
      `ModelRouter` to generate an arc/chapter. `--weeks N` week ordering no
      longer depends on this being FIFO: each week's `story` job enqueues
      week+1's `story` job itself (`run_story`), once its own arc+chapter
      are secured and this week's `plan` jobs are enqueued, so the chain is
      explicit DAG edges rather than queue order.
    - plan: 1, because ModelRouter's key cursor is not concurrency-safe.
    - generate_image: 1, one local GPU (LocalComfyBackend). A backend for a
      different resource would ask for a different number.
    - schedule: one worker per possible schedule job, because Meta scheduling
      sleeps until each upload_time and must not hold the others behind it.
      With `--weeks N`, each profile+platform can have up to N schedule jobs
      outstanding at once (one per planned week), so the caller multiplies
      its worker count by `weeks` too — otherwise week 1's Meta sleep would
      block week 2's schedule job for the same profile+platform.

    A profile with no entry in `backends` (ComfyUI was unreachable, see
    `build_backends(require_connection=False)`) gets its `generate_image`
    jobs left `pending` for a later run. A profile in `meta_unavailable`
    (its Meta token failed validation) gets its Meta `schedule` jobs left
    the same way; its Fanvue jobs still run.

    `wait_for_upload_time` is passed to `run_schedule`. With
    `llm_retry_after`, a `story` or `plan` job that failed less than that
    long ago is left `failed` for a later run instead of calling the LLM
    again; so is a story whose arc failed to be prepared ahead that recently.
    """

    def failed_recently(job: Job, failure: JobEventKind) -> bool:
        status = store.status(job.id)
        # Preparing an arc ahead records its failure under the story job of
        # the arc's first week without failing that job (it may not even
        # have a row yet): a story counts as failed until it is done.
        failed = status is JobStatus.FAILED or (
            failure is JobEventKind.STORY_FAILED and status is not JobStatus.DONE
        )
        if llm_retry_after is None or not failed:
            return False
        failed_at = store.last_event_at(job.id, [failure])
        if (
            failed_at is None
            or datetime.now(timezone.utc) - failed_at >= llm_retry_after
        ):
            return False
        logger.info(
            "{} failed at {}; retried after {}", job.id, failed_at, llm_retry_after
        )
        return True

    async def handle_story(batch: list[Job]) -> None:
        if failed_recently(batch[0], JobEventKind.STORY_FAILED):
            return
        await run_story(
            batch[0],
            store,
            queue,
            repository=repository,
            refresh_model_cache=refresh_model_cache,
            run_id=run_id,
            llm_retry_after=llm_retry_after,
        )

    async def handle_plan(batch: list[Job]) -> None:
        if failed_recently(batch[0], JobEventKind.PLAN_FAILED):
            return
        await run_plan(
            batch[0],
            store,
            queue,
            use_initial_conditions=use_initial_conditions,
            refresh_model_cache=refresh_model_cache,
            repository=repository,
            run_id=run_id,
        )

    async def handle_generate_image(batch: list[Job]) -> None:
        job = batch[0]
        backend = backends.get(job.payload.profile.name)
        if backend is None:
            logger.debug("No image backend; {} waits for a later run", job.id)
            return
        if may_generate is not None and not may_generate():
            logger.info("GPU session not running; {} waits", job.id)
            return
        await run_generate_image(job, store, queue, backend, run_id)

    async def handle_schedule(batch: list[Job]) -> None:
        job = batch[0]
        payload: ProfileJob = job.payload
        if skip_schedule:
            # Left pending on purpose, so a later run without the flag publishes it.
            logger.warning("Skipping publish for {} (--skip-schedule)", job.id)
            store.record_event(
                run_id,
                job.id,
                JobType.SCHEDULE,
                payload.profile.name,
                payload.platform,
                payload.week,
                JobEventKind.SCHEDULE_SKIPPED,
            )
            return
        if (
            payload.platform is Platform.META
            and payload.profile.name in meta_unavailable
        ):
            logger.warning("Meta token invalid; {} waits for a later run", job.id)
            return
        await run_schedule(
            job,
            store,
            PUBLISHERS[job.payload.platform],
            run_id,
            wait_for_upload_time=wait_for_upload_time,
            repository=repository,
        )

    queue.register(JobType.STORY.value, handle_story, concurrency=1)
    queue.register(JobType.PLAN.value, handle_plan, concurrency=1)
    queue.register(JobType.GENERATE_IMAGE.value, handle_generate_image, concurrency=1)
    queue.register(
        JobType.SCHEDULE.value, handle_schedule, concurrency=schedule_concurrency
    )


async def seed_story(
    queue: Queue,
    profiles: list[Profile],
    weeks: int = 1,
    start: date | None = None,
) -> None:
    """
    Seeds one `story` root per profile: only the FIRST target week.
    `weeks=1` (the default, same as before `--weeks N`) is the whole chain;
    `weeks=N` seeds that first week with `remaining_weeks=N-1`, and
    `run_story` itself enqueues each following week's `story` job as a DAG
    edge — only after this week's arc+chapter are secured and this week's
    `plan` jobs are enqueued. This guarantees week order without relying on
    the `story` queue being FIFO, and — more importantly — means a failed
    week k is never followed by week k+1's story (or any of its platforms'
    plans) being built on top of it in the same run.

    The starting week is computed once here, not per profile or inside
    `StoryManager`, so every job in this run agrees on the same target week
    even if the run straddles midnight. `start` overrides it (`jobs run
    --start-week`, already checked by `validate_start_week`).

    Always seeded, even when a profile's week-1 story is already `done`:
    `run_story` reuses an existing arc/chapter instead of regenerating it,
    but still re-enqueues this week's `plan` jobs (which is how a resumed
    run re-enqueues only unfinished images) and, for `--weeks N`, still
    walks the chain forward to whichever week is not yet done.
    """
    if start is None:
        start = planning_week_start(date.today())
    week = start.isoformat()
    for profile in profiles:
        await queue.enqueue(
            JobType.STORY.value,
            Job(
                id=story_job_id(profile, week),
                payload=StoryJob(profile=profile, week=week, remaining_weeks=weeks - 1),
            ),
        )


def build_backends(
    profiles: list[Profile], *, require_connection: bool = True
) -> dict[str, GenerationBackend]:
    """
    One backend per profile, because the ComfyUI workflow is per profile
    (`{profile}_comfyworkflow.json`). Connection is checked once up front so a
    ComfyUI that is down fails before any planning burns LLM quota.

    With `require_connection=False` (a periodic caller, for which the GPU
    machine being off is normal) a ComfyUI that is down is logged and no
    backend is returned, so image jobs wait for a later run instead.
    """
    backends: dict[str, GenerationBackend] = {}
    for profile in profiles:
        client = ComfyLocal(
            workflow_path=RESOURCES_DIR
            / profile.name
            / f"{profile.name}_comfyworkflow.json",
            server_host=settings.comfy_host,
            server_port=settings.comfy_port,
        )
        if not backends:
            try:
                client.check_connection()
            except RuntimeError as e:
                if require_connection:
                    raise
                logger.warning("ComfyUI is down; images wait for a later run: {}", e)
                return {}
        backends[profile.name] = LocalComfyBackend(client)
    return backends


def meta_auth_failures(profiles: list[Profile]) -> frozenset[str]:
    """
    Validates every profile's Meta credentials and returns the names of the
    ones that failed, logging each failure instead of raising, so one bad
    token does not stop the other profiles from publishing.
    """
    failing = set()
    for profile in profiles:
        try:
            validate_meta_profile_auth(profile)
        except Exception as e:
            logger.error("Meta auth failed for {}: {}", profile.name, e)
            failing.add(profile.name)
    return frozenset(failing)


async def _execute(
    profiles: list[Profile],
    use_initial_conditions: bool,
    refresh_model_cache: bool,
    skip_schedule: bool,
    weeks: int,
    start_week: date | None = None,
    *,
    serve: bool = False,
    stop: StopFlag | None = None,
    on_progress: Callable[[], None] | None = None,
) -> tuple[str, list[report.RunRow]]:
    """
    Runs the DAG to completion and returns `(run_id, rows)`: `rows` is this
    run's end-of-run summary (built from `job_events`), for the caller
    (`run()`) to render, log, write to a file, and decide the exit code
    from. The `Queue` itself swallows handler exceptions (logging them and
    moving on, so one failed node does not kill the whole run) — `job_events`
    is how failures still surface here instead of being silently absorbed.

    `serve=True` is one `jobs serve` tick: it never sleeps until an upload
    time (Meta posts only the days already due), tolerates ComfyUI being
    down and a failing Meta token per profile, re-enqueues the unfinished
    `schedule` jobs of the week in progress, and spaces out retries of
    failed LLM jobs. If the pass itself raises, the run is recorded as
    `failed` before the error propagates. `stop` and `on_progress` go to the
    `Queue`: once `stop` is set, the jobs in progress finish and the rest
    wait for the next run.
    """
    db_path = Path(settings.jobs_db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Jobs state: {}", db_path)

    store = JobStore(db_path)
    since = datetime.now(timezone.utc).isoformat()
    run_id = store.start_run(
        {
            "profiles": [p.name for p in profiles],
            "weeks": weeks,
            "start_week": start_week.isoformat() if start_week else None,
            "skip_schedule": skip_schedule,
            "use_initial_conditions": use_initial_conditions,
            "refresh_model_cache": refresh_model_cache,
            **({"serve": True} if serve else {}),
        }
    )
    queue = Queue(stop=stop, on_progress=on_progress)
    try:
        meta_unavailable: frozenset[str] = frozenset()
        if serve and not skip_schedule:
            meta_unavailable = meta_auth_failures(profiles)
            try:
                record_meta_auth_notices(
                    store, [p.name for p in profiles], meta_unavailable
                )
            except Exception:
                # Telling the user must never stop the work itself.
                logger.exception("Could not queue the Meta auth notices")
        backends = build_backends(profiles, require_connection=not serve)
        comfy_up = bool(backends)
        gpu_config = gpu_config_from_settings() if serve else None
        if gpu_config is not None and not gpu.start_generating(
            store, datetime.now(timezone.utc), comfy_up
        ):
            if backends:
                logger.info("ComfyUI is up but no GPU session is running; images wait")
            backends = {}
        register_handlers(
            queue,
            store,
            backends,
            repository=profile_repository,
            use_initial_conditions=use_initial_conditions,
            refresh_model_cache=refresh_model_cache,
            # One schedule job per profile+platform+week can be outstanding
            # at once, so the worker count must scale with `weeks` too.
            schedule_concurrency=max(1, len(profiles) * len(Platform) * weeks),
            run_id=run_id,
            skip_schedule=skip_schedule,
            meta_unavailable=meta_unavailable,
            wait_for_upload_time=not serve,
            llm_retry_after=(
                timedelta(minutes=settings.failed_llm_job_retry_minutes)
                if serve
                else None
            ),
            may_generate=(
                (lambda: gpu.may_generate(store)) if gpu_config is not None else None
            ),
        )
        await seed_story(queue, profiles, weeks, start_week)
        if serve:
            await enqueue_current_week_schedules(profiles, store, queue, date.today())
        await queue.run()
        if gpu_config is not None:
            try:
                gpu.reconcile(store, datetime.now(timezone.utc), gpu_config, comfy_up)
            except Exception:
                # The tick's own notices still go out; the next tick retries.
                logger.exception("Could not move the GPU session forward")
        try:
            record_run_notices(store, run_id, since)
        except Exception:
            logger.exception("Could not queue the notices of run {}", run_id)
        rows = report.build_run_rows(store.events_for_run(run_id))
        store.finish_run(run_id, "failed" if report.count_failures(rows) else "success")
        return run_id, rows
    except BaseException:
        store.finish_run(run_id, "failed")
        raise
    finally:
        store.close()


def _lock_busy_exit(command: str) -> typer.Exit:
    typer.echo(
        f"Another jobs process (jobs serve or jobs run) is using {settings.jobs_db_path}; "
        f"`{command}` did not start. Stop the reconciler service first, or retry "
        "once the running command ends.",
        err=True,
    )
    return typer.Exit(1)


def _write_report(rows: list[report.RunRow], command: str) -> Path:
    table = report.render_table(rows)
    report_dir = Path(settings.jobs_report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    report_path = report_dir / f"{timestamp}_jobs_{command}.md"
    report_path.write_text(
        f"# jobs {command} — {timestamp}\n\n{table}\n", encoding="utf-8"
    )
    logger.info("\n{}", table)
    return report_path


_FAILURE_KIND = {
    JobType.STORY.value: JobEventKind.STORY_FAILED,
    JobType.PLAN.value: JobEventKind.PLAN_FAILED,
    JobType.GENERATE_IMAGE.value: JobEventKind.IMAGE_FAILED,
    JobType.SCHEDULE.value: JobEventKind.SCHEDULE_FAILED,
}


def _record_stall_failures(store: JobStore, job_ids: list[str], error: str) -> None:
    """A failure event per stalled job, in the run that stalled: the retry
    guard of `jobs serve` reads the failure time from it, so the job that hung
    waits FAILED_LLM_JOB_RETRY_MINUTES after the restart instead of hanging
    again right away."""
    run_id = store.last_run_id()
    if run_id is None:
        return
    for job_id in job_ids:
        parsed = parse_job_id(job_id)
        kind = _FAILURE_KIND.get(parsed.type)
        if kind is None:
            continue
        store.record_event(
            run_id,
            job_id,
            JobType(parsed.type),
            parsed.profile,
            Platform(parsed.platform) if parsed.platform else None,
            parsed.week,
            kind,
            detail={"error": error},
        )


def _queue_tick_failure_notice(db_path: Path, error: Exception) -> None:
    """A tick that raises is notified once per distinct error, until a tick
    goes through again."""
    text = f"{type(error).__name__}: {error}"
    try:
        store = JobStore(db_path)
        try:
            store.add_notice(
                "A jobs serve tick failed; the next one retries.\n"
                + redact_secrets(text)[:300],
                dedup_key=f"tick_failed:{error_digest(text)}",
            )
        finally:
            store.close()
    except Exception:
        logger.exception("Could not queue the tick failure notice")


def gpu_config_from_settings() -> gpu.GpuConfig | None:
    """The GPU session settings, or None when GPU_SESSION_ENABLED is off.
    Raises ValueError on an invalid GPU_WINDOW or GPU_WOL_MAC."""
    if not settings.gpu_session_enabled:
        return None
    mac = settings.gpu_wol_mac
    if mac:
        gpu.mac_bytes(mac)
    address = settings.gpu_wol_address
    return gpu.GpuConfig(
        window=gpu.GpuWindow.parse(settings.gpu_window),
        deadline_margin=timedelta(hours=settings.gpu_deadline_margin_hours),
        postpone=timedelta(minutes=settings.gpu_postpone_minutes),
        host_seen_within=timedelta(minutes=settings.gpu_host_seen_minutes),
        wake_timeout=timedelta(minutes=settings.gpu_wake_timeout_minutes),
        failed_image_retry=timedelta(hours=settings.gpu_failed_image_retry_hours),
        wake=(lambda: gpu.send_magic_packet(mac, address)) if mac else None,
    )


def telegram_bot_from_settings(db_path: Path) -> TelegramBot | None:
    """The Telegram bot of `jobs serve`, or None when TELEGRAM_BOT_TOKEN or
    TELEGRAM_CHAT_ID is not set (notices then stay unsent in the jobs DB)."""
    token = settings.telegram_bot_token
    chat_id = settings.telegram_chat_id
    if token is None or chat_id is None:
        logger.info(
            "Telegram is off (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to get "
            "notices); notices stay in the jobs DB"
        )
        return None
    bot = TelegramBot(
        TelegramBotAPI(token.get_secret_value()),
        chat_id,
        db_path,
        poll_seconds=settings.telegram_poll_seconds,
    )
    if settings.gpu_session_enabled:
        postpone = timedelta(minutes=settings.gpu_postpone_minutes)
        bot.add_button_handler(
            gpu.CALLBACK_PREFIX,
            lambda store, data: gpu.button(store, data, postpone),
        )
        bot.add_command(
            "/pausa", gpu.command("pause", postpone), "pause the GPU session"
        )
        bot.add_command(
            "/reanudar", gpu.command("resume", postpone), "resume the GPU session"
        )
    return bot


def stall_handler(db_path: Path) -> Callable[[timedelta], None]:
    """
    What `StallWatchdog` does when a tick stops moving: marks the jobs
    still `running` as `failed` (so the one that hung is visible in `jobs
    status` and the report, and an LLM job waits for its retry interval
    instead of hanging again right away), then ends the process for the
    container to restart it.
    """

    def on_stall(idle: timedelta) -> None:
        try:
            store = JobStore(db_path)
            try:
                error = f"no progress for {idle}; jobs serve restarted"
                failed = store.fail_running(error)
                _record_stall_failures(store, failed, error)
                store.add_notice(
                    f"jobs serve made no progress for {idle} and restarts. "
                    f"Marked failed: {', '.join(failed) or 'nothing was running'}"
                )
            finally:
                store.close()
            logger.error("Stalled jobs marked failed: {}", failed)
        except Exception:
            logger.exception("Could not mark the stalled jobs failed")
        exit_for_restart(idle)

    return on_stall


async def serve_tick(
    profiles: list[Profile],
    drive: DriveCadence | None = None,
    stop: StopFlag | None = None,
) -> None:
    """
    One `jobs serve` tick: a `jobs run`-style pass in serve mode (see
    `_execute`) under the jobs DB lock, between `drive`'s periodic pull and
    its push-on-change. Skipped, with one log line, while a manual `jobs
    run` holds the lock. Writes a report file only when the tick recorded
    something beyond work found already done. Once `stop` is set, the jobs
    in progress finish and the rest wait for the next start. A tick in
    which no job starts or ends for SERVE_STALL_MINUTES ends the process
    (see `StallWatchdog`), so a hung call cannot block the service forever.
    """
    db_path = Path(settings.jobs_db_path)
    with tick_lock(db_path) as acquired:
        if not acquired:
            logger.info("jobs DB is locked by another jobs process; tick skipped")
            return
        try:
            await _tick(profiles, drive, stop, db_path)
        except Exception as e:
            # Whatever part of the tick failed: the pull, the pass, the push
            # or the report.
            _queue_tick_failure_notice(db_path, e)
            raise
        store = JobStore(db_path)
        try:
            store.release_notice_keys("tick_failed:")
        finally:
            store.close()


async def _tick(
    profiles: list[Profile],
    drive: DriveCadence | None,
    stop: StopFlag | None,
    db_path: Path,
) -> None:
    with StallWatchdog(
        timedelta(minutes=settings.serve_stall_minutes),
        on_stall=stall_handler(db_path),
    ) as watchdog:
        if drive is not None:
            drive.before_tick()
        try:
            run_id, _rows = await _execute(
                profiles,
                use_initial_conditions=True,
                refresh_model_cache=False,
                skip_schedule=False,
                weeks=settings.serve_weeks_ahead,
                serve=True,
                stop=stop,
                on_progress=watchdog.beat,
            )
        finally:
            # A failed tick may still have written an arc or chapter.
            if drive is not None:
                drive.after_tick()
    store = JobStore(db_path)
    try:
        events = store.events_for_run(run_id)
    finally:
        store.close()
    if all(JobEventKind(e["kind"]) in ROUTINE_EVENT_KINDS for e in events):
        logger.info("Tick {}: nothing new", run_id)
        return
    report_path = _write_report(report.build_run_rows(events), "serve")
    logger.info("Tick {} report: {}", run_id, report_path)


@app.command("run")
def run(
    profile_indexes: list[int] = typer.Option([], "-p", "--profile-indexes"),
    profile_names: Optional[str] = typer.Option(None, "-n", "--profile-names"),
    use_initial_conditions: bool = typer.Option(
        True, "--use-initial-conditions/--no-initial-conditions"
    ),
    refresh_model_cache: bool = typer.Option(
        False, "--refresh-model-cache", help="Refresh the cached model catalog."
    ),
    skip_schedule: bool = typer.Option(
        False,
        "--skip-schedule",
        help="Plan and generate only: never publish to Meta/Fanvue, and never "
        "sleep until upload_time. The schedule jobs stay pending for a later run.",
    ),
    weeks: int = typer.Option(
        1,
        "--weeks",
        min=1,
        help="Plan this many consecutive weeks per profile+platform in this "
        "run (today's target week, then the following weeks one after "
        "another), instead of only the current one.",
    ),
    start_week: Optional[str] = typer.Option(
        None,
        "--start-week",
        help="ISO date of the Monday to start planning from (default: today "
        "if Monday, else next Monday). Use it to plan a week that has already "
        "started; its past days are published as soon as they are scheduled. "
        "Must not be before the current week.",
    ),
):
    """
    Run plan -> generate -> schedule as a DAG for the selected profiles.

    Resumable: re-running the same command after a crash or Ctrl+C skips
    whatever already completed. Unlike `all run_all` this never clears
    outputs/, because those files are the checkpoint.
    """
    start: date | None = None
    if start_week is not None:
        try:
            start = validate_start_week(date.fromisoformat(start_week), date.today())
        except ValueError as e:
            raise typer.BadParameter(str(e), param_hint="--start-week")

    profiles = resolve_profiles(profile_indexes, profile_names)
    if not profiles:
        logger.warning("No profiles to process")
        return

    with tick_lock(Path(settings.jobs_db_path)) as acquired:
        if not acquired:
            raise _lock_busy_exit("jobs run")
        if not skip_schedule:
            # Nothing will be published in this run, so there is nothing to
            # validate Meta auth against.
            for profile in profiles:
                validate_meta_profile_auth(profile)

        _run_id, rows = asyncio.run(
            _execute(
                profiles,
                use_initial_conditions,
                refresh_model_cache,
                skip_schedule,
                weeks,
                start,
            )
        )
    get_gdrive_sync().push(RESOURCES_DIR)

    report_path = _write_report(rows, "run")
    failures = report.count_failures(rows)
    if failures:
        logger.error(
            "❌  DAG run finished with {} failure(s) — see {}", failures, report_path
        )
        raise typer.Exit(1)
    logger.success("✅  DAG run finished — see {}", report_path)


@app.command("seed-publications")
def seed_publications_command():
    """
    TEMPORARY, removed once the first deploy of the per-day publications
    record is verified: one-off for that deploy. Marks as published, without calling any
    API, the days already on the platform (past-due days on Meta, every day
    on Fanvue, which got the whole week at once) of every week whose schedule
    job already started (running or done), so the next `jobs run` does not
    publish them again.
    Run it right after stopping the old container, then `jobs run`.
    """
    db_path = Path(settings.jobs_db_path)
    if not db_path.exists():
        typer.echo(f"No jobs database found at {db_path}.")
        return

    profiles = resolve_profiles([], None)
    with tick_lock(db_path) as acquired:
        if not acquired:
            raise _lock_busy_exit("jobs seed-publications")
        store = JobStore(db_path)
        try:
            seeded = seed_publications(store, profiles, now=datetime.now(timezone.utc))
        finally:
            store.close()
    for profile_name, platform, week, day in seeded:
        typer.echo(f"{profile_name} {platform.value} {week} {day}")
    typer.echo(f"Seeded {len(seeded)} day(s) as published (no API was called).")


async def _serve(profiles: list[Profile], max_ticks: int | None = None) -> None:
    # Ends the tick in progress once its running jobs finish (the rest wait
    # in the jobs DB for the next start), then the loop.
    stop = StopSignal()
    with stop.on_signals(signal.SIGTERM, signal.SIGINT):
        await _serve_until_stopped(profiles, stop, max_ticks)


async def _serve_until_stopped(
    profiles: list[Profile], stop: StopSignal, max_ticks: int | None
) -> None:
    interval = timedelta(minutes=settings.serve_tick_minutes)
    logger.info(
        "jobs serve: one tick every {} for {} profile(s)", interval, len(profiles)
    )
    drive = DriveCadence(
        get_gdrive_sync(),
        RESOURCES_DIR,
        timedelta(minutes=settings.drive_pull_interval_minutes),
    )
    db_path = Path(settings.jobs_db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    sender_lock = contextlib.ExitStack()
    bot = telegram_bot_from_settings(db_path)
    if bot is not None and not sender_lock.enter_context(notice_sender_lock(db_path)):
        logger.warning(
            "Another jobs serve already sends the notices of this jobs DB; "
            "this one sends none"
        )
        bot = None
    bot_stop = threading.Event()
    bot_thread = bot.start(bot_stop) if bot is not None else None
    store = JobStore(db_path)
    try:
        # Also how a restart after a crash, a reboot or a stall shows up.
        store.add_notice(
            f"jobs serve started for {len(profiles)} profile(s): "
            + ", ".join(p.name for p in profiles)
        )
    finally:
        store.close()
    try:
        await serve_loop(
            lambda: serve_tick(profiles, drive, stop), interval, stop, max_ticks
        )
    finally:
        bot_stop.set()
        if bot is not None and bot_thread is not None:
            # The thread may be in a long poll; then send what the last tick
            # queued, so a shutdown does not hold it back until next start.
            await asyncio.to_thread(
                bot_thread.join, settings.telegram_poll_seconds + 15
            )
            if bot_thread.is_alive():
                # Still sending: a second sender would read the same rows
                # and send them twice. What is left goes out on next start.
                logger.warning("Telegram bot still busy; leaving its notices queued")
            else:
                try:
                    bot.send_pending()
                except Exception as e:
                    logger.warning("Could not send the last notices: {}", e)
        sender_lock.close()
    logger.info("jobs serve stopped")


@app.command("serve")
def serve() -> None:
    """
    Keep every loaded profile planned, generated and published, in one
    long-running process: a tick every SERVE_TICK_MINUTES (default 15) plans
    SERVE_WEEKS_AHEAD weeks (default 1) from the next Monday, generates the
    images ComfyUI can make, and publishes the Meta days already due (Fanvue
    gets the whole week with publishAt). It never sleeps until an upload
    time, waits for ComfyUI or a valid Meta token instead of failing, and
    retries failed LLM jobs at most every FAILED_LLM_JOB_RETRY_MINUTES.
    A failing tick is logged and the next one runs anyway; a tick in which
    no job starts or ends for SERVE_STALL_MINUTES (default 60) exits the
    process so the container restarts it. SIGTERM/Ctrl+C stop it once the
    jobs in progress finish. With TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
    set, it sends failures, publications and restarts to that chat and
    answers /estado there. With GPU_SESSION_ENABLED it generates images only
    inside a GPU session it opens, waking the GPU machine or asking first,
    and /pausa and /reanudar pause and resume it.
    """
    profiles = resolve_profiles([], None)
    if not profiles:
        logger.error("No profiles to serve")
        raise typer.Exit(1)
    db_path = Path(settings.jobs_db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # An unusable jobs DB is the one error no tick can recover from: fail at
    # startup so the container restart policy and its logs show it.
    JobStore(db_path).close()
    try:
        gpu_config_from_settings()
    except ValueError as e:
        logger.error("Invalid GPU session settings: {}", e)
        raise typer.Exit(1) from e
    asyncio.run(_serve(profiles))


@app.command("status")
def status(
    run: Optional[str] = typer.Option(
        None, "--run", help="Show this run id instead of the most recent one."
    ),
    show_runs: bool = typer.Option(
        False,
        "--runs",
        help="List recent runs (id, started, finished, outcome, "
        "failure count) instead of a report.",
    ),
    limit: int = typer.Option(
        10, "--limit", help="How many recent runs to list with --runs."
    ),
) -> None:
    """
    Read-only report on `jobs run` state from JOBS_DB_PATH: the last run's
    summary (or a specific `--run <id>`), plus a per profile/platform/week
    overview of current plan/images/schedule status. Never seeds or runs
    jobs, never pulls from Google Drive, never needs ComfyUI or LLM keys —
    `cli/main.py`'s top-level callback special-cases `jobs status` to skip
    the startup Drive pull and profile loading entirely.
    """
    db_path = Path(settings.jobs_db_path)
    if not db_path.exists():
        typer.echo(f"No jobs database found at {db_path}.")
        return

    store = JobStore(db_path)
    try:
        if show_runs:
            typer.echo(report.render_runs_list(store.list_runs(limit)))
            return

        last = store.list_runs(1)
        if last:
            typer.echo(
                f"Last run or jobs serve tick: {last[0]['started_at']} "
                f"({last[0]['outcome'] or 'in progress'})\n"
            )
        # Idle `jobs serve` ticks would otherwise always be the last run.
        target_run_id = run or store.last_run_id_with_news() or store.last_run_id()
        if target_run_id is None:
            typer.echo("No runs recorded yet.")
        else:
            typer.echo(f"Run {target_run_id}:\n")
            typer.echo(
                report.render_table(
                    report.build_run_rows(store.events_for_run(target_run_id))
                )
            )
            typer.echo("")

        overview_jobs = [
            {**job, **vars(parse_job_id(job["id"]))} for job in store.all_jobs()
        ]
        typer.echo("Current state:\n")
        typer.echo(report.render_overview(report.build_overview_rows(overview_jobs)))
        if approvals.anything_pending(store):
            typer.echo("")
            typer.echo(approvals.pending_text(store))
    finally:
        store.close()


def _answer_approval(approval_id: int, approve: bool) -> None:
    db_path = Path(settings.jobs_db_path)
    if not db_path.exists():
        typer.echo(f"No jobs database found at {db_path}.")
        raise typer.Exit(1)
    store = JobStore(db_path)
    try:
        decision = approvals.decide(store, approval_id, approve, by="cli")
    finally:
        store.close()
    typer.echo(decision.message)
    if not decision.changed:
        raise typer.Exit(1)


@app.command("approve")
def approve(
    approval_id: int = typer.Argument(
        ..., help="Approval number, as `jobs status` or Telegram show it."
    ),
) -> None:
    """
    Approves something that waits for a human approval (today: an arc the
    story step generated), the same as its Approve button on Telegram. The
    next run writes what depended on it. Only touches the local jobs DB.
    """
    _answer_approval(approval_id, approve=True)


@app.command("reject")
def reject(
    approval_id: int = typer.Argument(
        ..., help="Approval number, as `jobs status` or Telegram show it."
    ),
) -> None:
    """
    Rejects something that waits for a human approval, the same as its
    Reject button on Telegram: the next run generates a new one and asks
    again. Only touches the local jobs DB.
    """
    _answer_approval(approval_id, approve=False)
