"""
Thin client for the Telegram Bot API (https://core.telegram.org/bots/api),
covering only what `jobs serve` uses: long polling for updates, text
messages with optional inline buttons, photos, and deleting messages.

The bot token is part of every request URL, so it is a secret that error
messages must never carry: every error is rebuilt here from the method
name, the HTTP status and Telegram's own description, with the token
redacted, and never chained to the original exception (whose message or
traceback could include the URL).
"""

import json
from pathlib import Path
from typing import Any

import requests

_REDACTED = "<token>"


class TelegramAPIError(Exception):
    """A failed Bot API call. `status` is the HTTP status, or None when the
    request never got an answer (network error, timeout)."""

    def __init__(self, method: str, status: int | None, description: str) -> None:
        self.method = method
        self.status = status
        self.description = description
        super().__init__(f"Telegram {method} failed ({status}): {description}")


class TelegramBotAPI:
    def __init__(
        self,
        token: str,
        base_url: str = "https://api.telegram.org",
        session: Any = None,
        request_timeout: float = 20.0,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._session = session if session is not None else requests.Session()
        self._request_timeout = request_timeout

    def _redact(self, text: str) -> str:
        return text.replace(self._token, _REDACTED)

    def _call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        data: dict[str, str] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self._base_url}/bot{self._token}/{method}"
        failure: TelegramAPIError | None = None
        try:
            if files is not None:
                response = self._session.post(
                    url,
                    data=data,
                    files=files,
                    timeout=timeout or self._request_timeout,
                )
            else:
                response = self._session.post(
                    url, json=payload or {}, timeout=timeout or self._request_timeout
                )
            body = response.json()
        except (requests.RequestException, ValueError) as e:
            # Built outside the except block and raised from None below, so
            # the original exception (and the URL in it) is not chained.
            failure = TelegramAPIError(
                method, None, self._redact(f"{type(e).__name__}: {e}")
            )
        if failure is not None:
            raise failure from None
        if not isinstance(body, dict) or not body.get("ok"):
            description = (
                str(body.get("description", "no description"))
                if isinstance(body, dict)
                else "unexpected answer"
            )
            raise TelegramAPIError(
                method, response.status_code, self._redact(description)
            )
        return body.get("result")

    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        """Long polling: waits up to `timeout` seconds for new updates. Every
        update before `offset` is confirmed and never returned again."""
        payload: dict[str, Any] = {
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is None:
            del payload["offset"]
        return self._call("getUpdates", payload, timeout=timeout + 10) or []

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call("sendMessage", payload)

    def send_photo(
        self,
        chat_id: int,
        photo: Path,
        caption: str = "",
        spoiler: bool = True,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Uploads a local image. It is always sent with `protect_content`
        (it cannot be forwarded or saved), and blurred until tapped when
        `spoiler`."""
        data = {
            "chat_id": str(chat_id),
            "caption": caption,
            "has_spoiler": "true" if spoiler else "false",
            "protect_content": "true",
        }
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        with photo.open("rb") as handle:
            return self._call(
                "sendPhoto", data=data, files={"photo": (photo.name, handle)}
            )

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call("editMessageText", payload)

    def edit_message_caption(
        self,
        chat_id: int,
        message_id: int,
        caption: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "caption": caption,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call("editMessageCaption", payload)

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> Any:
        return self._call(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
        )

    def delete_message(self, chat_id: int, message_id: int) -> Any:
        """Only works on messages younger than 48 hours."""
        return self._call(
            "deleteMessage", {"chat_id": chat_id, "message_id": message_id}
        )
