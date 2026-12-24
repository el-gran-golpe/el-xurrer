"""
Human approval of what the pipeline generates (today: arcs). The state lives
in the jobs DB; Telegram and the CLI only call these commands.
"""

from datetime import datetime, timedelta, timezone

import pytest
from conftest import make_chapter, make_chapter_brief, make_week_brief

from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.plans import WeekPlan
from ai_content_pipeline.domain.story import Arc
from ai_content_pipeline.domain.types import Platform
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


# ---------------- days and plans the AI reviewer flagged ----------------


def _plan() -> WeekPlan:
    return WeekPlan.from_planning_dict(
        {
            WEEK: [
                {
                    "day": 1,
                    "posts": [{"title": "Morning run", "caption": "First light."}],
                },
                {"day": 2, "posts": [{"title": "Cafe", "caption": "Notes."}]},
            ]
        }
    )


def test_a_flagged_plan_is_held_with_the_reviewers_reason():
    store = _store()

    approval_id = approvals.request_plan_approval(
        store, "haru", Platform.META, _plan(), "Day 2 may be off-story."
    )

    subject = approvals.plan_subject(Platform.META, WEEK)
    assert subject == f"meta {WEEK}"
    assert not approvals.is_approved(store, approvals.PLAN, "haru", subject)
    (notice,) = store.unsent_notices()
    assert notice["text"] == (
        f"The meta plan for haru, week {WEEK}, waits for your approval "
        f"(#{approval_id}). The AI reviewer did not pass it:\n"
        "Day 2 may be off-story.\n\n"
        "Day 1: Morning run: First light.\n"
        "Day 2: Cafe: Notes.\n\n"
        "Approve it to generate its images (its posts then go out on schedule), "
        "or reject it to get a new plan."
    )
    decision = approvals.decide(store, approval_id, approve=True, by="cli")
    assert decision.message == (
        f"#{approval_id} plan haru meta {WEEK} approved: the next run writes its "
        "images (its posts then go out on schedule)."
    )


def test_flagged_chapter_days_are_held_with_the_reviewers_reason():
    store = _store()
    days = make_chapter(WEEK, weeks=1).days

    approval_id = approvals.request_chapter_week_approval(
        store, "haru", WEEK, days, "Day 3 skips the conflict."
    )

    assert not approvals.is_approved(store, approvals.CHAPTER_WEEK, "haru", WEEK)
    (notice,) = store.unsent_notices()
    assert notice["text"].startswith(
        f"Chapter days for haru, week {WEEK}, waits for your approval "
        f"(#{approval_id}). The AI reviewer did not pass it:\n"
        "Day 3 skips the conflict.\n\n"
        f"{days[0].date}: {days[0].situation}\n"
    )
    assert notice["text"].endswith(
        "Approve them to write their week's plans and the next week's days, or "
        "reject them to get new days. To change them yourself, edit the chapter "
        "on Drive, then approve them."
    )
    assert "chapter days haru" in approvals.pending_text(store)


@pytest.mark.parametrize("kind", [approvals.PLAN, approvals.CHAPTER_WEEK])
def test_flagged_days_and_plans_stay_held_with_the_story_gate_off(monkeypatch, kind):
    store = _store()
    if kind == approvals.PLAN:
        subject = approvals.plan_subject(Platform.META, WEEK)
        approval_id = approvals.request_plan_approval(
            store, "haru", Platform.META, _plan(), "Unsafe for work."
        )
    else:
        subject = WEEK
        approval_id = approvals.request_chapter_week_approval(
            store, "haru", WEEK, make_chapter(WEEK, weeks=1).days, "Flat."
        )
    monkeypatch.setattr(settings, "story_approval_required", False)

    assert not approvals.is_approved(store, kind, "haru", subject)
    approvals.decide(store, approval_id, approve=False, by="cli")
    assert approvals.is_rejected(store, kind, "haru", subject)


def test_a_withdrawn_request_counts_as_nobody_asked_and_is_not_sent():
    store = _store()
    days = make_chapter(WEEK, weeks=1).days
    approval_id = approvals.request_chapter_week_approval(
        store, "haru", WEEK, days, "Flat."
    )

    approvals.withdraw(store, approvals.CHAPTER_WEEK, "haru", WEEK)

    assert approvals.is_approved(store, approvals.CHAPTER_WEEK, "haru", WEEK)
    assert not approvals.is_rejected(store, approvals.CHAPTER_WEEK, "haru", WEEK)
    assert store.pending_approvals() == []
    assert store.unsent_notices() == []
    assert not approvals.decide(store, approval_id, approve=False, by="cli").changed


def test_withdrawing_a_rejected_request_stops_the_rewrite_it_asked_for():
    store = _store()
    approval_id = approvals.request_chapter_week_approval(
        store, "haru", WEEK, make_chapter(WEEK, weeks=1).days, "Flat."
    )
    approvals.decide(store, approval_id, approve=False, by="cli")

    approvals.withdraw(store, approvals.CHAPTER_WEEK, "haru", WEEK)

    assert not approvals.is_rejected(store, approvals.CHAPTER_WEEK, "haru", WEEK)
    assert approvals.is_approved(store, approvals.CHAPTER_WEEK, "haru", WEEK)


def test_withdrawing_leaves_an_approved_request_approved():
    store = _store()
    approval_id = approvals.request_chapter_week_approval(
        store, "haru", WEEK, make_chapter(WEEK, weeks=1).days, "Flat."
    )
    approvals.decide(store, approval_id, approve=True, by="cli")

    approvals.withdraw(store, approvals.CHAPTER_WEEK, "haru", WEEK)

    assert store.approval(approval_id)["status"] == "approved"


# ---------------- images the AI reviewer flagged ----------------


def test_a_flagged_image_is_asked_about_with_its_photo_and_a_caption_that_fits(
    tmp_path,
):
    store = _store()
    image = tmp_path / WEEK / "day_3" / "run_0.jpeg"

    approval_id = approvals.request_image_approval(
        store,
        "haru",
        Platform.META,
        WEEK,
        image,
        "A woman running at dawn " * 100,
        "It may show too much skin.",
    )

    subject = approvals.image_subject(Platform.META, WEEK, image)
    assert subject == f"meta {WEEK}/day_3/run_0.jpeg"
    assert not approvals.is_approved(store, approvals.IMAGE, "haru", subject)
    (notice,) = store.unsent_notices()
    assert notice["photo"] == image
    assert len(notice["text"]) <= 1024
    assert notice["text"].startswith(
        f"An image of the meta plan for haru, week {WEEK}, day_3, waits for "
        f"your approval (#{approval_id}). The AI reviewer did not pass it:\n"
        "It may show too much skin.\n\nDescription: A woman running at dawn"
    )
    assert notice["text"].endswith(
        "Approve it to publish its day as planned, or reject it to get a new image."
    )


def test_rejecting_an_image_deletes_its_photo_and_approving_keeps_it(tmp_path):
    store = _store()
    images = [tmp_path / WEEK / "day_1" / f"p_{i}.jpeg" for i in range(2)]
    ids = [
        approvals.request_image_approval(
            store, "haru", Platform.META, WEEK, image, "A run", "Doubtful."
        )
        for image in images
    ]
    for notice, message_id in zip(store.unsent_notices(), (11, 12)):
        store.mark_notice_sent(notice["id"], message_id)

    approvals.decide(store, ids[0], approve=False, by="cli")
    approvals.decide(store, ids[1], approve=True, by="cli")

    assert [n["message_id"] for n in store.notices_to_delete()] == [11]


def test_a_new_request_for_the_same_image_deletes_the_photo_it_replaces(tmp_path):
    store = _store()
    image = tmp_path / WEEK / "day_1" / "p_0.jpeg"
    approvals.request_image_approval(
        store, "haru", Platform.META, WEEK, image, "A run", "Doubtful."
    )
    (notice,) = store.unsent_notices()
    store.mark_notice_sent(notice["id"], 11)

    approvals.request_image_approval(
        store, "haru", Platform.META, WEEK, image, "A run", "Still doubtful."
    )

    assert [n["message_id"] for n in store.notices_to_delete()] == [11]


def test_a_rejected_image_holds_its_day_until_its_replacement_is_approved(tmp_path):
    store = _store()
    week_folder = tmp_path / "2027-03-08"
    image = week_folder / "day_1" / "pic.jpeg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"jpeg")
    first = approvals.request_image_approval(
        store, "haru", Platform.META, "2027-03-08", image, "A run", "Doubtful."
    )
    approvals.decide(store, first, approve=False, by="cli")
    # The fan-out removes a rejected image before its replacement exists.
    image.unlink()

    assert approvals.held_image_days(store, "haru", Platform.META, week_folder) == {
        "day_1"
    }

    image.write_bytes(b"new jpeg")
    second = approvals.request_image_approval(
        store, "haru", Platform.META, "2027-03-08", image, "A run", "Asked again."
    )
    assert approvals.held_image_days(store, "haru", Platform.META, week_folder) == {
        "day_1"
    }
    approvals.decide(store, second, approve=True, by="cli")
    assert approvals.held_image_days(store, "haru", Platform.META, week_folder) == set()


def _vetoable_image(tmp_path, deadline=None):
    store = _store()
    week_folder = tmp_path / "2027-03-08"
    image = week_folder / "day_1" / "pic.jpeg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"jpeg")
    approval_id = approvals.request_image_veto(
        store,
        "haru",
        Platform.META,
        "2027-03-08",
        image,
        "A run on the beach",
        deadline or approvals.veto_deadline("2027-03-08"),
    )
    subject = approvals.image_subject(Platform.META, "2027-03-08", image)
    return store, week_folder, approval_id, subject


def test_an_image_open_to_a_veto_goes_ahead_and_holds_nothing(tmp_path):
    store, week_folder, _, subject = _vetoable_image(tmp_path)

    assert approvals.is_approved(store, approvals.IMAGE, "haru", subject)
    assert approvals.held_image_days(store, "haru", Platform.META, week_folder) == set()
    (notice,) = store.unsent_notices()
    assert notice["photo"] == week_folder / "day_1" / "pic.jpeg"
    (buttons,) = notice["reply_markup"]["inline_keyboard"]
    assert [button["text"] for button in buttons] == ["OK", "Veto"]
    assert "goes ahead on its own unless you veto it before" in notice["text"]
    assert len(notice["text"]) <= 1024


def test_a_veto_before_the_deadline_gets_a_new_image_and_holds_its_day(tmp_path):
    store, week_folder, approval_id, subject = _vetoable_image(tmp_path)

    decision = approvals.decide(store, approval_id, approve=False, by="telegram")

    assert decision.changed
    assert "vetoed" in decision.message
    assert approvals.is_rejected(store, approvals.IMAGE, "haru", subject)
    assert approvals.held_image_days(store, "haru", Platform.META, week_folder) == {
        "day_1"
    }


def test_a_veto_after_the_deadline_is_refused(tmp_path):
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    store, _, approval_id, subject = _vetoable_image(tmp_path, deadline=past)

    decision = approvals.decide(store, approval_id, approve=False, by="telegram")

    assert not decision.changed
    assert "can no longer be vetoed" in decision.message
    assert approvals.is_approved(store, approvals.IMAGE, "haru", subject)


def test_pending_lists_open_vetoes_apart_and_leaves_out_expired_ones(tmp_path):
    store, week_folder, open_id, _ = _vetoable_image(tmp_path)
    other = week_folder / "day_2" / "pic.jpeg"
    waiting = approvals.request_image_approval(
        store, "haru", Platform.META, "2027-03-08", other, "A walk", "Doubtful."
    )
    expired = approvals.request_image_veto(
        store,
        "haru",
        Platform.META,
        "2027-03-08",
        week_folder / "day_3" / "pic.jpeg",
        "A swim",
        datetime.now(timezone.utc) - timedelta(hours=1),
    )

    text = approvals.pending_text(store)

    assert f"Waiting for your approval:\n- #{waiting} image haru" in text
    assert f"Going ahead unless you veto them:\n- #{open_id} image haru" in text
    assert f"#{expired} " not in text


def test_the_veto_deadline_is_its_week_monday_minus_the_margin(monkeypatch):
    monkeypatch.setattr(settings, "veto_deadline_margin_hours", 6)

    assert approvals.veto_deadline("2027-03-08") == datetime(
        2027, 3, 8
    ).astimezone() - timedelta(hours=6)


def test_a_new_request_for_an_image_open_to_a_veto_deletes_its_photo(tmp_path):
    store, _, veto, subject = _vetoable_image(tmp_path)
    (notice,) = store.unsent_notices()
    store.mark_notice_sent(notice["id"], 11)

    approvals.request_image_approval(
        store,
        "haru",
        Platform.META,
        "2027-03-08",
        tmp_path / "2027-03-08" / "day_1" / "pic.jpeg",
        "A run",
        "Doubtful.",
    )

    assert [n["message_id"] for n in store.notices_to_delete()] == [11]
    assert store.approval(veto)["status"] == "replaced"
    assert not approvals.is_approved(store, approvals.IMAGE, "haru", subject)


def test_a_replan_that_drops_an_image_open_to_a_veto_withdraws_it(tmp_path):
    store, week_folder, veto, _ = _vetoable_image(tmp_path)
    (notice,) = store.unsent_notices()
    store.mark_notice_sent(notice["id"], 11)

    dropped = approvals.withdraw_dropped_images(
        store, "haru", Platform.META, week_folder, planned=[]
    )

    assert dropped == [week_folder / "day_1" / "pic.jpeg"]
    assert store.approval(veto)["status"] == "replaced"
    assert [n["message_id"] for n in store.notices_to_delete()] == [11]
    assert store.open_vetoes() == []


def test_a_plan_veto_fits_one_message_and_says_until_when(tmp_path):
    store = _store()
    plan = WeekPlan.from_planning_dict(
        {
            "2027-03-08": [
                {"day": d, "posts": [{"title": "Run", "caption": "x" * 900}]}
                for d in range(1, 8)
            ]
        }
    )
    veto = approvals.request_plan_veto(
        store, "haru", Platform.META, plan, approvals.veto_deadline("2027-03-08")
    )

    (notice,) = store.unsent_notices()
    assert notice["text"].startswith(
        f"The meta plan for haru, week 2027-03-08 (#{veto}), goes ahead on its own"
    )
    assert notice["text"].endswith(
        "Veto it to get a new plan (its images then wait for your approval), or "
        "tap OK to keep it."
    )
    assert len(notice["text"]) <= 4096
    assert approvals.is_approved(store, approvals.PLAN, "haru", "meta 2027-03-08")


def test_a_days_veto_says_until_when_and_how_to_answer(tmp_path):
    store = _store()
    days = make_chapter("2027-03-08", weeks=1).days
    veto = approvals.request_chapter_week_veto(
        store, "haru", "2027-03-08", days, approvals.veto_deadline("2027-03-08")
    )

    (notice,) = store.unsent_notices()
    assert notice["text"].startswith(
        f"Chapter days for haru, week 2027-03-08 (#{veto}), go ahead on their own"
    )
    assert notice["text"].endswith(
        "Veto them to get new days (their week's plans then wait for your "
        "approval), or tap OK to keep them."
    )
    assert approvals.is_approved(store, approvals.CHAPTER_WEEK, "haru", "2027-03-08")


def test_each_kind_of_veto_says_what_the_next_run_does(tmp_path):
    store = _store()
    deadline = approvals.veto_deadline("2027-03-08")
    days = approvals.request_chapter_week_veto(
        store, "haru", "2027-03-08", make_chapter("2027-03-08", weeks=1).days, deadline
    )
    plan = approvals.request_plan_veto(
        store,
        "haru",
        Platform.META,
        _plan().model_copy(update={"week": "2027-03-08"}),
        deadline,
    )
    image = approvals.request_image_veto(
        store,
        "haru",
        Platform.META,
        "2027-03-08",
        tmp_path / "day_1" / "pic.jpeg",
        "A run",
        deadline,
    )

    messages = [
        approvals.decide(store, approval_id, approve=False, by="cli").message
        for approval_id in (days, plan, image)
    ]
    kept = approvals.decide(store, image, approve=True, by="cli")

    assert messages[0].endswith(
        "vetoed: the next run writes new days and asks for your approval."
    )
    assert messages[1].endswith(
        "vetoed: the next run plans it again and asks for your approval."
    )
    assert messages[2].endswith(
        "vetoed: the next run generates a new one and asks for your approval."
    )
    assert not kept.changed
