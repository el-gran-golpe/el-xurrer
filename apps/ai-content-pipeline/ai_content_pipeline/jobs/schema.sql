-- Schema for the local jobs DAG state store (ai_content_pipeline.jobs.store.JobStore).
-- Kept in its own file, separate from store.py, so the shape of the DB is
-- reviewable on its own even without an ORM/migration tool. See the plan doc
-- for why this is plain sqlite3 rather than SQLAlchemy + Alembic.
--
-- The CHECK constraints below must stay in sync with their Python enums:
--   type     <-> JobType (jobs/store.py)
--   platform <-> Platform (domain/types.py), or NULL for a 'story' job
--                (profile+week only, no single platform)
--   status   <-> JobStatus (jobs/store.py)
--   kind     <-> JobEventKind (jobs/store.py)
--   outcome  <-> the 'success'/'failed' strings jobs/commands/jobs.py passes
--                to JobStore.finish_run
--   publications.status <-> PublicationStatus (jobs/store.py)
--
-- SQLite cannot ALTER a CHECK constraint in place, so `JobStore` rebuilds a
-- table (rename -> recreate -> copy -> drop) whenever it opens a DB whose
-- table predates the newest value of its constraint: `jobs` without the
-- 'story' type, `job_events` without the 'plan_partial' kind, `publications`
-- without the 'outdated' status. See `JobStore._prepare_schema`; a new value
-- in one of these constraints needs its marker updated there.

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('plan', 'generate_image', 'schedule', 'story')),
    profile TEXT NOT NULL,
    -- NULL for a 'story' job: it covers a whole profile+week, not one platform.
    platform TEXT CHECK (platform IS NULL OR platform IN ('meta', 'fanvue')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    params_hash TEXT
);

-- Fan-in tracking for the one join point in the DAG: how many generate_image
-- children (per profile+platform group_key) are still outstanding before the
-- schedule job for that group can be enqueued.
CREATE TABLE IF NOT EXISTS fan_in_counters (
    group_key TEXT PRIMARY KEY,
    remaining INTEGER NOT NULL
);

-- One row per `jobs run` invocation (including `jobs run --skip-schedule`),
-- so a run's own events (below) can be grouped and so `jobs status --runs`
-- can list recent runs without re-deriving a run boundary from `jobs`
-- (which only holds the latest status per DAG node, not per run).
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    args TEXT,
    outcome TEXT CHECK (outcome IN ('success', 'failed'))
);

-- Append-only log of what happened to each DAG node during one run, used to
-- render the end-of-run summary table and `jobs status`. Unlike `jobs`
-- (latest status only), this is never overwritten, so it survives a node
-- being re-run in a later `jobs run` with a different outcome.
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('plan', 'generate_image', 'schedule', 'story')),
    profile TEXT NOT NULL,
    -- NULL for a 'story' event: it is not about one specific platform.
    platform TEXT CHECK (platform IS NULL OR platform IN ('meta', 'fanvue')),
    week TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'plan_reused',
        'plan_done',
        'plan_failed',
        'plan_attempt_invalid',
        'plan_frozen',
        'plan_partial',
        'week_not_enqueued',
        'image_generated',
        'image_reused',
        'image_stale_removed',
        'image_failed',
        'schedule_done',
        'schedule_skipped',
        'schedule_failed',
        'arc_done',
        'arc_reused',
        'chapter_done',
        'chapter_reused',
        'story_failed'
    )),
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_events_run_id ON job_events (run_id);

-- One row per published (or being published) day: the per-day record that
-- keeps `jobs run` from publishing a day twice or losing one. Keyed by
-- profile+platform+week+day (the `publications/{week}/day_N` folder names),
-- deliberately without any params hash: a re-plan resets the `schedule` job,
-- but the days it already published keep their row and are skipped.
-- `publishing` is written right before the API call and `published`/`failed`
-- right after, so a process killed in between leaves `publishing`, which is
-- retried (at least once: a small chance of a duplicate over a lost post).
-- `outdated` is a day already on Fanvue that a re-plan of its week replaced:
-- it keeps its post id, and the next `schedule` updates that post instead of
-- creating a second one.
CREATE TABLE IF NOT EXISTS publications (
    profile TEXT NOT NULL,
    platform TEXT NOT NULL CHECK (platform IN ('meta', 'fanvue')),
    week TEXT NOT NULL,
    day TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('publishing', 'published', 'failed', 'outdated')),
    -- Meta's Instagram media id or Fanvue's post uuid; NULL when unknown
    -- (e.g. a day recorded by the temporary `jobs seed-publications`).
    platform_post_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    note TEXT,
    -- For an `outdated` day, when the post it already has goes out (UTC ISO).
    -- Once that is less than `FANVUE_EDIT_MARGIN` away, the post is out as it
    -- was: it is no longer updated, and the day counts as published again.
    goes_out_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile, platform, week, day)
);

-- Outbox of the messages `jobs serve` sends to Telegram (jobs/notices.py
-- writes them, jobs/telegram_bot.py sends them). A run only inserts rows,
-- so it never waits for Telegram, and a notice written while Telegram is
-- unreachable is sent later. `dedup_key` makes a repeated failure a single
-- notice: inserting a key that is already taken does nothing, and the key is
-- released (set to NULL, the row is kept) once the job recovers, so its
-- next failure is notified again, or when the notice expires unsent or
-- Telegram refuses it, so a problem the user never heard about is notified
-- when it happens again.
-- `message_id` is what Telegram returned, kept to edit or delete the
-- message later. A notice with a `photo_path` is sent as that photo, its
-- text as the caption; the bot deletes a sent photo at `delete_at` (set when
-- it is sent to 47 h later, since Telegram only lets a bot delete messages
-- younger than 48 h, and moved earlier when what it shows was rejected or
-- published), then sets `deleted_at`. Telegram is not where images are kept.
CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT UNIQUE,
    text TEXT NOT NULL,
    -- Inline keyboard as Bot API JSON, NULL for a plain message.
    reply_markup TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    message_id INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    -- 'sent', 'expired' (too old to be worth sending), 'rejected' (Telegram
    -- refused it for good, e.g. a malformed message) or NULL while pending.
    outcome TEXT CHECK (outcome IS NULL OR outcome IN ('sent', 'expired', 'rejected')),
    -- Added after the table first shipped: `JobStore._add_missing_columns`
    -- adds them to an older DB.
    photo_path TEXT,
    delete_at TEXT,
    deleted_at TEXT
);

-- Human approvals of what the pipeline generated (`jobs/approvals.py`).
-- `kind` says what is approved ('arc' today) and `subject` which one (an
-- arc's start week); the latest row of a (kind, profile, subject) is its
-- current state. An approval is tied to that slot, not to the content, so a
-- hand edit made after the request never needs a new approval. There is no
-- CHECK on `kind`, so a new kind needs no table rebuild.
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    profile TEXT NOT NULL,
    subject TEXT NOT NULL,
    -- 'replaced': a newer request for the same slot superseded it before
    -- anyone answered (the arc was generated again), or what it was about
    -- was discarded (`JobStore.withdraw_approval`).
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'replaced')),
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    -- Who answered: 'telegram', 'cli', or 'pipeline' (a request taken back
    -- because what it asked about could not be saved, `approvals.undo`).
    decided_by TEXT,
    -- Set on a veto (`jobs/approvals.py`): a request that goes ahead on its
    -- own while it stays pending, and that can be rejected until this ISO
    -- UTC timestamp. NULL on a request that holds what it is about.
    veto_until TEXT
);
CREATE INDEX IF NOT EXISTS approvals_by_subject ON approvals (kind, profile, subject);

-- `jobs serve`'s GPU sessions (`jobs/gpu.py`): the GPU machine is borrowed
-- for a batch of images, and at most one session is open (state other than
-- 'done') at a time.
CREATE TABLE IF NOT EXISTS gpu_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    state TEXT NOT NULL CHECK (state IN (
        'requested', 'approved', 'postponed', 'running', 'paused', 'done'
    )),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- After this, the session no longer waits for the GPU window.
    deadline TEXT NOT NULL,
    postponed_until TEXT,
    -- When the consent request was last queued; NULL until it is.
    asked_at TEXT,
    -- When the Wake-on-LAN packet was sent; NULL if the machine was on. The
    -- machine powers itself off at the end only when it booted after this.
    woken_at TEXT,
    -- When the packet was last sent again, for a machine that did not come up.
    last_wake_at TEXT,
    started_at TEXT,
    finished_at TEXT
);

-- Last time each outside agent checked in, e.g. 'gpu_host' for the agent
-- script running on the GPU machine.
CREATE TABLE IF NOT EXISTS heartbeats (
    name TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
