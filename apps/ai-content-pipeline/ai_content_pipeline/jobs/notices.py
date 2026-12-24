"""
What `jobs serve` tells the user on Telegram, written to the `notices`
outbox of the jobs DB (see schema.sql) for `jobs/telegram_bot.py` to send:
failures (once per job and error, until the job recovers), the days
published by a run, and Meta tokens that stop or start working again. Also
the text of the bot's `/estado` command.
"""

import hashlib
import re
from collections.abc import Collection, Iterable
from datetime import date, timedelta
from typing import Any

from ai_content_pipeline.jobs import approvals, gpu, report
from ai_content_pipeline.jobs.store import JobStatus, JobStore
from ai_content_pipeline.jobs.tasks import parse_job_id

# Telegram rejects messages longer than 4096 characters.
MAX_MESSAGE_CHARS = 4000
_ERROR_CHARS = 300

FAILURE_KINDS = frozenset(
    {"plan_failed", "image_failed", "schedule_failed", "story_failed"}
)
# A job that reaches one of these has recovered: its next failure is news.
RECOVERY_KINDS = frozenset(
    {
        "plan_done",
        "plan_partial",
        "plan_reused",
        "image_generated",
        "image_reused",
        "schedule_done",
        # Not `arc_done`/`arc_reused`: a story job records them before its
        # chapter step, so a chapter that keeps failing would look recovered
        # on every retry and be notified again each time.
        "chapter_done",
        "chapter_reused",
    }
)


def fit_message(text: str) -> str:
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[: MAX_MESSAGE_CHARS - 15].rstrip() + "\n… (truncated)"


def job_label(job_type: str, profile: str, platform: str | None, week: str) -> str:
    return " ".join(part for part in (job_type, profile, platform, week) if part)


# Credentials that an HTTP library may print as part of a request URL or
# header. Errors leave the host when they are sent to Telegram, so these are
# masked first; the jobs DB and the logs keep the original text.
_SECRET_PATTERNS = (
    (
        re.compile(
            r"(?i)\b(access_token|refresh_token|client_secret|token|api_key|apikey"
            r"|key|secret|password|signature|sig)=[^&\s\"'<>]+"
        ),
        r"\1=<redacted>",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer <redacted>"),
    (re.compile(r"\bbot\d+:[A-Za-z0-9_-]+"), "bot<redacted>"),
)
# Ids, timestamps and counters change on every attempt of the same failure.
_VOLATILE = re.compile(r"[0-9a-f]{8,}(?:-[0-9a-f]{4,})*|\d+")


def redact_secrets(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def error_digest(error: str) -> str:
    """Same digest for two errors that only differ in ids, timestamps or
    other numbers, so one persistent failure stays one notice."""
    normalized = _VOLATILE.sub("#", error.lower())
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:10]


def _failure_key(job_id: str, error: str) -> str:
    return f"failed:{job_id}:{error_digest(error)}"


def _error_of(event: dict[str, Any]) -> str:
    detail = event.get("detail") or {}
    return str(detail.get("error", "")).strip() or "no error message"


def record_run_notices(store: JobStore, run_id: str, since: str) -> None:
    """
    Queues the notices for one run (a `jobs run` or a `jobs serve` tick):
    one per failed job, unless the same job already failed with the same
    error and has not recovered since, and one listing every day published
    at or after `since` (the run's start, an ISO UTC timestamp).
    """
    for event in store.events_for_run(run_id):
        kind = event["kind"]
        job_id = event["job_id"]
        if kind in RECOVERY_KINDS:
            store.release_notice_keys(f"failed:{job_id}:")
        elif kind in FAILURE_KINDS:
            error = _error_of(event)
            label = job_label(
                event["type"], event["profile"], event["platform"], event["week"]
            )
            if "/" in job_id:  # generate_image: {...}:{week}/day_N/{file}
                label = f"{label} {job_id.split('/', 1)[1]}"
            store.add_notice(
                fit_message(f"Failed: {label}\n{redact_secrets(error)[:_ERROR_CHARS]}"),
                dedup_key=_failure_key(job_id, error),
            )
    published = store.published_since(since)
    if published:
        lines = [
            f"- {row['profile']} {row['platform']} {row['week']} {row['day']}"
            for row in published
        ]
        store.add_notice(fit_message("Published:\n" + "\n".join(lines)))


def record_meta_auth_notices(
    store: JobStore, profiles: Iterable[str], failing: Collection[str]
) -> None:
    """One notice when a profile's Meta token starts failing (its Meta posts
    wait meanwhile) and one when it works again."""
    for profile in profiles:
        key = f"meta_auth:{profile}"
        if profile in failing:
            store.add_notice(
                f"Meta token of {profile} is failing: its Instagram posts wait "
                "until it works again. Renew it with the Page token runbook.",
                dedup_key=key,
            )
        elif store.release_notice_key_if_taken(key):
            store.add_notice(f"Meta token of {profile} works again.")


def status_text(store: JobStore, today: date) -> str:
    """`/estado`: the last run, the failing jobs and the state of every week
    from the current one on."""
    this_monday = (today - timedelta(days=today.weekday())).isoformat()
    lines: list[str] = []
    last = store.list_runs(1)
    if last:
        lines.append(
            f"Last run: {last[0]['started_at'][:16].replace('T', ' ')} UTC "
            f"({last[0]['outcome'] or 'in progress'})"
        )
    else:
        lines.append("Last run: none yet")

    jobs = [{**job, **vars(parse_job_id(job["id"]))} for job in store.all_jobs()]
    # Ids from before weeks were part of them parse to "unknown", which
    # compares greater than any date.
    current = [
        job for job in jobs if job["week"] != "unknown" and job["week"] >= this_monday
    ]
    failing = [job for job in current if job["status"] == JobStatus.FAILED.value]
    if failing:
        lines.append("")
        lines.append("Failing:")
        for job in sorted(failing, key=lambda j: (j["week"], j["id"])):
            label = job_label(job["type"], job["profile"], job["platform"], job["week"])
            lines.append(f"- {label}: {(job['error'] or '')[:150]}")

    rows = [
        row for row in report.build_overview_rows(current) if row.week >= this_monday
    ]
    if rows:
        lines.append("")
        lines.append("Weeks:")
        for row in rows:
            lines.append(
                f"- {row.profile} {row.platform} {row.week}: plan {row.plan_status}, "
                f"images {row.images_done}/{row.images_total}, "
                f"schedule {row.schedule_status}"
            )
    gpu_line = gpu.status_line(store)
    if gpu_line is not None:
        lines.append("")
        lines.append(gpu_line)
    if approvals.anything_pending(store):
        lines.append("")
        lines.append(approvals.pending_text(store))
    return fit_message("\n".join(lines))
