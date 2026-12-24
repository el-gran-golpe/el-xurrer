"""
Shared retry loop for "generate -> parse/validate -> maybe fail over" against
`ModelRouter`. Extracted from `PlanningManager._generate_valid_plan` so
`StoryManager` (arc/chapter generation) reuses the exact same policy instead
of a second copy: try up to `max_attempts` times, excluding the model that
produced the last invalid reply before each retry, and routing the final
attempt to the paid fallback only (`ModelRouter.use_fallback_only`) because
giving up means content that never gets written at all.

Callers own what "invalid" means for their payload: `parse` raises
`ValueError` (this also covers `json.JSONDecodeError` and pydantic's
`ValidationError`, both `ValueError` subclasses) for anything that should
trigger a retry rather than propagate immediately. An optional `review`
(`llm/review.py`) then judges a candidate that parsed: see
`generate_with_retries`.
"""

from dataclasses import dataclass, field
from typing import Callable, Generic, TypeVar

from loguru import logger

from ai_content_pipeline.llm.base_llm import BaseLLM
from ai_content_pipeline.llm.error_handlers.exceptions import NoCandidateModelsError
from ai_content_pipeline.llm.review import ReviewStatus, Verdict

T = TypeVar("T")


class GenerationFailedError(ValueError):
    """
    Raised when every attempt was invalid. Subclasses `ValueError` so a
    caller that only catches `ValueError` (or asserts with
    `pytest.raises(ValueError, match=...)`) keeps working; `invalid_attempts`
    carries every attempt's error message for callers that want to record
    more than just the last one.
    """

    def __init__(self, message: str, invalid_attempts: list[str]):
        super().__init__(message)
        self.invalid_attempts = invalid_attempts


@dataclass(frozen=True)
class RetryOutcome(Generic[T]):
    """What `generate_with_retries` actually did to produce its value."""

    value: T
    attempt: int
    max_attempts: int
    model: str | None
    used_fallback: bool
    invalid_attempts: list[str] = field(default_factory=list)
    # Why a human should look at `value` before it is used: the AI reviewer
    # doubted it, or rejected it on every attempt. None when it passed or
    # was not reviewed.
    review: str | None = None


def _label(model: tuple[str, str] | None) -> str | None:
    return f"{model[0]}/{model[1]}" if model else None


def generate_with_retries(
    llm: BaseLLM,
    parse: Callable[[dict], T],
    *,
    max_attempts: int,
    context: str,
    review: Callable[[T], Verdict] | None = None,
) -> RetryOutcome[T]:
    """
    Runs `llm.generate_dict_from_prompts()` then `parse(reply)` up to
    `max_attempts` times. `parse` is where a caller turns the raw dict into
    its own validated value (e.g. `WeekPlan`/`Arc`/`Chapter`) and raises
    `ValueError` for anything invalid — a non-JSON reply, a pydantic
    rejection, or a domain rule like "wrong day count".

    `llm.model_router.get_response` (called inside `generate_dict_from_prompts`)
    can also raise `NoCandidateModelsError` instead of returning a reply at
    all, when every candidate model is currently unavailable (e.g. excluded
    by a previous attempt, or censored for a sensitive prompt). That is
    treated exactly like an invalid reply — one more failed attempt that
    retries — rather than aborting the loop, so it still reaches the
    forced-fallback last attempt below.

    On the last attempt (only when there is more than one attempt),
    `llm.model_router.use_fallback_only()` routes it straight to the paid
    fallback. After every failed attempt, the model that produced that
    attempt's last prompt reply (`llm.model_router.last_model`) is excluded
    from the router instance so the next attempt cannot land on it again —
    `ModelRouter.exclude_model` itself is a no-op for the paid fallback
    provider, so this never strands a later attempt with zero candidates.

    `context` is a short human description (e.g. "plan for haru meta week
    2026-10-12") used only in log lines.

    With `review`, a candidate that parsed is judged too (`llm/review.py`).
    `pass` returns it. `doubt` returns it with `review` set, for the caller
    to hold for a human. `fail` counts as an invalid attempt and its
    feedback is passed to the next attempt (`BaseLLM.retry_feedback`); its
    model is not excluded, unlike after a parse error: a rejection is about
    the content, which the feedback fixes, and excluding writers for it
    could drain the models later generations need. When no attempt passes,
    the last rejected candidate is returned with `review` set rather than
    raising; only when no candidate ever parsed does it raise.
    """
    last_error: ValueError | NoCandidateModelsError | None = None
    invalid_attempts: list[str] = []
    used_fallback = False
    # The last candidate the reviewer rejected:
    # (value, model, attempt, used_fallback, why).
    rejected: tuple[T, str | None, int, bool, str] | None = None

    for attempt in range(1, max_attempts + 1):
        if attempt == max_attempts and attempt > 1:
            llm.model_router.use_fallback_only()
            used_fallback = True
            logger.warning("Last attempt for {}: using the paid fallback only", context)
        try:
            reply = llm.generate_dict_from_prompts()
            # Read before `review`, whose own call moves `last_model`.
            generator = llm.model_router.last_model
            value = parse(reply)
        except (ValueError, NoCandidateModelsError) as e:
            last_error = e
            invalid_attempts.append(str(e))
            last_model = llm.model_router.last_model
            if last_model is not None:
                provider_id, identifier = last_model
                llm.model_router.exclude_model(provider_id, identifier)
                logger.warning(
                    "Excluding model {} ({}) for the remaining attempts after "
                    "an invalid {}",
                    identifier,
                    provider_id,
                    context,
                )
            logger.warning(
                "Attempt {}/{} for {} was invalid: {}; retrying",
                attempt,
                max_attempts,
                context,
                e,
            )
            continue

        verdict = review(value) if review is not None else None
        if verdict is not None and verdict.status is ReviewStatus.FAIL:
            last_error = ValueError(f"Rejected by the AI reviewer: {verdict.feedback}")
            invalid_attempts.append(str(last_error))
            rejected = (
                value,
                _label(generator),
                attempt,
                used_fallback,
                verdict.feedback,
            )
            llm.retry_feedback = verdict.feedback
            logger.warning(
                "Attempt {}/{} for {} was rejected by the AI reviewer: {}",
                attempt,
                max_attempts,
                context,
                verdict.feedback,
            )
            continue
        doubt = (
            verdict.feedback
            if verdict is not None and verdict.status is ReviewStatus.DOUBT
            else None
        )
        if doubt is not None:
            logger.warning("The AI reviewer doubts {}: {}", context, doubt)
        return RetryOutcome(
            value=value,
            attempt=attempt,
            max_attempts=max_attempts,
            model=_label(generator),
            used_fallback=used_fallback,
            invalid_attempts=list(invalid_attempts),
            review=doubt,
        )

    if rejected is not None:
        value, model, attempt, rejected_on_fallback, feedback = rejected
        logger.warning(
            "The AI reviewer rejected every attempt for {}; returning the last "
            "rejected one for a human to decide",
            context,
        )
        return RetryOutcome(
            value=value,
            attempt=attempt,
            max_attempts=max_attempts,
            model=model,
            used_fallback=rejected_on_fallback,
            invalid_attempts=list(invalid_attempts),
            review=f"Rejected by the AI reviewer on every attempt: {feedback}",
        )
    assert last_error is not None  # the loop always sets it before falling through
    raise GenerationFailedError(str(last_error), invalid_attempts)
