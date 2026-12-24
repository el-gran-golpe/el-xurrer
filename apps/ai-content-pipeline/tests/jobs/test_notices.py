"""
Notices are the messages `jobs serve` sends to Telegram: what failed, what
was published, a Meta token that stopped working. They are first written to
an outbox table in the jobs DB (`notices`) and sent later by the bot, so a
run never waits for Telegram and nothing is lost while it is unreachable.
A failure that repeats every tick is notified once, until its job recovers.
"""

from datetime import date, datetime, timedelta, timezone

from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.config import settings
from ai_content_pipeline.jobs import approvals, notices
from ai_content_pipeline.jobs.store import JobEventKind, JobStore, JobType

PLAN = "plan:haru:meta:2026-12-28"


def _store() -> JobStore:
    return JobStore(":memory:")


def _texts(store):
    return [n["text"] for n in store.unsent_notices()]


def _fail(store, run_id, error="model said no", job_id=PLAN):
    store.record_event(
        run_id,
        job_id,
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-12-28",
        JobEventKind.PLAN_FAILED,
        {"error": error},
    )


def test_a_failure_is_notified_once_while_it_keeps_failing():
    store = _store()
    for _ in range(3):
        run_id = store.start_run({})
        _fail(store, run_id)
        notices.record_run_notices(store, run_id, since="2000-01-01")

    (text,) = _texts(store)
    assert "Failed" in text
    assert "plan haru meta 2026-12-28" in text
    assert "model said no" in text


def test_a_new_error_on_the_same_job_is_notified_again():
    store = _store()
    for error in ("timeout", "quota exceeded"):
        run_id = store.start_run({})
        _fail(store, run_id, error=error)
        notices.record_run_notices(store, run_id, since="2000-01-01")

    assert len(_texts(store)) == 2


def test_after_the_job_recovers_the_same_failure_is_notified_again():
    store = _store()
    run_id = store.start_run({})
    _fail(store, run_id)
    notices.record_run_notices(store, run_id, since="2000-01-01")
    run_id = store.start_run({})
    store.record_event(
        run_id,
        PLAN,
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-12-28",
        JobEventKind.PLAN_DONE,
        {},
    )
    notices.record_run_notices(store, run_id, since="2000-01-01")
    run_id = store.start_run({})
    _fail(store, run_id)
    notices.record_run_notices(store, run_id, since="2000-01-01")

    assert len(_texts(store)) == 2


def test_the_days_published_since_the_run_started_go_in_one_notice():
    store = _store()
    store.mark_publishing("haru", Platform.META, "2026-12-21", "day_1")
    since = datetime.now(timezone.utc).isoformat()
    store.mark_publishing("haru", Platform.META, "2026-12-21", "day_2")
    store.mark_published("haru", Platform.META, "2026-12-21", "day_2", "ig-1")
    store.mark_publishing("haru", Platform.FANVUE, "2026-12-21", "day_2")
    store.mark_published("haru", Platform.FANVUE, "2026-12-21", "day_2", "fv-1")
    run_id = store.start_run({})

    notices.record_run_notices(store, run_id, since=since)

    (text,) = _texts(store)
    assert text.startswith("Published")
    assert "haru meta 2026-12-21 day_2" in text
    assert "haru fanvue 2026-12-21 day_2" in text
    assert "day_1" not in text


def test_a_run_with_nothing_to_tell_records_no_notice():
    store = _store()
    run_id = store.start_run({})

    notices.record_run_notices(store, run_id, since="2000-01-01")

    assert _texts(store) == []


def test_a_failing_meta_token_is_notified_once_and_again_after_it_recovers():
    store = _store()
    notices.record_meta_auth_notices(store, ["haru", "charly"], {"haru"})
    notices.record_meta_auth_notices(store, ["haru", "charly"], {"haru"})
    assert len(_texts(store)) == 1
    assert "haru" in _texts(store)[0]

    notices.record_meta_auth_notices(store, ["haru", "charly"], set())
    notices.record_meta_auth_notices(store, ["haru", "charly"], set())
    notices.record_meta_auth_notices(store, ["haru", "charly"], {"haru"})

    texts = _texts(store)
    assert len(texts) == 3
    assert texts[1] == "Meta token of haru works again."
    assert "failing" in texts[2]


def test_status_text_shows_the_last_run_failures_and_upcoming_weeks():
    store = _store()
    run_id = store.start_run({})
    store.finish_run(run_id, "success")
    store.create(PLAN, JobType.PLAN, "haru", Platform.META)
    store.mark_failed(PLAN, "model said no")
    old = "plan:haru:meta:2026-11-30"
    store.create(old, JobType.PLAN, "haru", Platform.META)
    store.mark_done(old)

    text = notices.status_text(store, today=date(2026, 12, 23))

    assert "Last run" in text and "success" in text
    assert "plan haru meta 2026-12-28: model said no" in text
    assert "haru meta 2026-12-28" in text
    assert "2026-11-30" not in text


def test_status_text_lists_what_waits_for_an_approval(monkeypatch):
    monkeypatch.setattr(settings, "story_approval_required", True)
    store = JobStore(":memory:")
    approval_id = store.add_approval("arc", "haru", "2027-01-04")

    text = notices.status_text(store, today=date(2026, 12, 23))

    assert text.endswith(
        f"Waiting for your approval:\n- #{approval_id} arc haru 2027-01-04"
    )


def test_status_text_shows_the_open_gpu_session():
    store = _store()
    assert "GPU session" not in notices.status_text(store, today=date(2026, 12, 23))
    session_id = store.create_gpu_session("2026-12-27T11:00:00+00:00")
    store.update_gpu_session(session_id, state="paused")

    text = notices.status_text(store, today=date(2026, 12, 23))

    assert f"GPU session #{session_id}: paused, 0 image(s) waiting" in text


def test_status_text_fits_one_telegram_message():
    store = _store()
    for week in range(60):
        monday = date(2027, 1, 4) + timedelta(weeks=week)
        job_id = f"plan:haru:meta:{monday.isoformat()}"
        store.create(job_id, JobType.PLAN, "haru", Platform.META)
        store.mark_failed(job_id, "x" * 300)

    text = notices.status_text(store, today=date(2026, 12, 23))

    assert len(text) <= notices.MAX_MESSAGE_CHARS


def test_unsent_notices_older_than_a_day_expire_instead_of_flooding_the_chat():
    store = _store()
    store.add_notice("old", created_at="2000-01-01T00:00:00+00:00")
    store.add_notice("new")

    expired = store.expire_notices(older_than=timedelta(days=1))

    assert expired == 1
    assert _texts(store) == ["new"]


def test_credentials_in_an_error_never_reach_the_notice():
    store = _store()
    run_id = store.start_run({})
    _fail(
        store,
        run_id,
        error="HTTPError: GET https://graph.example/me?access_token=EAAsecret1&f=id "
        "(Authorization: Bearer abc.def)",
    )

    notices.record_run_notices(store, run_id, since="2000-01-01")

    (text,) = _texts(store)
    assert "EAAsecret1" not in text and "abc.def" not in text
    assert "access_token=<redacted>" in text and "Bearer <redacted>" in text


def test_errors_that_only_differ_in_ids_or_numbers_are_one_notice():
    store = _store()
    for error in (
        "Timeout for prompt 8f3a9c2e1b7d4f60 at 17:00:01",
        "Timeout for prompt 1a2b3c4d5e6f7a8b at 17:15:09",
    ):
        run_id = store.start_run({})
        _fail(store, run_id, error=error)
        notices.record_run_notices(store, run_id, since="2000-01-01")

    assert len(_texts(store)) == 1


def test_an_expired_notice_frees_its_key_so_the_problem_is_notified_again():
    store = _store()
    store.add_notice(
        "old", dedup_key="meta_auth:haru", created_at="2000-01-01T00:00:00+00:00"
    )

    store.expire_notices(older_than=timedelta(days=1))

    assert store.add_notice("again", dedup_key="meta_auth:haru") is not None
    assert _texts(store) == ["again"]


def test_an_arc_reused_before_the_same_story_failure_is_not_a_recovery():
    """A story job whose arc exists but whose chapter keeps failing records
    `arc_reused` before every `story_failed`: that is not the job
    recovering, so the repeated failure stays one notice."""
    story = "story:haru:2026-12-28"
    store = _store()
    for _ in range(3):
        run_id = store.start_run({})
        for kind, detail in (
            (JobEventKind.ARC_REUSED, {}),
            (JobEventKind.STORY_FAILED, {"error": "chapter: model said no"}),
        ):
            store.record_event(
                run_id, story, JobType.STORY, "haru", None, "2026-12-28", kind, detail
            )
        notices.record_run_notices(store, run_id, since="2000-01-01")

    assert len(_texts(store)) == 1


def test_status_text_leaves_out_failed_jobs_of_no_known_week():
    """Ids from before weeks were part of them parse to week "unknown",
    which sorts after any date: they are not a current week."""
    store = _store()
    legacy = "schedule:haru:meta"
    store.create(legacy, JobType.SCHEDULE, "haru", Platform.META)
    store.mark_failed(legacy, "old failure")

    text = notices.status_text(store, today=date(2026, 12, 23))

    assert "old failure" not in text
    assert "Failing" not in text


def test_a_notice_telegram_refused_frees_its_key_so_the_problem_is_notified_again():
    store = _store()
    store.add_notice("Failed: plan haru meta", dedup_key="failed:x:1")
    (notice,) = store.unsent_notices()
    store.mark_notice_rejected(notice["id"], "400 Bad Request")

    store.add_notice("Failed: plan haru meta", dedup_key="failed:x:1")

    assert len(store.unsent_notices()) == 1


def test_status_text_lists_the_images_open_to_a_veto(tmp_path):
    store = JobStore(":memory:")
    veto = approvals.request_image_veto(
        store,
        "haru",
        Platform.META,
        "2027-01-04",
        tmp_path / "day_1" / "pic.jpeg",
        "A run",
        approvals.veto_deadline("2027-01-04"),
    )

    text = notices.status_text(store, today=date(2026, 12, 23))

    assert "Waiting for your approval" not in text
    assert (
        f"Going ahead unless you veto them:\n- #{veto} image haru "
        "meta 2027-01-04/day_1/pic.jpeg (until "
    ) in text


def test_a_partial_replan_is_a_recovery_of_its_plan():
    store = _store()
    run_id = store.start_run({})
    _fail(store, run_id)
    notices.record_run_notices(store, run_id, since="2000-01-01")
    run_id = store.start_run({})
    store.record_event(
        run_id,
        PLAN,
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-12-28",
        JobEventKind.PLAN_PARTIAL,
        {"kept_days": [1], "replanned_days": [2, 3, 4, 5, 6, 7]},
    )
    notices.record_run_notices(store, run_id, since="2000-01-01")
    run_id = store.start_run({})
    _fail(store, run_id)
    notices.record_run_notices(store, run_id, since="2000-01-01")

    assert len(_texts(store)) == 2
