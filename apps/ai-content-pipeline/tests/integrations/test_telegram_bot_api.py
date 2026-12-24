"""
`TelegramBotAPI` is a thin client for the Telegram Bot API. The HTTP
session is faked: nothing leaves the machine. The bot token is a secret, so
no error it raises may contain it, even when the underlying HTTP library
puts the request URL (which carries the token) in its own message.
"""

import pytest
import requests

from ai_content_pipeline.integrations.telegram.bot_api import (
    TelegramAPIError,
    TelegramBotAPI,
)

TOKEN = "123456:SECRET-token"


class _Response:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _Session:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def post(self, url, json=None, files=None, data=None, timeout=None):
        self.calls.append(
            {"url": url, "json": json, "files": files, "data": data, "timeout": timeout}
        )
        if self.error is not None:
            raise self.error
        return self.response


def test_a_call_posts_to_the_method_url_and_returns_the_result():
    session = _Session(_Response(200, {"ok": True, "result": {"message_id": 7}}))
    api = TelegramBotAPI(TOKEN, session=session)

    result = api.send_message(42, "hello")

    assert result == {"message_id": 7}
    (call,) = session.calls
    assert call["url"] == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert call["json"] == {"chat_id": 42, "text": "hello"}


def test_send_message_passes_the_inline_keyboard():
    session = _Session(_Response(200, {"ok": True, "result": {"message_id": 7}}))
    api = TelegramBotAPI(TOKEN, session=session)
    keyboard = {"inline_keyboard": [[{"text": "OK", "callback_data": "a:1"}]]}

    api.send_message(42, "approve?", reply_markup=keyboard)

    assert session.calls[0]["json"]["reply_markup"] == keyboard


def test_get_updates_long_polls_from_the_offset():
    session = _Session(_Response(200, {"ok": True, "result": [{"update_id": 5}]}))
    api = TelegramBotAPI(TOKEN, session=session)

    updates = api.get_updates(offset=5, timeout=30)

    assert updates == [{"update_id": 5}]
    call = session.calls[0]
    assert call["json"] == {
        "offset": 5,
        "timeout": 30,
        "allowed_updates": ["message", "callback_query"],
    }
    assert call["timeout"] > 30


def test_an_api_error_carries_the_status_and_description_but_never_the_token():
    session = _Session(
        _Response(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
    )
    api = TelegramBotAPI(TOKEN, session=session)

    with pytest.raises(TelegramAPIError) as error:
        api.send_message(42, "hello")

    assert error.value.status == 401
    assert "Unauthorized" in str(error.value)
    assert "SECRET" not in str(error.value)


def test_a_network_error_is_redacted():
    leak = requests.ConnectionError(
        f"Max retries exceeded with url: /bot{TOKEN}/getUpdates"
    )
    api = TelegramBotAPI(TOKEN, session=_Session(error=leak))

    with pytest.raises(TelegramAPIError) as error:
        api.get_updates(offset=None, timeout=30)

    assert error.value.status is None
    assert "SECRET" not in str(error.value)
    assert "SECRET" not in repr(error.value)
    assert error.value.__cause__ is None
    assert "<token>" in str(error.value)


def test_send_photo_uploads_the_file_with_spoiler_and_protection(tmp_path):
    photo = tmp_path / "pic.jpeg"
    photo.write_bytes(b"jpeg")
    session = _Session(_Response(200, {"ok": True, "result": {"message_id": 9}}))
    api = TelegramBotAPI(TOKEN, session=session)

    api.send_photo(42, photo, caption="day 1", spoiler=True)

    call = session.calls[0]
    assert call["url"].endswith("/sendPhoto")
    assert call["data"]["chat_id"] == "42"
    assert call["data"]["caption"] == "day 1"
    assert call["data"]["has_spoiler"] == "true"
    assert call["data"]["protect_content"] == "true"
    assert "photo" in call["files"]


def test_delete_message_targets_the_chat_and_message():
    session = _Session(_Response(200, {"ok": True, "result": True}))
    api = TelegramBotAPI(TOKEN, session=session)

    api.delete_message(42, 9)

    assert session.calls[0]["json"] == {"chat_id": 42, "message_id": 9}
