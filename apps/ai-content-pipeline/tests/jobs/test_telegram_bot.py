"""
`TelegramBot` sends the notices outbox and answers commands, by long
polling the Bot API from a background thread of `jobs serve`. The API is
faked; only the configured chat is ever answered.
"""

import threading

import pytest

from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.story import Arc
from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.integrations.telegram.bot_api import TelegramAPIError
from ai_content_pipeline.jobs import approvals, notices
from ai_content_pipeline.jobs.store import JobStore
from ai_content_pipeline.jobs.telegram_bot import HELP_TEXT, TelegramBot

CHAT = 42


class FakeAPI:
    def __init__(self, updates=None, send_errors=0, poll_errors=None):
        self.sent = []
        self.offsets = []
        self.updates = list(updates or [])
        self.send_errors = send_errors
        self.poll_errors = list(poll_errors or [])

    def get_updates(self, offset, timeout):
        self.offsets.append(offset)
        if self.poll_errors:
            raise self.poll_errors.pop(0)
        updates, self.updates = self.updates, []
        return updates

    def send_message(self, chat_id, text, reply_markup=None):
        if self.send_errors:
            self.send_errors -= 1
            raise TelegramAPIError("sendMessage", 502, "Bad Gateway")
        self.sent.append((chat_id, text))
        return {"message_id": 100 + len(self.sent)}

    photos: list = []
    deleted: list = []
    caption_edits: list = []
    delete_error: TelegramAPIError | None = None

    def send_photo(self, chat_id, photo, caption="", spoiler=True, reply_markup=None):
        self.photos = [*self.photos, (chat_id, photo, caption, spoiler, reply_markup)]
        return {"message_id": 300 + len(self.photos)}

    def delete_message(self, chat_id, message_id):
        if self.delete_error is not None:
            error, self.delete_error = self.delete_error, None
            raise error
        self.deleted = [*self.deleted, (chat_id, message_id)]

    def edit_message_caption(self, chat_id, message_id, caption, reply_markup=None):
        self.caption_edits = [*self.caption_edits, (chat_id, message_id, caption)]

    edits: list = []
    answers: list = []
    edit_error: TelegramAPIError | None = None
    answer_error: TelegramAPIError | None = None

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        if self.edit_error is not None:
            error, self.edit_error = self.edit_error, None
            raise error
        self.edits = [*self.edits, (chat_id, message_id, text, reply_markup)]

    def answer_callback_query(self, callback_query_id, text=""):
        if self.answer_error is not None:
            error, self.answer_error = self.answer_error, None
            raise error
        self.answers = [*self.answers, (callback_query_id, text)]


def _message(update_id, text, chat_id=CHAT):
    return {
        "update_id": update_id,
        "message": {"message_id": 1, "chat": {"id": chat_id}, "text": text},
    }


def _bot(db_path, api):
    return TelegramBot(api, CHAT, db_path, poll_seconds=0)


def test_pending_notices_are_sent_once(tmp_path):
    db = tmp_path / "state.db"
    store = JobStore(db)
    store.add_notice("Failed: plan haru meta 2026-12-28")
    store.close()
    api = FakeAPI()
    bot = _bot(db, api)

    bot.run_once()
    bot.run_once()

    assert api.sent == [(CHAT, "Failed: plan haru meta 2026-12-28")]
    store = JobStore(db)
    assert store.unsent_notices() == []
    store.close()


def test_a_notice_whose_send_failed_is_sent_on_a_later_round(tmp_path):
    db = tmp_path / "state.db"
    store = JobStore(db)
    store.add_notice("hello")
    store.close()
    api = FakeAPI(send_errors=1)
    bot = _bot(db, api)

    with pytest.raises(TelegramAPIError):
        bot.run_once()
    assert api.sent == []
    bot.run_once()

    assert api.sent == [(CHAT, "hello")]


def test_a_notice_that_could_not_be_sent_pauses_the_bot_before_trying_again(
    tmp_path,
):
    """A 5xx or 429 on a notice waits like a network error does, even when
    polling works: retrying at once would hammer Telegram while updates keep
    the long poll returning immediately."""
    db = tmp_path / "state.db"
    store = JobStore(db)
    store.add_notice("hello")
    store.close()
    stop = threading.Event()

    class _API(FakeAPI):
        def get_updates(self, offset, timeout):
            if len(self.offsets) >= 2:
                stop.set()  # never loop forever, even if the bot is broken
            return super().get_updates(offset, timeout)

    api = _API(send_errors=1)
    waits = []

    def wait(seconds):
        waits.append(seconds)
        stop.set()
        return True

    TelegramBot(api, CHAT, db, poll_seconds=0, wait=wait).run_forever(stop)

    assert waits == [5]
    assert api.offsets == []


def test_estado_answers_with_the_status_and_moves_the_offset(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = FakeAPI(updates=[_message(7, "/estado")])
    bot = _bot(db, api)

    bot.run_once()
    bot.run_once()

    ((chat, text),) = api.sent
    assert chat == CHAT
    assert "Last run" in text
    assert api.offsets == [None, 8]


def test_other_chats_are_ignored(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = FakeAPI(updates=[_message(7, "/estado", chat_id=666)])

    _bot(db, api).run_once()

    assert api.sent == []


def test_an_unknown_command_gets_the_help(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = FakeAPI(updates=[_message(7, "hola")])

    _bot(db, api).run_once()

    ((_, text),) = api.sent
    assert "/estado" in text


def test_an_invalid_token_stops_the_bot_for_good(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = FakeAPI(poll_errors=[TelegramAPIError("getUpdates", 401, "Unauthorized")])
    stop = threading.Event()

    _bot(db, api).run_forever(stop)  # returns instead of looping

    assert api.offsets == [None]


def test_a_network_error_is_retried_after_a_pause(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    stop = threading.Event()

    class _API(FakeAPI):
        def get_updates(self, offset, timeout):
            if len(self.offsets) >= 1:
                stop.set()  # the retry is the last round of this test
            return super().get_updates(offset, timeout)

    api = _API(poll_errors=[TelegramAPIError("getUpdates", None, "timeout")])
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) > 5:  # never loop forever, even if the bot is broken
            stop.set()
        return stop.is_set()

    bot = TelegramBot(api, CHAT, db, poll_seconds=0, wait=wait)
    bot.run_forever(stop)

    assert api.offsets == [None, None]
    assert waits == [5]


class RedeliveringAPI(FakeAPI):
    """Like Telegram: an update comes back until an offset past it is sent."""

    def __init__(self, updates, reject=None, fail_sends=0):
        super().__init__()
        self.pending = list(updates)
        self.reject = reject
        self.fail_sends = fail_sends

    def get_updates(self, offset, timeout):
        self.offsets.append(offset)
        return [u for u in self.pending if offset is None or u["update_id"] >= offset]

    def send_message(self, chat_id, text, reply_markup=None):
        if self.reject is not None and text == self.reject:
            raise TelegramAPIError("sendMessage", 400, "Bad Request: can't parse")
        if self.fail_sends:
            self.fail_sends -= 1
            raise TelegramAPIError("sendMessage", 502, "Bad Gateway")
        self.sent.append((chat_id, text))
        return {"message_id": 100 + len(self.sent)}


def test_a_notice_telegram_refuses_for_good_does_not_hold_back_the_rest(tmp_path):
    db = tmp_path / "state.db"
    store = JobStore(db)
    store.add_notice("malformed")
    store.add_notice("Failed: plan haru meta 2026-12-28")
    store.close()
    api = RedeliveringAPI([], reject="malformed")
    bot = _bot(db, api)

    bot.run_once()
    bot.run_once()

    assert api.sent == [(CHAT, "Failed: plan haru meta 2026-12-28")]


def test_an_answer_telegram_could_not_take_is_sent_on_the_next_round(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = RedeliveringAPI([_message(7, "/help")], fail_sends=1)
    bot = _bot(db, api)

    try:
        bot.run_once()
    except TelegramAPIError:
        pass
    bot.run_once()
    bot.run_once()

    assert [text for _, text in api.sent] == [HELP_TEXT]
    assert api.offsets == [None, None, 8]


def test_a_command_that_fails_answers_with_the_failure_and_moves_on(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = RedeliveringAPI([_message(3, "/boom")])
    bot = _bot(db, api)

    def boom(store):
        raise RuntimeError("no db")

    bot.add_command("/boom", boom)
    bot.run_once()
    bot.run_once()

    assert api.sent == [(CHAT, "/boom failed: RuntimeError")]
    assert api.offsets == [None, 4]


# ---------------- approval buttons ----------------

ARC = Arc(
    start_week="2027-01-04",
    weeks=12,
    title="Winter in Kyoto",
    premise="p",
    goal="g",
    conflict="c",
    starting_point="s",
    ending_point="e",
    summary="sum",
)


@pytest.fixture
def held_arc(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "story_approval_required", True)
    db = tmp_path / "state.db"
    store = JobStore(db)
    approval_id = approvals.request_arc_approval(store, "haru", ARC)
    store.close()
    return db, approval_id


def _tap(update_id, data, chat_id=CHAT):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": chat_id},
            "data": data,
            "message": {
                "message_id": 7,
                "chat": {"id": chat_id},
                "text": "Arc for haru from 2027-01-04 waits for your approval",
            },
        },
    }


def test_tapping_approve_approves_the_arc_and_removes_the_buttons(held_arc):
    db, approval_id = held_arc
    api = FakeAPI(updates=[_tap(5, f"approval:{approval_id}:approve")])

    _bot(db, api).run_once()

    store = JobStore(db)
    assert approvals.is_approved(store, approvals.ARC, "haru", "2027-01-04")
    store.close()
    ((chat, message_id, text, markup),) = api.edits
    assert (chat, message_id, markup) == (CHAT, 7, None)
    assert text.startswith("Arc for haru") and "approved" in text.splitlines()[-1]
    ((callback_id, toast),) = api.answers
    assert callback_id == "cb5" and toast == text.splitlines()[-1]


def test_tapping_reject_rejects_the_arc(held_arc):
    db, approval_id = held_arc
    api = FakeAPI(updates=[_tap(5, f"approval:{approval_id}:reject")])

    _bot(db, api).run_once()

    store = JobStore(db)
    assert approvals.is_rejected(store, approvals.ARC, "haru", "2027-01-04")
    store.close()


def test_a_tap_from_another_chat_changes_nothing(held_arc):
    db, approval_id = held_arc
    api = FakeAPI(updates=[_tap(5, f"approval:{approval_id}:approve", chat_id=7)])

    _bot(db, api).run_once()

    store = JobStore(db)
    assert not approvals.is_approved(store, approvals.ARC, "haru", "2027-01-04")
    store.close()
    assert api.edits == [] and api.answers == []


def test_a_tap_whose_message_telegram_cannot_edit_is_still_recorded(held_arc):
    """Telegram refuses to edit a message it already shows that way (a tap
    delivered twice): the answer stands and the offset moves on."""
    db, approval_id = held_arc
    api = FakeAPI(updates=[_tap(5, f"approval:{approval_id}:approve")])
    api.edit_error = TelegramAPIError("editMessageText", 400, "message is not modified")
    bot = _bot(db, api)

    bot.run_once()
    bot.run_once()

    store = JobStore(db)
    assert approvals.is_approved(store, approvals.ARC, "haru", "2027-01-04")
    store.close()
    assert api.offsets[-1] == 6
    assert len(api.answers) == 1


def test_pendiente_lists_what_waits_for_an_answer(held_arc):
    db, approval_id = held_arc
    api = FakeAPI(updates=[_message(5, "/pendiente")])

    _bot(db, api).run_once()

    assert api.sent[-1] == (
        CHAT,
        f"Waiting for your approval:\n- #{approval_id} arc haru 2027-01-04",
    )


def test_a_tap_whose_confirmation_fails_keeps_its_outcome_on_the_message(held_arc):
    """Confirming the tap only stops the button's spinner: when it fails,
    the update is not handled again, so the message keeps the outcome of the
    tap instead of an 'already approved'."""
    db, approval_id = held_arc
    api = FakeAPI(updates=[_tap(5, f"approval:{approval_id}:approve")])
    api.answer_error = TelegramAPIError("answerCallbackQuery", 502, "Bad Gateway")
    bot = _bot(db, api)

    bot.run_once()
    bot.run_once()

    ((_, _, text, _),) = api.edits
    assert "approved:" in text.splitlines()[-1]
    assert api.offsets[-1] == 6


def test_the_answer_stays_on_a_request_too_long_to_add_it_to(held_arc):
    """The request is clipped to make room, never the answer."""
    db, approval_id = held_arc
    update = _tap(5, f"approval:{approval_id}:approve")
    update["callback_query"]["message"]["text"] = "x" * notices.MAX_MESSAGE_CHARS
    api = FakeAPI(updates=[update])

    _bot(db, api).run_once()

    ((_chat, _message_id, text, _markup),) = api.edits
    assert len(text) <= notices.MAX_MESSAGE_CHARS
    assert text.startswith("xxx")
    assert "approved" in text.splitlines()[-1]


def test_buttons_of_another_kind_go_to_their_own_handler(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = FakeAPI(updates=[_tap(5, "gpu:3:pause"), _tap(6, "unknown:1")])
    bot = _bot(db, api)
    seen = []

    def handler(store, data):
        seen.append(data)
        return "GPU session #3 paused"

    bot.add_button_handler("gpu", handler)

    bot.run_once()

    assert seen == ["gpu:3:pause"]
    ((_, message_id, text, _),) = api.edits
    assert message_id == 7 and text.endswith("GPU session #3 paused")
    assert api.answers == [("cb5", "GPU session #3 paused"), ("cb6", "")]


def test_an_added_command_is_answered_and_listed_in_the_help(tmp_path):
    db = tmp_path / "state.db"
    JobStore(db).close()
    api = FakeAPI(updates=[_message(1, "/pausa"), _message(2, "/nope")])
    bot = _bot(db, api)
    bot.add_command("/pausa", lambda store: "paused", "pause the GPU session")

    bot.run_once()

    assert [text for _, text in api.sent] == [
        "paused",
        HELP_TEXT + "\n/pausa - pause the GPU session",
    ]


# ---------------- photos ----------------


def test_a_photo_notice_is_sent_as_a_spoiler_photo_with_its_text_as_caption(
    tmp_path,
):
    db = tmp_path / "state.db"
    photo = tmp_path / "day_1.jpeg"
    photo.write_bytes(b"jpeg")
    store = JobStore(db)
    store.add_notice("x" * 2000, photo=photo, reply_markup={"inline_keyboard": []})
    store.add_notice("plain")
    store.close()
    api = FakeAPI()

    _bot(db, api).run_once()

    ((chat, sent_photo, caption, spoiler, markup),) = api.photos
    assert (chat, sent_photo, spoiler, markup) == (
        CHAT,
        photo,
        True,
        {"inline_keyboard": []},
    )
    assert len(caption) <= 1024 and caption.endswith("(truncated)")
    assert api.sent == [(CHAT, "plain")]
    assert JobStore(db).unsent_notices() == []


def test_a_photo_notice_whose_file_is_gone_is_refused_and_the_rest_go_on(tmp_path):
    db = tmp_path / "state.db"
    store = JobStore(db)
    store.add_notice("look", photo=tmp_path / "gone.jpeg")
    store.add_notice("plain")
    store.close()
    api = FakeAPI()

    _bot(db, api).run_once()

    assert api.photos == []
    assert api.sent == [(CHAT, "plain")]
    assert JobStore(db).unsent_notices() == []


def test_photos_due_for_deletion_are_deleted_once_even_when_telegram_refuses(
    tmp_path,
):
    db = tmp_path / "state.db"
    store = JobStore(db)
    first = store.add_notice("a", dedup_key="a", photo=tmp_path / "a.jpeg")
    second = store.add_notice("b", dedup_key="b", photo=tmp_path / "b.jpeg")
    assert first is not None and second is not None
    store.mark_notice_sent(first, 11)
    store.mark_notice_sent(second, 12)
    store.delete_sent_photo("a")
    store.delete_sent_photo("b")
    store.close()
    api = FakeAPI()
    # Too old, or already deleted by the user: nothing left to do.
    api.delete_error = TelegramAPIError(
        "deleteMessage", 400, "message can't be deleted"
    )
    bot = _bot(db, api)

    bot.run_once()
    bot.run_once()

    assert api.deleted == [(CHAT, 12)]
    assert JobStore(db).notices_to_delete() == []


def test_a_button_under_a_photo_edits_its_caption(held_arc):
    db, approval_id = held_arc
    tap = _tap(1, f"approval:{approval_id}:approve")
    message = tap["callback_query"]["message"]
    message["caption"] = message.pop("text")
    message["photo"] = [{"file_id": "f"}]
    api = FakeAPI(updates=[tap])

    _bot(db, api).run_once()

    ((chat, message_id, caption),) = api.caption_edits
    assert (chat, message_id) == (CHAT, 7)
    assert caption.startswith("Arc for haru from 2027-01-04 waits for your approval")
    assert "approved" in caption
    assert api.edits == []


def test_a_photo_still_waiting_for_an_answer_is_sent_again_before_it_is_deleted(
    tmp_path,
):
    """Telegram lets a bot delete a message only for 48 hours: a request
    still waiting by then is sent again, so its buttons stay in the chat."""
    db = tmp_path / "state.db"
    store = JobStore(db)
    images = []
    for day in ("day_1", "day_2"):
        image = tmp_path / day / "pic.jpeg"
        image.parent.mkdir()
        image.write_bytes(b"jpeg")
        images.append(image)
    waiting, answered = (
        approvals.request_image_approval(
            store, "haru", Platform.META, "2027-03-08", image, "A run", "Doubtful."
        )
        for image in images
    )
    store.close()
    api = FakeAPI()
    bot = _bot(db, api)
    bot.run_once()
    (first, _second) = api.photos
    store = JobStore(db)
    approvals.decide(store, answered, approve=True, by="cli")
    # As if 47 hours had passed for both photos.
    for approval_id in (waiting, answered):
        store.delete_sent_photo(f"{approvals.CALLBACK_PREFIX}:{approval_id}")
    store.close()

    bot.run_once()
    bot.run_once()

    assert sorted(message for _, message in api.deleted) == [301, 302]
    assert len(api.photos) == 3
    assert api.photos[-1] == first


def test_a_photo_open_to_a_veto_is_deleted_and_not_sent_again(tmp_path):
    """Only a request that holds something must stay in the chat: a veto
    goes ahead on its own, and `jobs reject` still takes it."""
    db = tmp_path / "state.db"
    store = JobStore(db)
    image = tmp_path / "day_1" / "pic.jpeg"
    image.parent.mkdir()
    image.write_bytes(b"jpeg")
    veto = approvals.request_image_veto(
        store,
        "haru",
        Platform.META,
        "2027-03-08",
        image,
        "A run",
        approvals.veto_deadline("2027-03-08"),
    )
    store.close()
    api = FakeAPI()
    bot = _bot(db, api)
    bot.run_once()
    store = JobStore(db)
    # As if 47 hours had passed.
    store.delete_sent_photo(f"{approvals.CALLBACK_PREFIX}:{veto}")
    store.close()

    bot.run_once()
    bot.run_once()

    assert [message for _, message in api.deleted] == [301]
    assert len(api.photos) == 1
