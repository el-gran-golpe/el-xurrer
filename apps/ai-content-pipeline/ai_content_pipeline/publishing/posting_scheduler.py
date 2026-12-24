import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Collection,
    Iterator,
    List,
    Protocol,
    Type,
    Union,
    cast,
)

from ai_content_pipeline.integrations.fanvue.publisher import (
    FanvueAPIPublisher,
    upload_media,
)
from ai_content_pipeline.integrations.meta.graph_api import MetaPublisher

from fanvue_api_client.posts import PostNotFoundError, update_post
from loguru import logger
from pydantic import BaseModel, ConfigDict, field_validator, ValidationError

from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.types import Platform, Profile


class PublicationStore(Protocol):
    """
    The per-day publishing record `PostingScheduler` reads and writes when it
    gets a `job_store` (`jobs/store.py:JobStore` implements it). A Protocol
    rather than an import, so `publishing/` does not depend on `jobs/`.
    """

    def published_days(
        self, profile: str, platform: Platform, week: str
    ) -> set[str]: ...

    def publication(
        self, profile: str, platform: Platform, week: str, day: str
    ) -> dict[str, Any] | None: ...

    def mark_publishing(
        self, profile: str, platform: Platform, week: str, day: str
    ) -> None: ...

    def mark_published(
        self,
        profile: str,
        platform: Platform,
        week: str,
        day: str,
        platform_post_id: str | None = None,
        note: str | None = None,
        forget_goes_out_at: bool = False,
    ) -> None: ...

    def mark_publication_failed(
        self, profile: str, platform: Platform, week: str, day: str, error: str
    ) -> None: ...


def _platform_post_id(response: Any) -> str | None:
    """
    The post id out of a publisher's response: Fanvue's post data carries
    `uuid`, Meta's `{"instagram": {"id": ...}}` the Instagram media id.
    `None` when there is none (fakes in tests, or an unexpected shape) — the
    day still counts as published, only the id is missing.
    """
    if not isinstance(response, dict):
        return None
    nested = response.get("instagram")
    if isinstance(nested, dict):
        response = nested
    value = response.get("uuid") or response.get("id")
    return str(value) if value else None


def _error_message(err: Exception) -> str:
    # httpx transport errors can have an empty str(), keep the type name.
    return str(err) or type(err).__name__


FANVUE_UPLOAD_MAX_ATTEMPTS = 3
# A Fanvue post this close to going out (or already out) is never edited:
# uploading a day's new media takes a while, and once out, a post stays as
# it was published.
FANVUE_EDIT_MARGIN = timedelta(minutes=60)
FANVUE_UPLOAD_RETRY_BACKOFF_SECONDS = 5.0


async def update_fanvue_publication(
    client: FanvueAPIPublisher,
    post_uuid: str,
    image_paths: list[Path],
    caption: str,
    publish_at: str | None,
) -> dict[str, Any]:
    """
    Puts a re-planned day into the Fanvue post it already has: uploads its
    images as new media, then `PATCH`es the post's text, media (which replace
    the old ones) and publish time (`None`, for a day whose new time has
    passed, publishes it now, as a new post would be). Raises
    `PostNotFoundError` when the post no
    longer exists. Returns the updated post.
    """
    access_token = await client.token_manager.ensure_valid_token()
    media_uuids = []
    for path in image_paths:
        logger.info(f"Uploading media: {path.name}")
        media_uuids.append(await upload_media(path, access_token))
    return await update_post(
        settings.fanvue_api_base_url,
        post_uuid,
        access_token,
        text=caption,
        media_uuids=media_uuids,
        publish_at=publish_at,
        publish_now=publish_at is None,
    )


class Publication(BaseModel):
    """
    Pydantic model representing a single publication.
    """

    day_folder: Path
    caption_text: str
    upload_time: datetime
    image_paths: List[Path]

    model_config = ConfigDict(arbitrary_types_allowed=True)

    @field_validator("caption_text", mode="before")
    def _validate_caption(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError(f"caption must be a string, got {type(v)}")
        if not v.strip():
            raise ValueError("caption cannot be empty or whitespace only")
        return v.strip()

    @field_validator("upload_time", mode="after")
    def _parse_upload_time(cls, v: Any) -> datetime:
        if isinstance(v, datetime):
            return v
        raise ValueError(f"upload_time must be a datetime object, got {type(v)}")

    @field_validator("image_paths", mode="before")
    def validate_image_paths(cls, v: Any) -> List[Path]:
        if not isinstance(v, list) or not v:
            raise ValueError("image_paths must be a non-empty list")
        valid_exts = {".png", ".jpg", ".jpeg"}
        paths = []
        for p in v:
            path = Path(p)
            if not path.is_file():
                raise ValueError(f"{path} is not a file")
            if path.suffix.lower() not in valid_exts:
                raise ValueError(f"{path} does not have a valid image extension")
            paths.append(path)
        return paths


def read_upload_time(day_folder: Path) -> datetime:
    """
    The `upload_time` of one `day_N` folder, from its `upload_times.txt`.
    A trailing `Z` means UTC; a time without offset is naive (local time).
    Raises `OSError`/`ValueError` when the file is missing or malformed.
    """
    return datetime.fromisoformat(
        (day_folder / "upload_times.txt")
        .read_text(encoding="utf-8")
        .strip()
        .replace("Z", "+00:00")
    )


def is_due(upload_time: datetime, now: datetime | None = None) -> bool:
    """True once `upload_time` has arrived by `now` (default: the current
    time). A naive time is local time."""
    if now is None:
        return upload_time <= datetime.now(upload_time.tzinfo)
    if upload_time.tzinfo is None:
        now = now.astimezone().replace(tzinfo=None)
    return upload_time <= now


def _pending_publications(publications: list[Publication]) -> list[Publication]:
    """Drop publications whose upload_time has already passed."""
    return [
        p for p in publications if p.upload_time >= datetime.now(p.upload_time.tzinfo)
    ]


def _iter_day_folders(
    root: Path, weeks: Collection[str] | None = None
) -> Iterator[Path]:
    """
    Yield day folders sorted by week then day, validating folder names.

    Accepts both the legacy `week_N` folder name and the real ISO-date week
    key (`YYYY-MM-DD`) this plan introduces, since `jobs run` never clears
    `outputs/` and both can be sitting under `publications/` at once. With
    `weeks`, only those week folders are walked — `None` (the default) walks
    every week folder, which is what `all run_all` relies on after it clears
    `outputs/` itself.
    """
    week_pattern = re.compile(r"^(week_\d+|\d{4}-\d{2}-\d{2})$")
    day_pattern = re.compile(r"^day_\d+$")

    for week_folder in sorted(p for p in root.iterdir() if p.is_dir()):
        if not week_pattern.match(week_folder.name):
            raise ValueError(f"Invalid week folder name: {week_folder.name}")
        if weeks is not None and week_folder.name not in weeks:
            continue
        for day_folder in sorted(p for p in week_folder.iterdir() if p.is_dir()):
            if not day_pattern.match(day_folder.name):
                raise ValueError(
                    f"Invalid day folder name: {day_folder.name} in {week_folder.name}"
                )
            yield day_folder


class PostingScheduler:
    def __init__(
        self,
        template_profiles: List[Profile],
        platform_name: Platform,
        publisher: Union[Type[MetaPublisher], Type[FanvueAPIPublisher]],
        resume: bool = False,
        weeks: Collection[str] | None = None,
        job_store: PublicationStore | None = None,
        wait_for_upload_time: bool = True,
        holds: Callable[[Path], str | None] | None = None,
    ):
        self.platform_name = platform_name
        self.template_profiles = template_profiles
        self.publisher = publisher
        self.resume = resume
        # Restrict to these week folders only (e.g. the one `jobs run` just
        # planned). `None` reads every week folder under `publications/`,
        # which is what the `all run_all`/`pipeline.py` fallback path needs.
        self.weeks = weeks
        # Per-day publishing record (only `jobs run` passes one). With it,
        # days already `published` are skipped and every attempt is recorded
        # (`publishing` before the API call, `published`/`failed` after), so
        # a re-run never publishes a day twice and never drops one. A day
        # left `publishing` or `failed` is retried. `None` keeps the
        # stateless behavior of `all run_all`/`meta schedule`/`fanvue schedule`.
        self.job_store = job_store
        # Meta has no scheduling API, so each day is posted at its
        # `upload_time`. `True` sleeps until then, one day after another, for
        # the whole week. `False` posts only the days already due and leaves
        # the later ones for a later run, so a caller that runs periodically
        # never blocks for days. Fanvue ignores it: it sends the whole week
        # at once with `publishAt`.
        self.wait_for_upload_time = wait_for_upload_time
        # Whether a day folder must not be published yet (one of its images
        # waits for a human approval or is still being generated; only the
        # jobs DAG passes it). Asked again
        # right before each Meta publication: the wait for its time can last
        # hours, and an image may be asked about meanwhile.
        self.holds = holds

    async def upload(self) -> None:
        results = await asyncio.gather(
            *(self._upload_profile(profile) for profile in self.template_profiles),
            return_exceptions=True,
        )
        for profile, result in zip(self.template_profiles, results):
            if isinstance(result, Exception):
                logger.error("Failed to process profile {}: {}", profile.name, result)

    async def _upload_profile(self, profile: Profile) -> None:
        outputs = profile.platform_info[self.platform_name].outputs_path

        pub_root = Path(outputs) / "publications"
        # TODO: should be this included in the Profile class?
        if not pub_root.exists():
            raise FileNotFoundError(f"No publications folder for {profile}")

        publications = []
        for day_folder in _iter_day_folders(pub_root, self.weeks):
            try:
                caption_text: str = (
                    (day_folder / "captions.txt").read_text(encoding="utf-8").strip()
                )

                upload_time: datetime = read_upload_time(day_folder)

                image_paths: List[Path] = (
                    list(day_folder.glob("*.png"))
                    + list(day_folder.glob("*.jpg"))
                    + list(day_folder.glob("*.jpeg"))
                )

                # Let Pydantic handle all validation
                publications.append(
                    Publication(
                        day_folder=day_folder,  # This Path variable is used for logging stuff in the terminal
                        caption_text=caption_text,
                        upload_time=upload_time,
                        image_paths=image_paths,
                    )
                )
            except (FileNotFoundError, ValueError, ValidationError) as err:
                logger.error(f"Failed to create publication for {day_folder}: {err}")
                continue

        if self.resume:
            pending_publications = _pending_publications(publications)
            skipped = len(publications) - len(pending_publications)
            if skipped:
                logger.info(
                    f"[resume] Skipping {skipped} already-past-due day(s) for {profile.name}"
                )
            publications = pending_publications

        if self.job_store is not None:
            publications = self._drop_published(profile, publications)
        publications = self._drop_held(profile, publications)

        if self.platform_name == Platform.FANVUE:
            try:
                await self._upload_via_fanvue_api(
                    publications,
                    cast(Type[FanvueAPIPublisher], self.publisher),
                    profile,
                )
            except Exception as e:
                logger.error("Failed to upload via Fanvue API: {}", e)
        elif self.platform_name == Platform.META:
            await self._upload_via_api(
                publications,
                cast(Type[MetaPublisher], self.publisher),
                profile,
            )
        else:
            raise NotImplementedError(f"Unsupported platform: {self.platform_name}")

    def _drop_held(
        self, profile: Profile, publications: list[Publication]
    ) -> list[Publication]:
        return [pub for pub in publications if not self._held(profile, pub)]

    def _held(self, profile: Profile, pub: Publication) -> bool:
        reason = self.holds(pub.day_folder) if self.holds is not None else None
        if not reason:
            return False
        logger.info(
            "[{}] {} {}/{} {}; not publishing it yet",
            self.platform_name,
            profile.name,
            pub.day_folder.parent.name,
            pub.day_folder.name,
            reason,
        )
        return True

    def _drop_published(
        self, profile: Profile, publications: list[Publication]
    ) -> list[Publication]:
        assert self.job_store is not None
        published: dict[str, set[str]] = {}
        pending = []
        for pub in publications:
            week = pub.day_folder.parent.name
            if week not in published:
                published[week] = self.job_store.published_days(
                    profile.name, self.platform_name, week
                )
            if pub.day_folder.name in published[week]:
                logger.info(
                    "[{}] {} {}/{} already published; skipping",
                    self.platform_name,
                    profile.name,
                    week,
                    pub.day_folder.name,
                )
                continue
            pending.append(pub)
        return pending

    def _existing_post(self, profile: Profile, pub: Publication) -> str | None:
        """The post a day not published (any more) already has on the
        platform: a re-plan replaced it after it was sent (`outdated`), or an
        update of it failed or was cut off. That post is updated, never
        joined by a second one."""
        if self.job_store is None:
            return None
        row = self.job_store.publication(
            profile.name,
            self.platform_name,
            pub.day_folder.parent.name,
            pub.day_folder.name,
        )
        return row["platform_post_id"] if row else None

    def _went_out(self, profile: Profile, pub: Publication) -> bool:
        """Whether the post a re-plan outdated is out by now, or less than
        `FANVUE_EDIT_MARGIN` from it (`goes_out_at`, recorded when it was
        outdated): only a post still scheduled is updated."""
        if self.job_store is None:
            return False
        row = self.job_store.publication(
            profile.name,
            self.platform_name,
            pub.day_folder.parent.name,
            pub.day_folder.name,
        )
        if row is None or row["goes_out_at"] is None:
            return False
        goes_out_at = datetime.fromisoformat(row["goes_out_at"])
        return goes_out_at <= datetime.now(timezone.utc) + FANVUE_EDIT_MARGIN

    def _record_publishing(self, profile: Profile, pub: Publication) -> None:
        if self.job_store is not None:
            self.job_store.mark_publishing(
                profile.name,
                self.platform_name,
                pub.day_folder.parent.name,
                pub.day_folder.name,
            )

    def _record_published(
        self,
        profile: Profile,
        pub: Publication,
        response: Any,
        forget_goes_out_at: bool = False,
    ) -> None:
        if self.job_store is not None:
            self.job_store.mark_published(
                profile.name,
                self.platform_name,
                pub.day_folder.parent.name,
                pub.day_folder.name,
                platform_post_id=_platform_post_id(response),
                forget_goes_out_at=forget_goes_out_at,
            )

    def _record_failed(self, profile: Profile, pub: Publication, error: str) -> None:
        if self.job_store is not None:
            self.job_store.mark_publication_failed(
                profile.name,
                self.platform_name,
                pub.day_folder.parent.name,
                pub.day_folder.name,
                error,
            )

    async def _upload_via_api(
        self,
        publications: list[Publication],
        client_class: Type[MetaPublisher],
        profile: Profile,
    ) -> None:
        """
        Uses Meta's graph API to upload publications.
        """
        client = client_class(profile)

        for pub in publications:
            if not self.wait_for_upload_time and not is_due(pub.upload_time):
                logger.info(
                    "[{}] {} not due until {}; left for a later run",
                    self.platform_name,
                    pub.day_folder,
                    pub.upload_time.isoformat(),
                )
                continue
            logger.info(
                f"Uploading {pub.day_folder.name} via API on {self.platform_name}"
            )
            # We have to wait anyway since Instagram does not have a built-in api for scheduling
            await self._wait_for_time(pub.upload_time)
            if self._held(profile, pub):
                continue

            self._record_publishing(profile, pub)
            try:
                meta_resp = await client.upload_publication(
                    pub.image_paths,
                    pub.caption_text,
                    pub.upload_time,
                )
                logger.debug(f"Meta response: {meta_resp}")

            except Exception as err:
                logger.error(f"API upload failed for {pub.day_folder}: {err}")
                self._record_failed(profile, pub, _error_message(err))
                continue
            self._record_published(profile, pub, meta_resp)

    async def _wait_for_time(self, scheduled: datetime) -> None:
        """
        Sleep until scheduled time.
        """
        now = datetime.now(scheduled.tzinfo)
        delay = (scheduled - now).total_seconds()

        if delay > 0:
            logger.info(
                f"[{self.platform_name}] Sleeping for {delay:.0f}s until {scheduled.isoformat()}"
            )
            await asyncio.sleep(delay)
        else:
            logger.info(
                f"[{self.platform_name}] Scheduled time has already passed. Continuing without sleep..."
            )

    async def _upload_via_fanvue_api(
        self,
        publications: list[Publication],
        client_class: Type[FanvueAPIPublisher],
        profile: Profile,
    ) -> None:
        """Upload via Fanvue OAuth API with multiple images as single carousel post."""

        # Create API client
        client = client_class(profile)

        for pub in publications:
            # Convert datetime to ISO 8601 string with 'Z' suffix (Fanvue requirement)
            # Fanvue API requires format: YYYY-MM-DDTHH:MM:SSZ
            utc_time = pub.upload_time.astimezone(timezone.utc)
            publish_at: str | None = utc_time.strftime("%Y-%m-%dT%H:%M:%SZ")

            # Fanvue documents publishAt as a future time, so a day whose
            # upload time already passed (e.g. a week planned late with
            # `jobs run --start-week`) is published now instead, the same way
            # Meta's `_wait_for_time` publishes it without sleeping.
            if utc_time <= datetime.now(timezone.utc):
                logger.info(
                    f"Upload time {publish_at} for {pub.day_folder.name} has "
                    "already passed; publishing it now via Fanvue API"
                )
                publish_at = None
            else:
                logger.info(
                    f"Scheduling {pub.day_folder.name} via Fanvue API for {publish_at}"
                )

            post_uuid = self._existing_post(profile, pub)
            if post_uuid is not None and self._went_out(profile, pub):
                logger.warning(
                    "Fanvue post {} of {} went out before its replacement was "
                    "ready; leaving it as it is",
                    post_uuid,
                    pub.day_folder,
                )
                self._record_published(profile, pub, {"uuid": post_uuid})
                continue
            self._record_publishing(profile, pub)
            for attempt in range(1, FANVUE_UPLOAD_MAX_ATTEMPTS + 1):
                try:
                    if post_uuid is not None:
                        try:
                            fanvue_resp = await self._update_fanvue_post(
                                client, post_uuid, pub, publish_at
                            )
                        except PostNotFoundError:
                            logger.warning(
                                "Fanvue post {} of {} no longer exists; "
                                "creating a new one",
                                post_uuid,
                                pub.day_folder,
                            )
                            post_uuid = None
                    if post_uuid is None:
                        fanvue_resp = await client.post_publication_batch(
                            pub.image_paths, pub.caption_text, publish_at
                        )
                except Exception as err:
                    message = _error_message(err)
                    if attempt == FANVUE_UPLOAD_MAX_ATTEMPTS:
                        self._record_failed(profile, pub, message)
                        logger.error(
                            "API upload failed for {} after {} attempts: {}",
                            pub.day_folder,
                            FANVUE_UPLOAD_MAX_ATTEMPTS,
                            message,
                        )
                    else:
                        delay = FANVUE_UPLOAD_RETRY_BACKOFF_SECONDS * attempt
                        logger.warning(
                            "API upload attempt {}/{} failed for {}: {} — retrying in {:.0f}s",
                            attempt,
                            FANVUE_UPLOAD_MAX_ATTEMPTS,
                            pub.day_folder,
                            message,
                            delay,
                        )
                        await asyncio.sleep(delay)
                    continue
                # Outside the `try`, so a failure to record the success can
                # never be mistaken for a failed upload and post it again.
                # The post now goes out at the day's own time.
                self._record_published(
                    profile, pub, fanvue_resp, forget_goes_out_at=True
                )
                break

    async def _update_fanvue_post(
        self,
        client: FanvueAPIPublisher,
        post_uuid: str,
        pub: Publication,
        publish_at: str | None,
    ) -> dict[str, Any]:
        logger.info(
            "Updating Fanvue post {} with the re-planned {}", post_uuid, pub.day_folder
        )
        return await update_fanvue_publication(
            client, post_uuid, pub.image_paths, pub.caption_text, publish_at
        )
