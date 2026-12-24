import json

import httpx
import pytest

from fanvue_api_client import posts

API = "https://api.fanvue.com"


def _fanvue(monkeypatch, response: httpx.Response) -> list[httpx.Request]:
    """Answers every request with `response` through httpx's mock transport
    and returns the requests sent, so no test reaches the network."""
    sent: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return response

    monkeypatch.setattr(
        posts.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    return sent


@pytest.mark.asyncio
async def test_update_post_patches_its_text_media_and_publish_time(monkeypatch):
    sent = _fanvue(
        monkeypatch, httpx.Response(200, json={"uuid": "post-1", "text": "new"})
    )

    result = await posts.update_post(
        API,
        "post-1",
        access_token="token",
        text="new",
        media_uuids=["m-1", "m-2"],
        publish_at="2099-01-01T18:00:00Z",
    )

    assert result == {"uuid": "post-1", "text": "new"}
    (request,) = sent
    assert request.method == "PATCH"
    assert str(request.url) == f"{API}/posts/post-1"
    assert request.headers["Authorization"] == "Bearer token"
    assert json.loads(request.content) == {
        "text": "new",
        "mediaUuids": ["m-1", "m-2"],
        "publishAt": "2099-01-01T18:00:00Z",
    }


@pytest.mark.asyncio
async def test_update_post_leaves_out_the_fields_it_was_not_given(monkeypatch):
    """Only the fields given are sent: no `publishAt` keeps the post's own."""
    sent = _fanvue(monkeypatch, httpx.Response(200, json={"uuid": "post-1"}))

    await posts.update_post(
        API, "post-1", access_token="token", text="new", media_uuids=["m-1"]
    )

    assert json.loads(sent[0].content) == {"text": "new", "mediaUuids": ["m-1"]}


@pytest.mark.asyncio
async def test_update_post_can_publish_a_scheduled_post_now(monkeypatch):
    """A day whose new time has passed goes out now, as a new post would:
    Fanvue publishes a scheduled post at once when `publishAt` is null."""
    sent = _fanvue(monkeypatch, httpx.Response(200, json={"uuid": "post-1"}))

    await posts.update_post(
        API, "post-1", access_token="token", text="new", publish_now=True
    )

    assert json.loads(sent[0].content) == {"text": "new", "publishAt": None}


@pytest.mark.asyncio
async def test_update_post_raises_post_not_found_when_the_post_is_gone(monkeypatch):
    _fanvue(monkeypatch, httpx.Response(404, text="Post not found"))

    with pytest.raises(posts.PostNotFoundError) as excinfo:
        await posts.update_post(API, "post-1", access_token="token", text="new")

    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_update_post_raises_an_update_error_on_any_other_failure(monkeypatch):
    _fanvue(monkeypatch, httpx.Response(400, text="publishAt must be in the future"))

    with pytest.raises(posts.PostUpdateError) as excinfo:
        await posts.update_post(API, "post-1", access_token="token", text="new")

    assert not isinstance(excinfo.value, posts.PostNotFoundError)
    assert excinfo.value.status_code == 400
    assert "publishAt must be in the future" in str(excinfo.value)


@pytest.mark.asyncio
async def test_update_post_names_a_transport_error_that_has_no_message(monkeypatch):
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(
        posts.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    with pytest.raises(posts.PostUpdateError, match="ReadTimeout"):
        await posts.update_post(API, "post-1", access_token="token", text="new")
