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

Generated Meta images (`IMAGE`, subject `"{platform} {week}/day_N/{file}"`)
are held the same way when the vision reviewer doubted them or failed them
on every attempt (`IMAGE_REVIEW_ENABLED`): the request is sent with the
image itself, and the image's day is not published until it is approved. A
rejected image is generated again and asked about again; its photo leaves
the chat as soon as it is rejected, or once its day is published.

Every other generated image (a Meta one the reviewer passed, any Fanvue
one), week of chapter days and plan is open to a veto while `VETO_ENABLED`:
it is sent the same way but goes ahead on its own, and a human can still
veto it until its week's deadline (`veto_deadline`). A veto is handled like
a rejection: what it is about is generated again, and the new one holds
what depends on it until approved. A veto holds nothing, so it is not among
the requests that wait (`JobStore.pending_approvals`), and once Fanvue has
a week, which it gets whole, the vetoes of its images, its plan and the
days it was planned from are closed.
"""

from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from pathlib import Path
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
IMAGE = "image"
_LABELS = {
    ARC: "arc",
    CHAPTER_BRIEF: "chapter brief",
    WEEK_BRIEF: "week brief",
    CHAPTER_WEEK: "chapter days",
    PLAN: "plan",
    IMAGE: "image",
}
# What an approval lets the next run write.
_UNLOCKS = {
    ARC: "its chapters and plans",
    CHAPTER_BRIEF: "its week briefs, days and plans",
    WEEK_BRIEF: "its days and plans",
    CHAPTER_WEEK: "its plans and the next week's days",
    PLAN: "its images (its posts then go out on schedule)",
    IMAGE: "nothing more: its day's post goes out on schedule",
}
# What the next run does after a veto.
_REPLACES = {
    CHAPTER_WEEK: "writes new days",
    PLAN: "plans it again",
    IMAGE: "generates a new one",
}
# Kinds held only when the AI reviewer flagged them, whatever
# `STORY_APPROVAL_REQUIRED` says.
_REVIEWED_KINDS = frozenset({CHAPTER_WEEK, PLAN, IMAGE})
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
    IMAGE: (
        "Approve it to publish its day as planned, or reject it to get a new image."
    ),
}
_VETO_HINTS = {
    CHAPTER_WEEK: (
        "Veto them to get new days (their week's plans then wait for your "
        "approval), or tap OK to keep them."
    ),
    PLAN: (
        "Veto it to get a new plan (its images then wait for your approval), "
        "or tap OK to keep it."
    ),
    IMAGE: (
        "Veto it to get a new image (its day then waits for your approval), "
        "or tap OK to keep it."
    ),
}
# An image request is a photo caption, which Telegram cuts at 1024.
_CAPTION_CHARS = 1024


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


def _is_veto(row: dict[str, Any]) -> bool:
    """An unanswered request that goes ahead on its own (`request_image_veto`)."""
    return (
        row["status"] == ApprovalStatus.PENDING.value and row["veto_until"] is not None
    )


def _holds(row: dict[str, Any]) -> bool:
    """Whether the latest request of a slot holds what it is about: it waits
    for an answer, or was rejected and nothing new was asked yet."""
    return row["status"] == ApprovalStatus.REJECTED.value or (
        row["status"] == ApprovalStatus.PENDING.value and not _is_veto(row)
    )


def _status(store: JobStore, kind: str, profile: str, subject: str) -> str | None:
    """The latest answer of a slot; None when nobody was asked, the request
    was replaced, or it is a veto nobody used."""
    row = store.latest_approval(kind, profile, subject)
    if row is None or row["status"] == ApprovalStatus.REPLACED.value or _is_veto(row):
        return None
    return row["status"]


def withdraw(store: JobStore, kind: str, profile: str, subject: str) -> None:
    """Stops asking about a slot whose content was discarded: a request
    still waiting or rejected counts as never made, and its notice is not
    sent if it was not yet."""
    approval_id = store.withdraw_approval(kind, profile, subject)
    if approval_id is not None:
        store.drop_unsent_notice(_notice_key(approval_id))
        store.delete_sent_photo(_notice_key(approval_id))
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


def _fit(body: list[str], kind: str, hint: str | None = None) -> str:
    """`body` and the answer hint (by default, `kind`'s), with the body cut
    so the whole message fits in one Telegram message."""
    hint = hint or _HINTS.get(kind) or _ANSWER_HINT.format(unlocks=_UNLOCKS[kind])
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
        + _day_lines(days),
        CHAPTER_WEEK,
    )


def _day_lines(days: list[ChapterDay]) -> list[str]:
    return [f"{day.date}: {_clip(day.situation, _WEEK_CHARS)}" for day in days]


def chapter_week_veto_text(
    profile: str,
    week: str,
    days: list[ChapterDay],
    deadline: datetime,
    approval_id: int,
) -> str:
    return _fit(
        [
            f"Chapter days for {profile}, week {week} (#{approval_id}), go ahead "
            f"on their own unless you veto them before {_local(deadline)}:",
            "",
        ]
        + _day_lines(days),
        CHAPTER_WEEK,
        _VETO_HINTS[CHAPTER_WEEK],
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
    return _fit(lines + _post_lines(plan), PLAN)


def _post_lines(plan: WeekPlan) -> list[str]:
    return [
        f"Day {day.day}: {_clip(post.title, _FIELD_CHARS)}: "
        f"{_clip(post.caption, _WEEK_CHARS)}"
        for day in plan.days
        for post in day.posts
    ]


def plan_veto_text(
    profile: str,
    platform: Platform,
    plan: WeekPlan,
    deadline: datetime,
    approval_id: int,
) -> str:
    return _fit(
        [
            f"The {platform.value} plan for {profile}, week {plan.week} "
            f"(#{approval_id}), goes ahead on its own unless you veto it before "
            f"{_local(deadline)}:",
            "",
        ]
        + _post_lines(plan),
        PLAN,
        _VETO_HINTS[PLAN],
    )


def _week_subjects(platform: Platform, week: str) -> str:
    """What the slots of a week's images start with."""
    return f"{platform.value} {week}/"


def image_subject(platform: Platform, week: str, image: Path) -> str:
    """The slot of one generated image: its path under the week folder."""
    return f"{_week_subjects(platform, week)}{image.parent.name}/{image.name}"


def week_deadline(week: str, margin: timedelta) -> datetime:
    """Monday 00:00 local time of `week` (an ISO Monday), minus `margin`."""
    return datetime.combine(date.fromisoformat(week), time.min).astimezone() - margin


def veto_deadline(week: str) -> datetime:
    """Until when the images of `week` can be vetoed: early enough to
    generate a vetoed one again before the week starts
    (`VETO_DEADLINE_MARGIN_HOURS`)."""
    return week_deadline(week, timedelta(hours=settings.veto_deadline_margin_hours))


def veto_window(week: str) -> datetime | None:
    """The deadline of a veto asked now about `week`, or None when none is
    asked: the veto is off, there is no Telegram chat to send it to (nobody
    would see it, and a Fanvue week would wait for it for nothing), or its
    deadline has already passed."""
    telegram = settings.telegram_bot_token and settings.telegram_chat_id
    if not settings.veto_enabled or not telegram:
        return None
    deadline = veto_deadline(week)
    return deadline if deadline > datetime.now(timezone.utc) else None


def _local(moment: datetime) -> str:
    return moment.astimezone().strftime("%a %d %b %H:%M")


def _image_caption(head: str, description: str, tail: str) -> str:
    head += "\nDescription: "
    tail = f"\n\n{tail}"
    room = max(_CAPTION_CHARS - len(head) - len(tail), 1)
    return head + _clip(description, room) + tail


def image_veto_text(
    profile: str,
    platform: Platform,
    week: str,
    image: Path,
    description: str,
    deadline: datetime,
    approval_id: int,
) -> str:
    return _image_caption(
        f"An image of the {platform.value} plan for {profile}, week {week}, "
        f"{image.parent.name} (#{approval_id}). It goes ahead on its own "
        f"unless you veto it before {_local(deadline)}.",
        description,
        _VETO_HINTS[IMAGE],
    )


def image_approval_text(
    profile: str,
    platform: Platform,
    week: str,
    image: Path,
    description: str,
    reason: str,
    approval_id: int,
) -> str:
    return _image_caption(
        "\n".join(
            _reviewed_intro(
                f"An image of the {platform.value} plan for {profile}, week {week}, "
                f"{image.parent.name},",
                approval_id,
                reason,
            )
        ),
        description,
        _HINTS[IMAGE],
    )


def _buttons(
    approval_id: int, labels: tuple[str, str] = ("Approve", "Reject")
) -> dict[str, Any]:
    # `callback_data` takes at most 64 bytes: only the short DB id travels.
    return {
        "inline_keyboard": [
            [
                {
                    "text": labels[0],
                    "callback_data": f"{CALLBACK_PREFIX}:{approval_id}:approve",
                },
                {
                    "text": labels[1],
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
    photo: Path | None = None,
    before_notice: Callable[[], object] | None = None,
    veto_until: datetime | None = None,
) -> int:
    """Holds one slot until it is answered and asks for the answer on
    Telegram (a notice with Approve/Reject buttons, which never expires
    unsent; with `photo`, sent as that image). With `veto_until` it holds
    nothing and asks for a veto instead (OK/Veto buttons). A request still
    waiting for the same slot is replaced: its notice is not sent if it was
    not yet, and its photo leaves the chat if it was."""
    latest = store.latest_approval(kind, profile, subject)
    approval_id = store.add_approval(
        kind,
        profile,
        subject,
        veto_until=veto_until.astimezone(timezone.utc).isoformat()
        if veto_until is not None
        else None,
    )
    if latest is not None and latest["status"] == ApprovalStatus.PENDING.value:
        store.drop_unsent_notice(_notice_key(latest["id"]))
        store.delete_sent_photo(_notice_key(latest["id"]))
    if before_notice is not None:
        before_notice()
    store.add_notice(
        text_for(approval_id),
        dedup_key=_notice_key(approval_id),
        reply_markup=_buttons(approval_id, ("OK", "Veto"))
        if veto_until is not None
        else _buttons(approval_id),
        photo=photo,
    )
    if veto_until is not None:
        logger.info(
            "{} {} {} goes ahead unless vetoed before {} (#{}: `jobs reject {}`)",
            _LABELS.get(kind, kind).capitalize(),
            profile,
            subject,
            _local(veto_until),
            approval_id,
            approval_id,
        )
        return approval_id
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


def request_chapter_week_veto(
    store: JobStore,
    profile: str,
    week: str,
    days: list[ChapterDay],
    deadline: datetime,
) -> int:
    """Sends a week of chapter days nobody has to approve, which go ahead on
    their own unless a human vetoes them before `deadline`."""
    return _request(
        store,
        CHAPTER_WEEK,
        profile,
        week,
        lambda approval_id: chapter_week_veto_text(
            profile, week, days, deadline, approval_id
        ),
        veto_until=deadline,
    )


def request_plan_veto(
    store: JobStore,
    profile: str,
    platform: Platform,
    plan: WeekPlan,
    deadline: datetime,
) -> int:
    """Sends a plan nobody has to approve, which goes ahead on its own
    unless a human vetoes it before `deadline`."""
    return _request(
        store,
        PLAN,
        profile,
        plan_subject(platform, plan.week),
        lambda approval_id: plan_veto_text(
            profile, platform, plan, deadline, approval_id
        ),
        veto_until=deadline,
    )


def request_image_approval(
    store: JobStore,
    profile: str,
    platform: Platform,
    week: str,
    image: Path,
    description: str,
    reason: str,
    before_notice: Callable[[], object] | None = None,
) -> int:
    """`before_notice` runs once the request holds the image's day and
    before its photo is queued: the image is moved into place there, so it
    never sits where it would be published without its hold, and the photo
    is never queued before its file exists."""
    return _request(
        store,
        IMAGE,
        profile,
        image_subject(platform, week, image),
        lambda approval_id: image_approval_text(
            profile, platform, week, image, description, reason, approval_id
        ),
        photo=image,
        before_notice=before_notice,
    )


def request_image_veto(
    store: JobStore,
    profile: str,
    platform: Platform,
    week: str,
    image: Path,
    description: str,
    deadline: datetime,
    before_notice: Callable[[], object] | None = None,
) -> int:
    """Sends a generated image that goes ahead on its own unless a human
    vetoes it before `deadline`; `before_notice` as in
    `request_image_approval`."""
    return _request(
        store,
        IMAGE,
        profile,
        image_subject(platform, week, image),
        lambda approval_id: image_veto_text(
            profile, platform, week, image, description, deadline, approval_id
        ),
        photo=image,
        before_notice=before_notice,
        veto_until=deadline,
    )


def close_week_vetoes(
    store: JobStore, profile: str, platform: Platform, week: str
) -> list[dict[str, Any]]:
    """Closes the open vetoes of a week of `platform` (`open_week_vetoes`)
    before the week goes where a veto can no longer change it; returns them
    as they were, for `reopen_vetoes`."""
    closed = open_week_vetoes(store, profile, platform, week)
    for row in closed:
        store.close_veto(row["id"])
        logger.info("Veto #{} closed: its week is being scheduled", row["id"])
    return closed


def reopen_vetoes(
    store: JobStore, closed: Iterable[dict[str, Any]], published_days: Collection[str]
) -> None:
    """Gives back their deadline to the vetoes `close_week_vetoes` closed
    that the platform did not get after all (its upload failed): an image's
    while its day was not published, the plan's and the days' while none
    of the week was."""
    for row in closed:
        day = row["subject"].split("/")[-2] if row["kind"] == IMAGE else None
        if (day is None and not published_days) or (
            day is not None and day not in published_days
        ):
            store.reopen_veto(row["id"], row["veto_until"])
            logger.info(
                "Veto #{} ({}) reopened: the upload failed before it went out",
                row["id"],
                _LABELS.get(row["kind"], row["kind"]),
            )


def open_week_vetoes(
    store: JobStore, profile: str, platform: Platform, week: str
) -> list[dict[str, Any]]:
    """The vetoes still open about a week of `platform`: its images, its
    plan, and the chapter days it was planned from."""
    prefix = _week_subjects(platform, week)

    def about_week(row: dict[str, Any]) -> bool:
        if row["kind"] == IMAGE:
            return bool(row["subject"].startswith(prefix))
        if row["kind"] == PLAN:
            return bool(row["subject"] == plan_subject(platform, week))
        return bool(row["kind"] == CHAPTER_WEEK and row["subject"] == week)

    return [
        row
        for row in store.open_vetoes()
        if row["profile"] == profile and about_week(row)
    ]


def _image_requests(
    store: JobStore, profile: str, platform: Platform, week_folder: Path
) -> dict[Path, dict[str, Any]]:
    """The latest request about each image of a week, by the image's path."""
    prefix = _week_subjects(platform, week_folder.name)
    return {
        week_folder / row["subject"][len(prefix) :]: row
        for row in store.latest_approvals(IMAGE, profile, prefix)
    }


_OUTSTANDING = (ApprovalStatus.PENDING.value, ApprovalStatus.REJECTED.value)


def held_image_days(
    store: JobStore, profile: str, platform: Platform, week_folder: Path
) -> set[str]:
    """The day folders of a week that must not be published yet: an image
    of it waits for an answer, or was rejected and its replacement was not
    asked about yet (the fan-out removes a rejected file before the new one
    exists). A re-plan that drops an image withdraws its request
    (`withdraw_dropped_images`), which releases its day."""
    return {
        image.parent.name
        for image, row in _image_requests(store, profile, platform, week_folder).items()
        if _holds(row)
    }


def rejected_images(
    store: JobStore, profile: str, platform: Platform, week_folder: Path
) -> list[Path]:
    """The images of a week a human rejected whose replacement was not
    asked about yet, whether the fan-out (`tasks._fan_out_images`) already
    removed their file or not: it generates each again."""
    return sorted(
        image
        for image, row in _image_requests(store, profile, platform, week_folder).items()
        if row["status"] == ApprovalStatus.REJECTED.value
    )


def withdraw_dropped_images(
    store: JobStore,
    profile: str,
    platform: Platform,
    week_folder: Path,
    planned: Collection[Path],
) -> list[Path]:
    """Withdraws the requests about the images of a week its new plan no
    longer has, so they hold nothing; returns those images."""
    dropped = []
    for image, row in _image_requests(store, profile, platform, week_folder).items():
        if image not in planned and row["status"] in _OUTSTANDING:
            withdraw(store, IMAGE, profile, row["subject"])
            dropped.append(image)
    return dropped


def release_published_photos(
    store: JobStore,
    profile: str,
    platform: Platform,
    week_folder: Path,
    days: Iterable[str],
) -> None:
    """Moves to now the deletion of the photos sent about the images of
    `days` once they are published: Telegram is not where images are kept."""
    published = set(days)
    for image, row in _image_requests(store, profile, platform, week_folder).items():
        if image.parent.name in published:
            store.delete_sent_photo(_notice_key(int(row["id"])))


def send_again_if_waiting(store: JobStore, notice: dict[str, Any]) -> None:
    """Queues again a photo request (`JobStore.notices_to_delete`) whose
    approval still waits: Telegram lets a bot delete a message only for 48
    hours, so the old one goes and a new one keeps the buttons in the
    chat."""
    key = notice.get("dedup_key") or ""
    prefix = f"{CALLBACK_PREFIX}:"
    if not key.startswith(prefix) or not key[len(prefix) :].isdigit():
        return
    row = store.approval(int(key[len(prefix) :]))
    # A veto holds nothing, so it need not stay in the chat: `jobs reject`
    # still takes it until its deadline.
    if row is None or row["status"] != ApprovalStatus.PENDING.value or _is_veto(row):
        return
    store.release_notice_key_if_taken(key)
    store.add_notice(
        notice["text"],
        dedup_key=key,
        reply_markup=notice["reply_markup"],
        photo=notice["photo"],
    )
    logger.info("Sending approval #{} again before Telegram keeps it", row["id"])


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
    veto = _is_veto(row)
    status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
    if not store.decide_approval(approval_id, status.value, by):
        current = store.approval(approval_id) or row
        if _is_veto(current):
            return Decision(
                False,
                f"{label} can no longer be vetoed: it went ahead at "
                f"{_local(datetime.fromisoformat(current['veto_until']))}.",
            )
        return Decision(False, f"{label} was already {current['status']}.")
    store.drop_unsent_notice(_notice_key(approval_id))
    if not approve:
        # A rejected image is regenerated: its photo has nothing left to show.
        store.delete_sent_photo(_notice_key(approval_id))
    logger.info("{} {} ({})", label, status.value, by)
    if veto and approve:
        return Decision(True, f"{label} kept: it goes ahead as planned.")
    if veto:
        return Decision(
            True,
            f"{label} vetoed: the next run {_REPLACES[row['kind']]} and asks for "
            "your approval.",
        )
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


def anything_pending(store: JobStore) -> bool:
    """Whether `pending_text` has something to list."""
    return bool(store.pending_approvals() or store.open_vetoes())


def pending_text(store: JobStore) -> str:
    rows = store.pending_approvals()
    vetoes = store.open_vetoes()
    if not rows and not vetoes:
        return "Nothing waits for your approval."
    parts = []
    if rows:
        parts.append(
            "Waiting for your approval:\n"
            + "\n".join(f"- {_label(row)}" for row in rows)
        )
    if vetoes:
        parts.append(
            "Going ahead unless you veto them:\n"
            + "\n".join(
                f"- {_label(row)} (until "
                f"{_local(datetime.fromisoformat(row['veto_until']))})"
                for row in vetoes
            )
        )
    return "\n\n".join(parts)
