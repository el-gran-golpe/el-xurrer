"""
`TelegramBot` sends the notices outbox and answers commands, by long
polling the Bot API from a background thread of `jobs serve`. The API is
faked; only the configured chat is ever answered.
"""

import threading

import pytest

from ai_content_pipeline.integrations.telegram.bot_api import TelegramAPIError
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
