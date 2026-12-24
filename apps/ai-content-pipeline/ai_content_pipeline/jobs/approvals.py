"""
Human approval of what the pipeline generates. Today only arcs: an arc the
story step generates is held, with its chapters and plans, until someone
approves it on Telegram or with `jobs approve`; a rejected arc is generated
again and asked again. These are the reconciler's commands: Telegram and the
CLI only call them, so another front end would just be one more caller.

The state lives in the `approvals` table of the jobs DB, tied to the arc's
slot (profile and start week), not to its text: a hand edit on Drive never
needs a new approval, and approving a held arc approves whatever its file
says by then. An arc nobody was asked about (written by hand, by `arc plan`,
or before the gate existed) counts as approved. `STORY_APPROVAL_REQUIRED=false`
turns the gate off: nothing is asked and nothing is held.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any

from loguru import logger

from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.story import Arc
from ai_content_pipeline.jobs.store import JobStore

ARC = "arc"
CALLBACK_PREFIX = "approval"
# Telegram rejects messages over 4096 characters; the fields of an arc are
# clipped so the whole request always fits.
_FIELD_CHARS = 400
_SUMMARY_CHARS = 1200


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    # A newer request for the same slot superseded it before an answer.
    REPLACED = "replaced"


@dataclass(frozen=True)
class Decision:
    """What an answer did: `changed` is False when the approval was already
    answered or does not exist; `message` is what to tell whoever answered."""

    changed: bool
    message: str


def _arc_status(store: JobStore, profile: str, start_week: str) -> str | None:
    row = store.latest_approval(ARC, profile, start_week)
    return None if row is None else row["status"]


def arc_approved(store: JobStore, profile: str, start_week: str) -> bool:
    if not settings.story_approval_required:
        return True
    return _arc_status(store, profile, start_week) in (
        None,
        ApprovalStatus.APPROVED.value,
    )


def arc_rejected(store: JobStore, profile: str, start_week: str) -> bool:
    """True when the latest answer about this arc was a rejection: the story
    step then generates a new one in its place and asks again."""
    return (
        settings.story_approval_required
        and _arc_status(store, profile, start_week) == ApprovalStatus.REJECTED.value
    )


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def arc_approval_text(profile: str, arc: Arc, approval_id: int) -> str:
    return "\n".join(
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
            "",
            "Approve it to write its chapters and plans, or reject it to get a "
            "new one. To change it yourself, edit it on Drive, then approve it.",
        ]
    )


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


def request_arc_approval(store: JobStore, profile: str, arc: Arc) -> int:
    """Holds `arc` until it is answered and asks for the answer on Telegram
    (a notice with Approve/Reject buttons, which never expires unsent). A
    request still waiting for the same arc is replaced, and its notice is
    not sent if it was not yet."""
    replaced = [
        row["id"]
        for row in store.pending_approvals()
        if (row["kind"], row["profile"], row["subject"])
        == (ARC, profile, arc.start_week)
    ]
    approval_id = store.add_approval(ARC, profile, arc.start_week)
    for old_id in replaced:
        store.drop_unsent_notice(_notice_key(old_id))
    store.add_notice(
        arc_approval_text(profile, arc, approval_id),
        dedup_key=_notice_key(approval_id),
        reply_markup=_buttons(approval_id),
    )
    logger.warning(
        "Arc {} {} waits for approval #{}: answer it on Telegram or with "
        "`jobs approve {}` / `jobs reject {}`",
        profile,
        arc.start_week,
        approval_id,
        approval_id,
        approval_id,
    )
    return approval_id


def undo(store: JobStore, approval_id: int, reason: str) -> None:
    """Takes back a request whose content was never saved: records it as
    rejected by `pipeline`, so the slot is generated again and the new
    version asked about, and drops its notice if it was not sent yet.
    Withdrawing it instead (`replaced`) would read as "nobody asked", which
    approves whatever the slot already holds, e.g. the arc a human rejected."""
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


def decide(store: JobStore, approval_id: int, approve: bool, by: str) -> Decision:
    """Approves or rejects a pending approval. Answering one that was
    already answered changes nothing and says so."""
    row = store.approval(approval_id)
    if row is None:
        return Decision(False, f"Approval #{approval_id} does not exist.")
    label = f"#{approval_id} {row['kind']} {row['profile']} {row['subject']}"
    status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
    if not store.decide_approval(approval_id, status.value, by):
        current = store.approval(approval_id) or row
        return Decision(False, f"{label} was already {current['status']}.")
    store.drop_unsent_notice(_notice_key(approval_id))
    logger.info("{} {} ({})", label, status.value, by)
    if approve:
        return Decision(
            True, f"{label} approved: the next run writes its chapters and plans."
        )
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
        f"- #{row['id']} {row['kind']} {row['profile']} {row['subject']}"
        for row in rows
    )
