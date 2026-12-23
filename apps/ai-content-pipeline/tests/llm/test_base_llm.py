"""Tests for `llm/base_llm.py:BaseLLM.retry_feedback`, with a fake router."""

from datetime import date

from ai_content_pipeline.domain.types import Platform, PromptItem
from ai_content_pipeline.llm.base_llm import BaseLLM


class _Router:
    def __init__(self):
        self.prompts: list[str] = []

    def get_response(self, prompt_item):
        self.prompts.append(prompt_item.prompt)
        return '{"ok": true}'


def _llm(router) -> BaseLLM:
    items = [
        PromptItem(
            system_prompt="Writer for {day}.",
            prompt="Story: {previous_storyline}",
            cache_key="outline",
            output_as_json=False,
            is_sensitive_content=False,
        ),
        PromptItem(
            system_prompt="Writer for {day}.",
            prompt="Expand {outline} as JSON.",
            cache_key="plan",
            output_as_json=True,
            is_sensitive_content=False,
        ),
    ]
    return BaseLLM(
        prompts=items,
        previous_storyline="the story",
        platform_name=Platform.META,
        model_router=router,  # type: ignore[arg-type]
        week_start=date(2026, 10, 12),
    )


def test_reviewer_feedback_goes_into_the_last_prompt_only():
    router = _Router()
    llm = _llm(router)
    llm.retry_feedback = 'Day 2 repeats day 1 (see {"day": 2}).'

    assert llm.generate_dict_from_prompts() == {"ok": True}

    first, last = router.prompts
    assert first == "Story: the story"
    assert last == (
        'Expand {"ok": true} as JSON.\n\nA reviewer rejected the previous answer '
        "to this request for this reason; fix it while keeping every other "
        'instruction:\nDay 2 repeats day 1 (see {"day": 2}).'
    )


def test_without_feedback_the_prompts_are_unchanged():
    router = _Router()

    _llm(router).generate_dict_from_prompts()

    assert router.prompts == ["Story: the story", 'Expand {"ok": true} as JSON.']
