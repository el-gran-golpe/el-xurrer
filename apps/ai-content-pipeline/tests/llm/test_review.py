"""Tests for `llm/review.py:TextReviewer` and `ImageReviewer`, with a fake
router."""

import pytest

from ai_content_pipeline.llm.error_handlers.exceptions import NoCandidateModelsError
from ai_content_pipeline.llm.review import (
    ImageReviewer,
    ReviewStatus,
    TextReviewer,
    Verdict,
)


class _Router:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def get_response(self, prompt_item):
        self.prompts.append(prompt_item)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _review(router, sensitive=False) -> Verdict:
    return TextReviewer(router, sensitive=sensitive).review(
        "The story so far", '{"days": []}', ["follows the story;", "is short."]
    )


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('{"verdict": "pass", "feedback": ""}', Verdict(ReviewStatus.PASS, "")),
        (
            '```json\n{"verdict": "FAIL", "feedback": "Day 2 repeats day 1."}\n```',
            Verdict(ReviewStatus.FAIL, "Day 2 repeats day 1."),
        ),
        (
            '{"verdict": "doubt", "feedback": "Day 4 may be too explicit."}',
            Verdict(ReviewStatus.DOUBT, "Day 4 may be too explicit."),
        ),
    ],
)
def test_a_verdict_is_read_from_the_reply(reply, expected):
    assert _review(_Router(reply)) == expected


def test_the_prompt_carries_the_context_the_candidate_and_the_checks():
    router = _Router('{"verdict": "pass"}')

    _review(router, sensitive=True)

    (prompt,) = router.prompts
    assert "<context>\nThe story so far\n</context>" in prompt.prompt
    assert '<candidate>\n{"days": []}\n</candidate>' in prompt.prompt
    assert "- follows the story;\n- is short." in prompt.prompt
    assert prompt.output_as_json is True
    assert prompt.is_sensitive_content is True


def test_a_reply_that_is_not_a_verdict_is_asked_again():
    router = _Router("I think it is fine", '{"verdict": "pass"}')

    assert _review(router).status is ReviewStatus.PASS
    assert len(router.prompts) == 2


@pytest.mark.parametrize(
    "replies",
    [
        ("not json", '{"verdict": "maybe", "feedback": "x"}'),
        ('{"verdict": "fail"}', '{"verdict": "fail", "feedback": ""}'),
    ],
)
def test_no_verdict_after_two_replies_leaves_it_to_a_human(replies):
    verdict = _review(_Router(*replies))

    assert verdict.status is ReviewStatus.DOUBT
    assert verdict.feedback.startswith("The AI reviewer gave no verdict: its reply")


def test_an_unreachable_reviewer_leaves_it_to_a_human():
    router = _Router(NoCandidateModelsError("every model is excluded"))

    verdict = _review(router)

    assert verdict == Verdict(
        ReviewStatus.DOUBT,
        "The AI reviewer gave no verdict: it could not be reached "
        "(NoCandidateModelsError: every model is excluded).",
    )
    assert len(router.prompts) == 1


def test_an_image_is_reviewed_against_its_description(tmp_path):
    image = tmp_path / "post.jpeg"
    image.write_bytes(b"jpeg")
    router = _Router('{"verdict": "fail", "feedback": "Her hand has six fingers."}')

    verdict = ImageReviewer(router, sensitive=False).review(
        "A woman running at dawn", image, ["is safe for work;", "has no defects."]
    )

    assert verdict == Verdict(ReviewStatus.FAIL, "Her hand has six fingers.")
    (prompt,) = router.prompts
    assert prompt.image == image
    assert "<description>\nA woman running at dawn\n</description>" in prompt.prompt
    assert "- is safe for work;\n- has no defects." in prompt.prompt
    assert prompt.output_as_json is True
    assert prompt.is_sensitive_content is False


def test_an_image_no_model_can_see_is_left_to_a_human(tmp_path):
    image = tmp_path / "post.jpeg"
    image.write_bytes(b"jpeg")
    router = _Router(NoCandidateModelsError("none takes images"))

    verdict = ImageReviewer(router, sensitive=False).review("A run", image, ["ok."])

    assert verdict.status is ReviewStatus.DOUBT
    assert "could not be reached" in verdict.feedback
