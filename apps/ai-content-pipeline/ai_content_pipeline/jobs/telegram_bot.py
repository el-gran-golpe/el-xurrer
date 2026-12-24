"""
The Telegram side of `jobs serve`: a background thread that sends the
`notices` outbox and answers the user's commands, by long polling the Bot
API (no webhook, no open port). It only ever talks to one chat, the user's
(`TELEGRAM_CHAT_ID`); messages from any other chat are ignored.

Approval buttons (`jobs/approvals.py`) arrive as callback queries from the
same chat: the bot records the answer with the reconciler's own command,
replaces the buttons with the outcome and confirms the tap.

It runs in its own thread with its own jobs DB connection, so a tick that
blocks the event loop (a long ComfyUI call) never delays a notice or an
answer, and Telegram being down never slows a tick: the tick only writes
rows, and this thread sends them when it can.
"""

import threading
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol

from loguru import logger

from ai_content_pipeline.integrations.telegram.bot_api import TelegramAPIError
from ai_content_pipeline.jobs import approvals, notices
from ai_content_pipeline.jobs.store import JobStore

# An unsent notice older than this is dropped instead of sent late.
NOTICE_MAX_AGE = timedelta(days=1)
# Telegram's limit for a photo caption (a message's text allows 4096).
MAX_CAPTION_CHARS = 1024


def fit_caption(text: str) -> str:
    if len(text) <= MAX_CAPTION_CHARS:
        return text
    return text[: MAX_CAPTION_CHARS - 15].rstrip() + "\n… (truncated)"


_MIN_BACKOFF_SECONDS = 5
_MAX_BACKOFF_SECONDS = 300

HELP_TEXT = (
    "Commands:\n"
    "/estado - last run, failing jobs and the state of the coming weeks\n"
    "/pendiente - what waits for your approval"
)


def _is_permanent(error: TelegramAPIError) -> bool:
    """A 4xx other than a rejected token (401) or a rate limit (429): the
    request itself is wrong, so sending it again fails again."""
    return (
        error.status is not None
        and 400 <= error.status < 500
        and (error.status not in (401, 429))
    )


class BotAPI(Protocol):
    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]: ...

    def send_message(
        self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None
    ) -> dict[str, Any]: ...

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any: ...

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> Any: ...

    def send_photo(
        self,
        chat_id: int,
        photo: Path,
        caption: str = "",
        spoiler: bool = True,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def edit_message_caption(
        self,
        chat_id: int,
        message_id: int,
        caption: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any: ...

    def delete_message(self, chat_id: int, message_id: int) -> Any: ...


Command = Callable[[JobStore], str]
# Answers one button's `callback_data`, or returns None when it is not its
# kind of button.
ButtonHandler = Callable[[JobStore, str], str | None]


def _approval_button(store: JobStore, data: str) -> str | None:
    parsed = approvals.parse_callback(data)
    if parsed is None:
        return None
    approval_id, approve = parsed
    return approvals.decide(store, approval_id, approve, by="telegram").message


def with_answer(text: str, answer: str, limit: int) -> str:
    """A request's `text` followed by its `answer`, within `limit`: the
    request is clipped to make room, never the answer."""
    suffix = f"\n\n{answer}"
    if len(text) + len(suffix) <= limit:
        return f"{text}{suffix}".strip()
    return text[: limit - len(suffix) - 2].rstrip() + " …" + suffix


class TelegramBot:
    def __init__(
        self,
        api: BotAPI,
        chat_id: int,
        db_path: Path,
        poll_seconds: int = 30,
        wait: Callable[[float], bool] | None = None,
        today: Callable[[], date] = date.today,
    ) -> None:
        self._api = api
        self._chat_id = chat_id
        self._db_path = db_path
        self._poll_seconds = poll_seconds
        self._wait = wait
        self._today = today
        # Updates before the offset are confirmed to Telegram and never come
        # back. It only moves past an update once it was answered, so an
        # answer Telegram could not take is tried again next round; it
        # starts unknown after a restart, so an update that was being
        # handled when the process died is handled again. Every command is
        # safe to repeat.
        self._offset: int | None = None
        self._commands: dict[str, Command] = {
            "/estado": lambda store: notices.status_text(store, self._today()),
            "/pendiente": approvals.pending_text,
        }
        self._help = HELP_TEXT
        self._buttons: dict[str, ButtonHandler] = {
            approvals.CALLBACK_PREFIX: _approval_button
        }

    def add_command(
        self, name: str, handler: Command, description: str | None = None
    ) -> None:
        self._commands[name] = handler
        if description is not None:
            self._help += f"\n{name} - {description}"

    def add_button_handler(self, prefix: str, handler: ButtonHandler) -> None:
        """Answers the buttons whose `callback_data` starts with `prefix:`."""
        self._buttons[prefix] = handler

    def send_pending(self) -> None:
        """Sends the queued notices, oldest first, stopping at the first one
        Telegram refuses (it is tried again on the next round)."""
        store = JobStore(self._db_path)
        try:
            self._send_notices(store)
        finally:
            store.close()

    def run_once(self) -> None:
        """One round: send the queued notices, then wait up to
        `poll_seconds` for updates and handle them."""
        store = JobStore(self._db_path)
        try:
            self._send_notices(store)
            self._delete_photos(store)
            updates = self._api.get_updates(self._offset, timeout=self._poll_seconds)
            for update in updates:
                try:
                    self._handle(store, update)
                except TelegramAPIError as e:
                    if not _is_permanent(e):
                        raise
                    logger.warning("Telegram refused an answer, skipping it: {}", e)
                self._offset = int(update["update_id"]) + 1
        finally:
            store.close()

    def _send_notices(self, store: JobStore) -> None:
        store.expire_notices(older_than=NOTICE_MAX_AGE)
        for notice in store.unsent_notices():
            photo = notice["photo"]
            if photo is not None and not photo.is_file():
                # Replaced or removed before it could be sent: what it showed
                # is gone, so there is nothing left to ask or tell.
                store.mark_notice_rejected(notice["id"], f"photo {photo} is gone")
                logger.warning("Notice {} not sent: {} is gone", notice["id"], photo)
                continue
            try:
                if photo is not None:
                    result = self._api.send_photo(
                        self._chat_id,
                        photo,
                        caption=fit_caption(notice["text"]),
                        reply_markup=notice["reply_markup"],
                    )
                else:
                    result = self._api.send_message(
                        self._chat_id, notice["text"], notice["reply_markup"]
                    )
            except TelegramAPIError as e:
                if e.status == 401:
                    raise
                if _is_permanent(e):
                    store.mark_notice_rejected(notice["id"], str(e))
                    logger.warning("Telegram refused notice {}: {}", notice["id"], e)
                    continue
                store.mark_notice_failed(notice["id"], str(e))
                logger.warning("Telegram notice {} not sent yet: {}", notice["id"], e)
                # Ends the round, so `run_forever` pauses before the retry
                # even when polling would return at once.
                raise
            store.mark_notice_sent(notice["id"], (result or {}).get("message_id"))

    def _delete_photos(self, store: JobStore) -> None:
        """Deletes the sent photos that are due (`JobStore.notices_to_delete`).
        A refusal for good (already deleted, too old) counts as done; any
        other failure ends the round, like a failed send. A photo whose
        request still waits is queued again (`approvals.send_again_if_waiting`)."""
        for notice in store.notices_to_delete():
            try:
                self._api.delete_message(self._chat_id, int(notice["message_id"]))
            except TelegramAPIError as e:
                if e.status == 401 or not _is_permanent(e):
                    raise
                logger.warning(
                    "Telegram did not delete message {}: {}", notice["message_id"], e
                )
                store.mark_notice_deleted(notice["id"], str(e))
            else:
                store.mark_notice_deleted(notice["id"])
            approvals.send_again_if_waiting(store, notice)

    def _handle(self, store: JobStore, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            self._handle_button(store, callback)
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id != self._chat_id:
            logger.warning("Ignoring a Telegram message from chat {}", chat_id)
            return
        text = str(message.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text else ""
        handler = self._commands.get(command)
        try:
            reply = handler(store) if handler is not None else self._help
        except Exception as e:
            logger.exception("Telegram command {} failed", command)
            reply = f"{command} failed: {type(e).__name__}"
        self._api.send_message(self._chat_id, notices.fit_message(reply))

    def _handle_button(self, store: JobStore, callback: dict[str, Any]) -> None:
        """
        A button tap (an approval, a GPU session). The answer is recorded
        first, so it stands even when Telegram then refuses to edit the
        message (it already shows the outcome: a tap delivered twice) or
        fails to confirm the tap; a second tap on the same button changes
        nothing and says so.
        """
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id != self._chat_id:
            logger.warning("Ignoring a Telegram button from chat {}", chat_id)
            return
        data = str(callback.get("data") or "")
        handler = self._buttons.get(data.split(":", 1)[0])
        reply = (handler(store, data) if handler is not None else None) or ""
        if reply and "photo" in message:
            caption = with_answer(
                str(message.get("caption") or ""), reply, MAX_CAPTION_CHARS
            )
            self._ignore_refusal(
                lambda: self._api.edit_message_caption(
                    self._chat_id, int(message["message_id"]), caption
                )
            )
        elif reply:
            text = with_answer(
                str(message.get("text") or ""), reply, notices.MAX_MESSAGE_CHARS
            )
            self._ignore_refusal(
                lambda: self._api.edit_message_text(
                    self._chat_id, int(message["message_id"]), text
                )
            )
        # Confirming only stops the button's spinner: a failure is logged and
        # never handles the update again, which would replace the outcome
        # shown on the message with an "already answered".
        try:
            self._api.answer_callback_query(str(callback["id"]), reply[:200])
        except TelegramAPIError as e:
            logger.warning("Telegram did not take a button confirmation: {}", e)

    @staticmethod
    def _ignore_refusal(call: Callable[[], Any]) -> None:
        """Runs one Telegram call, logging a permanent refusal instead of
        raising it; anything else is raised so the update is tried again."""
        try:
            call()
        except TelegramAPIError as e:
            if not _is_permanent(e):
                raise
            logger.warning("Telegram refused a button answer: {}", e)

    def run_forever(self, stop: threading.Event) -> None:
        """Rounds until `stop` is set. A network error or a Telegram error
        waits a growing pause and tries again; a rejected token (401) ends
        the bot for good, because retrying cannot fix it."""
        wait = self._wait or stop.wait
        backoff: float = _MIN_BACKOFF_SECONDS
        while not stop.is_set():
            try:
                self.run_once()
                backoff = _MIN_BACKOFF_SECONDS
                continue
            except TelegramAPIError as e:
                if e.status == 401:
                    logger.error(
                        "Telegram rejected the bot token; notices stay in the "
                        "jobs DB until the service restarts with a valid one ({})",
                        e,
                    )
                    return
                logger.warning("Telegram unreachable, retrying in {}s: {}", backoff, e)
            except Exception:
                logger.exception("Telegram bot round failed; retrying in {}s", backoff)
            if wait(backoff):
                return
            backoff = min(backoff * 2, _MAX_BACKOFF_SECONDS)

    def start(self, stop: threading.Event) -> threading.Thread:
        thread = threading.Thread(
            target=self.run_forever, args=(stop,), name="telegram-bot", daemon=True
        )
        thread.start()
        return thread
