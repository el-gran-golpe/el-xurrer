from typing import Any, Dict, List, Optional

import httpx


class PostCreationError(Exception):
    """Error creating a post."""

    def __init__(self, message: str, status_code: int = 0):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


async def create_post(
    api_base_url: str,
    text: Optional[str],
    media_uuids: List[str],
    audience: str,
    publish_at: Optional[str],
    access_token: str,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"audience": audience}

    if text:
        payload["text"] = text
    if media_uuids:
        payload["mediaUuids"] = media_uuids
    if publish_at:
        payload["publishAt"] = publish_at

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{api_base_url}/posts",
                headers={"Authorization": f"Bearer {access_token}"},
                json=payload,
            )
    except httpx.HTTPError as e:
        # httpx transport errors (timeouts, connection resets) often have an
        # empty str(), so fall back to the exception type name to avoid a
        # blank error message.
        raise PostCreationError(f"Request failed: {str(e) or type(e).__name__}")

    if response.status_code != 201:
        raise PostCreationError(
            f"Failed to create post: {response.text}",
            status_code=response.status_code,
        )

    return response.json()


class PostUpdateError(Exception):
    """Error updating a post."""

    def __init__(self, message: str, status_code: int = 0):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class PostNotFoundError(PostUpdateError):
    """The post to update does not exist (any more): Fanvue answered 404."""


async def update_post(
    api_base_url: str,
    post_uuid: str,
    access_token: str,
    text: Optional[str] = None,
    media_uuids: Optional[List[str]] = None,
    publish_at: Optional[str] = None,
    publish_now: bool = False,
) -> Dict[str, Any]:
    """
    Changes a post in place (`PATCH /posts/{uuid}`, scope `write:post`).
    Every field is optional and only the ones given are sent: `media_uuids`
    replaces the post's media, and `publish_at` must be in the future (at
    most a year ahead). `publish_now` sends a null `publishAt` instead,
    which publishes a scheduled post at once. Returns the updated post.
    """
    payload: Dict[str, Any] = {}
    if text is not None:
        payload["text"] = text
    if media_uuids is not None:
        payload["mediaUuids"] = media_uuids
    if publish_at is not None:
        payload["publishAt"] = publish_at
    elif publish_now:
        payload["publishAt"] = None

    try:
        async with httpx.AsyncClient() as client:
            response = await client.patch(
                f"{api_base_url}/posts/{post_uuid}",
                headers={"Authorization": f"Bearer {access_token}"},
                json=payload,
            )
    except httpx.HTTPError as e:
        # Same fallback as `create_post`: transport errors often have an
        # empty str().
        raise PostUpdateError(f"Request failed: {str(e) or type(e).__name__}")

    if response.status_code == 404:
        raise PostNotFoundError(
            f"Post {post_uuid} not found: {response.text}", status_code=404
        )
    if response.status_code != 200:
        raise PostUpdateError(
            f"Failed to update post {post_uuid}: {response.text}",
            status_code=response.status_code,
        )

    return response.json()
