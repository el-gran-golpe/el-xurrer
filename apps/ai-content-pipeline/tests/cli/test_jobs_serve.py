"""
`jobs serve`: the tick loop, what one tick does in serve mode, the jobs DB
lock it shares with `jobs run`/`jobs seed-publications`, and how `jobs
status` reports ticks. Every external effect (LLM, ComfyUI, Meta, Fanvue,
Drive) is faked; `_execute`'s own DAG is covered by tests/jobs/.
"""

import asyncio
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from pydantic import SecretStr

from ai_content_pipeline.cli.commands import jobs as jobs_cli
from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.jobs import serve
from ai_content_pipeline.jobs.queue import Job, Queue
from ai_content_pipeline.jobs.serve import serve_loop, tick_lock
from ai_content_pipeline.jobs.store import JobEventKind, JobStore, JobType


def _profile(name: str = "haru") -> SimpleNamespace:
    return SimpleNamespace(name=name)


def _db() -> Path:
    path = Path(settings.jobs_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# ---------------- the lock ----------------


def test_the_lock_is_exclusive_and_released_after_use():
    with tick_lock(_db()) as first:
        with tick_lock(_db()) as second:
            assert first is True
            assert second is False
    with tick_lock(_db()) as again:
        assert again is True


def test_jobs_run_refuses_to_start_while_the_lock_is_held(monkeypatch, capsys):
    executed = []

    async def fake_execute(*args, **kwargs):
        executed.append(args)
        return "run1", []

    monkeypatch.setattr(jobs_cli, "_execute", fake_execute)
    monkeypatch.setattr(jobs_cli, "resolve_profiles", lambda i, n: [_profile()])
    monkeypatch.setattr(jobs_cli, "validate_meta_profile_auth", lambda p: None)

    with tick_lock(_db()):
        with pytest.raises(typer.Exit) as exit_info:
            jobs_cli.run(
                profile_indexes=[],
                profile_names=None,
                use_initial_conditions=True,
                refresh_model_cache=False,
                skip_schedule=False,
                weeks=1,
                start_week=None,
            )

    assert exit_info.value.exit_code == 1
    assert executed == []
    assert "did not start" in capsys.readouterr().err


def test_seed_publications_refuses_to_start_while_the_lock_is_held(monkeypatch, capsys):
    JobStore(_db()).close()
    monkeypatch.setattr(jobs_cli, "resolve_profiles", lambda i, n: [_profile()])
    seeded = []
    monkeypatch.setattr(
        jobs_cli, "seed_publications", lambda *a, **k: seeded.append(a) or []
    )

    with tick_lock(_db()):
        with pytest.raises(typer.Exit) as exit_info:
            jobs_cli.seed_publications_command()

    assert exit_info.value.exit_code == 1
    assert seeded == []
    assert "did not start" in capsys.readouterr().err


# ---------------- backoff for failed LLM jobs ----------------


async def _run_story_and_plan(monkeypatch, store, retry_after):
    called: list[str] = []

    async def fake_story(job, *args, **kwargs):
        called.append(job.id)

    async def fake_plan(job, *args, **kwargs):
        called.append(job.id)

    monkeypatch.setattr(jobs_cli, "run_story", fake_story)
    monkeypatch.setattr(jobs_cli, "run_plan", fake_plan)
    queue = Queue()
    jobs_cli.register_handlers(
        queue,
        store,
        {},
        repository=None,
        use_initial_conditions=True,
        refresh_model_cache=False,
        schedule_concurrency=1,
        run_id="tick",
        llm_retry_after=retry_after,
    )
    await queue.enqueue(JobType.STORY.value, Job(id="story:haru:2026-12-21"))
    await queue.enqueue(JobType.PLAN.value, Job(id="plan:haru:meta:2026-12-21"))
    await queue.run()
    return called


def _fail(store, job_id, job_type, kind, platform=None):
    store.create(job_id, job_type, "haru", platform)
    store.mark_failed(job_id, "llm down")
    store.record_event(
        "earlier", job_id, job_type, "haru", platform, "2026-12-21", kind
    )


@pytest.mark.asyncio
async def test_a_recently_failed_story_or_plan_is_not_retried_yet(monkeypatch):
    store = JobStore(_db())
    _fail(store, "story:haru:2026-12-21", JobType.STORY, JobEventKind.STORY_FAILED)
    _fail(
        store,
        "plan:haru:meta:2026-12-21",
        JobType.PLAN,
        JobEventKind.PLAN_FAILED,
        Platform.META,
    )

    called = await _run_story_and_plan(monkeypatch, store, timedelta(minutes=60))

    assert called == []
    store.close()


@pytest.mark.asyncio
async def test_a_failed_story_or_plan_is_retried_once_the_backoff_passed(monkeypatch):
    store = JobStore(_db())
    _fail(store, "story:haru:2026-12-21", JobType.STORY, JobEventKind.STORY_FAILED)
    _fail(
        store,
        "plan:haru:meta:2026-12-21",
        JobType.PLAN,
        JobEventKind.PLAN_FAILED,
        Platform.META,
    )

    called = await _run_story_and_plan(monkeypatch, store, timedelta(0))

    assert sorted(called) == ["plan:haru:meta:2026-12-21", "story:haru:2026-12-21"]
    store.close()


@pytest.mark.asyncio
async def test_without_a_backoff_failed_llm_jobs_retry_right_away(monkeypatch):
    """`jobs run` passes no backoff: its behavior is unchanged."""
    store = JobStore(_db())
    _fail(store, "story:haru:2026-12-21", JobType.STORY, JobEventKind.STORY_FAILED)

    called = await _run_story_and_plan(monkeypatch, store, None)

    assert sorted(called) == ["plan:haru:meta:2026-12-21", "story:haru:2026-12-21"]
    store.close()


# ---------------- the loop ----------------


@pytest.mark.asyncio
async def test_a_failing_tick_does_not_stop_the_loop():
    calls = []

    async def tick():
        calls.append(len(calls))
        if len(calls) == 1:
            raise RuntimeError("first tick blew up")

    await serve_loop(tick, timedelta(0), asyncio.Event(), max_ticks=3)

    assert calls == [0, 1, 2]


@pytest.mark.asyncio
async def test_stop_ends_the_loop_after_the_tick_in_progress():
    stop = asyncio.Event()
    finished = []

    async def tick():
        stop.set()  # e.g. SIGTERM arriving mid-tick
        await asyncio.sleep(0)
        finished.append(True)

    await serve_loop(tick, timedelta(hours=1), stop)

    assert finished == [True]


# ---------------- one tick ----------------


def _wire_execute(monkeypatch, kinds):
    calls = []

    async def fake_execute(profiles, **kwargs):
        calls.append(kwargs)
        store = JobStore(_db())
        run_id = store.start_run({})
        for kind in kinds:
            store.record_event(
                run_id,
                "plan:haru:meta:2026-12-21",
                JobType.PLAN,
                "haru",
                Platform.META,
                "2026-12-21",
                kind,
            )
        store.finish_run(run_id, "success")
        store.close()
        return run_id, []

    monkeypatch.setattr(jobs_cli, "_execute", fake_execute)
    return calls


@pytest.fixture
def report_dir(monkeypatch, tmp_path):
    path = tmp_path / "runs"
    monkeypatch.setattr(settings, "jobs_report_dir", path)
    return path


@pytest.mark.asyncio
async def test_an_idle_tick_writes_no_report(monkeypatch, report_dir):
    calls = _wire_execute(monkeypatch, [JobEventKind.PLAN_REUSED])

    await jobs_cli.serve_tick([_profile()])

    assert calls[0]["serve"] is True
    assert calls[0]["weeks"] == settings.serve_weeks_ahead
    assert not report_dir.exists() or list(report_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_a_tick_that_did_something_writes_a_serve_report(monkeypatch, report_dir):
    _wire_execute(monkeypatch, [JobEventKind.PLAN_DONE])

    await jobs_cli.serve_tick([_profile()])

    assert len(list(report_dir.glob("*_jobs_serve.md"))) == 1


@pytest.mark.asyncio
async def test_a_tick_is_skipped_while_the_lock_is_held(monkeypatch, report_dir):
    calls = _wire_execute(monkeypatch, [JobEventKind.PLAN_DONE])

    with tick_lock(_db()):
        await jobs_cli.serve_tick([_profile()])

    assert calls == []


# ---------------- _execute in serve mode vs jobs run ----------------


def _wire_dag(monkeypatch):
    seen: dict = {"enqueued_current_week": False}

    def fake_build_backends(profiles, *, require_connection=True):
        seen["require_connection"] = require_connection
        return {}

    def fake_register(queue, store, backends, **kwargs):
        seen["register"] = kwargs

    async def fake_seed_story(*args):
        pass

    async def fake_enqueue_current(*args):
        seen["enqueued_current_week"] = True

    monkeypatch.setattr(jobs_cli, "build_backends", fake_build_backends)
    monkeypatch.setattr(jobs_cli, "register_handlers", fake_register)
    monkeypatch.setattr(jobs_cli, "seed_story", fake_seed_story)
    monkeypatch.setattr(
        jobs_cli, "enqueue_current_week_schedules", fake_enqueue_current
    )
    monkeypatch.setattr(jobs_cli, "meta_auth_failures", lambda p: frozenset({"haru"}))
    return seen


@pytest.mark.asyncio
async def test_serve_mode_tolerates_failures_and_never_waits(monkeypatch):
    seen = _wire_dag(monkeypatch)

    await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    assert seen["require_connection"] is False
    assert seen["register"]["meta_unavailable"] == frozenset({"haru"})
    assert seen["register"]["wait_for_upload_time"] is False
    assert seen["register"]["llm_retry_after"] == timedelta(
        minutes=settings.failed_llm_job_retry_minutes
    )
    assert seen["enqueued_current_week"] is True


@pytest.mark.asyncio
async def test_jobs_run_mode_is_unchanged(monkeypatch):
    seen = _wire_dag(monkeypatch)

    await jobs_cli._execute([_profile()], True, False, False, 1)

    assert seen["require_connection"] is True
    assert seen["register"]["meta_unavailable"] == frozenset()
    assert seen["register"]["wait_for_upload_time"] is True
    assert seen["register"]["llm_retry_after"] is None
    assert seen["enqueued_current_week"] is False


@pytest.mark.asyncio
async def test_a_pass_that_raises_is_recorded_as_failed(monkeypatch):
    _wire_dag(monkeypatch)

    async def broken_seed_story(*args):
        raise RuntimeError("profiles unreadable")

    monkeypatch.setattr(jobs_cli, "seed_story", broken_seed_story)

    with pytest.raises(RuntimeError):
        await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    store = JobStore(_db())
    assert store.list_runs(1)[0]["outcome"] == "failed"
    store.close()


# ---------------- jobs status ----------------


def test_status_shows_the_last_tick_and_the_last_run_that_did_something(capsys):
    store = JobStore(_db())
    busy = store.start_run({})
    store.record_event(
        busy,
        "plan:haru:meta:2026-12-21",
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-12-21",
        JobEventKind.PLAN_DONE,
    )
    store.finish_run(busy, "success")
    idle = store.start_run({"serve": True})
    store.record_event(
        idle,
        "plan:haru:meta:2026-12-21",
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-12-21",
        JobEventKind.PLAN_REUSED,
    )
    store.finish_run(idle, "success")
    started = store.list_runs(1)[0]["started_at"]
    store.close()

    jobs_cli.status(run=None, show_runs=False, limit=10)

    out = capsys.readouterr().out
    assert f"Last run or jobs serve tick: {started} (success)" in out
    assert f"Run {busy}:" in out


class _RecordingDrive:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def before_tick(self) -> None:
        self.calls.append("before")

    def after_tick(self) -> None:
        self.calls.append("after")


@pytest.mark.asyncio
async def test_a_tick_pulls_before_and_pushes_after_its_pass(monkeypatch, report_dir):
    _wire_execute(monkeypatch, [JobEventKind.PLAN_DONE])
    drive = _RecordingDrive()

    await jobs_cli.serve_tick([_profile()], drive)

    assert drive.calls == ["before", "after"]


@pytest.mark.asyncio
async def test_a_failed_pass_still_pushes_what_it_wrote(monkeypatch, report_dir):
    async def broken_execute(profiles, **kwargs):
        raise RuntimeError("tick blew up")

    monkeypatch.setattr(jobs_cli, "_execute", broken_execute)
    drive = _RecordingDrive()

    with pytest.raises(RuntimeError):
        await jobs_cli.serve_tick([_profile()], drive)

    assert drive.calls == ["before", "after"]


# ---------------- stopping and stalls ----------------


class _RecordingWatchdog:
    instances: list["_RecordingWatchdog"] = []

    def __init__(self, timeout, on_stall=None):
        self.timeout = timeout
        self.on_stall = on_stall
        self.beats = 0
        self.entered = False
        _RecordingWatchdog.instances.append(self)

    def beat(self):
        self.beats += 1

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.entered = False


@pytest.mark.asyncio
async def test_a_tick_runs_under_the_stall_watchdog_and_honours_stop(
    monkeypatch, report_dir
):
    _RecordingWatchdog.instances = []
    monkeypatch.setattr(jobs_cli, "StallWatchdog", _RecordingWatchdog)
    monkeypatch.setattr(settings, "serve_stall_minutes", 45)
    calls = _wire_execute(monkeypatch, [JobEventKind.PLAN_DONE])
    stop = asyncio.Event()

    await jobs_cli.serve_tick([_profile()], stop=stop)

    (watchdog,) = _RecordingWatchdog.instances
    assert watchdog.timeout == timedelta(minutes=45)
    assert watchdog.on_stall is not None
    assert calls[0]["stop"] is stop
    calls[0]["on_progress"]()
    assert watchdog.beats == 1


@pytest.mark.asyncio
async def test_execute_hands_stop_and_progress_to_the_queue(monkeypatch):
    seen = {}

    class _Queue(Queue):
        def __init__(self, stop=None, on_progress=None):
            super().__init__(stop=stop, on_progress=on_progress)
            seen["stop"], seen["on_progress"] = stop, on_progress

    monkeypatch.setattr(jobs_cli, "Queue", _Queue)
    monkeypatch.setattr(jobs_cli, "build_backends", lambda *a, **k: {})
    monkeypatch.setattr(jobs_cli, "meta_auth_failures", lambda profiles: frozenset())

    async def no_story(*args, **kwargs):
        return None

    async def no_schedules(*args, **kwargs):
        return None

    monkeypatch.setattr(jobs_cli, "seed_story", no_story)
    monkeypatch.setattr(jobs_cli, "enqueue_current_week_schedules", no_schedules)
    stop = asyncio.Event()

    def beat():
        return None

    await jobs_cli._execute(
        [_profile()], True, False, False, 1, serve=True, stop=stop, on_progress=beat
    )

    assert seen == {"stop": stop, "on_progress": beat}


def test_a_stalled_tick_fails_its_running_jobs_before_the_process_exits(monkeypatch):
    exits = []
    monkeypatch.setattr(jobs_cli, "exit_for_restart", lambda idle: exits.append(idle))
    store = JobStore(_db())
    run_id = store.start_run({})
    store.create("plan:haru:meta:2026-12-21", JobType.PLAN, "haru", Platform.META)
    store.mark_running("plan:haru:meta:2026-12-21")
    store.close()

    jobs_cli.stall_handler(_db())(timedelta(hours=1))

    store = JobStore(_db())
    (job,) = store.all_jobs()
    events = store.events_for_run(run_id)
    failed_at = store.last_event_at(
        "plan:haru:meta:2026-12-21", [JobEventKind.PLAN_FAILED]
    )
    store.close()
    assert job["status"] == "failed"
    assert "no progress for 1:00:00" in job["error"]
    # The failure time is what holds the LLM retry back after the restart.
    assert [e["kind"] for e in events] == ["plan_failed"]
    assert failed_at is not None
    assert exits == [timedelta(hours=1)]


# ---------------- Telegram notices ----------------


def _notice_texts():
    store = JobStore(_db())
    try:
        return [n["text"] for n in store.unsent_notices()]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_every_pass_queues_its_notices(monkeypatch):
    _wire_dag(monkeypatch)
    recorded = []
    monkeypatch.setattr(
        jobs_cli,
        "record_run_notices",
        lambda store, run_id, since: recorded.append((run_id, since)),
    )

    run_id, _ = await jobs_cli._execute([_profile()], True, False, False, 1)

    ((noticed_run, since),) = recorded
    assert noticed_run == run_id
    assert since <= JobStore(_db()).list_runs(1)[0]["started_at"]


@pytest.mark.asyncio
async def test_serve_mode_notifies_a_failing_meta_token(monkeypatch):
    _wire_dag(monkeypatch)

    await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    (text,) = _notice_texts()
    assert "Meta token of haru is failing" in text


def test_a_stalled_tick_queues_a_notice(monkeypatch):
    monkeypatch.setattr(jobs_cli, "exit_for_restart", lambda idle: None)
    JobStore(_db()).close()

    jobs_cli.stall_handler(_db())(timedelta(hours=1))

    (text,) = _notice_texts()
    assert "no progress for 1:00:00" in text


def test_no_bot_without_a_token_and_a_chat(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", None)
    monkeypatch.setattr(settings, "telegram_chat_id", 42)
    assert jobs_cli.telegram_bot_from_settings(_db()) is None

    monkeypatch.setattr(settings, "telegram_bot_token", SecretStr("1:abc"))
    monkeypatch.setattr(settings, "telegram_chat_id", None)
    assert jobs_cli.telegram_bot_from_settings(_db()) is None


def test_a_configured_bot_talks_to_the_configured_chat(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", SecretStr("1:abc"))
    monkeypatch.setattr(settings, "telegram_chat_id", 42)

    bot = jobs_cli.telegram_bot_from_settings(_db())

    assert bot is not None
    assert bot._chat_id == 42


@pytest.mark.asyncio
async def test_serve_announces_its_start_and_runs_the_bot_until_it_stops(monkeypatch):
    events = []

    class _Bot:
        def start(self, stop):
            events.append("start")
            thread = threading.Thread(target=stop.wait)
            thread.start()
            return thread

        def send_pending(self):
            events.append("send_pending")

    async def fake_tick(profiles, drive=None, stop=None):
        events.append("tick")

    class _Sync:
        def pull(self, dest):
            pass

        def push(self, src):
            pass

    monkeypatch.setattr(jobs_cli, "serve_tick", fake_tick)
    monkeypatch.setattr(jobs_cli, "get_gdrive_sync", lambda: _Sync())
    monkeypatch.setattr(jobs_cli, "telegram_bot_from_settings", lambda db: _Bot())

    await jobs_cli._serve([_profile()], max_ticks=1)

    assert events == ["start", "tick", "send_pending"]
    (text,) = _notice_texts()
    assert text == "jobs serve started for 1 profile(s): haru"


@pytest.mark.asyncio
async def test_serve_leaves_the_notices_queued_while_the_bot_is_still_sending(
    monkeypatch,
):
    sent = []

    class _BusyThread:
        def join(self, timeout=None):
            pass

        def is_alive(self):
            return True

    class _Bot:
        def start(self, stop):
            return _BusyThread()

        def send_pending(self):
            sent.append("send_pending")

    async def fake_tick(profiles, drive=None, stop=None):
        pass

    class _Sync:
        def pull(self, dest):
            pass

        def push(self, src):
            pass

    monkeypatch.setattr(jobs_cli, "serve_tick", fake_tick)
    monkeypatch.setattr(jobs_cli, "get_gdrive_sync", lambda: _Sync())
    monkeypatch.setattr(jobs_cli, "telegram_bot_from_settings", lambda db: _Bot())

    await jobs_cli._serve([_profile()], max_ticks=1)

    assert sent == []


@pytest.mark.asyncio
async def test_a_failing_tick_is_notified_once_until_a_tick_goes_through(
    monkeypatch, report_dir
):
    async def broken_execute(profiles, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(jobs_cli, "_execute", broken_execute)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await jobs_cli.serve_tick([_profile()])
    _wire_execute(monkeypatch, [JobEventKind.PLAN_REUSED])
    await jobs_cli.serve_tick([_profile()])
    monkeypatch.setattr(jobs_cli, "_execute", broken_execute)
    with pytest.raises(RuntimeError):
        await jobs_cli.serve_tick([_profile()])

    texts = _notice_texts()
    assert len(texts) == 2
    assert all("RuntimeError: disk full" in text for text in texts)


@pytest.mark.asyncio
async def test_a_tick_whose_report_cannot_be_written_is_notified(
    monkeypatch, report_dir
):
    _wire_execute(monkeypatch, [JobEventKind.PLAN_DONE])

    def unwritable(rows, label):
        raise OSError("read-only file system")

    monkeypatch.setattr(jobs_cli, "_write_report", unwritable)

    with pytest.raises(OSError):
        await jobs_cli.serve_tick([_profile()])

    (text,) = _notice_texts()
    assert "OSError: read-only file system" in text


@pytest.mark.asyncio
async def test_a_tick_whose_drive_pull_fails_is_notified(monkeypatch, report_dir):
    _wire_execute(monkeypatch, [JobEventKind.PLAN_DONE])

    class _BrokenDrive(_RecordingDrive):
        def before_tick(self) -> None:
            raise ConnectionError("Drive unreachable")

    with pytest.raises(ConnectionError):
        await jobs_cli.serve_tick([_profile()], _BrokenDrive())

    (text,) = _notice_texts()
    assert "ConnectionError: Drive unreachable" in text


@pytest.mark.asyncio
async def test_a_meta_auth_notice_that_cannot_be_queued_does_not_stop_the_tick(
    monkeypatch,
):
    _wire_dag(monkeypatch)

    def locked(store, profiles, failing):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(jobs_cli, "record_meta_auth_notices", locked)

    run_id, _ = await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    assert JobStore(_db()).list_runs(1)[0]["outcome"] != "failed"
    assert run_id


def test_only_one_process_sends_the_notices_of_a_jobs_db(tmp_path):
    """Two `jobs serve` on the same jobs DB would both read the same unsent
    notices and send them twice: only the first one gets the sender lock."""
    db = tmp_path / "state.db"

    with serve.notice_sender_lock(db) as first:
        with serve.notice_sender_lock(db) as second:
            assert (first, second) == (True, False)
    with serve.notice_sender_lock(db) as again:
        assert again is True


@pytest.mark.asyncio
async def test_a_second_serve_on_the_same_jobs_db_starts_no_bot(monkeypatch):
    started = []

    class _Bot:
        def start(self, stop):
            started.append("start")

    async def fake_tick(profiles, drive=None, stop=None):
        pass

    class _Sync:
        def pull(self, dest):
            pass

        def push(self, src):
            pass

    monkeypatch.setattr(jobs_cli, "serve_tick", fake_tick)
    monkeypatch.setattr(jobs_cli, "get_gdrive_sync", lambda: _Sync())
    monkeypatch.setattr(jobs_cli, "telegram_bot_from_settings", lambda db: _Bot())

    with serve.notice_sender_lock(_db()) as first_serve_sends:
        assert first_serve_sends
        await jobs_cli._serve([_profile()], max_ticks=1)

    assert started == []


@pytest.mark.asyncio
async def test_a_story_whose_arc_failed_ahead_is_not_retried_yet(monkeypatch):
    """Preparing an arc ahead records its failure under the story job of
    the arc's first week, which has no row yet: the story queued for that
    week waits like a failed one instead of calling the LLM again."""
    store = JobStore(_db())
    store.record_event(
        "earlier",
        "story:haru:2026-12-21",
        JobType.STORY,
        "haru",
        None,
        "2026-12-21",
        JobEventKind.STORY_FAILED,
    )

    called = await _run_story_and_plan(monkeypatch, store, timedelta(minutes=60))

    assert called == ["plan:haru:meta:2026-12-21"]
    store.close()


# ---------------- GPU sessions ----------------


def _wire_gpu_dag(monkeypatch, comfy_up: bool) -> dict:
    seen = _wire_dag(monkeypatch)
    backend = object()

    def fake_build_backends(profiles, *, require_connection=True):
        return {"haru": backend} if comfy_up else {}

    def fake_register(queue, store, backends, **kwargs):
        seen["backends"] = backends
        seen["may_generate"] = kwargs["may_generate"]
        seen["may_generate_now"] = (
            kwargs["may_generate"]() if kwargs["may_generate"] else None
        )

    monkeypatch.setattr(jobs_cli, "build_backends", fake_build_backends)
    monkeypatch.setattr(jobs_cli, "register_handlers", fake_register)
    seen["backend"] = backend
    return seen


@pytest.mark.asyncio
async def test_without_gpu_sessions_images_are_generated_whenever_comfyui_answers(
    monkeypatch,
):
    seen = _wire_gpu_dag(monkeypatch, comfy_up=True)

    await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    assert seen["backends"] == {"haru": seen["backend"]}
    assert seen["may_generate"] is None


@pytest.mark.asyncio
async def test_with_gpu_sessions_comfyui_alone_does_not_let_images_through(
    monkeypatch,
):
    monkeypatch.setattr(settings, "gpu_session_enabled", True)
    seen = _wire_gpu_dag(monkeypatch, comfy_up=True)

    await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    assert seen["backends"] == {}
    assert seen["may_generate_now"] is False


@pytest.mark.asyncio
async def test_an_approved_gpu_session_runs_once_comfyui_answers(monkeypatch):
    monkeypatch.setattr(settings, "gpu_session_enabled", True)
    store = JobStore(_db())
    session_id = store.create_gpu_session("2099-01-01T00:00:00+00:00")
    store.update_gpu_session(session_id, state="approved")
    store.close()
    seen = _wire_gpu_dag(monkeypatch, comfy_up=True)

    await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    assert seen["backends"] == {"haru": seen["backend"]}
    assert seen["may_generate_now"] is True
    store = JobStore(_db())
    # No image waited, so the end of the tick closed it.
    assert store.gpu_session(session_id)["state"] == "done"
    store.close()


@pytest.mark.asyncio
async def test_a_tick_that_leaves_images_waiting_requests_a_gpu_session(
    monkeypatch,
):
    monkeypatch.setattr(settings, "gpu_session_enabled", True)
    monkeypatch.setattr(settings, "gpu_window", "")
    monkeypatch.setattr(settings, "gpu_wol_mac", None)
    store = JobStore(_db())
    store.create(
        "generate_image:haru:meta:2099-01-05/day_1/a_0.jpeg",
        JobType.GENERATE_IMAGE,
        "haru",
        Platform.META,
        "h",
    )
    store.close()
    _wire_gpu_dag(monkeypatch, comfy_up=False)

    await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    store = JobStore(_db())
    session = store.open_gpu_session()
    texts = [n["text"] for n in store.unsent_notices()]
    store.close()
    assert session is not None and session["state"] == "requested"
    assert any("the PC is off" in text for text in texts)


@pytest.mark.asyncio
async def test_a_failing_gpu_session_step_still_queues_the_tick_notices(
    monkeypatch,
):
    monkeypatch.setattr(settings, "gpu_session_enabled", True)
    _wire_gpu_dag(monkeypatch, comfy_up=False)
    recorded = []
    monkeypatch.setattr(
        jobs_cli,
        "record_run_notices",
        lambda store, run_id, since: recorded.append(run_id),
    )

    def broken_reconcile(*args):
        raise OSError("Network is unreachable")

    monkeypatch.setattr(jobs_cli.gpu, "reconcile", broken_reconcile)

    run_id, _ = await jobs_cli._execute([_profile()], True, False, False, 1, serve=True)

    assert recorded == [run_id]


def test_gpu_settings_are_read_only_when_sessions_are_on(monkeypatch):
    assert jobs_cli.gpu_config_from_settings() is None

    monkeypatch.setattr(settings, "gpu_session_enabled", True)
    monkeypatch.setattr(settings, "gpu_wol_mac", "aa:bb:cc:dd:ee:ff")
    monkeypatch.setattr(settings, "gpu_wol_address", "192.168.1.255")
    sent = []
    monkeypatch.setattr(
        jobs_cli.gpu,
        "send_magic_packet",
        lambda mac, address: sent.append((mac, address)),
    )
    config = jobs_cli.gpu_config_from_settings()
    assert config is not None and config.wake is not None
    config.wake()
    assert sent == [("aa:bb:cc:dd:ee:ff", "192.168.1.255")]

    assert config.failed_image_retry == timedelta(hours=6)

    monkeypatch.setattr(settings, "gpu_wol_mac", "aa:bb:cc")
    with pytest.raises(ValueError, match="GPU_WOL_MAC is not a MAC address"):
        jobs_cli.gpu_config_from_settings()

    monkeypatch.setattr(settings, "gpu_wol_mac", None)
    monkeypatch.setattr(settings, "gpu_window", "25:00-26:00")
    with pytest.raises(ValueError, match="GPU window"):
        jobs_cli.gpu_config_from_settings()


def test_with_gpu_sessions_the_bot_answers_their_buttons_and_commands(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", SecretStr("1:abc"))
    monkeypatch.setattr(settings, "telegram_chat_id", 42)
    bot = jobs_cli.telegram_bot_from_settings(_db())
    assert bot is not None
    assert "/pausa" not in bot._commands and "gpu" not in bot._buttons

    monkeypatch.setattr(settings, "gpu_session_enabled", True)
    bot = jobs_cli.telegram_bot_from_settings(_db())

    assert bot is not None
    assert {"/pausa", "/reanudar"} <= set(bot._commands)
    assert "gpu" in bot._buttons
    assert "/pausa - pause the GPU session" in bot._help
