import json
from datetime import date, timedelta

import pytest

from ai_content_pipeline.domain.story import Arc
from ai_content_pipeline.domain.types import Platform, Profile
from conftest import (
    make_chapter,
    make_chapter_brief,
    make_week_brief,
    repository_for,
    write_arc,
    write_chapter,
    write_chapter_brief,
    write_persona,
    write_week_brief,
)
from ai_content_pipeline.planning import story_manager as story_manager_module
from ai_content_pipeline.planning.story_manager import (
    StoryGenerationFailedError,
    StoryManager,
)

ARC_REPLY = {
    "title": "A new season",
    "premise": "premise text",
    "goal": "goal text",
    "conflict": "conflict text",
    "starting_point": "start text",
    "ending_point": "end text",
    "summary": "summary text",
}


def _chapter_brief_reply(weeks: int = 1, title: str = "A chapter") -> dict:
    return {
        "title": title,
        "goal": "chapter goal",
        "conflict": "chapter conflict",
        "starting_point": "chapter start",
        "ending_point": "chapter end",
        "arc_part": "the opening of the arc",
        "summary": "chapter summary",
        "week_summaries": [f"week {i} summary" for i in range(weeks)],
    }


def _chapter_week_reply(start_week: str, week_index: int) -> dict:
    """A valid `ChapterWeekDays`-shaped reply for week `week_index` (0-based)
    of a chapter starting `start_week`. Day content is deterministic and
    distinct per absolute day index (`week_index * 7 + i`), so tests can
    assert on it (e.g. continuity between weeks)."""
    week_start = date.fromisoformat(start_week) + timedelta(weeks=week_index)
    return {
        "days": [
            {
                "date": (week_start + timedelta(days=i)).isoformat(),
                "situation": f"situation {week_index * 7 + i}",
                "angles": {
                    "meta": f"meta {week_index * 7 + i}",
                    "fanvue": f"fanvue {week_index * 7 + i}",
                },
            }
            for i in range(7)
        ],
    }


def _set_chapter_replies(start_week: str, weeks: int = 1, **outline_kwargs) -> None:
    """Populates `FakeBaseLLM.replies` with a valid outline reply plus one
    valid week-days reply per week, matching `plan_chapter`'s call sequence
    (one outline call, then one call per week, in order)."""
    FakeBaseLLM.replies["chapter_brief"] = [
        _chapter_brief_reply(weeks, **outline_kwargs)
    ]
    for week_index in range(weeks):
        FakeBaseLLM.replies[f"chapter_week_{week_index}"] = [
            _chapter_week_reply(start_week, week_index)
        ]


class FakeModelRouter:
    excluded: list[tuple[str, str]] = []
    fallback_only_calls: int = 0

    def __init__(self, **kwargs):
        self.last_model: tuple[str, str] | None = ("openrouter", "some-model")

    def initialize_model_classifiers(self, **kwargs):
        pass

    def exclude_model(self, provider_id: str, identifier: str) -> None:
        FakeModelRouter.excluded.append((provider_id, identifier))

    def use_fallback_only(self) -> None:
        FakeModelRouter.fallback_only_calls += 1


class FakeBaseLLM:
    """
    Replies and failures are keyed by the first prompt's `cache_key`
    ("arc", "chapter_brief", or "chapter_week_{i}"), since `plan_chapter`
    now makes several distinct calls (one outline, one per week) instead of
    one, each needing its own reply shape and its own ability to fail then
    retry independently.

    `replies[key]` is a list: with more than one entry, each call for that
    key pops the front one until only one is left, which then repeats for
    any further call — lets a test script "first reply invalid, second
    reply valid" without needing to raise an exception.
    """

    instances: list["FakeBaseLLM"] = []
    replies: dict[str, list[dict]] = {}
    fail_times: dict[str, int] = {}
    call_count: dict[str, int] = {}

    def __init__(
        self, prompts, previous_storyline, platform_name, model_router, week_start
    ):
        self.prompts = prompts
        self.previous_storyline = previous_storyline
        self.platform_name = platform_name
        self.model_router = model_router
        self.week_start = week_start
        self.cache_key = prompts[0].cache_key
        FakeBaseLLM.instances.append(self)

    def generate_dict_from_prompts(self) -> dict:
        key = self.cache_key
        FakeBaseLLM.call_count[key] = FakeBaseLLM.call_count.get(key, 0) + 1
        if FakeBaseLLM.call_count[key] <= FakeBaseLLM.fail_times.get(key, 0):
            raise ValueError("not JSON")
        queue = FakeBaseLLM.replies[key]
        return queue[0] if len(queue) == 1 else queue.pop(0)

    def generate_simple_text(self, prompt: str) -> str:
        return "summary"


@pytest.fixture(autouse=True)
def _fake_llm_boundary(monkeypatch):
    FakeBaseLLM.instances = []
    FakeBaseLLM.replies = {"arc": [ARC_REPLY]}
    FakeBaseLLM.fail_times = {}
    FakeBaseLLM.call_count = {}
    FakeModelRouter.excluded = []
    FakeModelRouter.fallback_only_calls = 0
    monkeypatch.setattr(story_manager_module, "ModelRouter", FakeModelRouter)
    monkeypatch.setattr(story_manager_module, "BaseLLM", FakeBaseLLM)
    monkeypatch.setattr(
        story_manager_module.api_keys, "extract_openrouter_keys", lambda: ["key"]
    )
    monkeypatch.setattr(
        story_manager_module.api_keys, "extract_deepseek_key", lambda: "key"
    )


def _manager(profile: Profile) -> StoryManager:
    return StoryManager(profile, repository_for(profile))


# ---------------- ensure_arc ----------------


def test_ensure_arc_reuses_an_existing_arc_without_calling_the_llm(profile: Profile):
    existing = write_arc(profile, "2026-10-05", weeks=12)

    arc, generated, outcome = _manager(profile).ensure_arc("2026-10-12")

    assert arc == existing
    assert generated is False
    assert outcome is None
    assert FakeBaseLLM.instances == []


def test_ensure_arc_generates_when_missing(profile: Profile):
    arc, generated, outcome = _manager(profile).ensure_arc("2026-10-05")

    assert generated is True
    assert outcome is not None
    assert outcome.attempt == 1
    assert arc.start_week == "2026-10-05"
    assert arc.weeks == 12  # default StoryConfig
    assert arc.title == "A new season"
    assert repository_for(profile).get_arc_covering(profile, "2026-10-05") == arc


def test_ensure_arc_uses_the_profiles_story_config(profile: Profile):
    story_dir = profile.platform_info[Platform.META].inputs_path.parents[1] / "story"
    story_dir.mkdir(parents=True)
    (story_dir / "config.json").write_text('{"arc_weeks": 6, "chapter_weeks": 2}')

    arc, _, _ = _manager(profile).ensure_arc("2026-10-05")

    assert arc.weeks == 6


def test_ensure_arc_force_regenerates_even_when_one_already_covers_the_week(
    profile: Profile,
):
    write_arc(profile, "2026-10-05", weeks=12)

    arc, generated, outcome = _manager(profile).ensure_arc("2026-10-12", force=True)

    assert generated is True
    assert outcome is not None
    # A forced regeneration keeps the same slot (the existing arc's own
    # start_week), rather than treating the arc being replaced as "the
    # previous arc" and skipping past it.
    assert FakeBaseLLM.instances[0].week_start == date(2026, 10, 5)
    assert arc.start_week == "2026-10-05"


def test_ensure_arc_starts_a_new_arc_the_monday_after_the_previous_one_ends(
    profile: Profile,
):
    write_arc(profile, "2026-01-05", weeks=4)  # ends 2026-01-26

    arc, generated, _ = _manager(profile).ensure_arc("2026-02-02")

    assert generated is True
    assert arc.start_week == "2026-02-02"


def test_plan_arc_rejects_an_invalid_reply_and_retries(profile: Profile):
    FakeBaseLLM.fail_times["arc"] = 1

    arc, generated, outcome = _manager(profile).ensure_arc("2026-10-05")

    assert generated is True
    assert FakeBaseLLM.call_count["arc"] == 2
    assert outcome.attempt == 2
    assert outcome.invalid_attempts == ["not JSON"]
    assert FakeModelRouter.excluded == [("openrouter", "some-model")]


def test_plan_arc_gives_up_after_every_attempt_fails(profile: Profile):
    FakeBaseLLM.fail_times["arc"] = story_manager_module.MAX_ARC_ATTEMPTS

    with pytest.raises(StoryGenerationFailedError) as excinfo:
        _manager(profile).ensure_arc("2026-10-05")

    assert len(excinfo.value.invalid_attempts) == story_manager_module.MAX_ARC_ATTEMPTS
    assert FakeModelRouter.fallback_only_calls == 1
    # Nothing saved on total failure.
    assert repository_for(profile).get_arc_covering(profile, "2026-10-05") is None


def test_arc_context_includes_persona_every_platforms_notes_and_the_previous_arc(
    profile: Profile,
):
    write_persona(profile, "persona text")
    (
        profile.platform_info[Platform.META].inputs_path / "initial_conditions.md"
    ).write_text("meta notes", encoding="utf-8")
    (
        profile.platform_info[Platform.FANVUE].inputs_path / "initial_conditions.md"
    ).write_text("fanvue notes", encoding="utf-8")
    repository_for(profile).save_arc(
        profile,
        Arc(
            start_week="2026-01-05",
            weeks=4,
            title="t",
            premise="p",
            goal="g",
            conflict="c",
            starting_point="s",
            ending_point="e",
            summary="PREVIOUS_ARC_SUMMARY",
        ),
    )

    _manager(profile).ensure_arc("2026-02-02")

    storyline = FakeBaseLLM.instances[0].previous_storyline
    assert "persona text" in storyline
    assert "meta notes" in storyline
    assert "fanvue notes" in storyline
    assert "PREVIOUS_ARC_SUMMARY" in storyline


# ---------------- ensure_chapter ----------------


def test_ensure_chapter_reuses_an_existing_chapter_without_calling_the_llm(
    profile: Profile,
):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    existing = write_chapter(
        profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week
    )

    chapter, generated, outcome = _manager(profile).ensure_chapter(arc, "2026-10-12")

    # Same content; a pre-stamp chapter only gains its stamps.
    assert chapter.model_dump(exclude={"days": {"__all__": {"stamp"}}}) == (
        existing.model_dump(exclude={"days": {"__all__": {"stamp"}}})
    )
    assert all(day.stamp == day.current_stamp() for day in chapter.days)
    assert generated is False
    assert outcome is None
    assert FakeBaseLLM.instances == []


def test_ensure_chapter_generates_when_missing_using_config_boundaries(
    profile: Profile,
):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=4)

    chapter, generated, outcome = _manager(profile).ensure_chapter(arc, "2026-10-05")

    assert generated is True
    assert chapter.start_week == "2026-10-05"
    assert chapter.weeks == 4  # default StoryConfig.chapter_weeks
    assert chapter.arc_start_week == arc.start_week
    assert (
        repository_for(profile).get_chapter_covering(profile, "2026-10-05") == chapter
    )


def test_ensure_chapter_force_regenerates_even_when_one_already_covers_the_week(
    profile: Profile,
):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    write_chapter(profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week)
    _set_chapter_replies("2026-10-05", weeks=4)

    chapter, generated, outcome = _manager(profile).ensure_chapter(
        arc, "2026-10-12", force=True
    )

    assert generated is True
    assert outcome is not None


def test_chapter_context_includes_arc_persona_notes_and_previous_chapters(
    profile: Profile,
):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    write_persona(profile, "persona text")
    (
        profile.platform_info[Platform.META].inputs_path / "initial_conditions.md"
    ).write_text("meta notes", encoding="utf-8")
    write_chapter(
        profile,
        "2026-10-05",
        weeks=4,
        arc_start_week=arc.start_week,
        situation="PREVIOUS_CHAPTER_SITUATION",
    )
    _set_chapter_replies("2026-11-02", weeks=4)

    _manager(profile).ensure_chapter(arc, "2026-11-02")

    # The first BaseLLM instance is the brief call; its storyline is the
    # base chapter context.
    storyline = FakeBaseLLM.instances[0].previous_storyline
    assert "persona text" in storyline
    assert "meta notes" in storyline
    assert arc.title in storyline
    assert "PREVIOUS_CHAPTER_SITUATION" in storyline


def test_plan_chapter_retries_and_excludes_the_failing_model(profile: Profile):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=4)
    FakeBaseLLM.fail_times["chapter_brief"] = 1

    chapter, generated, outcome = _manager(profile).ensure_chapter(arc, "2026-10-05")

    assert generated is True
    assert FakeBaseLLM.call_count["chapter_brief"] == 2
    assert FakeModelRouter.excluded == [("openrouter", "some-model")]


def test_chapter_week_validation_failure_triggers_a_retry(profile: Profile):
    """A week reply with the wrong day count is a `ValueError` (pydantic),
    which the shared retry helper treats the same as a non-JSON reply."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=1)
    bad_week = _chapter_week_reply("2026-10-05", week_index=0)
    bad_week["days"] = bad_week["days"][:-1]  # one day short
    good_week = _chapter_week_reply("2026-10-05", week_index=0)
    FakeBaseLLM.replies["chapter_week_0"] = [bad_week, good_week]

    chapter, outcome = _manager(profile).plan_chapter(
        arc, make_chapter_brief("2026-10-05", 1, arc.start_week)
    )

    assert chapter.weeks == 1
    assert outcome.attempt == 2
    assert "Expected 7 days for one week, got 6" in outcome.invalid_attempts[0]


def test_chapter_week_rejects_non_contiguous_dates_and_retries(profile: Profile):
    """A week reply with the right day count but a date that doesn't align
    to that week's Monday is also invalid and retried."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=1)
    bad_week = _chapter_week_reply("2026-10-05", week_index=0)
    bad_week["days"][3]["date"] = "2099-01-01"  # breaks contiguity
    good_week = _chapter_week_reply("2026-10-05", week_index=0)
    FakeBaseLLM.replies["chapter_week_0"] = [bad_week, good_week]

    chapter, outcome = _manager(profile).plan_chapter(
        arc, make_chapter_brief("2026-10-05", 1, arc.start_week)
    )

    assert chapter.weeks == 1
    assert outcome.attempt == 2
    assert "must be exactly contiguous" in outcome.invalid_attempts[0]


def test_plan_chapter_assembles_an_outline_plus_one_call_per_week(profile: Profile):
    """
    The core of the split-generation fix: `plan_chapter` makes one outline
    call and exactly `weeks` week calls, in order, and assembles their
    results into one valid `Chapter` — instead of asking one model for the
    whole multi-week chapter in a single reply (what produced "Expected 28
    days ... got 7" in a real run).
    """
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=3)

    chapter, outcome = _manager(profile).plan_chapter(
        arc, make_chapter_brief("2026-10-05", 3, arc.start_week)
    )

    assert chapter.weeks == 3
    assert len(chapter.days) == 21
    assert chapter.title == "Test chapter"
    assert chapter.summary == "Test chapter summary"
    assert [i.cache_key for i in FakeBaseLLM.instances] == [
        "chapter_week_0",
        "chapter_week_1",
        "chapter_week_2",
    ]
    assert outcome.attempt == 1
    assert outcome.used_fallback is False
    assert outcome.invalid_attempts == []


def test_week_storyline_includes_the_outline_and_earlier_weeks_days(profile: Profile):
    """The input to a week call is the arc/persona/platform-notes context,
    the chapter outline, and (for week > 0) the days already generated for
    this chapter's earlier weeks — for continuity within the chapter."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=2)

    _manager(profile).plan_chapter(
        arc, make_chapter_brief("2026-10-05", 2, arc.start_week)
    )

    week0_llm, week1_llm = FakeBaseLLM.instances[0], FakeBaseLLM.instances[1]
    assert "This chapter's brief" in week0_llm.previous_storyline
    assert "Goal: goal" in week0_llm.previous_storyline
    assert "week 0 summary" in week0_llm.previous_storyline
    assert "Earlier days already written" not in week0_llm.previous_storyline

    assert "week 1 summary" in week1_llm.previous_storyline
    assert (
        "Earlier days already written in this chapter" in week1_llm.previous_storyline
    )
    # Week 0's own generated day shows up as week 1's continuity input.
    assert "situation 0" in week1_llm.previous_storyline


def test_a_week_that_fails_every_attempt_saves_nothing(profile: Profile):
    """
    Generation is all-or-nothing per chapter: if any week exhausts its own
    retry budget, nothing is assembled or saved, even though an earlier
    week (and the outline) already succeeded.
    """
    arc = write_arc(profile, "2026-10-05", weeks=12)
    story_dir = profile.platform_info[Platform.META].inputs_path.parents[1] / "story"
    story_dir.mkdir(parents=True, exist_ok=True)
    (story_dir / "config.json").write_text('{"arc_weeks": 12, "chapter_weeks": 2}')
    _set_chapter_replies("2026-10-05", weeks=2)
    FakeBaseLLM.fail_times["chapter_week_1"] = story_manager_module.MAX_CHAPTER_ATTEMPTS

    with pytest.raises(StoryGenerationFailedError):
        _manager(profile).ensure_chapter(arc, "2026-10-05")

    assert repository_for(profile).get_chapter_covering(profile, "2026-10-05") is None
    # Week 0 and the outline succeeded on their own, but week 1 never did.
    assert FakeBaseLLM.call_count["chapter_brief"] == 1
    assert FakeBaseLLM.call_count["chapter_week_0"] == 1
    assert (
        FakeBaseLLM.call_count["chapter_week_1"]
        == story_manager_module.MAX_CHAPTER_ATTEMPTS
    )


def test_chapter_brief_rejects_a_week_summary_count_mismatch(profile: Profile):
    """The brief reply must have exactly one summary per week."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    FakeBaseLLM.replies["chapter_brief"] = [_chapter_brief_reply(weeks=1)]

    with pytest.raises(StoryGenerationFailedError) as excinfo:
        _manager(profile).plan_chapter_brief(arc, "2026-10-05", weeks=2)

    assert "Expected 2 week summaries, got 1" in str(excinfo.value)


def test_ensure_chapter_brief_reuses_an_existing_brief(profile: Profile):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    existing = write_chapter_brief(profile, "2026-10-05", weeks=4)

    brief, generated, outcome = _manager(profile).ensure_chapter_brief(
        arc, "2026-10-19"
    )

    assert (brief, generated, outcome) == (existing, False, None)
    assert FakeBaseLLM.instances == []


def test_ensure_chapter_brief_runs_before_save_first_and_saves_nothing_if_it_fails(
    profile: Profile,
):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=4)

    def refuse(brief):
        raise RuntimeError("database is locked")

    with pytest.raises(RuntimeError):
        _manager(profile).ensure_chapter_brief(arc, "2026-10-05", before_save=refuse)

    repo = repository_for(profile)
    assert repo.get_chapter_brief_covering(profile, "2026-10-05") is None


def test_a_missing_chapter_is_written_from_its_existing_brief(profile: Profile):
    """The jobs DAG has the brief approved first: writing the chapter reuses
    it (no brief call) and the chapter takes its title and summary."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    write_chapter_brief(profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week)
    for week_index in range(4):
        FakeBaseLLM.replies[f"chapter_week_{week_index}"] = [
            _chapter_week_reply("2026-10-05", week_index)
        ]

    chapter, generated, _ = _manager(profile).ensure_chapter(arc, "2026-10-05")

    assert generated and chapter.weeks == 4 and chapter.title == "Test chapter"
    assert all(i.cache_key != "chapter_brief" for i in FakeBaseLLM.instances)


def test_a_hand_edited_brief_that_no_longer_validates_is_not_overwritten(
    profile: Profile,
):
    """A brief edited on Drive into something invalid (here: 2 weeks with
    one summary) is skipped when reading; generating a new one in its place
    would silently lose the edit, so it fails instead."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    brief = make_chapter_brief("2026-10-05", weeks=2, arc_start_week=arc.start_week)
    profile_dir = profile.platform_info[Platform.META].inputs_path.parents[1]
    path = profile_dir / "story" / "chapter_briefs" / "2026-10-05.json"
    path.parent.mkdir(parents=True)
    edited = brief.model_dump() | {"week_summaries": ["only one"]}
    path.write_text(json.dumps(edited), encoding="utf-8")
    _set_chapter_replies("2026-10-05", weeks=4)

    with pytest.raises(FileExistsError, match="Fix it or delete it"):
        _manager(profile).ensure_chapter_brief(arc, "2026-10-05")

    assert json.loads(path.read_text("utf-8")) == edited


def test_an_unreadable_brief_in_the_slot_fails_before_generating_or_asking(
    profile: Profile,
):
    """The approval of a brief is asked right before it is saved; a save
    that would refuse to overwrite the file in its slot must fail before
    that, or the request would wait for a brief that was never written."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    profile_dir = profile.platform_info[Platform.META].inputs_path.parents[1]
    path = profile_dir / "story" / "chapter_briefs" / "2026-10-05.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    _set_chapter_replies("2026-10-05", weeks=4)
    asked = []

    with pytest.raises(FileExistsError, match="Fix it or delete it"):
        _manager(profile).ensure_chapter_brief(
            arc, "2026-10-19", before_save=asked.append
        )

    assert asked == []
    assert FakeBaseLLM.instances == []
    assert path.read_text("utf-8") == "{not json"


def test_a_brief_edited_to_stop_covering_the_week_is_not_replaced_even_forced(
    profile: Profile,
):
    """A 4-week chapter's brief shortened by hand to 3 weeks no longer
    covers the chapter's last week; asking for that week finds the brief in
    the chapter's slot anyway and refuses it, instead of overwriting the
    edit with a new brief."""
    arc = write_arc(profile, "2026-10-05", weeks=12)
    edited = write_chapter_brief(
        profile, "2026-10-05", weeks=3, arc_start_week=arc.start_week
    )
    _set_chapter_replies("2026-10-05", weeks=4)
    asked = []

    for force in (False, True):
        with pytest.raises(ValueError, match="does not fit arc 2026-10-05"):
            _manager(profile).ensure_chapter_brief(
                arc, "2026-10-26", force=force, before_save=asked.append
            )

    assert asked == []
    assert FakeBaseLLM.instances == []
    repo = repository_for(profile)
    assert repo.get_chapter_brief_covering(profile, "2026-10-05") == edited


@pytest.mark.parametrize(
    "brief_kwargs",
    [
        {"weeks": 3},  # the arc's chapters are 4 weeks long
        {"weeks": 4, "arc_start_week": "2026-09-07"},  # another arc's brief
    ],
)
def test_a_brief_that_does_not_fit_the_arc_is_neither_used_nor_replaced(
    profile: Profile, brief_kwargs
):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    write_chapter_brief(profile, "2026-10-05", **brief_kwargs)
    _set_chapter_replies("2026-10-05", weeks=4)

    for force in (False, True):
        with pytest.raises(ValueError, match="does not fit arc 2026-10-05"):
            _manager(profile).ensure_chapter_brief(arc, "2026-10-05", force=force)

    assert FakeBaseLLM.instances == []


def test_force_regenerates_the_brief_and_the_chapter_in_the_same_slot(
    profile: Profile,
):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    write_chapter_brief(profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week)
    write_chapter(profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week)
    _set_chapter_replies("2026-10-05", weeks=4, title="Regenerated")

    chapter, generated, _ = _manager(profile).ensure_chapter(
        arc, "2026-10-19", force=True
    )

    brief = repository_for(profile).get_chapter_brief_covering(profile, "2026-10-19")
    assert generated and chapter.title == "Regenerated"
    assert brief is not None and brief.title == "Regenerated"
    assert (brief.start_week, brief.weeks) == ("2026-10-05", 4)


def test_a_missing_chapter_without_a_brief_saves_its_brief_too(profile: Profile):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=4)

    chapter, _, _ = _manager(profile).ensure_chapter(arc, "2026-10-05")

    brief = repository_for(profile).get_chapter_brief_covering(profile, "2026-10-05")
    assert brief is not None and brief.goal == "chapter goal"
    assert chapter.title == "A chapter"


# ---------------- week briefs and week-at-a-time chapters ----------------


def _week_brief_reply(title: str = "A week") -> dict:
    return {
        "title": title,
        "goal": "week goal",
        "conflict": "week conflict",
        "starting_point": "week start",
        "ending_point": "week end",
        "chapter_part": "the opening of the chapter",
        "summary": "week summary",
    }


def _chapter_with_brief(profile: Profile) -> Arc:
    arc = write_arc(profile, "2026-10-05", weeks=12)
    write_chapter_brief(profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week)
    return arc


def test_ensure_week_brief_generates_saves_and_then_reuses_it(profile: Profile):
    arc = _chapter_with_brief(profile)
    FakeBaseLLM.replies["week_brief_1"] = [_week_brief_reply()]
    manager = _manager(profile)

    brief, generated, outcome = manager.ensure_week_brief(arc, "2026-10-12")
    again, generated_again, _ = manager.ensure_week_brief(arc, "2026-10-12")

    assert generated and outcome is not None and not generated_again
    assert again == brief
    assert (brief.week, brief.chapter_start_week) == ("2026-10-12", "2026-10-05")
    assert "This chapter's brief: Test chapter" in (
        FakeBaseLLM.instances[0].previous_storyline
    )
    assert repository_for(profile).get_week_brief(profile, "2026-10-12") == brief


def test_a_week_brief_builds_on_the_briefs_of_the_earlier_weeks(profile: Profile):
    arc = _chapter_with_brief(profile)
    write_week_brief(
        profile,
        "2026-10-05",
        chapter_start_week="2026-10-05",
        arc_start_week=arc.start_week,
    )
    FakeBaseLLM.replies["week_brief_1"] = [_week_brief_reply()]

    _manager(profile).ensure_week_brief(arc, "2026-10-12")

    storyline = FakeBaseLLM.instances[0].previous_storyline
    assert "Briefs of the earlier weeks of this chapter" in storyline
    assert "week 2026-10-05 summary" in storyline


def test_ensure_week_brief_saves_nothing_when_before_save_fails(profile: Profile):
    arc = _chapter_with_brief(profile)
    FakeBaseLLM.replies["week_brief_0"] = [_week_brief_reply()]

    def refuse(brief):
        raise RuntimeError("database is locked")

    with pytest.raises(RuntimeError):
        _manager(profile).ensure_week_brief(arc, "2026-10-05", before_save=refuse)

    assert repository_for(profile).get_week_brief(profile, "2026-10-05") is None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        # A valid brief, but of another week: the lookup skips it too.
        json.dumps(
            make_week_brief("2026-10-19", chapter_start_week="2026-10-05").model_dump()
        ),
    ],
    ids=["unreadable", "another_week"],
)
def test_a_week_brief_file_that_does_not_read_back_fails_before_generating_or_asking(
    profile: Profile, content: str
):
    """Same rule as for a chapter brief: the save would refuse to overwrite
    the file, so it fails before the approval is asked."""
    arc = _chapter_with_brief(profile)
    profile_dir = profile.platform_info[Platform.META].inputs_path.parents[1]
    path = profile_dir / "story" / "week_briefs" / "2026-10-12.json"
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    FakeBaseLLM.replies["week_brief_1"] = [_week_brief_reply()]
    asked = []

    with pytest.raises(FileExistsError, match="Fix it or delete it"):
        _manager(profile).ensure_week_brief(arc, "2026-10-12", before_save=asked.append)

    assert asked == []
    assert FakeBaseLLM.instances == []
    assert path.read_text("utf-8") == content


def test_a_week_brief_of_another_chapter_is_neither_used_nor_replaced(
    profile: Profile,
):
    arc = _chapter_with_brief(profile)
    write_week_brief(profile, "2026-10-12", chapter_start_week="2026-10-12")

    for force in (False, True):
        with pytest.raises(ValueError, match="does not fit chapter 2026-10-05"):
            _manager(profile).ensure_week_brief(arc, "2026-10-12", force=force)

    assert FakeBaseLLM.instances == []


def test_write_chapter_week_grows_the_chapter_one_week_at_a_time(profile: Profile):
    arc = _chapter_with_brief(profile)
    for week_index in range(2):
        FakeBaseLLM.replies[f"chapter_week_{week_index}"] = [
            _chapter_week_reply("2026-10-05", week_index)
        ]
    manager = _manager(profile)

    first, _ = manager.write_chapter_week(arc, "2026-10-05")
    second, outcome = manager.write_chapter_week(arc, "2026-10-12")

    assert (first.written_weeks, second.written_weeks) == (1, 2)
    assert second.days[:7] == first.days
    assert second.title == "Test chapter" and outcome.attempt == 1
    stored = repository_for(profile).get_chapter_covering(profile, "2026-10-05")
    assert stored == second
    week1 = FakeBaseLLM.instances[1].previous_storyline
    assert "situation 6" in week1  # the first week's days, for continuity


def test_write_chapter_week_follows_the_week_brief(profile: Profile):
    arc = _chapter_with_brief(profile)
    write_week_brief(
        profile,
        "2026-10-05",
        chapter_start_week="2026-10-05",
        arc_start_week=arc.start_week,
    )
    FakeBaseLLM.replies["chapter_week_0"] = [_chapter_week_reply("2026-10-05", 0)]

    _manager(profile).write_chapter_week(arc, "2026-10-05")

    storyline = FakeBaseLLM.instances[0].previous_storyline
    assert "This week's brief: Week 2026-10-05" in storyline
    assert "Part of the chapter: part of the chapter" in storyline


@pytest.mark.parametrize("week", ["2026-10-12", "2026-10-19"])
def test_write_chapter_week_never_skips_a_week(profile: Profile, week):
    arc = _chapter_with_brief(profile)
    if week == "2026-10-19":
        write_chapter(profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week)
        partial = make_chapter("2026-10-05", weeks=4, arc_start_week=arc.start_week)
        partial = partial.model_copy(update={"days": partial.days[:7]})
        repository_for(profile).save_chapter(profile, partial)

    with pytest.raises(ValueError, match="cannot be written before week"):
        _manager(profile).write_chapter_week(arc, week)

    assert FakeBaseLLM.instances == []


def test_ensure_chapter_finishes_a_chapter_written_a_week_at_a_time(
    profile: Profile,
):
    """A chapter the DAG wrote a week at a time, reached by a command
    without the gate: its written weeks stay, the rest are written."""
    arc = _chapter_with_brief(profile)
    partial = make_chapter("2026-10-05", weeks=4, arc_start_week=arc.start_week)
    partial = partial.model_copy(
        update={"days": [d.stamped() for d in partial.days[:7]]}
    )
    repository_for(profile).save_chapter(profile, partial)
    for week_index in range(1, 4):
        FakeBaseLLM.replies[f"chapter_week_{week_index}"] = [
            _chapter_week_reply("2026-10-05", week_index)
        ]

    chapter, generated, _ = _manager(profile).ensure_chapter(arc, "2026-10-19")

    assert generated and chapter.written_weeks == 4
    assert chapter.days[:7] == partial.days
    assert [i.cache_key for i in FakeBaseLLM.instances] == [
        "chapter_week_1",
        "chapter_week_2",
        "chapter_week_3",
    ]


def test_write_chapter_week_returns_a_week_already_written_as_it_is(
    profile: Profile,
):
    """A retried story job never rewrites, nor fails on, a written week."""
    arc = _chapter_with_brief(profile)
    write_chapter(profile, "2026-10-05", weeks=4, arc_start_week=arc.start_week)

    chapter, outcome = _manager(profile).write_chapter_week(arc, "2026-10-19")

    assert outcome is None and chapter.written_weeks == 4
    assert FakeBaseLLM.instances == []


def test_write_chapter_week_refuses_a_chapter_that_does_not_fit_its_brief(
    profile: Profile,
):
    arc = _chapter_with_brief(profile)  # the brief has 4 weeks
    partial = make_chapter("2026-10-05", weeks=3, arc_start_week=arc.start_week)
    partial = partial.model_copy(update={"days": partial.days[:7]})
    repository_for(profile).save_chapter(profile, partial)

    with pytest.raises(ValueError, match="does not fit its brief"):
        _manager(profile).write_chapter_week(arc, "2026-10-12")

    assert FakeBaseLLM.instances == []


@pytest.mark.parametrize("grow", ["write_chapter_week", "ensure_chapter"])
def test_a_partial_chapter_gets_its_hand_edits_synced_before_it_grows(
    profile: Profile, grow
):
    start = _future_monday()
    second = (date.fromisoformat(start) + timedelta(weeks=1)).isoformat()
    arc = write_arc(profile, start, weeks=12)
    write_chapter_brief(profile, start, weeks=4, arc_start_week=start)
    partial = make_chapter(start, weeks=4, arc_start_week=start)
    partial = partial.model_copy(
        update={"days": [d.stamped() for d in partial.days[:7]]}
    )
    _edit_day(profile, partial, 2, situation="She rehearses in a park")
    FakeBaseLLM.replies["chapter_angles_refresh"] = [
        {
            "days": [
                {
                    "date": partial.days[2].date,
                    "angles": {"meta": "new meta", "fanvue": "new fv"},
                }
            ]
        }
    ]
    for week_index in range(1, 4):
        FakeBaseLLM.replies[f"chapter_week_{week_index}"] = [
            _chapter_week_reply(start, week_index)
        ]

    getattr(_manager(profile), grow)(arc, second)

    keys = [i.cache_key for i in FakeBaseLLM.instances]
    assert keys[:2] == ["chapter_angles_refresh", "chapter_week_1"]
    chapter = repository_for(profile).get_chapter_covering(profile, start)
    assert chapter.written_weeks == (2 if grow == "write_chapter_week" else 4)
    assert chapter.days[2].angles == {"meta": "new meta", "fanvue": "new fv"}


def test_ensure_chapter_reuses_a_partial_chapter_that_has_the_week(
    profile: Profile,
):
    arc = _chapter_with_brief(profile)
    partial = make_chapter("2026-10-05", weeks=4, arc_start_week=arc.start_week)
    partial = partial.model_copy(update={"days": partial.days[:7]})
    repository_for(profile).save_chapter(profile, partial)

    chapter, generated, _ = _manager(profile).ensure_chapter(arc, "2026-10-05")

    assert not generated and chapter.written_weeks == 1
    assert FakeBaseLLM.instances == []


def test_a_forced_chapter_ignores_the_week_briefs_of_the_old_one(profile: Profile):
    arc = _chapter_with_brief(profile)
    write_week_brief(
        profile,
        "2026-10-05",
        chapter_start_week="2026-10-05",
        arc_start_week=arc.start_week,
    )
    _set_chapter_replies("2026-10-05", weeks=4)

    _manager(profile).ensure_chapter(arc, "2026-10-05", force=True)

    week0 = next(i for i in FakeBaseLLM.instances if i.cache_key == "chapter_week_0")
    assert "This week's brief" not in week0.previous_storyline


# ---------------- hand edits ----------------


def _stamped_chapter(profile: Profile, start_week: str, weeks: int = 1):
    """A chapter as `plan_chapter` would have saved it: every day stamped."""
    arc = write_arc(profile, start_week, weeks=12)
    chapter = write_chapter(profile, start_week, weeks=weeks, arc_start_week=start_week)
    chapter = chapter.model_copy(update={"days": [d.stamped() for d in chapter.days]})
    repository_for(profile).save_chapter(profile, chapter)
    return arc, chapter


def _edit_day(profile: Profile, chapter, index: int, **changes):
    days = list(chapter.days)
    days[index] = days[index].model_copy(update=changes)
    edited = chapter.model_copy(update={"days": days})
    repository_for(profile).save_chapter(profile, edited)
    return edited


def _future_monday() -> str:
    today = date.today()
    return (today + timedelta(days=7 - today.weekday())).isoformat()


def _past_monday() -> str:
    today = date.today()
    return (today - timedelta(days=today.weekday() + 7)).isoformat()


def test_generated_chapter_days_are_stamped(profile: Profile):
    arc = write_arc(profile, "2026-10-05", weeks=12)
    write_persona(profile, "persona")
    _set_chapter_replies("2026-10-05", weeks=4)

    chapter, generated, _ = _manager(profile).ensure_chapter(arc, "2026-10-05")

    assert generated is True
    assert all(day.stamp == day.current_stamp() for day in chapter.days)


def test_edited_situation_regenerates_only_that_days_angles(profile: Profile):
    start = _future_monday()
    arc, chapter = _stamped_chapter(profile, start)
    edited = _edit_day(profile, chapter, 2, situation="She rehearses in a park")
    day = edited.days[2].date
    FakeBaseLLM.replies["chapter_angles_refresh"] = [
        {"days": [{"date": day, "angles": {"meta": "new meta", "fanvue": "new fv"}}]}
    ]

    result, generated, _ = _manager(profile).ensure_chapter(arc, start)

    assert generated is False
    assert [llm.cache_key for llm in FakeBaseLLM.instances] == [
        "chapter_angles_refresh"
    ]
    assert "She rehearses in a park" in FakeBaseLLM.instances[0].previous_storyline
    assert result.days[2].angles == {"meta": "new meta", "fanvue": "new fv"}
    assert result.days[2].stamp == result.days[2].current_stamp()
    assert [d.angles for i, d in enumerate(result.days) if i != 2] == [
        d.angles for i, d in enumerate(chapter.days) if i != 2
    ]
    saved = repository_for(profile).get_chapter_covering(profile, start)
    assert saved == result


def test_edited_angles_are_kept_and_restamped(profile: Profile):
    start = _future_monday()
    arc, chapter = _stamped_chapter(profile, start)
    _edit_day(
        profile,
        chapter,
        2,
        situation="She rehearses in a park",
        angles={"meta": "my meta", "fanvue": "my fanvue"},
    )

    result, _, _ = _manager(profile).ensure_chapter(arc, start)

    assert FakeBaseLLM.instances == []
    assert result.days[2].angles == {"meta": "my meta", "fanvue": "my fanvue"}
    assert result.days[2].stamp == result.days[2].current_stamp()


def test_edited_situation_in_a_started_week_is_left_alone(profile: Profile):
    start = _past_monday()
    arc, chapter = _stamped_chapter(profile, start)
    edited = _edit_day(profile, chapter, 2, situation="She rehearses in a park")

    result, _, _ = _manager(profile).ensure_chapter(arc, start)

    assert FakeBaseLLM.instances == []
    assert result == edited
    assert result.days[2].angles_are_stale


def test_angle_refresh_retries_a_reply_with_the_wrong_days(profile: Profile):
    start = _future_monday()
    arc, chapter = _stamped_chapter(profile, start)
    edited = _edit_day(profile, chapter, 2, situation="She rehearses in a park")
    day = edited.days[2].date
    angles = {"meta": "new meta", "fanvue": "new fv"}
    FakeBaseLLM.replies["chapter_angles_refresh"] = [
        {"days": [{"date": edited.days[3].date, "angles": angles}]},
        {"days": [{"date": day, "angles": angles}]},
    ]

    result, _, _ = _manager(profile).ensure_chapter(arc, start)

    assert result.days[2].angles == angles
    assert len(FakeModelRouter.excluded) == 1


# ---------------- AI review ----------------


class _FakeReviewer:
    calls: list = []
    verdicts: list = []

    def __init__(self, router, *, sensitive):
        self.sensitive = sensitive

    def review(self, context, candidate, checks):
        _FakeReviewer.calls.append(
            (context, json.loads(candidate), checks, self.sensitive)
        )
        return _FakeReviewer.verdicts.pop(0)


def test_a_week_of_days_is_reviewed_against_its_brief(profile: Profile, monkeypatch):
    from ai_content_pipeline.config import settings
    from ai_content_pipeline.llm.review import ReviewStatus, Verdict

    monkeypatch.setattr(settings, "text_review_enabled", True)
    monkeypatch.setattr(story_manager_module, "TextReviewer", _FakeReviewer)
    _FakeReviewer.calls = []
    _FakeReviewer.verdicts = [Verdict(ReviewStatus.DOUBT, "Day 3 skips the conflict.")]
    arc = _chapter_with_brief(profile)
    write_week_brief(
        profile,
        "2026-10-05",
        chapter_start_week="2026-10-05",
        arc_start_week=arc.start_week,
    )
    FakeBaseLLM.replies["chapter_week_0"] = [_chapter_week_reply("2026-10-05", 0)]

    chapter, outcome = _manager(profile).write_chapter_week(arc, "2026-10-05")

    ((context, candidate, checks, sensitive),) = _FakeReviewer.calls
    assert context == FakeBaseLLM.instances[0].previous_storyline
    assert "This week's brief: Week 2026-10-05" in context
    assert [day["date"] for day in candidate] == [day.date for day in chapter.days[:7]]
    assert checks == story_manager_module._CHAPTER_WEEK_CHECKS
    assert sensitive is True
    assert outcome is not None
    assert outcome.reviews == {"2026-10-05": "Day 3 skips the conflict."}
    assert chapter.has_week("2026-10-05")


def test_a_chapter_written_with_its_brief_keeps_the_reviews_of_its_weeks(
    profile: Profile, monkeypatch
):
    from ai_content_pipeline.config import settings
    from ai_content_pipeline.llm.review import ReviewStatus, Verdict

    monkeypatch.setattr(settings, "text_review_enabled", True)
    monkeypatch.setattr(story_manager_module, "TextReviewer", _FakeReviewer)
    _FakeReviewer.calls = []
    pass_ = Verdict(ReviewStatus.PASS, "")
    _FakeReviewer.verdicts = [
        Verdict(ReviewStatus.DOUBT, "Day 2 is flat."),
        pass_,
        pass_,
        pass_,
    ]
    arc = write_arc(profile, "2026-10-05", weeks=12)
    _set_chapter_replies("2026-10-05", weeks=4)

    _, generated, outcome = _manager(profile).ensure_chapter(arc, "2026-10-05")

    assert generated
    assert outcome is not None
    assert outcome.reviews == {"2026-10-05": "Day 2 is flat."}


def test_rewriting_the_last_written_week_replaces_its_days(profile: Profile):
    arc = _chapter_with_brief(profile)
    FakeBaseLLM.replies["chapter_week_0"] = [_chapter_week_reply("2026-10-05", 0)]
    again = _chapter_week_reply("2026-10-05", 1)
    for day in again["days"]:
        day["situation"] = "rewritten " + day["situation"]
    FakeBaseLLM.replies["chapter_week_1"] = [
        _chapter_week_reply("2026-10-05", 1),
        again,
    ]
    manager = _manager(profile)
    manager.write_chapter_week(arc, "2026-10-05")
    first, _ = manager.write_chapter_week(arc, "2026-10-12")
    seen = []

    chapter, outcome = manager.write_chapter_week(
        arc,
        "2026-10-12",
        before_save=lambda chapter, outcome: seen.append(chapter.written_weeks),
        rewrite=True,
    )

    assert outcome is not None
    assert seen == [2]
    assert chapter.days[:7] == first.days[:7]
    assert chapter.written_weeks == 2
    assert [day.situation for day in chapter.days[7:]] == [
        f"rewritten situation {i}" for i in range(7, 14)
    ]
    saved = repository_for(profile).get_chapter_covering(profile, "2026-10-12")
    assert saved is not None and saved.days == chapter.days


def test_rewriting_a_week_drops_the_weeks_written_after_it(profile: Profile):
    """The later weeks continued the days being replaced, so they go too;
    the story step writes them again when their turn comes."""
    arc = _chapter_with_brief(profile)
    again = _chapter_week_reply("2026-10-05", 0)
    for day in again["days"]:
        day["situation"] = "rewritten " + day["situation"]
    FakeBaseLLM.replies["chapter_week_0"] = [
        _chapter_week_reply("2026-10-05", 0),
        again,
    ]
    FakeBaseLLM.replies["chapter_week_1"] = [_chapter_week_reply("2026-10-05", 1)]
    manager = _manager(profile)
    manager.write_chapter_week(arc, "2026-10-05")
    manager.write_chapter_week(arc, "2026-10-12")

    chapter, outcome = manager.write_chapter_week(arc, "2026-10-05", rewrite=True)

    assert outcome is not None
    assert chapter.written_weeks == 1
    assert [day.situation for day in chapter.days] == [
        f"rewritten situation {i}" for i in range(7)
    ]
    saved = repository_for(profile).get_chapter_covering(profile, "2026-10-12")
    assert saved is not None and not saved.has_week("2026-10-12")


def test_a_failing_before_save_leaves_the_chapter_unwritten(profile: Profile):
    arc = _chapter_with_brief(profile)
    FakeBaseLLM.replies["chapter_week_0"] = [_chapter_week_reply("2026-10-05", 0)]

    def refuse(chapter, outcome):
        raise RuntimeError("could not ask")

    with pytest.raises(RuntimeError, match="could not ask"):
        _manager(profile).write_chapter_week(arc, "2026-10-05", before_save=refuse)

    assert repository_for(profile).get_chapter_covering(profile, "2026-10-05") is None


def test_a_chapter_outcome_names_the_weeks_its_call_wrote(profile: Profile):
    """Only those get a veto: weeks written before are not asked again."""
    arc = _chapter_with_brief(profile)
    partial = make_chapter("2026-10-05", weeks=4, arc_start_week=arc.start_week)
    partial = partial.model_copy(
        update={"days": [d.stamped() for d in partial.days[:7]]}
    )
    repository_for(profile).save_chapter(profile, partial)
    FakeBaseLLM.replies["chapter_week_1"] = [_chapter_week_reply("2026-10-05", 1)]
    for week_index in range(2, 4):
        FakeBaseLLM.replies[f"chapter_week_{week_index}"] = [
            _chapter_week_reply("2026-10-05", week_index)
        ]
    manager = _manager(profile)

    _, one_week = manager.write_chapter_week(arc, "2026-10-12")
    _, _, the_rest = manager.ensure_chapter(arc, "2026-10-26")

    assert one_week is not None and one_week.written_weeks == ["2026-10-12"]
    assert the_rest is not None
    assert the_rest.written_weeks == ["2026-10-19", "2026-10-26"]
