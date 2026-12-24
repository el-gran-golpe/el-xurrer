"""
Human approval of what the pipeline generates (today: arcs). The state lives
in the jobs DB; Telegram and the CLI only call these commands.
"""

from datetime import timedelta

import pytest
from conftest import make_chapter_brief, make_week_brief

from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.story import Arc
from ai_content_pipeline.jobs import approvals
from ai_content_pipeline.jobs.store import JobStore

WEEK = "2027-01-04"


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.setattr(settings, "story_approval_required", True)


def _store() -> JobStore:
    return JobStore(":memory:")


def _arc() -> Arc:
    return Arc(
        start_week=WEEK,
        weeks=12,
        title="Winter in Kyoto",
        premise="She moves to Kyoto",
        goal="Find a studio",
        conflict="Money runs out",
        starting_point="Arrival",
        ending_point="First exhibition",
        summary="A season of starting over",
    )


def test_an_arc_the_pipeline_did_not_generate_counts_as_approved():
    """Arcs written by hand, by `arc plan` or before the gate existed have
    no approval request, and nobody is asked about them."""
    assert approvals.is_approved(_store(), approvals.ARC, "haru", WEEK)


def test_a_request_whose_save_fails_is_taken_back_as_a_rejection():
    """`undone_unless_saved` wraps a save whose `before_save` asked first: if
    the save raises, its requests are rejected by `pipeline` (a withdrawn
    one would read as "nobody asked", i.e. approved) and their notices are
    not sent, so the slot is generated again and asked about again."""
    store = _store()

    with pytest.raises(OSError):
        with approvals.undone_unless_saved(store) as requests:
            requests.append(approvals.request_arc_approval(store, "haru", _arc()))
            raise OSError("No space left on device")

    latest = store.latest_approval(approvals.ARC, "haru", WEEK)
    assert latest is not None and latest["id"] == requests[0]
    assert (latest["status"], latest["decided_by"]) == ("rejected", "pipeline")
    assert approvals.is_rejected(store, approvals.ARC, "haru", WEEK)
    assert store.pending_approvals() == []
    assert store.unsent_notices() == []


def test_a_request_whose_save_succeeds_keeps_waiting():
    store = _store()

    with approvals.undone_unless_saved(store) as requests:
        requests.append(approvals.request_arc_approval(store, "haru", _arc()))

    assert [row["id"] for row in store.pending_approvals()] == requests
    assert len(store.unsent_notices()) == 1


def test_requesting_an_arc_approval_holds_it_and_asks_on_telegram():
    store = _store()

    approval_id = approvals.request_arc_approval(store, "haru", _arc())

    assert not approvals.is_approved(store, approvals.ARC, "haru", WEEK)
    (notice,) = store.unsent_notices()
    assert "haru" in notice["text"] and WEEK in notice["text"]
    assert "Winter in Kyoto" in notice["text"] and "Money runs out" in notice["text"]
    buttons = notice["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [
        f"approval:{approval_id}:approve",
        f"approval:{approval_id}:reject",
    ]


def test_an_approved_arc_goes_through_and_a_later_answer_changes_nothing():
    store = _store()
    approval_id = approvals.request_arc_approval(store, "haru", _arc())

    first = approvals.decide(store, approval_id, approve=True, by="telegram")
    second = approvals.decide(store, approval_id, approve=False, by="cli")

    assert first.changed and "approved" in first.message
    assert not second.changed and "already approved" in second.message
    assert approvals.is_approved(store, approvals.ARC, "haru", WEEK)
    assert approvals.is_rejected(store, approvals.ARC, "haru", WEEK) is False


def test_a_rejected_arc_is_held_and_marked_for_regeneration():
    store = _store()
    approval_id = approvals.request_arc_approval(store, "haru", _arc())

    result = approvals.decide(store, approval_id, approve=False, by="telegram")

    assert result.changed and "rejected" in result.message
    assert not approvals.is_approved(store, approvals.ARC, "haru", WEEK)
    assert approvals.is_rejected(store, approvals.ARC, "haru", WEEK)


def test_a_new_request_for_the_same_arc_replaces_a_rejected_one():
    store = _store()
    first = approvals.request_arc_approval(store, "haru", _arc())
    approvals.decide(store, first, approve=False, by="telegram")

    approvals.request_arc_approval(store, "haru", _arc())

    assert not approvals.is_rejected(store, approvals.ARC, "haru", WEEK)
    assert not approvals.is_approved(store, approvals.ARC, "haru", WEEK)


def test_an_unknown_approval_id_is_reported():
    result = approvals.decide(_store(), 999, approve=True, by="cli")

    assert not result.changed and "999" in result.message


def test_with_the_gate_off_a_held_arc_counts_as_approved(monkeypatch):
    store = _store()
    approvals.request_arc_approval(store, "haru", _arc())
    monkeypatch.setattr(settings, "story_approval_required", False)

    assert approvals.is_approved(store, approvals.ARC, "haru", WEEK)


def test_pending_text_lists_what_waits_for_an_answer():
    store = _store()
    approval_id = approvals.request_arc_approval(store, "haru", _arc())

    assert approvals.pending_text(store) == (
        f"Waiting for your approval:\n- #{approval_id} arc haru {WEEK}"
    )
    approvals.decide(store, approval_id, approve=True, by="cli")
    assert approvals.pending_text(store) == "Nothing waits for your approval."


def test_an_approval_request_never_expires_unsent():
    """It is not stale news: the arc stays held until someone answers."""
    store = _store()
    approvals.request_arc_approval(store, "haru", _arc())
    store.add_notice("old news", created_at="2000-01-01T00:00:00+00:00")
    store._conn.execute("UPDATE notices SET created_at = '2000-01-01T00:00:00+00:00'")

    store.expire_notices(older_than=timedelta(days=1))

    assert [n["text"][:5] for n in store.unsent_notices()] == ["Arc f"]


def test_a_new_request_replaces_one_still_waiting_for_the_same_arc():
    """The arc file was deleted on Drive and generated again: only the new
    request waits, and the old buttons say it was replaced."""
    store = _store()
    old = approvals.request_arc_approval(store, "haru", _arc())

    new = approvals.request_arc_approval(store, "haru", _arc())

    assert [row["id"] for row in store.pending_approvals()] == [new]
    result = approvals.decide(store, old, approve=True, by="telegram")
    assert not result.changed and "already replaced" in result.message
    assert not approvals.is_approved(store, approvals.ARC, "haru", WEEK)


def test_answering_or_replacing_a_request_drops_its_unsent_notice():
    """A request answered with `jobs approve`, or replaced, before the bot
    could send it is not sent late with live buttons."""
    store = _store()
    answered = approvals.request_arc_approval(store, "haru", _arc())
    approvals.decide(store, answered, approve=True, by="cli")
    replaced = approvals.request_arc_approval(store, "mia", _arc())
    waiting = approvals.request_arc_approval(store, "mia", _arc())

    buttons = [
        n["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        for n in store.unsent_notices()
    ]
    assert buttons == [f"approval:{waiting}:approve"]
    assert replaced != waiting


def test_a_chapter_brief_is_asked_and_answered_like_an_arc():
    store = _store()
    brief = make_chapter_brief(WEEK, weeks=2)

    approval_id = approvals.request_chapter_brief_approval(store, "haru", brief)

    assert not approvals.is_approved(store, approvals.CHAPTER_BRIEF, "haru", WEEK)
    assert approvals.is_approved(store, approvals.ARC, "haru", WEEK)
    (notice,) = store.unsent_notices()
    assert notice["text"].startswith(f"Chapter brief for haru from {WEEK}")
    assert "Week 2: week 1 summary" in notice["text"]
    result = approvals.decide(store, approval_id, approve=True, by="cli")
    assert result.message == (
        f"#{approval_id} chapter brief haru {WEEK} approved: the next run "
        "writes its week briefs, days and plans."
    )
    assert approvals.is_approved(store, approvals.CHAPTER_BRIEF, "haru", WEEK)


def test_a_week_brief_is_asked_and_answered_like_an_arc():
    store = _store()
    brief = make_week_brief(WEEK, chapter_start_week=WEEK)

    approval_id = approvals.request_week_brief_approval(store, "haru", brief)

    assert not approvals.is_approved(store, approvals.WEEK_BRIEF, "haru", WEEK)
    assert approvals.is_approved(store, approvals.CHAPTER_BRIEF, "haru", WEEK)
    (notice,) = store.unsent_notices()
    assert notice["text"].startswith(
        f"Week brief for haru, week {WEEK} (chapter from {WEEK})"
    )
    assert "Part of the chapter: part of the chapter" in notice["text"]
    assert notice["text"].endswith(
        approvals._ANSWER_HINT.format(unlocks="its days and plans")
    )
    result = approvals.decide(store, approval_id, approve=True, by="cli")
    assert result.message == (
        f"#{approval_id} week brief haru {WEEK} approved: the next run "
        "writes its days and plans."
    )
    assert approvals.is_approved(store, approvals.WEEK_BRIEF, "haru", WEEK)


def test_a_long_chapter_brief_request_fits_one_telegram_message():
    """Every field is clipped, but a long chapter adds a line per week: the
    request is still cut to one message, keeping how to answer it."""
    long = "x" * 2000
    brief = make_chapter_brief(WEEK, weeks=12).model_copy(
        update={
            field: long
            for field in (
                "title",
                "goal",
                "conflict",
                "starting_point",
                "ending_point",
                "arc_part",
                "summary",
            )
        }
        | {"week_summaries": [long] * 12}
    )

    text = approvals.chapter_brief_approval_text("haru", brief, 7)

    assert len(text) <= 4096
    assert "(cut, read it on Drive)" in text
    assert text.endswith("edit it on Drive, then approve it.")
