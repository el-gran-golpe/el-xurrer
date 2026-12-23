"""
AI review of generated text: a second LLM call that checks a candidate (a
week of chapter days, a week plan) against the context it was written from
and says whether it passes, fails (with what to change) or needs a human.

`generate_with_retries(review=...)` runs it after each candidate parses: a
`fail` feeds its feedback into the next attempt, a `doubt` accepts the
candidate but marks it for a human, and a candidate that still fails on the
last attempt is kept for a human too, instead of writing nothing.
"""

import json
from dataclasses import dataclass
from enum import StrEnum

from loguru import logger

from ai_content_pipeline.domain.types import PromptItem
from ai_content_pipeline.llm.routing.model_router import ModelRouter
from ai_content_pipeline.llm.utils.response import decode_json_from_message


class ReviewStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    DOUBT = "doubt"


@dataclass(frozen=True)
class Verdict:
    status: ReviewStatus
    feedback: str


_SYSTEM_PROMPT = (
    "You review text another model generated for a social media persona's "
    "content pipeline. You check it against the context it was written from "
    "and the checks you are given; you never rewrite it. Reply with JSON only."
)

_PROMPT = """The context the text was written from:
<context>
{context}
</context>

The text to review:
<candidate>
{candidate}
</candidate>

Check that the text:
{checks}

Reply with a JSON object and nothing else:
{{"verdict": "pass" | "fail" | "doubt", "feedback": "..."}}
- "pass": it meets every check. "feedback" may be empty.
- "fail": it misses a check. In "feedback", say what to change, in one to three sentences the writer can act on.
- "doubt": it may be acceptable but a human should decide. In "feedback", say why, in one to three sentences.
"""

# A reply that is not a verdict is asked again this many times before the
# candidate is left to a human.
_READ_ATTEMPTS = 2


def _parse(reply: str) -> Verdict:
    data = decode_json_from_message(message=reply)
    status = ReviewStatus(str(data.get("verdict", "")).strip().lower())
    feedback = str(data.get("feedback") or "").strip()
    if status is not ReviewStatus.PASS and not feedback:
        raise ValueError(f"a {status} verdict needs feedback")
    return Verdict(status, feedback)


class TextReviewer:
    """Reviews candidates through the same `ModelRouter` as the generation
    it checks, so a sensitive candidate only reaches uncensored models."""

    def __init__(self, router: ModelRouter, *, sensitive: bool):
        self.router = router
        self.sensitive = sensitive

    def review(self, context: str, candidate: str, checks: list[str]) -> Verdict:
        # `model_construct` skips the `{day}` placeholder rule, which is
        # for the profiles' prompt files: this prompt has no day to fill.
        prompt = PromptItem.model_construct(
            system_prompt=_SYSTEM_PROMPT,
            prompt=_PROMPT.format(
                context=context.strip() or "(none)",
                candidate=candidate.strip(),
                checks="\n".join(f"- {check}" for check in checks),
            ),
            output_as_json=True,
            cache_key="review",
            is_sensitive_content=self.sensitive,
        )
        problem = ""
        for _ in range(_READ_ATTEMPTS):
            try:
                return _parse(self.router.get_response(prompt_item=prompt))
            except (ValueError, json.JSONDecodeError) as e:
                problem = f"its reply was not a verdict ({e})"
            except Exception as e:  # noqa: BLE001 - any router failure
                problem = f"it could not be reached ({type(e).__name__}: {e})"
                break
            logger.warning("Reviewer reply was not a verdict: {}", problem)
        return Verdict(
            ReviewStatus.DOUBT, f"The AI reviewer gave no verdict: {problem}."
        )


def to_json(value: object) -> str:
    """A candidate as indented JSON for the reviewer prompt."""
    return json.dumps(value, ensure_ascii=False, indent=1)
