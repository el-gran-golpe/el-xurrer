"""
Human approval of the story the pipeline generates: arcs, chapter briefs
and week briefs. One the story step generates is held, with everything
below it, until someone approves it on Telegram or with `jobs approve`; a
rejected one is generated again and asked again. These are the reconciler's commands: Telegram and the
CLI only call them, so another front end would just be one more caller.

The state lives in the `approvals` table of the jobs DB, tied to the slot
(kind, profile and start week), not to the text: a hand edit on Drive never
needs a new approval, and approving a held arc or brief approves whatever
its file says by then. One nobody was asked about (written by hand, by `arc
plan`/`chapter plan`, or before the gate existed) counts as approved. `STORY_APPROVAL_REQUIRED=false`
turns the gate off: nothing is asked and nothing is held.

Generated days and plans are held the same way, but only when the AI
reviewer (`llm/review.py`) doubted them or rejected them on every attempt:
a week of chapter days (`CHAPTER_WEEK`) holds that week's plans and the next
week's days, a plan (`PLAN`) holds its images and so its posts. Those holds
do not depend on `STORY_APPROVAL_REQUIRED` (`TEXT_REVIEW_ENABLED=false`
turns the review, and so them, off): a Meta plan the reviewer found unsafe
for work must never be published without a human seeing it.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any

from loguru import logger

from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.plans import WeekPlan
from ai_content_pipeline.domain.story import Arc, ChapterBrief, ChapterDay, WeekBrief
from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.jobs.store import JobStore

ARC = "arc"
CHAPTER_BRIEF = "chapter_brief"
WEEK_BRIEF = "week_brief"
CHAPTER_WEEK = "chapter_week"
PLAN = "plan"
_LABELS = {
    ARC: "arc",
    CHAPTER_BRIEF: "chapter brief",
    WEEK_BRIEF: "week brief",
    CHAPTER_WEEK: "chapter days",
    PLAN: "plan",
}
# What an approval lets the next run write.
_UNLOCKS = {
    ARC: "its chapters and plans",
    CHAPTER_BRIEF: "its week briefs, days and plans",
    WEEK_BRIEF: "its days and plans",
    CHAPTER_WEEK: "its plans and the next week's days",
    PLAN: "its images (its posts then go out on schedule)",
}
# Kinds held only when the AI reviewer flagged them, whatever
# `STORY_APPROVAL_REQUIRED` says.
_REVIEWED_KINDS = frozenset({CHAPTER_WEEK, PLAN})
CALLBACK_PREFIX = "approval"
# Telegram rejects messages over 4096 characters. Each field is clipped, and
# `_fit` cuts the body when many fields still add up to more, never the
# closing line that says how to answer.
_MAX_CHARS = 4000
_FIELD_CHARS = 400
_SUMMARY_CHARS = 1200
_WEEK_CHARS = 300
_CUT = "\n… (cut, read it on Drive)"
_ANSWER_HINT = (
    "Approve it to write {unlocks}, or reject it to get a new one. To change "
    "it yourself, edit it on Drive, then approve it."
)


# Plans are local files, not on Drive, and chapter days live in the
# chapter's file.
_HINTS = {
    CHAPTER_WEEK: (
        "Approve them to write their week's plans and the next week's days, "
        "or reject them to get new days. To change them yourself, edit the "
        "chapter on Drive, then approve them."
    ),
    PLAN: (
        "Approve it to generate its images (its posts then go out on "
        "schedule), or reject it to get a new plan."
    ),
}


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    # A newer request for the same slot superseded it before an answer, or
    # what it was about was discarded; as the latest status of a slot it
    # counts as nobody asked.
    REPLACED = "replaced"


@dataclass(frozen=True)
class Decision:
    """What an answer did: `changed` is False when the approval was already
    answered or does not exist; `message` is what to tell whoever answered."""

    changed: bool
    message: str


def _status(store: JobStore, kind: str, profile: str, subject: str) -> str | None:
    row = store.latest_approval(kind, profile, subject)
    if row is None or row["status"] == ApprovalStatus.REPLACED.value:
        return None
    return row["status"]


def withdraw(store: JobStore, kind: str, profile: str, subject: str) -> None:
    """Stops asking about a slot whose content was discarded: a request
    still waiting or rejected counts as never made, and its notice is not
    sent if it was not yet."""
    approval_id = store.withdraw_approval(kind, profile, subject)
    if approval_id is not None:
        store.drop_unsent_notice(_notice_key(approval_id))
        logger.info(
            "Approval #{} withdrawn: what it asked about was discarded", approval_id
        )


def is_approved(store: JobStore, kind: str, profile: str, subject: str) -> bool:
    """True when the gate is off, nobody was asked, or the latest answer
    was an approval. Days and plans the AI reviewer flagged are held even
    with the gate off."""
    if not settings.story_approval_required and kind not in _REVIEWED_KINDS:
        return True
    return _status(store, kind, profile, subject) in (
        None,
        ApprovalStatus.APPROVED.value,
    )


def is_rejected(store: JobStore, kind: str, profile: str, subject: str) -> bool:
    """True when the latest answer was a rejection: the story step then
    generates a new one in its place and asks again."""
    return (settings.story_approval_required or kind in _REVIEWED_KINDS) and _status(
        store, kind, profile, subject
    ) == ApprovalStatus.REJECTED.value


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _fit(body: list[str], kind: str) -> str:
    """`body` and the answer hint for `kind`, with the body cut so the whole
    message fits in one Telegram message."""
    hint = _HINTS.get(kind) or _ANSWER_HINT.format(unlocks=_UNLOCKS[kind])
    text = "\n".join(body)
    room = _MAX_CHARS - len(hint) - 2
    if len(text) > room:
        text = text[: room - len(_CUT)].rstrip() + _CUT
    return f"{text}\n\n{hint}"


def arc_approval_text(profile: str, arc: Arc, approval_id: int) -> str:
    return _fit(
        [
            f"Arc for {profile} from {arc.start_week} ({arc.weeks} weeks) waits "
            f"for your approval (#{approval_id}):",
            "",
            _clip(arc.title, _FIELD_CHARS),
            f"Premise: {_clip(arc.premise, _FIELD_CHARS)}",
            f"Goal: {_clip(arc.goal, _FIELD_CHARS)}",
            f"Conflict: {_clip(arc.conflict, _FIELD_CHARS)}",
            f"From: {_clip(arc.starting_point, _FIELD_CHARS)}",
            f"To: {_clip(arc.ending_point, _FIELD_CHARS)}",
            "",
            _clip(arc.summary, _SUMMARY_CHARS),
        ],
        ARC,
    )


def chapter_brief_approval_text(
    profile: str, brief: ChapterBrief, approval_id: int
) -> str:
    lines = [
        f"Chapter brief for {profile} from {brief.start_week} ({brief.weeks} "
        f"weeks) waits for your approval (#{approval_id}):",
        "",
        _clip(brief.title, _FIELD_CHARS),
        f"Goal: {_clip(brief.goal, _FIELD_CHARS)}",
        f"Conflict: {_clip(brief.conflict, _FIELD_CHARS)}",
        f"From: {_clip(brief.starting_point, _FIELD_CHARS)}",
        f"To: {_clip(brief.ending_point, _FIELD_CHARS)}",
        f"Part of the arc: {_clip(brief.arc_part, _FIELD_CHARS)}",
        "",
        _clip(brief.summary, _FIELD_CHARS),
    ]
    lines += [
        f"Week {i + 1}: {_clip(summary, _WEEK_CHARS)}"
        for i, summary in enumerate(brief.week_summaries)
    ]
    return _fit(lines, CHAPTER_BRIEF)


def week_brief_approval_text(profile: str, brief: WeekBrief, approval_id: int) -> str:
    return _fit(
        [
            f"Week brief for {profile}, week {brief.week} (chapter from "
            f"{brief.chapter_start_week}), waits for your approval "
            f"(#{approval_id}):",
            "",
            _clip(brief.title, _FIELD_CHARS),
            f"Goal: {_clip(brief.goal, _FIELD_CHARS)}",
            f"Conflict: {_clip(brief.conflict, _FIELD_CHARS)}",
            f"From: {_clip(brief.starting_point, _FIELD_CHARS)}",
            f"To: {_clip(brief.ending_point, _FIELD_CHARS)}",
            f"Part of the chapter: {_clip(brief.chapter_part, _FIELD_CHARS)}",
            "",
            _clip(brief.summary, _SUMMARY_CHARS),
        ],
        WEEK_BRIEF,
    )


def plan_subject(platform: Platform, week: str) -> str:
    """The slot of one platform's plan for one week."""
    return f"{platform.value} {week}"


def _reviewed_intro(what: str, approval_id: int, reason: str) -> list[str]:
    return [
        f"{what} waits for your approval (#{approval_id}). The AI reviewer "
        "did not pass it:",
        _clip(reason, _FIELD_CHARS),
        "",
    ]


def chapter_week_approval_text(
    profile: str,
    week: str,
    days: list[ChapterDay],
    reason: str,
    approval_id: int,
) -> str:
    return _fit(
        _reviewed_intro(
            f"Chapter days for {profile}, week {week},", approval_id, reason
        )
        + [f"{day.date}: {_clip(day.situation, _WEEK_CHARS)}" for day in days],
        CHAPTER_WEEK,
    )


def plan_approval_text(
    profile: str,
    platform: Platform,
    plan: WeekPlan,
    reason: str,
    approval_id: int,
) -> str:
    lines = _reviewed_intro(
        f"The {platform.value} plan for {profile}, week {plan.week},",
        approval_id,
        reason,
    )
    for day in plan.days:
        for post in day.posts:
            lines.append(
                f"Day {day.day}: {_clip(post.title, _FIELD_CHARS)}: "
                f"{_clip(post.caption, _WEEK_CHARS)}"
            )
    return _fit(lines, PLAN)


def _buttons(approval_id: int) -> dict[str, Any]:
    # `callback_data` takes at most 64 bytes: only the short DB id travels.
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Approve",
                    "callback_data": f"{CALLBACK_PREFIX}:{approval_id}:approve",
                },
                {
                    "text": "Reject",
                    "callback_data": f"{CALLBACK_PREFIX}:{approval_id}:reject",
                },
            ]
        ]
    }


def _notice_key(approval_id: int) -> str:
    return f"{CALLBACK_PREFIX}:{approval_id}"


def _request(
    store: JobStore,
    kind: str,
    profile: str,
    subject: str,
    text_for: Callable[[int], str],
) -> int:
    """Holds one slot until it is answered and asks for the answer on
    Telegram (a notice with Approve/Reject buttons, which never expires
    unsent). A request still waiting for the same slot is replaced, and its
    notice is not sent if it was not yet."""
    replaced = [
        row["id"]
        for row in store.pending_approvals()
        if (row["kind"], row["profile"], row["subject"]) == (kind, profile, subject)
    ]
    approval_id = store.add_approval(kind, profile, subject)
    for old_id in replaced:
        store.drop_unsent_notice(_notice_key(old_id))
    store.add_notice(
        text_for(approval_id),
        dedup_key=_notice_key(approval_id),
        reply_markup=_buttons(approval_id),
    )
    logger.warning(
        "{} {} {} waits for approval #{}: answer it on Telegram or with "
        "`jobs approve {}` / `jobs reject {}`",
        _LABELS.get(kind, kind).capitalize(),
        profile,
        subject,
        approval_id,
        approval_id,
        approval_id,
    )
    return approval_id


def request_arc_approval(store: JobStore, profile: str, arc: Arc) -> int:
    return _request(
        store,
        ARC,
        profile,
        arc.start_week,
        lambda approval_id: arc_approval_text(profile, arc, approval_id),
    )


def request_chapter_brief_approval(
    store: JobStore, profile: str, brief: ChapterBrief
) -> int:
    return _request(
        store,
        CHAPTER_BRIEF,
        profile,
        brief.start_week,
        lambda approval_id: chapter_brief_approval_text(profile, brief, approval_id),
    )


def request_week_brief_approval(store: JobStore, profile: str, brief: WeekBrief) -> int:
    return _request(
        store,
        WEEK_BRIEF,
        profile,
        brief.week,
        lambda approval_id: week_brief_approval_text(profile, brief, approval_id),
    )


def request_chapter_week_approval(
    store: JobStore,
    profile: str,
    week: str,
    days: list[ChapterDay],
    reason: str,
) -> int:
    return _request(
        store,
        CHAPTER_WEEK,
        profile,
        week,
        lambda approval_id: chapter_week_approval_text(
            profile, week, days, reason, approval_id
        ),
    )


def request_plan_approval(
    store: JobStore,
    profile: str,
    platform: Platform,
    plan: WeekPlan,
    reason: str,
) -> int:
    return _request(
        store,
        PLAN,
        profile,
        plan_subject(platform, plan.week),
        lambda approval_id: plan_approval_text(
            profile, platform, plan, reason, approval_id
        ),
    )


def undo(store: JobStore, approval_id: int, reason: str) -> None:
    """Takes back a request whose content was never saved: records it as
    rejected by `pipeline`, so the slot is generated again and the new
    version asked about, and drops its notice if it was not sent yet.
    Withdrawing it instead (`replaced`) would read as "nobody asked", which
    approves whatever the slot already holds, e.g. the file a human rejected."""
    if not store.decide_approval(
        approval_id, ApprovalStatus.REJECTED.value, "pipeline"
    ):
        logger.warning(
            "Approval #{} was already answered; not taking it back", approval_id
        )
    store.drop_unsent_notice(_notice_key(approval_id))
    logger.warning(
        "Approval #{} taken back: what it asks about was not saved ({})",
        approval_id,
        reason,
    )


@contextmanager
def undone_unless_saved(store: JobStore) -> Iterator[list[int]]:
    """Wraps a save whose `before_save` hook asks for approval first, which
    appends the id of each request it makes to the yielded list. A request
    is made before its file is written, so a file on disk always has one;
    when the block raises (the write failed), every request it made is
    undone (`undo`) before the error goes on, so none is left waiting for a
    version that was never saved."""
    requests: list[int] = []
    try:
        yield requests
    except BaseException as e:
        for approval_id in requests:
            try:
                undo(store, approval_id, f"{type(e).__name__}: {e}")
            except Exception:
                logger.exception("Could not take back approval #{}", approval_id)
        raise


def _label(row: dict[str, Any]) -> str:
    kind = _LABELS.get(row["kind"], row["kind"])
    return f"#{row['id']} {kind} {row['profile']} {row['subject']}"


def decide(store: JobStore, approval_id: int, approve: bool, by: str) -> Decision:
    """Approves or rejects a pending approval. Answering one that was
    already answered changes nothing and says so."""
    row = store.approval(approval_id)
    if row is None:
        return Decision(False, f"Approval #{approval_id} does not exist.")
    label = _label(row)
    status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
    if not store.decide_approval(approval_id, status.value, by):
        current = store.approval(approval_id) or row
        return Decision(False, f"{label} was already {current['status']}.")
    store.drop_unsent_notice(_notice_key(approval_id))
    logger.info("{} {} ({})", label, status.value, by)
    if approve:
        unlocks = _UNLOCKS.get(row["kind"], "what depends on it")
        return Decision(True, f"{label} approved: the next run writes {unlocks}.")
    return Decision(
        True, f"{label} rejected: the next run generates a new one and asks again."
    )


def parse_callback(data: str) -> tuple[int, bool] | None:
    """(approval id, approve?) from a button's `callback_data`, or None when
    it is not an approval button."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX:
        return None
    if not parts[1].isdigit() or parts[2] not in ("approve", "reject"):
        return None
    return int(parts[1]), parts[2] == "approve"


def pending_text(store: JobStore) -> str:
    rows = store.pending_approvals()
    if not rows:
        return "Nothing waits for your approval."
    return "Waiting for your approval:\n" + "\n".join(
        f"- {_label(row)}" for row in rows
    )
