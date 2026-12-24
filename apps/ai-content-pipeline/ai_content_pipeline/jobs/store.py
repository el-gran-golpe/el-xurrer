import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Collection

from loguru import logger

from ai_content_pipeline.domain.types import Platform

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")
# Columns `notices` gained after it first shipped (see `schema.sql`).
_NOTICE_COLUMNS_ADDED = {
    "photo_path": "TEXT",
    "delete_at": "TEXT",
    "deleted_at": "TEXT",
}
# Approval columns added after the table was first created.
_APPROVAL_COLUMNS_ADDED = {"veto_until": "TEXT"}
# Publication columns added after the table was first created.
_PUBLICATION_COLUMNS_ADDED = {"goes_out_at": "TEXT"}
# Tables whose CHECK constraint gained a value after they first shipped: the
# newest value (a DB whose table lacks it is rebuilt, see `_prepare_schema`)
# and the columns copied across.
_REBUILT_TABLES = {
    "jobs": (
        "'story'",
        "id, type, profile, platform, status, attempts, error, params_hash",
    ),
    "job_events": (
        "'plan_partial'",
        "id, run_id, job_id, type, profile, platform, week, kind, detail, created_at",
    ),
    "publications": (
        "'outdated'",
        "profile, platform, week, day, status, platform_post_id, attempts, error, "
        "note, updated_at",
    ),
}
# Telegram only lets a bot delete messages younger than 48 hours, so a sent
# photo is deleted at the latest this long after it was sent.
PHOTO_MAX_AGE = timedelta(hours=47)


class JobType(str, Enum):
    """The 4 node kinds in the story -> plan -> generate_image -> schedule DAG."""

    STORY = "story"
    PLAN = "plan"
    GENERATE_IMAGE = "generate_image"
    SCHEDULE = "schedule"


class JobStatus(str, Enum):
    """Status of a single DAG node, persisted so a run can resume without repeating work."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class PublicationStatus(str, Enum):
    """
    Status of one published day in the `publications` table. Kept in sync
    with its CHECK constraint in schema.sql.
    """

    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"
    # On Fanvue already, but a re-plan of its week replaced it: the next
    # `schedule` updates its post (the id is kept) instead of a second one.
    OUTDATED = "outdated"


class JobEventKind(str, Enum):
    """
    What happened to one DAG node during one `jobs run`, recorded in
    `job_events` so the end-of-run summary and `jobs status` can report on a
    run without grepping logs. Kept in sync with the `kind` CHECK constraint
    in schema.sql.
    """

    PLAN_REUSED = "plan_reused"
    PLAN_DONE = "plan_done"
    PLAN_FAILED = "plan_failed"
    PLAN_ATTEMPT_INVALID = "plan_attempt_invalid"
    # A `plan` already `done` whose week has started (Monday <= today) is
    # never re-planned, even if its resume hash changed.
    PLAN_FROZEN = "plan_frozen"
    # A started week planned again only for the days that can still change
    # (the others are published), with both lists in its detail.
    PLAN_PARTIAL = "plan_partial"
    WEEK_NOT_ENQUEUED = "week_not_enqueued"
    IMAGE_GENERATED = "image_generated"
    IMAGE_REUSED = "image_reused"
    IMAGE_STALE_REMOVED = "image_stale_removed"
    IMAGE_FAILED = "image_failed"
    SCHEDULE_DONE = "schedule_done"
    SCHEDULE_SKIPPED = "schedule_skipped"
    SCHEDULE_FAILED = "schedule_failed"
    ARC_DONE = "arc_done"
    ARC_REUSED = "arc_reused"
    CHAPTER_DONE = "chapter_done"
    CHAPTER_REUSED = "chapter_reused"
    STORY_FAILED = "story_failed"


# Events a periodic `jobs serve` tick records even when nothing changed
# (work found already done). A tick whose events are all routine is idle:
# it writes no report file and `jobs status` skips it by default.
ROUTINE_EVENT_KINDS = frozenset(
    {
        JobEventKind.PLAN_REUSED,
        JobEventKind.PLAN_FROZEN,
        JobEventKind.ARC_REUSED,
        JobEventKind.CHAPTER_REUSED,
        JobEventKind.IMAGE_REUSED,
    }
)


class JobStore:
    """
    Persists DAG node status (plan/generate_image/schedule) plus a fan-in
    counter, so a crashed run can resume by skipping nodes already `done`.

    Not thread-safe across OS threads; safe to share across coroutines on a
    single event loop, which is how the in-process Queue uses it.
    """

    def __init__(self, path: str | Path):
        self._conn = sqlite3.connect(str(path))
        self._prepare_schema()
        self._conn.commit()

    def _prepare_schema(self) -> None:
        """
        Creates the schema if missing, upgrading an existing DB in place
        first if needed. SQLite cannot ALTER a CHECK constraint, so a table
        whose constraint lacks the newest value it allows (`_REBUILT_TABLES`:
        `jobs` before the 'story' type and nullable `platform`, `job_events`
        before the 'plan_partial' kind, `publications` before the 'outdated'
        status) is rebuilt in a single transaction: renamed out of the way,
        recreated by `schema.sql` (its name is free again), then its rows are
        copied over and the renamed table is dropped; a failure rolls all of
        it back. A fresh DB, or one already on the current shape, only runs
        `schema.sql`.
        """
        schema = _SCHEMA_PATH.read_text(encoding="utf-8")
        rebuilt = [
            table
            for table, (marker, _) in _REBUILT_TABLES.items()
            if self._needs_migration(table, marker)
        ]
        if not rebuilt:
            self._conn.executescript(schema)
        else:
            for table in rebuilt:
                logger.warning(
                    "Upgrading jobs DB schema: rebuilding {} for its new CHECK "
                    "constraint",
                    table,
                )
            # One transaction: a run that failed or died after renaming a
            # table must not leave an empty one in its place, e.g. a
            # `publications` that no longer knows what was published.
            script = ["BEGIN;"]
            script += [f"ALTER TABLE {t} RENAME TO {t}_old;" for t in rebuilt]
            script.append(schema)
            for table in rebuilt:
                columns = _REBUILT_TABLES[table][1]
                script.append(
                    f"INSERT INTO {table} ({columns}) "
                    f"SELECT {columns} FROM {table}_old;"
                )
                script.append(f"DROP TABLE {table}_old;")
            # A renamed table takes its indexes along, so the `CREATE INDEX IF
            # NOT EXISTS` above found their names taken; with the old tables
            # gone, the same script now creates them on the new ones.
            script.append(schema)
            script.append("COMMIT;")
            try:
                self._conn.executescript("\n".join(script))
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise
        self._add_missing_columns("notices", _NOTICE_COLUMNS_ADDED)
        self._add_missing_columns("approvals", _APPROVAL_COLUMNS_ADDED)
        self._add_missing_columns("publications", _PUBLICATION_COLUMNS_ADDED)

    def _add_missing_columns(self, table: str, columns: dict[str, str]) -> None:
        """Adds to an existing `table` the nullable `columns` (name -> SQL
        type) that `schema.sql` gained after it was created: `CREATE TABLE
        IF NOT EXISTS` leaves an existing table as it is."""
        present = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
        for name, sql_type in columns.items():
            if name not in present:
                logger.warning("Upgrading jobs DB schema: adding {}.{}", table, name)
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")

    def _needs_migration(self, table: str, marker: str) -> bool:
        """True when `table` exists but predates `marker`, the newest value of
        its CHECK constraint (its stored `CREATE TABLE` does not mention it
        yet). False for a table that does not exist at all — `schema.sql`'s
        own `CREATE TABLE IF NOT EXISTS` creates it fresh, already in the
        current shape."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        return row is not None and marker not in row[0]

    def close(self) -> None:
        self._conn.close()

    def status(self, job_id: str) -> JobStatus | None:
        row = self._conn.execute(
            "SELECT status FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return JobStatus(row[0]) if row else None

    def params_hash(self, job_id: str) -> str | None:
        """
        The `params_hash` currently stored for this job, or `None` if it has
        never been seen. Read this *before* calling `create()` with a newly
        computed hash, if the caller needs to tell whether that hash changed
        — `create()`'s own UPDATE overwrites the stored value.
        """
        row = self._conn.execute(
            "SELECT params_hash FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return row[0] if row else None

    def create(
        self,
        job_id: str,
        job_type: JobType,
        profile: str,
        platform: Platform | None,
        params_hash: str | None = None,
    ) -> JobStatus:
        """
        Idempotent seed: insert as `pending` if unseen. If already `done` with
        a matching `params_hash`, leave it alone (resume skips it). If `done`
        with a different `params_hash` (its inputs changed since it last
        completed) or `failed`, reset to `pending` so it re-runs. Returns the
        resulting status.

        `platform` is `None` for a `story` job (profile+week only, no single
        platform).
        """
        row = self._conn.execute(
            "SELECT status, params_hash FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        platform_value = platform.value if platform is not None else None
        if row is None:
            self._conn.execute(
                "INSERT INTO jobs (id, type, profile, platform, status, params_hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    job_type,
                    profile,
                    platform_value,
                    JobStatus.PENDING,
                    params_hash,
                ),
            )
            self._conn.commit()
            return JobStatus.PENDING

        status, existing_hash = JobStatus(row[0]), row[1]
        if status is JobStatus.DONE and existing_hash == params_hash:
            return JobStatus.DONE
        if status in (JobStatus.PENDING, JobStatus.RUNNING):
            return status

        self._conn.execute(
            "UPDATE jobs SET status = ?, params_hash = ?, error = NULL WHERE id = ?",
            (JobStatus.PENDING, params_hash, job_id),
        )
        self._conn.commit()
        return JobStatus.PENDING

    def mark_running(self, job_id: str) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = ?, attempts = attempts + 1 WHERE id = ?",
            (JobStatus.RUNNING, job_id),
        )
        self._conn.commit()

    def forget(self, job_id: str) -> None:
        """
        Deletes a job's row. For nodes that no longer exist in the DAG at all
        (an image whose post a re-plan removed), so status reports do not
        keep counting them.
        """
        self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        self._conn.commit()

    def mark_done(self, job_id: str) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = ?, error = NULL WHERE id = ?",
            (JobStatus.DONE, job_id),
        )
        self._conn.commit()

    def mark_pending(self, job_id: str) -> None:
        """Back to `pending` after a run that left work for a later run."""
        self._conn.execute(
            "UPDATE jobs SET status = ?, error = NULL WHERE id = ?",
            (JobStatus.PENDING, job_id),
        )
        self._conn.commit()

    def mark_failed(self, job_id: str, error: str) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = ?, error = ? WHERE id = ?",
            (JobStatus.FAILED, error, job_id),
        )
        self._conn.commit()

    def fail_running(self, error: str) -> list[str]:
        """
        Marks every `running` job `failed` with `error` and returns their
        ids. For `jobs serve`'s stall watchdog, right before it ends a process
        whose jobs stopped moving: the job that hung shows up as failed (and
        an LLM job waits FAILED_LLM_JOB_RETRY_MINUTES) instead of silently
        starting over from `running`.
        """
        rows = self._conn.execute(
            "SELECT id FROM jobs WHERE status = ? ORDER BY id", (JobStatus.RUNNING,)
        ).fetchall()
        self._conn.execute(
            "UPDATE jobs SET status = ?, error = ? WHERE status = ?",
            (JobStatus.FAILED, error, JobStatus.RUNNING),
        )
        self._conn.commit()
        return [row[0] for row in rows]

    def init_counter(self, group_key: str, total: int) -> None:
        """Idempotent: only sets the counter the first time a group is seen."""
        self._conn.execute(
            "INSERT OR IGNORE INTO fan_in_counters (group_key, remaining) VALUES (?, ?)",
            (group_key, total),
        )
        self._conn.commit()

    def decrement_counter(self, group_key: str) -> int:
        """Decrements and returns the remaining count (0 means the fan-in is complete)."""
        self._conn.execute(
            "UPDATE fan_in_counters SET remaining = remaining - 1 WHERE group_key = ?",
            (group_key,),
        )
        remaining = self._conn.execute(
            "SELECT remaining FROM fan_in_counters WHERE group_key = ?", (group_key,)
        ).fetchone()[0]
        self._conn.commit()
        return int(remaining)

    # ---------------- publications (one row per published day) ----------------

    def publication(
        self, profile: str, platform: Platform, week: str, day: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT status, platform_post_id, attempts, error, note, updated_at, "
            "goes_out_at FROM publications "
            "WHERE profile = ? AND platform = ? AND week = ? AND day = ?",
            (profile, platform.value, week, day),
        ).fetchone()
        if row is None:
            return None
        return {
            "status": row[0],
            "platform_post_id": row[1],
            "attempts": row[2],
            "error": row[3],
            "note": row[4],
            "updated_at": row[5],
            "goes_out_at": row[6],
        }

    def publication_status(
        self, profile: str, platform: Platform, week: str, day: str
    ) -> PublicationStatus | None:
        row = self.publication(profile, platform, week, day)
        return PublicationStatus(row["status"]) if row else None

    def published_days(self, profile: str, platform: Platform, week: str) -> set[str]:
        """The day folder names (`day_N`) of `week` already `published`."""
        rows = self._conn.execute(
            "SELECT day FROM publications "
            "WHERE profile = ? AND platform = ? AND week = ? AND status = ?",
            (profile, platform.value, week, PublicationStatus.PUBLISHED.value),
        ).fetchall()
        return {r[0] for r in rows}

    def mark_publishing(
        self, profile: str, platform: Platform, week: str, day: str
    ) -> None:
        """Written right before the platform API call; counts one attempt."""
        self._upsert_publication(
            profile,
            platform,
            week,
            day,
            PublicationStatus.PUBLISHING,
            attempts_increment=1,
        )

    def mark_published(
        self,
        profile: str,
        platform: Platform,
        week: str,
        day: str,
        platform_post_id: str | None = None,
        note: str | None = None,
        forget_goes_out_at: bool = False,
    ) -> None:
        """`forget_goes_out_at` drops the time an outdated day's old post went
        out at: once its update reached the platform, the post goes out at
        the day's own time."""
        self._upsert_publication(
            profile,
            platform,
            week,
            day,
            PublicationStatus.PUBLISHED,
            platform_post_id=platform_post_id,
            note=note,
            forget_goes_out_at=forget_goes_out_at,
        )

    def mark_publication_failed(
        self, profile: str, platform: Platform, week: str, day: str, error: str
    ) -> None:
        self._upsert_publication(
            profile, platform, week, day, PublicationStatus.FAILED, error=error
        )

    def mark_outdated(
        self,
        profile: str,
        platform: Platform,
        week: str,
        day: str,
        goes_out_at: datetime | None = None,
    ) -> bool:
        """
        A re-plan replaced a day already on the platform: it leaves
        `published_days`, so the next `schedule` takes it again, and keeps its
        post id, so `PostingScheduler` updates that post instead of creating a
        second one. Only a `published` day with a post id changes (one
        recorded without an id cannot be updated); returns whether it did.
        `goes_out_at` is when that post goes out (see `schema.sql`).
        """
        cursor = self._conn.execute(
            "UPDATE publications SET status = ?, goes_out_at = ?, updated_at = ? "
            "WHERE profile = ? AND platform = ? AND week = ? AND day = ? "
            "AND status = ? AND platform_post_id IS NOT NULL",
            (
                PublicationStatus.OUTDATED.value,
                goes_out_at.astimezone(timezone.utc).isoformat()
                if goes_out_at is not None
                else None,
                _now(),
                profile,
                platform.value,
                week,
                day,
                PublicationStatus.PUBLISHED.value,
            ),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def _upsert_publication(
        self,
        profile: str,
        platform: Platform,
        week: str,
        day: str,
        status: PublicationStatus,
        *,
        platform_post_id: str | None = None,
        error: str | None = None,
        note: str | None = None,
        attempts_increment: int = 0,
        forget_goes_out_at: bool = False,
    ) -> None:
        # `platform_post_id`/`note` are kept when a later write has none
        # (COALESCE), `error` always reflects the latest write.
        self._conn.execute(
            "INSERT INTO publications "
            "(profile, platform, week, day, status, platform_post_id, attempts, "
            "error, note, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (profile, platform, week, day) DO UPDATE SET "
            "status = excluded.status, "
            "platform_post_id = COALESCE(excluded.platform_post_id, platform_post_id), "
            "attempts = attempts + excluded.attempts, "
            "error = excluded.error, "
            "note = COALESCE(excluded.note, note), "
            "goes_out_at = CASE WHEN ? THEN NULL ELSE goes_out_at END, "
            "updated_at = excluded.updated_at",
            (
                profile,
                platform.value,
                week,
                day,
                status.value,
                platform_post_id,
                attempts_increment,
                error,
                note,
                _now(),
                forget_goes_out_at,
            ),
        )
        self._conn.commit()

    # ---------------- run lifecycle + events ----------------

    # --- Notices outbox (Telegram), see `notices` in schema.sql ---

    def add_notice(
        self,
        text: str,
        dedup_key: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        created_at: str | None = None,
        photo: Path | None = None,
    ) -> int | None:
        """Queues a notice and returns its id, or None when `dedup_key` is
        already taken (the same notice is already queued or sent). With a
        `photo`, it is sent as that local image with `text` as its caption,
        and deleted from the chat within `PHOTO_MAX_AGE` of being sent."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO notices "
            "(dedup_key, text, reply_markup, created_at, photo_path) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                dedup_key,
                text,
                json.dumps(reply_markup) if reply_markup is not None else None,
                created_at or _now(),
                str(photo) if photo is not None else None,
            ),
        )
        self._conn.commit()
        return cursor.lastrowid if cursor.rowcount else None

    def release_notice_keys(self, prefix: str) -> None:
        """Frees every dedup key starting with `prefix`, so the next notice
        with one of those keys is sent again."""
        self._conn.execute(
            "UPDATE notices SET dedup_key = NULL WHERE dedup_key LIKE ? ESCAPE '\\'",
            (_like_prefix(prefix),),
        )
        self._conn.commit()

    def release_notice_key_if_taken(self, dedup_key: str) -> bool:
        """Frees one exact dedup key and returns whether it was taken."""
        cursor = self._conn.execute(
            "UPDATE notices SET dedup_key = NULL WHERE dedup_key = ?", (dedup_key,)
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def unsent_notices(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, text, reply_markup, created_at, attempts, photo_path "
            "FROM notices WHERE outcome IS NULL ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "id": row[0],
                "text": row[1],
                "reply_markup": json.loads(row[2]) if row[2] else None,
                "created_at": row[3],
                "attempts": row[4],
                "photo": Path(row[5]) if row[5] else None,
            }
            for row in rows
        ]

    def mark_notice_sent(self, notice_id: int, message_id: int | None) -> None:
        now = datetime.now(timezone.utc)
        self._conn.execute(
            "UPDATE notices SET outcome = 'sent', sent_at = ?, message_id = ?, "
            "attempts = attempts + 1, error = NULL, "
            "delete_at = CASE WHEN photo_path IS NOT NULL THEN ? END WHERE id = ?",
            (now.isoformat(), message_id, (now + PHOTO_MAX_AGE).isoformat(), notice_id),
        )
        self._conn.commit()

    def delete_sent_photo(self, dedup_key: str) -> None:
        """Moves the deletion of the sent photo holding `dedup_key` to now:
        what it shows was rejected or published. Text notices are kept."""
        self._conn.execute(
            "UPDATE notices SET delete_at = ? WHERE dedup_key = ? "
            "AND outcome = 'sent' AND photo_path IS NOT NULL AND deleted_at IS NULL",
            (_now(), dedup_key),
        )
        self._conn.commit()

    def notices_to_delete(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Sent photos whose `delete_at` has come and that are not deleted
        yet, oldest first."""
        rows = self._conn.execute(
            "SELECT id, message_id, dedup_key, text, reply_markup, photo_path "
            "FROM notices WHERE outcome = 'sent' "
            "AND deleted_at IS NULL AND delete_at IS NOT NULL AND delete_at <= ? "
            "AND message_id IS NOT NULL ORDER BY id",
            ((now or datetime.now(timezone.utc)).isoformat(),),
        ).fetchall()
        return [
            {
                "id": row[0],
                "message_id": row[1],
                "dedup_key": row[2],
                "text": row[3],
                "reply_markup": json.loads(row[4]) if row[4] else None,
                "photo": Path(row[5]),
            }
            for row in rows
        ]

    def mark_notice_deleted(self, notice_id: int, error: str | None = None) -> None:
        """The photo is gone from the chat, or Telegram refused to delete it
        for good (already deleted, too old): either way nothing is left to
        do. `error` keeps the refusal."""
        self._conn.execute(
            "UPDATE notices SET deleted_at = ?, error = COALESCE(?, error) WHERE id = ?",
            (_now(), error, notice_id),
        )
        self._conn.commit()

    def mark_notice_failed(self, notice_id: int, error: str) -> None:
        self._conn.execute(
            "UPDATE notices SET attempts = attempts + 1, error = ? WHERE id = ?",
            (error, notice_id),
        )
        self._conn.commit()

    def mark_notice_rejected(self, notice_id: int, error: str) -> None:
        """Telegram refused the notice for good: retrying cannot help, and
        keeping it pending would hold back every newer notice. Its key is
        released, like an expired one: the user never heard about it."""
        self._conn.execute(
            "UPDATE notices SET attempts = attempts + 1, error = ?, "
            "outcome = 'rejected', dedup_key = NULL WHERE id = ?",
            (error, notice_id),
        )
        self._conn.commit()

    def drop_unsent_notice(self, dedup_key: str) -> None:
        """Gives up on the unsent notice holding `dedup_key`, if any: what it
        was about no longer needs telling (an approval answered elsewhere).
        Recorded as 'expired', like a notice too old to send."""
        self._conn.execute(
            "UPDATE notices SET outcome = 'expired', dedup_key = NULL "
            "WHERE dedup_key = ? AND outcome IS NULL",
            (dedup_key,),
        )
        self._conn.commit()

    def expire_notices(self, older_than: timedelta) -> int:
        """Gives up on unsent notices older than `older_than` (Telegram was
        down for that long, or no bot is configured): sending them late
        would only flood the chat with stale news. Their dedup keys are
        released, so a problem the user never heard about is notified again
        if it happens again."""
        cutoff = (datetime.now(timezone.utc) - older_than).isoformat()
        # A notice with buttons asks for an answer (an approval) and stays
        # valid until it is given, so it never expires; answering drops it
        # (`drop_unsent_notice`).
        cursor = self._conn.execute(
            "UPDATE notices SET outcome = 'expired', dedup_key = NULL "
            "WHERE outcome IS NULL AND reply_markup IS NULL AND created_at < ?",
            (cutoff,),
        )
        self._conn.commit()
        return cursor.rowcount

    # --- Approvals (jobs/approvals.py) ---

    def add_approval(
        self, kind: str, profile: str, subject: str, veto_until: str | None = None
    ) -> int:
        """A new pending request for one slot; one still pending for the
        same slot is marked 'replaced', so only the latest waits. With
        `veto_until` (an ISO timestamp) it is a veto: what it is about goes
        ahead while it stays pending, and it can be rejected until then."""
        self._conn.execute(
            "UPDATE approvals SET status = 'replaced', decided_at = ? "
            "WHERE kind = ? AND profile = ? AND subject = ? AND status = 'pending'",
            (_now(), kind, profile, subject),
        )
        cursor = self._conn.execute(
            "INSERT INTO approvals (kind, profile, subject, status, requested_at, "
            "veto_until) VALUES (?, ?, ?, 'pending', ?, ?)",
            (kind, profile, subject, _now(), veto_until),
        )
        self._conn.commit()
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def withdraw_approval(self, kind: str, profile: str, subject: str) -> int | None:
        """Marks the latest request for one slot 'replaced' when it still
        waits or was rejected, because what it was about no longer exists:
        nobody is asked about it anymore. An approved one is left as it is.
        Returns the id it withdrew, if any."""
        row = self.latest_approval(kind, profile, subject)
        if row is None or row["status"] not in ("pending", "rejected"):
            return None
        self._conn.execute(
            "UPDATE approvals SET status = 'replaced', decided_at = ? WHERE id = ?",
            (_now(), row["id"]),
        )
        self._conn.commit()
        return int(row["id"])

    def approval(self, approval_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()
        return _approval_row(row)

    def latest_approval(
        self, kind: str, profile: str, subject: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"SELECT {_APPROVAL_COLUMNS} FROM approvals "
            "WHERE kind = ? AND profile = ? AND subject = ? ORDER BY id DESC LIMIT 1",
            (kind, profile, subject),
        ).fetchone()
        return _approval_row(row)

    def latest_approvals(
        self, kind: str, profile: str, subject_prefix: str
    ) -> list[dict[str, Any]]:
        """The latest request of every slot of `kind` and `profile` whose
        subject starts with `subject_prefix`, oldest first."""
        rows = self._conn.execute(
            f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE id IN ("
            "SELECT MAX(id) FROM approvals WHERE kind = ? AND profile = ? "
            "AND substr(subject, 1, ?) = ? GROUP BY subject) ORDER BY id",
            (kind, profile, len(subject_prefix), subject_prefix),
        ).fetchall()
        return [row for row in map(_approval_row, rows) if row is not None]

    def last_rejected_approval_id(
        self, kind: str, profile: str, subject: str
    ) -> int | None:
        """The id of the slot's latest rejected request, even when newer
        requests followed it: it marks which rejection was already acted on."""
        row = self._conn.execute(
            "SELECT MAX(id) FROM approvals WHERE kind = ? AND profile = ? "
            "AND subject = ? AND status = 'rejected'",
            (kind, profile, subject),
        ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def decide_approval(self, approval_id: int, status: str, by: str) -> bool:
        """Records the answer of a pending approval; False when it was
        already answered (or does not exist), so a second tap changes
        nothing, and when it rejects a veto whose deadline has passed. That
        check is part of the same statement, so a veto `close_veto` closes
        meanwhile (another process) is never rejected after its week was
        sent. Every timestamp here is UTC `isoformat()`, which compares as
        text in time order."""
        now = _now()
        cursor = self._conn.execute(
            "UPDATE approvals SET status = ?, decided_at = ?, decided_by = ? "
            "WHERE id = ? AND status = 'pending' AND (? = 'approved' "
            "OR veto_until IS NULL OR veto_until > ?)",
            (status, now, by, approval_id, status, now),
        )
        self._conn.commit()
        return cursor.rowcount == 1

    def pending_approvals(self) -> list[dict[str, Any]]:
        """The requests that hold something until they are answered; a veto
        holds nothing (`open_vetoes`)."""
        rows = self._conn.execute(
            f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE status = 'pending' "
            "AND veto_until IS NULL ORDER BY id"
        ).fetchall()
        return [row for row in map(_approval_row, rows) if row is not None]

    def open_vetoes(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """The unanswered vetoes whose deadline is still ahead of `now`
        (default: now)."""
        now = now or datetime.now(timezone.utc)
        rows = self._conn.execute(
            f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE status = 'pending' "
            "AND veto_until IS NOT NULL ORDER BY id"
        ).fetchall()
        return [
            row
            for row in map(_approval_row, rows)
            if row is not None and datetime.fromisoformat(row["veto_until"]) > now
        ]

    def reopen_veto(self, approval_id: int, veto_until: str) -> None:
        """Gives back its deadline to a veto `close_veto` closed."""
        self._conn.execute(
            "UPDATE approvals SET veto_until = ? WHERE id = ? AND status = 'pending'",
            (veto_until, approval_id),
        )
        self._conn.commit()

    def close_veto(self, approval_id: int) -> None:
        """Moves the deadline of an unanswered veto to now: what it is about
        went where a veto can no longer change it."""
        self._conn.execute(
            "UPDATE approvals SET veto_until = ? "
            "WHERE id = ? AND status = 'pending' AND veto_until IS NOT NULL",
            (_now(), approval_id),
        )
        self._conn.commit()

    def published_since(self, since: str) -> list[dict[str, Any]]:
        """Days that reached `published` at or after `since` (an ISO UTC
        timestamp), leaving out the ones recorded without a platform call."""
        rows = self._conn.execute(
            "SELECT profile, platform, week, day FROM publications "
            "WHERE status = ? AND updated_at >= ? AND note IS NULL "
            "ORDER BY week, day, profile, platform",
            (PublicationStatus.PUBLISHED.value, since),
        ).fetchall()
        return [
            {"profile": r[0], "platform": r[1], "week": r[2], "day": r[3]} for r in rows
        ]

    def start_run(self, args: dict[str, Any]) -> str:
        """Records the start of one `jobs run` invocation and returns its id."""
        run_id = uuid.uuid4().hex[:12]
        self._conn.execute(
            "INSERT INTO runs (run_id, started_at, finished_at, args, outcome) "
            "VALUES (?, ?, NULL, ?, NULL)",
            (run_id, _now(), json.dumps(args)),
        )
        self._conn.commit()
        return run_id

    def finish_run(self, run_id: str, outcome: str) -> None:
        """`outcome` is `"success"` or `"failed"` — whatever `jobs run` decided
        after looking at this run's events."""
        self._conn.execute(
            "UPDATE runs SET finished_at = ?, outcome = ? WHERE run_id = ?",
            (_now(), outcome, run_id),
        )
        self._conn.commit()

    def record_event(
        self,
        run_id: str,
        job_id: str,
        job_type: JobType,
        profile: str,
        platform: Platform | None,
        week: str,
        kind: JobEventKind,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """
        Appends one fact about a DAG node to this run's history. Never
        overwrites a previous event — unlike `jobs` (latest status only),
        `job_events` is append-only so a node re-run in a later `jobs run`
        does not erase what happened the first time.

        `platform` is `None` for a `story` event — it is not about one
        specific platform.
        """
        self._conn.execute(
            "INSERT INTO job_events "
            "(run_id, job_id, type, profile, platform, week, kind, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                job_id,
                job_type.value,
                profile,
                platform.value if platform is not None else None,
                week,
                kind.value,
                json.dumps(detail) if detail is not None else None,
                _now(),
            ),
        )
        self._conn.commit()

    def events_for_run(self, run_id: str) -> list[dict[str, Any]]:
        """Every event recorded for one run, in the order they were recorded."""
        rows = self._conn.execute(
            "SELECT job_id, type, profile, platform, week, kind, detail, created_at "
            "FROM job_events WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        return [
            {
                "job_id": r[0],
                "type": r[1],
                "profile": r[2],
                "platform": r[3],
                "week": r[4],
                "kind": r[5],
                "detail": json.loads(r[6]) if r[6] else None,
                "created_at": r[7],
            }
            for r in rows
        ]

    def last_event_at(
        self, job_id: str, kinds: Collection[JobEventKind]
    ) -> datetime | None:
        """When the newest event of one of `kinds` was recorded for `job_id`."""
        if not kinds:
            return None
        placeholders = ", ".join("?" for _ in kinds)
        row = self._conn.execute(
            f"SELECT MAX(created_at) FROM job_events "
            f"WHERE job_id = ? AND kind IN ({placeholders})",
            (job_id, *(k.value for k in kinds)),
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    def last_run_id_with_news(self) -> str | None:
        """The newest run that recorded at least one non-routine event (see
        `ROUTINE_EVENT_KINDS`), so idle `jobs serve` ticks do not hide it."""
        placeholders = ", ".join("?" for _ in ROUTINE_EVENT_KINDS)
        row = self._conn.execute(
            f"SELECT run_id FROM job_events WHERE kind NOT IN ({placeholders}) "
            f"ORDER BY id DESC LIMIT 1",
            tuple(k.value for k in ROUTINE_EVENT_KINDS),
        ).fetchone()
        return row[0] if row else None

    def last_run_id(self) -> str | None:
        row = self._conn.execute(
            "SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        return row[0] if row else None

    # ---------------- GPU sessions ----------------

    def open_gpu_session(self) -> dict[str, Any] | None:
        """The session that is not `done` yet, if any (there is at most one)."""
        return _gpu_session_row(
            self._conn.execute(
                f"SELECT {_GPU_SESSION_COLUMNS} FROM gpu_sessions "
                "WHERE state != 'done' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        )

    def last_finished_gpu_session(self) -> dict[str, Any] | None:
        return _gpu_session_row(
            self._conn.execute(
                f"SELECT {_GPU_SESSION_COLUMNS} FROM gpu_sessions "
                "WHERE state = 'done' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        )

    def gpu_session(self, session_id: int) -> dict[str, Any] | None:
        return _gpu_session_row(
            self._conn.execute(
                f"SELECT {_GPU_SESSION_COLUMNS} FROM gpu_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        )

    def create_gpu_session(self, deadline: str, now: str | None = None) -> int:
        """Opens a `requested` session; refuses while another one is open."""
        if self.open_gpu_session() is not None:
            raise RuntimeError("A GPU session is already open")
        now = now or _now()
        cursor = self._conn.execute(
            "INSERT INTO gpu_sessions (state, created_at, updated_at, deadline) "
            "VALUES ('requested', ?, ?, ?)",
            (now, now, deadline),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    def update_gpu_session(
        self,
        session_id: int,
        now: str | None = None,
        expected_state: str | None = None,
        **fields: Any,
    ) -> bool:
        """Sets `fields` on a session. With `expected_state`, only while the
        session is still in that state, so a decision another connection
        (the Telegram bot thread) made meanwhile is never overwritten.
        Returns whether the row changed."""
        unknown = set(fields) - _GPU_SESSION_FIELDS
        if unknown:
            raise ValueError(f"Unknown GPU session fields: {sorted(unknown)}")
        fields["updated_at"] = now or _now()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        query = f"UPDATE gpu_sessions SET {assignments} WHERE id = ?"
        params: list[Any] = [*fields.values(), session_id]
        if expected_state is not None:
            query += " AND state = ?"
            params.append(str(expected_state))
        cursor = self._conn.execute(query, params)
        self._conn.commit()
        return cursor.rowcount > 0

    def record_heartbeat(self, name: str, now: str | None = None) -> None:
        self._conn.execute(
            "INSERT INTO heartbeats (name, seen_at) VALUES (?, ?) "
            "ON CONFLICT (name) DO UPDATE SET seen_at = excluded.seen_at",
            (name, now or _now()),
        )
        self._conn.commit()

    def heartbeat(self, name: str) -> str | None:
        row = self._conn.execute(
            "SELECT seen_at FROM heartbeats WHERE name = ?", (name,)
        ).fetchone()
        return row[0] if row else None

    def images_waiting_for_gpu(self, failed_since: str | None = None) -> list[str]:
        """Ids of the `generate_image` jobs still pending or running, leaving
        out those that failed at or after `failed_since`: an image that keeps
        failing must not call for a new GPU session on its own."""
        return [
            row[0]
            for row in self._conn.execute(
                "SELECT j.id FROM jobs j WHERE j.type = 'generate_image' "
                "AND j.status IN ('pending', 'running') AND NOT EXISTS ("
                "SELECT 1 FROM job_events e WHERE e.job_id = j.id "
                "AND e.kind = 'image_failed' AND e.created_at >= ?) ORDER BY j.id",
                # Nothing compares greater than "9999": none is left out.
                (failed_since or "9999",),
            )
        ]

    def count_events_since(self, kind: str, since: str) -> int:
        row = self._conn.execute(
            "SELECT count(*) FROM job_events WHERE kind = ? AND created_at >= ?",
            (kind, since),
        ).fetchone()
        return int(row[0])

    def list_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        """Most recent runs first, each with its failure-event count."""
        rows = self._conn.execute(
            "SELECT run_id, started_at, finished_at, args, outcome FROM runs "
            "ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        results = []
        for run_id, started_at, finished_at, args, outcome in rows:
            failure_count = self._conn.execute(
                "SELECT COUNT(*) FROM job_events WHERE run_id = ? AND kind LIKE '%\\_failed' ESCAPE '\\'",
                (run_id,),
            ).fetchone()[0]
            results.append(
                {
                    "run_id": run_id,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "args": json.loads(args) if args else {},
                    "outcome": outcome,
                    "failure_count": failure_count,
                }
            )
        return results

    def unfinished_jobs(self, prefix: str) -> list[str]:
        """Ids starting with `prefix` of the jobs not `done` yet, sorted."""
        return [
            row[0]
            for row in self._conn.execute(
                "SELECT id FROM jobs WHERE id LIKE ? ESCAPE '\\' AND status != ? "
                "ORDER BY id",
                (_like_prefix(prefix), JobStatus.DONE.value),
            )
        ]

    def all_jobs(self) -> list[dict[str, Any]]:
        """Every DAG node's latest status, for `jobs status`'s overview."""
        rows = self._conn.execute(
            "SELECT id, type, profile, platform, status, attempts, error, params_hash "
            "FROM jobs"
        ).fetchall()
        return [
            {
                "id": r[0],
                "type": r[1],
                "profile": r[2],
                "platform": r[3],
                "status": r[4],
                "attempts": r[5],
                "error": r[6],
                "params_hash": r[7],
            }
            for r in rows
        ]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_GPU_SESSION_COLUMNS = (
    "id, state, created_at, updated_at, deadline, postponed_until, asked_at, "
    "woken_at, last_wake_at, started_at, finished_at"
)
_GPU_SESSION_FIELDS = frozenset(_GPU_SESSION_COLUMNS.split(", ")) - {"id", "created_at"}


def _gpu_session_row(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(zip(_GPU_SESSION_COLUMNS.split(", "), row))


def _approval_row(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    keys = (
        "id",
        "kind",
        "profile",
        "subject",
        "status",
        "requested_at",
        "decided_at",
        "decided_by",
        "veto_until",
    )
    return dict(zip(keys, row))


_APPROVAL_COLUMNS = (
    "id, kind, profile, subject, status, requested_at, decided_at, decided_by, "
    "veto_until"
)


def _like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"
