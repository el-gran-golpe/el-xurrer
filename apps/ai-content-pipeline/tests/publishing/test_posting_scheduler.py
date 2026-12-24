import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.jobs.store import JobStore
from ai_content_pipeline.publishing.posting_scheduler import (
    PostingScheduler,
    _iter_day_folders,
    _pending_publications,
)


def _profile(name):
    return SimpleNamespace(name=name)


@pytest.mark.asyncio
async def test_upload_processes_profiles_concurrently(monkeypatch):
    profiles = [_profile("a"), _profile("b"), _profile("c")]
    delay = 0.05

    async def fake_upload_profile(self, profile):
        await asyncio.sleep(delay)

    monkeypatch.setattr(PostingScheduler, "_upload_profile", fake_upload_profile)

    scheduler = PostingScheduler(
        template_profiles=profiles,
        platform_name=Platform.META,
        publisher=object,
    )

    start = time.monotonic()
    await scheduler.upload()
    elapsed = time.monotonic() - start

    # Sequential execution would take ~3 * delay; concurrent stays near 1 * delay.
    assert elapsed < delay * len(profiles)


@pytest.mark.asyncio
async def test_upload_isolates_one_profile_failure_from_the_rest(monkeypatch):
    profiles = [_profile("failing"), _profile("ok")]
    processed = []

    async def fake_upload_profile(self, profile):
        if profile.name == "failing":
            raise RuntimeError("boom")
        processed.append(profile.name)

    monkeypatch.setattr(PostingScheduler, "_upload_profile", fake_upload_profile)

    scheduler = PostingScheduler(
        template_profiles=profiles,
        platform_name=Platform.META,
        publisher=object,
    )

    await scheduler.upload()

    assert processed == ["ok"]


def test_pending_publications_skips_past_due():
    now = datetime.now(timezone.utc)
    past = SimpleNamespace(upload_time=now - timedelta(days=1))
    future = SimpleNamespace(upload_time=now + timedelta(hours=1))

    assert _pending_publications([past, future]) == [future]


def _make_week_folder(root: Path, week_name: str, days: int = 1) -> None:
    for day in range(1, days + 1):
        (root / week_name / f"day_{day}").mkdir(parents=True)


def test_iter_day_folders_accepts_both_iso_and_legacy_week_names(tmp_path: Path):
    _make_week_folder(tmp_path, "week_1")
    _make_week_folder(tmp_path, "2026-10-12")

    folders = list(_iter_day_folders(tmp_path))

    assert {f.parent.name for f in folders} == {"week_1", "2026-10-12"}


def test_iter_day_folders_rejects_an_invalid_week_name(tmp_path: Path):
    (tmp_path / "not_a_week").mkdir()

    with pytest.raises(ValueError, match="Invalid week folder name"):
        list(_iter_day_folders(tmp_path))


def test_iter_day_folders_with_weeks_only_yields_those_weeks(tmp_path: Path):
    _make_week_folder(tmp_path, "week_1")
    _make_week_folder(tmp_path, "2026-10-12")
    _make_week_folder(tmp_path, "2026-10-19")

    folders = list(_iter_day_folders(tmp_path, weeks={"2026-10-12"}))

    assert {f.parent.name for f in folders} == {"2026-10-12"}


@pytest.mark.asyncio
async def test_upload_profile_only_reads_the_requested_weeks(monkeypatch, tmp_path):
    outputs = tmp_path / "outputs"
    pub_root = outputs / "publications"
    for week_name in ("week_1", "2026-10-12"):
        day = pub_root / week_name / "day_1"
        day.mkdir(parents=True)
        (day / "captions.txt").write_text("hi", encoding="utf-8")
        (day / "upload_times.txt").write_text("2099-01-01T00:00:00Z", encoding="utf-8")
        (day / "pic.jpeg").write_bytes(b"jpeg")

    profile = SimpleNamespace(
        name="haru",
        platform_info={Platform.META: SimpleNamespace(outputs_path=outputs)},
    )

    seen_day_folders: list[Path] = []

    async def fake_upload_via_api(self, publications, client_class, profile):
        seen_day_folders.extend(p.day_folder for p in publications)

    monkeypatch.setattr(PostingScheduler, "_upload_via_api", fake_upload_via_api)

    scheduler = PostingScheduler(
        template_profiles=[profile],
        platform_name=Platform.META,
        publisher=object,
        weeks={"2026-10-12"},
    )
    await scheduler._upload_profile(profile)

    assert [f.parent.name for f in seen_day_folders] == ["2026-10-12"]


@pytest.mark.asyncio
async def test_fanvue_publishes_a_past_due_day_now_and_schedules_a_future_one():
    """
    Fanvue documents publishAt as a future time: a day whose upload time has
    already passed is sent without one (published immediately) instead.
    """
    sent: list[str | None] = []

    class FakeFanvueClient:
        def __init__(self, profile):
            pass

        async def post_publication_batch(self, image_paths, caption, publish_at):
            sent.append(publish_at)

    past = datetime.now(timezone.utc) - timedelta(hours=1)
    future = datetime(2099, 1, 1, 18, 0, tzinfo=timezone.utc)
    publications = [
        SimpleNamespace(
            day_folder=Path(f"day_{i}"),
            upload_time=upload_time,
            image_paths=[Path("pic.jpeg")],
            caption_text="hi",
        )
        for i, upload_time in enumerate((past, future), start=1)
    ]
    scheduler = PostingScheduler(
        template_profiles=[],
        platform_name=Platform.FANVUE,
        publisher=FakeFanvueClient,
    )

    await scheduler._upload_via_fanvue_api(
        publications, FakeFanvueClient, _profile("haru")
    )

    assert sent == [None, "2099-01-01T18:00:00Z"]


# ---------------- job_store: never publish a day twice, never lose one ----------------

WEEK = "2026-10-12"


def _publication(week: str, day: int, upload_time: datetime) -> SimpleNamespace:
    return SimpleNamespace(
        day_folder=Path("publications") / week / f"day_{day}",
        upload_time=upload_time,
        image_paths=[Path("pic.jpeg")],
        caption_text=f"caption {day}",
    )


def _write_week(outputs: Path, week: str, upload_times: list[str]) -> None:
    for day, upload_time in enumerate(upload_times, start=1):
        folder = outputs / "publications" / week / f"day_{day}"
        folder.mkdir(parents=True)
        (folder / "captions.txt").write_text(f"caption {day}", encoding="utf-8")
        (folder / "upload_times.txt").write_text(upload_time, encoding="utf-8")
        (folder / "pic.jpeg").write_bytes(b"jpeg")


class FakeMetaClient:
    """Stands in for MetaPublisher: records calls, never touches the network."""

    calls: list[str] = []
    fail_captions: set[str] = set()

    def __init__(self, profile):
        pass

    async def upload_publication(self, image_paths, caption, upload_time):
        FakeMetaClient.calls.append(caption)
        if caption in FakeMetaClient.fail_captions:
            raise RuntimeError("meta is down")
        return {"instagram": {"id": f"ig-{caption}", "status": "published"}}


class FakeFanvueClient:
    """Stands in for FanvueAPIPublisher: records calls, never touches the network."""

    calls: list[str] = []
    fail_captions: set[str] = set()

    def __init__(self, profile):
        pass

    async def post_publication_batch(self, image_paths, caption, publish_at):
        FakeFanvueClient.calls.append(caption)
        if caption in FakeFanvueClient.fail_captions:
            raise RuntimeError("fanvue is down")
        return {"uuid": f"fv-{caption}"}


@pytest.fixture(autouse=True)
def _reset_fake_clients(monkeypatch):
    for fake in (FakeMetaClient, FakeFanvueClient):
        fake.calls = []
        fake.fail_captions = set()
    monkeypatch.setattr(
        "ai_content_pipeline.publishing.posting_scheduler."
        "FANVUE_UPLOAD_RETRY_BACKOFF_SECONDS",
        0,
    )


@pytest.mark.asyncio
async def test_upload_skips_days_the_job_store_already_has_as_published(tmp_path):
    outputs = tmp_path / "outputs"
    _write_week(outputs, WEEK, ["2000-01-01T10:00:00Z", "2000-01-02T10:00:00Z"])
    profile = SimpleNamespace(
        name="haru",
        platform_info={Platform.META: SimpleNamespace(outputs_path=outputs)},
    )
    store = JobStore(":memory:")
    store.mark_published("haru", Platform.META, WEEK, "day_1", "ig-old")

    await PostingScheduler(
        template_profiles=[profile],
        platform_name=Platform.META,
        publisher=FakeMetaClient,
        weeks={WEEK},
        job_store=store,
    ).upload()

    assert FakeMetaClient.calls == ["caption 2"]
    assert store.publication("haru", Platform.META, WEEK, "day_1")[
        "platform_post_id"
    ] == ("ig-old")
    assert store.published_days("haru", Platform.META, WEEK) == {"day_1", "day_2"}


@pytest.mark.asyncio
async def test_meta_publishes_every_overdue_day_in_order_and_records_each_id():
    store = JobStore(":memory:")
    past = datetime.now(timezone.utc) - timedelta(days=2)
    publications = [
        _publication(WEEK, day, past + timedelta(days=day)) for day in (1, 2)
    ]
    scheduler = PostingScheduler(
        template_profiles=[],
        platform_name=Platform.META,
        publisher=FakeMetaClient,
        job_store=store,
    )

    await scheduler._upload_via_api(publications, FakeMetaClient, _profile("haru"))

    assert FakeMetaClient.calls == ["caption 1", "caption 2"]
    for day in ("day_1", "day_2"):
        row = store.publication("haru", Platform.META, WEEK, day)
        assert row["status"] == "published"
        assert row["platform_post_id"] == f"ig-caption {day[-1]}"
        assert row["attempts"] == 1


@pytest.mark.asyncio
async def test_meta_records_a_failed_day_and_keeps_publishing_the_rest():
    store = JobStore(":memory:")
    FakeMetaClient.fail_captions = {"caption 1"}
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    publications = [_publication(WEEK, day, past) for day in (1, 2)]
    scheduler = PostingScheduler(
        template_profiles=[],
        platform_name=Platform.META,
        publisher=FakeMetaClient,
        job_store=store,
    )

    await scheduler._upload_via_api(publications, FakeMetaClient, _profile("haru"))

    failed = store.publication("haru", Platform.META, WEEK, "day_1")
    assert failed["status"] == "failed"
    assert "meta is down" in failed["error"]
    assert store.published_days("haru", Platform.META, WEEK) == {"day_2"}


@pytest.mark.asyncio
async def test_a_day_left_publishing_or_failed_is_retried(tmp_path):
    """At least once: a run killed between the API call and `published`
    leaves `publishing`, and that day is published again rather than lost."""
    outputs = tmp_path / "outputs"
    _write_week(outputs, WEEK, ["2000-01-01T10:00:00Z", "2000-01-02T10:00:00Z"])
    profile = SimpleNamespace(
        name="haru",
        platform_info={Platform.META: SimpleNamespace(outputs_path=outputs)},
    )
    store = JobStore(":memory:")
    store.mark_publishing("haru", Platform.META, WEEK, "day_1")
    store.mark_publishing("haru", Platform.META, WEEK, "day_2")
    store.mark_publication_failed("haru", Platform.META, WEEK, "day_2", "boom")

    await PostingScheduler(
        template_profiles=[profile],
        platform_name=Platform.META,
        publisher=FakeMetaClient,
        weeks={WEEK},
        job_store=store,
    ).upload()

    assert FakeMetaClient.calls == ["caption 1", "caption 2"]
    assert store.published_days("haru", Platform.META, WEEK) == {"day_1", "day_2"}
    assert store.publication("haru", Platform.META, WEEK, "day_1")["attempts"] == 2


@pytest.mark.asyncio
async def test_fanvue_records_the_post_uuid_and_a_day_that_exhausts_its_retries():
    store = JobStore(":memory:")
    FakeFanvueClient.fail_captions = {"caption 2"}
    future = datetime(2099, 1, 1, 18, 0, tzinfo=timezone.utc)
    publications = [_publication(WEEK, day, future) for day in (1, 2)]
    scheduler = PostingScheduler(
        template_profiles=[],
        platform_name=Platform.FANVUE,
        publisher=FakeFanvueClient,
        job_store=store,
    )

    await scheduler._upload_via_fanvue_api(
        publications, FakeFanvueClient, _profile("haru")
    )

    assert FakeFanvueClient.calls == ["caption 1"] + ["caption 2"] * 3
    published = store.publication("haru", Platform.FANVUE, WEEK, "day_1")
    assert published["platform_post_id"] == "fv-caption 1"
    failed = store.publication("haru", Platform.FANVUE, WEEK, "day_2")
    assert failed["status"] == "failed"
    assert failed["attempts"] == 1
    assert "fanvue is down" in failed["error"]


@pytest.mark.asyncio
async def test_without_a_job_store_every_day_is_still_published(tmp_path):
    """`all run_all`, `meta schedule` and `fanvue schedule` pass no job_store
    and keep today's behavior."""
    outputs = tmp_path / "outputs"
    _write_week(outputs, WEEK, ["2000-01-01T10:00:00Z", "2000-01-02T10:00:00Z"])
    profile = SimpleNamespace(
        name="haru",
        platform_info={Platform.FANVUE: SimpleNamespace(outputs_path=outputs)},
    )

    await PostingScheduler(
        template_profiles=[profile],
        platform_name=Platform.FANVUE,
        publisher=FakeFanvueClient,
    ).upload()

    assert FakeFanvueClient.calls == ["caption 1", "caption 2"]


# ---------------- re-planned Fanvue days: update the post, never a second one ----------------


@pytest.fixture
def fanvue_updates(monkeypatch):
    """Fakes `update_fanvue_publication`: records each update and answers
    with the post, or raises what `errors` holds for that post."""
    from ai_content_pipeline.publishing import posting_scheduler

    calls: list[tuple[str, list[str], str, str | None]] = []
    errors: dict[str, Exception] = {}

    async def update(client, post_uuid, image_paths, caption, publish_at):
        calls.append((post_uuid, [p.name for p in image_paths], caption, publish_at))
        if post_uuid in errors:
            raise errors[post_uuid]
        return {"uuid": post_uuid}

    monkeypatch.setattr(posting_scheduler, "update_fanvue_publication", update)
    return SimpleNamespace(calls=calls, errors=errors)


def _fanvue_week(
    tmp_path, store: JobStore, goes_out_at: datetime | None = None
) -> SimpleNamespace:
    outputs = tmp_path / "outputs"
    _write_week(outputs, WEEK, ["2099-01-01T18:00:00Z", "2099-01-02T18:00:00Z"])
    store.mark_publishing("haru", Platform.FANVUE, WEEK, "day_1")
    store.mark_published("haru", Platform.FANVUE, WEEK, "day_1", "fv-1")
    store.mark_outdated("haru", Platform.FANVUE, WEEK, "day_1", goes_out_at)
    return SimpleNamespace(
        name="haru",
        platform_info={Platform.FANVUE: SimpleNamespace(outputs_path=outputs)},
    )


async def _schedule_fanvue(profile, store) -> None:
    await PostingScheduler(
        template_profiles=[profile],
        platform_name=Platform.FANVUE,
        publisher=FakeFanvueClient,
        weeks={WEEK},
        job_store=store,
    ).upload()


@pytest.mark.asyncio
async def test_a_replanned_fanvue_day_updates_its_post_instead_of_creating_one(
    tmp_path, fanvue_updates
):
    store = JobStore(":memory:")
    profile = _fanvue_week(tmp_path, store)

    await _schedule_fanvue(profile, store)

    assert fanvue_updates.calls == [
        ("fv-1", ["pic.jpeg"], "caption 1", "2099-01-01T18:00:00Z")
    ]
    assert FakeFanvueClient.calls == ["caption 2"]  # day 2 had no post yet
    updated = store.publication("haru", Platform.FANVUE, WEEK, "day_1")
    assert (updated["status"], updated["platform_post_id"], updated["attempts"]) == (
        "published",
        "fv-1",
        2,
    )
    assert store.published_days("haru", Platform.FANVUE, WEEK) == {"day_1", "day_2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes_ahead", [-60, 30], ids=["out", "about_to_go_out"])
async def test_a_replanned_fanvue_day_whose_old_post_went_out_is_left_as_it_is(
    tmp_path, fanvue_updates, minutes_ahead
):
    """Only a post still scheduled is updated. One whose time came while its
    replacement was being made (or is less than `FANVUE_EDIT_MARGIN` away,
    uploading the new media takes a while) is out as it was: it is neither
    edited nor joined by a second post, and its day counts as published."""
    store = JobStore(":memory:")
    profile = _fanvue_week(
        tmp_path,
        store,
        goes_out_at=datetime.now(timezone.utc) + timedelta(minutes=minutes_ahead),
    )

    await _schedule_fanvue(profile, store)

    assert fanvue_updates.calls == []
    assert FakeFanvueClient.calls == ["caption 2"]
    row = store.publication("haru", Platform.FANVUE, WEEK, "day_1")
    assert (row["status"], row["platform_post_id"]) == ("published", "fv-1")
    assert row["goes_out_at"] is not None  # what keeps it out of later re-plans
    assert store.published_days("haru", Platform.FANVUE, WEEK) == {"day_1", "day_2"}


@pytest.mark.asyncio
async def test_a_hold_that_answers_false_holds_nothing(tmp_path):
    """`holds` answers why a day waits, or nothing; a `False` is nothing too."""
    store = JobStore(":memory:")
    profile = _fanvue_week(tmp_path, store)

    await PostingScheduler(
        template_profiles=[profile],
        platform_name=Platform.FANVUE,
        publisher=FakeFanvueClient,
        weeks={WEEK},
        holds=lambda day_folder: False,
    ).upload()

    assert FakeFanvueClient.calls == ["caption 1", "caption 2"]


@pytest.mark.asyncio
async def test_a_replanned_fanvue_day_whose_old_post_is_still_ahead_is_updated(
    tmp_path, fanvue_updates
):
    store = JobStore(":memory:")
    profile = _fanvue_week(
        tmp_path, store, goes_out_at=datetime.now(timezone.utc) + timedelta(hours=3)
    )

    await _schedule_fanvue(profile, store)

    assert [call[0] for call in fanvue_updates.calls] == ["fv-1"]
    assert FakeFanvueClient.calls == ["caption 2"]
    # The post now goes out at the day's new time, which a later re-plan reads
    # from the day folder: the old one would freeze the day for nothing.
    row = store.publication("haru", Platform.FANVUE, WEEK, "day_1")
    assert (row["status"], row["goes_out_at"]) == ("published", None)


@pytest.mark.asyncio
async def test_a_replanned_fanvue_day_whose_post_is_gone_gets_a_new_post(
    tmp_path, fanvue_updates
):
    from fanvue_api_client.posts import PostNotFoundError

    store = JobStore(":memory:")
    profile = _fanvue_week(tmp_path, store)
    fanvue_updates.errors["fv-1"] = PostNotFoundError("gone", status_code=404)

    await _schedule_fanvue(profile, store)

    assert [call[0] for call in fanvue_updates.calls] == ["fv-1"]
    assert FakeFanvueClient.calls == ["caption 1", "caption 2"]
    row = store.publication("haru", Platform.FANVUE, WEEK, "day_1")
    assert (row["status"], row["platform_post_id"]) == ("published", "fv-caption 1")


@pytest.mark.asyncio
async def test_a_failing_update_is_retried_as_an_update_and_keeps_the_post_id(
    tmp_path, fanvue_updates
):
    from fanvue_api_client.posts import PostUpdateError

    store = JobStore(":memory:")
    profile = _fanvue_week(tmp_path, store)
    fanvue_updates.errors["fv-1"] = PostUpdateError("fanvue is down", 503)

    await _schedule_fanvue(profile, store)

    assert [call[0] for call in fanvue_updates.calls] == ["fv-1"] * 3
    assert FakeFanvueClient.calls == ["caption 2"]
    row = store.publication("haru", Platform.FANVUE, WEEK, "day_1")
    assert (row["status"], row["platform_post_id"]) == ("failed", "fv-1")
    assert "fanvue is down" in row["error"]


@pytest.mark.asyncio
async def test_a_past_due_replanned_fanvue_day_is_updated_without_a_publish_time(
    tmp_path, fanvue_updates
):
    store = JobStore(":memory:")
    profile = _fanvue_week(tmp_path, store)
    day_1 = profile.platform_info[Platform.FANVUE].outputs_path / "publications"
    (day_1 / WEEK / "day_1" / "upload_times.txt").write_text(
        "2000-01-01T18:00:00Z", encoding="utf-8"
    )

    await _schedule_fanvue(profile, store)

    assert fanvue_updates.calls == [("fv-1", ["pic.jpeg"], "caption 1", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_at", ["2099-01-01T18:00:00Z", None])
async def test_update_fanvue_publication_uploads_new_media_then_patches_the_post(
    monkeypatch, tmp_path, publish_at
):
    """With no publish time (the day's new time has passed) the post goes
    out now, as a new post would, instead of keeping its old time."""
    from ai_content_pipeline.config import settings
    from ai_content_pipeline.publishing import posting_scheduler

    uploads: list[tuple[str, str]] = []
    patches: list[dict] = []

    async def upload_media(path, access_token):
        uploads.append((path.name, access_token))
        return f"m-{path.stem}"

    async def update_post(api_base_url, post_uuid, access_token, **fields):
        patches.append(
            {"url": api_base_url, "uuid": post_uuid, "token": access_token, **fields}
        )
        return {"uuid": post_uuid}

    class TokenManager:
        async def ensure_valid_token(self):
            return "token"

    monkeypatch.setattr(posting_scheduler, "upload_media", upload_media)
    monkeypatch.setattr(posting_scheduler, "update_post", update_post)
    client = SimpleNamespace(token_manager=TokenManager())

    result = await posting_scheduler.update_fanvue_publication(
        client,
        "fv-1",
        [tmp_path / "a.jpeg", tmp_path / "b.jpeg"],
        "new caption",
        publish_at,
    )

    assert result == {"uuid": "fv-1"}
    assert uploads == [("a.jpeg", "token"), ("b.jpeg", "token")]
    assert patches == [
        {
            "url": settings.fanvue_api_base_url,
            "uuid": "fv-1",
            "token": "token",
            "text": "new caption",
            "media_uuids": ["m-a", "m-b"],
            "publish_at": publish_at,
            "publish_now": publish_at is None,
        }
    ]
