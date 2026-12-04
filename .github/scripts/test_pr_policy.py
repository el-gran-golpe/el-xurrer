from unittest.mock import patch

import pytest

import pr_policy as policy

REPO = "el-gran-golpe/el-xurrer"
HEAD = "a" * 40
PR = {
    "number": 27,
    "head": {"sha": HEAD},
    "draft": False,
    "title": "EGG-134 ci: Protect main",
}
BOT = {"login": "coderabbitai[bot]", "id": 136622811, "type": "Bot"}
RUN = {
    "id": 1,
    "name": "CodeRabbit",
    "app": {"id": 347564},
    "head_sha": HEAD,
    "pull_requests": [
        {"number": 27, "url": f"https://api.github.com/repos/{REPO}/pulls/27"}
    ],
    "status": "completed",
    "conclusion": "success",
    "output": {
        "title": "Finished",
        "summary": "Result: Success - Review completed\nRun ID: test",
    },
}
REVIEW = {
    "id": 1,
    "submitted_at": "2026-01-01T10:00:00Z",
    "commit_id": HEAD,
    "user": BOT,
    "state": "APPROVED",
}


@pytest.mark.parametrize(
    "kind", "feat fix chore docs refactor perf test build ci style revert".split()
)
def test_assigned_id_and_supported_types(kind):
    assert policy.valid_title(f"EGG-134 {kind}: Include the change")


@pytest.mark.parametrize(
    "title",
    [
        "EGG-0 ci: Zero",
        "EGG-01 ci: Leading zero",
        "EGG-١ ci: Non-ASCII digits",
        "EGG-134 some: Unknown",
        "egg-134 ci: Case",
        "EGG-134 ci:  ",
        "EGG-134 ci:no space",
        "EGG-134 ci: First\nsecond",
        "feat: Missing ID",
    ],
)
def test_invalid_title_can_be_corrected_without_a_push(title):
    assert not policy.valid_title(title)
    assert policy.valid_title(PR["title"])


def test_current_approval_and_completed_official_check():
    assert policy.approval_problem(PR, [REVIEW], RUN) is None


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [dict(REVIEW, state="COMMENTED")],
        [dict(REVIEW, commit_id="b" * 40)],
        [dict(REVIEW, user={"login": "coderabbitai[bot]", "id": 2, "type": "User"})],
        [dict(REVIEW, id=2, state="DISMISSED"), REVIEW],
        [REVIEW, dict(REVIEW, id=2, state="CHANGES_REQUESTED")],
    ],
)
def test_successful_check_alone_cannot_approve(reviews):
    assert policy.approval_problem(PR, reviews, RUN)


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "in_progress"},
        {"conclusion": "neutral"},
        {"conclusion": "skipped"},
        {
            "output": {
                "title": "Finished",
                "summary": "Result: Success - Review rate limited",
            }
        },
        {
            "output": {
                "title": "Finished",
                "summary": "Review skipped\nResult: Success - Review completed",
            }
        },
    ],
)
def test_latest_incomplete_check_supersedes_a_completed_check(changes):
    latest = dict(RUN, id=2, **changes)
    check = policy.pr_check(REPO, PR, [latest, RUN])
    assert policy.approval_problem(PR, [REVIEW], check)


@pytest.mark.parametrize(
    "changes",
    [
        {"head_sha": "b" * 40},
        {"app": {"id": 12}},
        {"name": "Another check"},
        {
            "pull_requests": [
                {"number": 28, "url": f"https://api.github.com/repos/{REPO}/pulls/28"}
            ]
        },
        {
            "pull_requests": [],
            "details_url": "https://app.coderabbit.ai/change-stack/elsewhere/el-xurrer/pull/27",
        },
    ],
)
def test_only_the_official_app_check_for_this_pr_and_head_counts(changes):
    check = policy.pr_check(REPO, PR, [dict(RUN, **changes)])
    assert policy.approval_problem(PR, [REVIEW], check)


def test_fork_check_with_empty_associations_uses_the_official_pr_url():
    check = dict(
        RUN,
        pull_requests=[],
        details_url=f"https://app.coderabbit.ai/change-stack/{REPO}/pull/27?scope=example",
    )
    assert policy.pr_check(REPO, PR, [check]) == check
    assert policy.pr_check(REPO, dict(PR, number=28), [check]) is None


def test_request_deduplication_is_scoped_to_the_head():
    since = "2026-01-02T10:00:00Z"
    old = {
        "body": "@coderabbitai review",
        "created_at": "2026-01-01T10:00:00Z",
        "author_association": "MEMBER",
    }
    assert policy.already_requested([old], HEAD, since) is False
    assert policy.already_requested([dict(old, created_at=since)], HEAD, since)
    assert policy.already_requested(
        [dict(old, body=policy.request_body(HEAD))], HEAD, since
    )
    assert not policy.already_requested(
        [dict(old, body=policy.request_body("b" * 40))], HEAD, since
    )


def test_shared_head_requires_approval_and_title_on_each_pr():
    other = dict(PR, number=28, title="Missing issue")
    with (
        patch.object(policy, "reviews_for", side_effect=[[REVIEW], []]),
        patch.object(policy, "checks_for", return_value=[RUN]),
        patch.object(policy, "publish") as publish,
    ):
        policy.check_head(REPO, HEAD, [PR, other])
    results = {call.args[2]: call.args[3] for call in publish.call_args_list}
    assert results == {"PR title": "failure", "CodeRabbit approval": "failure"}


def test_an_unrelated_commenter_cannot_suppress_a_review_request():
    comment = {
        "body": policy.request_body(HEAD),
        "author_association": "NONE",
        "user": {"id": 100},
    }
    assert not policy.already_requested([comment], HEAD, "2026-01-02T10:00:00Z")


def test_summary_can_contain_an_additional_colon():
    assert policy.valid_title("EGG-134 test: Check the target: main")


def test_summary_can_describe_multiple_platforms():
    assert policy.valid_title("EGG-134 test: Check Python and Actions workflows")
