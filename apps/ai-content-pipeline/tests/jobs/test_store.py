import pytest
import sqlite3
from datetime import datetime, timedelta, timezone

from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.jobs import store as store_module
from ai_content_pipeline.jobs.store import (
    JobEventKind,
    JobStatus,
    JobStore,
    JobType,
    PublicationStatus,
)


def _store() -> JobStore:
    return JobStore(":memory:")


def test_create_seeds_a_new_job_as_pending():
    store = _store()
    status = store.create("plan:haru:meta", JobType.PLAN, "haru", Platform.META)
    assert status is JobStatus.PENDING
    assert store.status("plan:haru:meta") is JobStatus.PENDING


def test_unknown_job_has_no_status():
    store = _store()
    assert store.status("nope") is None


def test_running_then_done_transitions():
    store = _store()
    job_id = "plan:haru:meta"
    store.create(job_id, JobType.PLAN, "haru", Platform.META)

    store.mark_running(job_id)
    assert store.status(job_id) is JobStatus.RUNNING

    store.mark_done(job_id)
    assert store.status(job_id) is JobStatus.DONE


def test_resume_skips_a_done_job_with_matching_params_hash():
    store = _store()
    job_id = "generate_image:haru:meta:slug:0"
    store.create(
        job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, params_hash="abc"
    )
    store.mark_done(job_id)

    status = store.create(
        job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, params_hash="abc"
    )

    assert status is JobStatus.DONE


def test_resume_reruns_a_done_job_whose_params_hash_changed():
    store = _store()
    job_id = "generate_image:haru:meta:slug:0"
    store.create(
        job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, params_hash="abc"
    )
    store.mark_done(job_id)

    status = store.create(
        job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, params_hash="different"
    )

    assert status is JobStatus.PENDING


def test_resume_reruns_a_previously_failed_job():
    store = _store()
    job_id = "generate_image:haru:meta:slug:0"
    store.create(job_id, JobType.GENERATE_IMAGE, "haru", Platform.META)
    store.mark_failed(job_id, "boom")

    status = store.create(job_id, JobType.GENERATE_IMAGE, "haru", Platform.META)

    assert status is JobStatus.PENDING
    assert store.status(job_id) is JobStatus.PENDING


def test_resume_leaves_a_pending_job_untouched():
    store = _store()
    job_id = "generate_image:haru:meta:slug:0"
    store.create(
        job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, params_hash="abc"
    )

    status = store.create(
        job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, params_hash="different"
    )

    assert status is JobStatus.PENDING


def test_fan_in_counter_reaches_zero_after_every_decrement():
    store = _store()
    store.init_counter("haru:meta", 3)

    assert store.decrement_counter("haru:meta") == 2
    assert store.decrement_counter("haru:meta") == 1
    assert store.decrement_counter("haru:meta") == 0


def test_init_counter_is_idempotent():
    store = _store()
    store.init_counter("haru:meta", 3)
    store.decrement_counter("haru:meta")
    store.init_counter("haru:meta", 3)  # re-seed on resume must not reset progress

    assert store.decrement_counter("haru:meta") == 1


# ---------------- run lifecycle + events ----------------


def test_start_run_returns_a_run_id_and_persists_the_args():
    store = _store()
    run_id = store.start_run({"weeks": 2, "skip_schedule": False})

    assert run_id
    runs = store.list_runs()
    assert len(runs) == 1
    assert runs[0]["run_id"] == run_id
    assert runs[0]["args"] == {"weeks": 2, "skip_schedule": False}
    assert runs[0]["finished_at"] is None
    assert runs[0]["outcome"] is None


def test_finish_run_records_outcome_and_finished_at():
    store = _store()
    run_id = store.start_run({})

    store.finish_run(run_id, "success")

    runs = store.list_runs()
    assert runs[0]["outcome"] == "success"
    assert runs[0]["finished_at"] is not None


def test_last_run_id_is_the_most_recently_started_run():
    store = _store()
    store.start_run({})
    second = store.start_run({})

    assert store.last_run_id() == second


def test_last_run_id_is_none_when_no_run_was_ever_started():
    store = _store()
    assert store.last_run_id() is None


def test_record_event_round_trips_through_events_for_run():
    store = _store()
    run_id = store.start_run({})

    store.record_event(
        run_id,
        "plan:haru:meta:2026-09-01",
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-09-01",
        JobEventKind.PLAN_DONE,
        detail={"attempt": 1, "max_attempts": 5},
    )

    events = store.events_for_run(run_id)
    assert len(events) == 1
    event = events[0]
    assert event["job_id"] == "plan:haru:meta:2026-09-01"
    assert event["type"] == "plan"
    assert event["profile"] == "haru"
    assert event["platform"] == "meta"
    assert event["week"] == "2026-09-01"
    assert event["kind"] == "plan_done"
    assert event["detail"] == {"attempt": 1, "max_attempts": 5}


def test_record_event_without_detail_round_trips_as_none():
    store = _store()
    run_id = store.start_run({})

    store.record_event(
        run_id,
        "plan:haru:meta:2026-09-01",
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-09-01",
        JobEventKind.PLAN_REUSED,
    )

    assert store.events_for_run(run_id)[0]["detail"] is None


def test_events_for_run_only_returns_that_runs_events():
    store = _store()
    run_a = store.start_run({})
    run_b = store.start_run({})
    store.record_event(
        run_a, "plan:a", JobType.PLAN, "a", Platform.META, "w", JobEventKind.PLAN_DONE
    )
    store.record_event(
        run_b, "plan:b", JobType.PLAN, "b", Platform.META, "w", JobEventKind.PLAN_DONE
    )

    assert [e["job_id"] for e in store.events_for_run(run_a)] == ["plan:a"]
    assert [e["job_id"] for e in store.events_for_run(run_b)] == ["plan:b"]


def test_list_runs_reports_a_failure_count_per_run():
    store = _store()
    run_id = store.start_run({})
    store.record_event(
        run_id,
        "plan:a",
        JobType.PLAN,
        "a",
        Platform.META,
        "w",
        JobEventKind.PLAN_FAILED,
        detail={"error": "boom"},
    )
    store.record_event(
        run_id,
        "img:a",
        JobType.GENERATE_IMAGE,
        "a",
        Platform.META,
        "w",
        JobEventKind.IMAGE_FAILED,
        detail={"error": "boom"},
    )
    store.record_event(
        run_id,
        "plan:b",
        JobType.PLAN,
        "b",
        Platform.META,
        "w",
        JobEventKind.PLAN_DONE,
    )

    runs = store.list_runs()
    assert runs[0]["failure_count"] == 2


def test_list_runs_orders_most_recent_first_and_respects_limit():
    store = _store()
    first = store.start_run({})
    second = store.start_run({})
    third = store.start_run({})

    runs = store.list_runs(limit=2)

    assert [r["run_id"] for r in runs] == [third, second]
    assert first not in [r["run_id"] for r in runs]


def test_all_jobs_returns_every_job_row():
    store = _store()
    store.create("plan:haru:meta:2026-09-01", JobType.PLAN, "haru", Platform.META)
    store.mark_done("plan:haru:meta:2026-09-01")

    jobs = store.all_jobs()

    assert len(jobs) == 1
    assert jobs[0]["id"] == "plan:haru:meta:2026-09-01"
    assert jobs[0]["type"] == "plan"
    assert jobs[0]["status"] == "done"


def test_schema_upgrades_an_existing_db_that_only_has_the_old_tables(tmp_path):
    """
    `JOBS_DB_PATH` points at a real file across `jobs run` invocations, so an
    existing DB created before `runs`/`job_events` existed must keep working
    once this code opens it — `CREATE TABLE IF NOT EXISTS` must only add the
    new tables, never touch `jobs`/`fan_in_counters` or their data.
    """
    db_path = tmp_path / "state.db"
    old_conn = sqlite3.connect(str(db_path))
    old_conn.executescript(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            profile TEXT NOT NULL,
            platform TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            params_hash TEXT
        );
        CREATE TABLE fan_in_counters (
            group_key TEXT PRIMARY KEY,
            remaining INTEGER NOT NULL
        );
        """
    )
    old_conn.execute(
        "INSERT INTO jobs (id, type, profile, platform, status) "
        "VALUES ('plan:haru:meta:2026-09-01', 'plan', 'haru', 'meta', 'done')"
    )
    old_conn.commit()
    old_conn.close()

    store = JobStore(db_path)

    # Pre-existing data survived the upgrade.
    assert store.status("plan:haru:meta:2026-09-01") is JobStatus.DONE
    # And the new tables are usable.
    run_id = store.start_run({})
    store.record_event(
        run_id,
        "plan:haru:meta:2026-09-01",
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-09-01",
        JobEventKind.PLAN_DONE,
    )
    assert len(store.events_for_run(run_id)) == 1


def test_forget_deletes_the_job_row(tmp_path):
    store = JobStore(tmp_path / "state.db")
    store.create(
        "generate_image:p:meta:2026-10-12/day_1/a_0.jpeg",
        JobType.GENERATE_IMAGE,
        "p",
        Platform.META,
        "h",
    )

    store.forget("generate_image:p:meta:2026-10-12/day_1/a_0.jpeg")

    assert store.status("generate_image:p:meta:2026-10-12/day_1/a_0.jpeg") is None


# ---------------- story job type + nullable platform ----------------


def test_story_job_can_be_created_with_no_platform():
    store = _store()

    status = store.create("story:haru:2026-10-05", JobType.STORY, "haru", None)

    assert status is JobStatus.PENDING
    jobs = store.all_jobs()
    assert jobs[0]["platform"] is None
    assert jobs[0]["type"] == "story"


def test_story_event_can_be_recorded_with_no_platform():
    store = _store()
    run_id = store.start_run({})

    store.record_event(
        run_id,
        "story:haru:2026-10-05",
        JobType.STORY,
        "haru",
        None,
        "2026-10-05",
        JobEventKind.ARC_DONE,
    )

    events = store.events_for_run(run_id)
    assert events[0]["platform"] is None
    assert events[0]["kind"] == "arc_done"


def test_schema_upgrades_a_db_whose_jobs_table_predates_the_story_type(tmp_path):
    """
    A `JOBS_DB_PATH` created before the `story` job type (and nullable
    `platform`) existed has a `jobs`/`job_events` CHECK constraint that
    rejects both. SQLite cannot `ALTER` a CHECK constraint, so `JobStore`
    must rebuild those two tables (preserving their rows) rather than fail
    to open the DB or silently keep the old, incompatible constraint.
    """
    db_path = tmp_path / "state.db"
    old_conn = sqlite3.connect(str(db_path))
    old_conn.executescript(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL CHECK (type IN ('plan', 'generate_image', 'schedule')),
            profile TEXT NOT NULL,
            platform TEXT NOT NULL CHECK (platform IN ('meta', 'fanvue')),
            status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            params_hash TEXT
        );
        CREATE TABLE fan_in_counters (
            group_key TEXT PRIMARY KEY,
            remaining INTEGER NOT NULL
        );
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            args TEXT,
            outcome TEXT
        );
        CREATE TABLE job_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            type TEXT NOT NULL CHECK (type IN ('plan', 'generate_image', 'schedule')),
            profile TEXT NOT NULL,
            platform TEXT NOT NULL CHECK (platform IN ('meta', 'fanvue')),
            week TEXT NOT NULL,
            kind TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    old_conn.execute(
        "INSERT INTO jobs (id, type, profile, platform, status) "
        "VALUES ('plan:haru:meta:2026-09-01', 'plan', 'haru', 'meta', 'done')"
    )
    old_conn.execute(
        "INSERT INTO runs (run_id, started_at, finished_at, args, outcome) "
        "VALUES ('run-old', '2026-09-01T00:00:00+00:00', NULL, '{}', NULL)"
    )
    old_conn.execute(
        "INSERT INTO job_events "
        "(run_id, job_id, type, profile, platform, week, kind, detail, created_at) "
        "VALUES ('run-old', 'plan:haru:meta:2026-09-01', 'plan', 'haru', 'meta', "
        "'2026-09-01', 'plan_done', NULL, '2026-09-01T00:00:00+00:00')"
    )
    old_conn.commit()
    old_conn.close()

    store = JobStore(db_path)

    # Pre-existing rows in both rebuilt tables survived the upgrade.
    assert store.status("plan:haru:meta:2026-09-01") is JobStatus.DONE
    old_events = store.events_for_run("run-old")
    assert len(old_events) == 1
    assert old_events[0]["kind"] == "plan_done"

    # And the new shape (story type, nullable platform) is now usable.
    status = store.create("story:haru:2026-10-05", JobType.STORY, "haru", None)
    assert status is JobStatus.PENDING
    run_id = store.start_run({})
    store.record_event(
        run_id,
        "story:haru:2026-10-05",
        JobType.STORY,
        "haru",
        None,
        "2026-10-05",
        JobEventKind.ARC_DONE,
    )
    assert len(store.events_for_run(run_id)) == 1


def test_schema_upgrade_is_a_noop_on_a_db_already_on_the_current_shape(tmp_path):
    """Opening a DB a second time (the normal case across `jobs run`
    invocations) must not re-trigger the rename/copy/drop migration dance."""
    db_path = tmp_path / "state.db"
    JobStore(db_path).close()

    store = JobStore(db_path)  # second open: schema already current

    status = store.create("story:haru:2026-10-05", JobType.STORY, "haru", None)
    assert status is JobStatus.PENDING


# ---------------- publications (per-day publishing record) ----------------


def test_unknown_publication_has_no_status():
    store = _store()
    assert (
        store.publication_status("haru", Platform.META, "2026-10-12", "day_1") is None
    )


def test_publishing_then_published_records_the_platform_post_id():
    store = _store()
    key = ("haru", Platform.META, "2026-10-12", "day_1")

    store.mark_publishing(*key)
    assert store.publication_status(*key) is PublicationStatus.PUBLISHING

    store.mark_published(*key, platform_post_id="ig-123")
    assert store.publication_status(*key) is PublicationStatus.PUBLISHED
    assert store.publication(*key)["platform_post_id"] == "ig-123"
    assert store.publication(*key)["attempts"] == 1


def test_a_failed_publication_keeps_its_error_and_counts_each_attempt():
    store = _store()
    key = ("haru", Platform.FANVUE, "2026-10-12", "day_2")

    store.mark_publishing(*key)
    store.mark_publication_failed(*key, "fanvue is down")
    store.mark_publishing(*key)

    row = store.publication(*key)
    assert row["status"] == PublicationStatus.PUBLISHING.value
    assert row["attempts"] == 2
    assert row["error"] is None


def test_published_days_only_lists_published_days_of_that_week():
    store = _store()
    store.mark_published("haru", Platform.META, "2026-10-12", "day_1")
    store.mark_publishing("haru", Platform.META, "2026-10-12", "day_2")
    store.mark_publishing("haru", Platform.META, "2026-10-12", "day_3")
    store.mark_publication_failed("haru", Platform.META, "2026-10-12", "day_3", "boom")
    store.mark_published("haru", Platform.META, "2026-10-19", "day_1")
    store.mark_published("haru", Platform.FANVUE, "2026-10-12", "day_4")

    assert store.published_days("haru", Platform.META, "2026-10-12") == {"day_1"}


def test_a_seeded_publication_has_no_post_id_and_keeps_its_note():
    store = _store()
    store.mark_published("haru", Platform.META, "2026-10-12", "day_1", note="seeded")

    row = store.publication("haru", Platform.META, "2026-10-12", "day_1")
    assert row["status"] == PublicationStatus.PUBLISHED.value
    assert row["platform_post_id"] is None
    assert row["note"] == "seeded"
    assert row["attempts"] == 0


def test_publications_table_is_added_to_an_existing_db_without_touching_jobs(
    tmp_path,
):
    db = tmp_path / "state.db"
    first = JobStore(db)
    first.create("plan:haru:meta:2026-10-12", JobType.PLAN, "haru", Platform.META)
    first._conn.execute("DROP TABLE publications")
    first._conn.commit()
    first.close()

    reopened = JobStore(db)

    assert reopened.status("plan:haru:meta:2026-10-12") is JobStatus.PENDING
    reopened.mark_published("haru", Platform.META, "2026-10-12", "day_1")
    assert reopened.published_days("haru", Platform.META, "2026-10-12") == {"day_1"}


def test_fail_running_marks_only_running_jobs_failed_and_returns_them():
    store = _store()
    for job_id in ("a", "b", "c"):
        store.create(job_id, JobType.PLAN, "haru", Platform.META)
    store.mark_running("a")
    store.mark_running("b")
    store.mark_done("b")

    failed = store.fail_running("no progress for 1:00:00")

    assert failed == ["a"]
    assert store.status("a") == JobStatus.FAILED
    assert store.status("b") == JobStatus.DONE
    assert store.status("c") == JobStatus.PENDING
    assert store.all_jobs()[0]["error"] == "no progress for 1:00:00"


# ---------------- photo notices ----------------


def test_schema_adds_the_photo_columns_to_an_older_notices_table(tmp_path):
    db_path = tmp_path / "state.db"
    old_conn = sqlite3.connect(str(db_path))
    old_conn.executescript(
        """
        CREATE TABLE notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedup_key TEXT UNIQUE,
            text TEXT NOT NULL,
            reply_markup TEXT,
            created_at TEXT NOT NULL,
            sent_at TEXT,
            message_id INTEGER,
            attempts INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            outcome TEXT CHECK (outcome IS NULL OR outcome IN ('sent', 'expired', 'rejected'))
        );
        INSERT INTO notices (text, created_at) VALUES ('old', '2026-12-20T00:00:00+00:00');
        """
    )
    old_conn.commit()
    old_conn.close()

    store = JobStore(db_path)
    store.add_notice("new", photo=tmp_path / "a.jpeg")

    assert [(n["text"], n["photo"]) for n in store.unsent_notices()] == [
        ("old", None),
        ("new", tmp_path / "a.jpeg"),
    ]
    store.close()
    assert JobStore(db_path).unsent_notices()[1]["photo"] == tmp_path / "a.jpeg"


def test_a_sent_photo_is_deleted_at_most_47_hours_after_it_was_sent(tmp_path):
    store = JobStore(":memory:")
    photo_id = store.add_notice("look", dedup_key="photo", photo=tmp_path / "a.jpeg")
    text_id = store.add_notice("plain")
    assert photo_id is not None and text_id is not None
    store.mark_notice_sent(photo_id, 501)
    store.mark_notice_sent(text_id, 502)
    now = datetime.now(timezone.utc)

    assert store.notices_to_delete(now) == []
    due = store.notices_to_delete(now + timedelta(hours=47, minutes=1))
    # With what it takes to send it again while its request waits.
    assert due == [
        {
            "id": photo_id,
            "message_id": 501,
            "dedup_key": "photo",
            "text": "look",
            "reply_markup": None,
            "photo": tmp_path / "a.jpeg",
        }
    ]

    store.mark_notice_deleted(photo_id)
    assert store.notices_to_delete(now + timedelta(hours=47, minutes=1)) == []


def test_a_sent_photo_can_be_deleted_right_away_and_text_never_is(tmp_path):
    store = JobStore(":memory:")
    photo_id = store.add_notice("look", dedup_key="photo", photo=tmp_path / "a.jpeg")
    text_id = store.add_notice("plain", dedup_key="text")
    assert photo_id is not None and text_id is not None
    store.mark_notice_sent(photo_id, 501)
    store.mark_notice_sent(text_id, 502)

    store.delete_sent_photo("photo")
    store.delete_sent_photo("text")

    assert [n["id"] for n in store.notices_to_delete()] == [photo_id]


def test_schema_adds_the_veto_column_to_an_older_approvals_table(tmp_path):
    db_path = tmp_path / "state.db"
    old_conn = sqlite3.connect(str(db_path))
    old_conn.executescript(
        """
        CREATE TABLE approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            profile TEXT NOT NULL,
            subject TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'replaced')),
            requested_at TEXT NOT NULL,
            decided_at TEXT,
            decided_by TEXT
        );
        INSERT INTO approvals (kind, profile, subject, status, requested_at)
        VALUES ('arc', 'haru', '2027-01-04', 'pending', '2026-12-20T00:00:00+00:00');
        """
    )
    old_conn.commit()
    old_conn.close()

    store = JobStore(db_path)
    veto = store.add_approval(
        "image",
        "haru",
        "meta 2027-01-04/day_1/a.jpeg",
        veto_until="2027-01-03T18:00:00+00:00",
    )

    # A request open to a veto goes ahead on its own: nothing waits for it.
    assert [row["subject"] for row in store.pending_approvals()] == ["2027-01-04"]
    before = datetime(2027, 1, 3, tzinfo=timezone.utc)
    assert [row["id"] for row in store.open_vetoes(before)] == [veto]
    assert store.open_vetoes(datetime(2027, 1, 4, tzinfo=timezone.utc)) == []
    store.close()


def test_a_veto_closed_meanwhile_cannot_be_rejected(tmp_path):
    """The deadline check and the answer are one statement: a veto read
    open just before `jobs run` closes it is refused."""
    store = JobStore(tmp_path / "state.db")
    veto = store.add_approval(
        "image", "haru", "fanvue 2027-01-04/day_1/a.jpeg", "2999-01-01T00:00:00+00:00"
    )
    store.close_veto(veto)

    assert not store.decide_approval(veto, "rejected", "cli")
    assert store.decide_approval(veto, "approved", "cli")


# ---------------- re-planned days ----------------


def test_an_outdated_day_is_no_longer_published_but_keeps_its_post_id():
    """A re-plan replaced a day already on Fanvue: the next schedule must
    update its post, so it leaves `published_days` and keeps the post id."""
    store = _store()
    key = ("haru", Platform.FANVUE, "2026-10-12", "day_4")
    store.mark_publishing(*key)
    store.mark_published(*key, platform_post_id="fv-4")

    assert store.mark_outdated(*key) is True

    row = store.publication(*key)
    assert row["status"] == PublicationStatus.OUTDATED.value
    assert row["platform_post_id"] == "fv-4"
    assert row["attempts"] == 1
    assert store.published_days(*key[:3]) == set()


def test_only_a_published_day_with_a_post_id_can_be_outdated():
    store = _store()
    week = ("haru", Platform.FANVUE, "2026-10-12")
    store.mark_published(*week, "day_1", note="seeded")  # no post id
    store.mark_publishing(*week, "day_2")
    store.mark_publication_failed(*week, "day_3", "boom")

    assert [store.mark_outdated(*week, day) for day in ("day_1", "day_2")] == [
        False,
        False,
    ]
    assert store.mark_outdated(*week, "day_3") is False
    assert store.mark_outdated(*week, "day_9") is False
    assert store.publication_status(*week, "day_1") is PublicationStatus.PUBLISHED
    assert store.publication_status(*week, "day_2") is PublicationStatus.PUBLISHING


def test_unfinished_jobs_lists_the_ids_under_a_prefix_not_done():
    store = _store()
    prefix = "generate_image:haru:meta:2026-10-12/"
    for job_id in ("day_1/a_0.jpeg", "day_2/b_0.jpeg", "day_3/c_0.jpeg"):
        store.create(prefix + job_id, JobType.GENERATE_IMAGE, "haru", Platform.META)
    store.mark_done(prefix + "day_1/a_0.jpeg")
    store.mark_failed(prefix + "day_3/c_0.jpeg", "comfy exploded")
    store.create(
        "generate_image:haru:meta:2026-10-19/day_1/d_0.jpeg",
        JobType.GENERATE_IMAGE,
        "haru",
        Platform.META,
    )
    # `_` is a LIKE wildcard: it must match itself only.
    store.create(
        "generate_image:haru:meta:2026-10-12Xday_1/e_0.jpeg",
        JobType.GENERATE_IMAGE,
        "haru",
        Platform.META,
    )

    assert store.unfinished_jobs(prefix) == [
        prefix + "day_2/b_0.jpeg",
        prefix + "day_3/c_0.jpeg",
    ]


def test_a_partial_plan_event_can_be_recorded():
    store = _store()
    run_id = store.start_run({})

    store.record_event(
        run_id,
        "plan:haru:meta:2026-10-12",
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-10-12",
        JobEventKind.PLAN_PARTIAL,
        detail={"kept_days": [1, 2], "replanned_days": [3, 4, 5, 6, 7]},
    )

    (event,) = store.events_for_run(run_id)
    assert event["kind"] == "plan_partial"


def _db_before_partial_replans(tmp_path):
    """A DB whose `job_events` kinds predate `plan_partial` and whose
    `publications` statuses predate `outdated`, with one row in each."""
    db_path = tmp_path / "state.db"
    JobStore(db_path).close()
    conn = sqlite3.connect(str(db_path))
    for table, new_value in (
        ("job_events", "'plan_partial',\n"),
        ("publications", ", 'outdated'"),
    ):
        (sql,) = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        conn.execute(f"DROP TABLE {table}")
        conn.execute(sql.replace(new_value, ""))
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_job_events_run_id ON job_events (run_id)"
    )
    conn.execute(
        "INSERT INTO job_events "
        "(run_id, job_id, type, profile, platform, week, kind, detail, created_at) "
        "VALUES ('run-old', 'plan:haru:meta:2026-10-12', 'plan', 'haru', 'meta', "
        "'2026-10-12', 'plan_frozen', NULL, '2026-10-12T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO publications (profile, platform, week, day, status, "
        "platform_post_id, attempts, error, note, updated_at) VALUES "
        "('haru', 'fanvue', '2026-10-12', 'day_4', 'published', 'fv-4', 2, NULL, "
        "NULL, '2026-10-12T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    return db_path


def test_schema_upgrades_job_events_and_publications_for_partial_replans(tmp_path):
    """SQLite cannot ALTER a CHECK constraint: a DB whose `job_events` kinds
    predate `plan_partial` and whose `publications` statuses predate
    `outdated` gets both tables rebuilt, keeping every row and the
    `job_events` index."""
    db_path = _db_before_partial_replans(tmp_path)

    store = JobStore(db_path)

    (old,) = store.events_for_run("run-old")
    assert old["kind"] == "plan_frozen"
    row = store.publication("haru", Platform.FANVUE, "2026-10-12", "day_4")
    assert (row["status"], row["platform_post_id"], row["attempts"]) == (
        "published",
        "fv-4",
        2,
    )
    assert store.mark_outdated("haru", Platform.FANVUE, "2026-10-12", "day_4")
    run_id = store.start_run({})
    store.record_event(
        run_id,
        "plan:haru:meta:2026-10-12",
        JobType.PLAN,
        "haru",
        Platform.META,
        "2026-10-12",
        JobEventKind.PLAN_PARTIAL,
    )
    indexes = {row[1] for row in store._conn.execute("PRAGMA index_list(job_events)")}
    assert "idx_job_events_run_id" in indexes


def test_a_schema_upgrade_that_fails_halfway_leaves_the_db_as_it_was(
    tmp_path, monkeypatch
):
    """The tables are rebuilt in one transaction: a run that fails (or dies)
    after renaming `publications` out of the way must not leave an empty
    table in its place, or the next run would see no day as published and
    post them again."""
    db_path = _db_before_partial_replans(tmp_path)
    marker, _ = store_module._REBUILT_TABLES["publications"]
    monkeypatch.setitem(
        store_module._REBUILT_TABLES,
        "publications",
        (marker, "profile, platform, week, day, no_such_column"),
    )

    with pytest.raises(sqlite3.OperationalError):
        JobStore(db_path)

    conn = sqlite3.connect(str(db_path))
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "publications_old" not in tables
    assert "job_events_old" not in tables
    assert conn.execute(
        "SELECT status, platform_post_id FROM publications WHERE day = 'day_4'"
    ).fetchall() == [("published", "fv-4")]
    assert conn.execute(
        "SELECT kind FROM job_events WHERE run_id = 'run-old'"
    ).fetchall() == [("plan_frozen",)]
    conn.close()

    monkeypatch.undo()
    store = JobStore(db_path)
    row = store.publication("haru", Platform.FANVUE, "2026-10-12", "day_4")
    assert (row["status"], row["platform_post_id"]) == ("published", "fv-4")
