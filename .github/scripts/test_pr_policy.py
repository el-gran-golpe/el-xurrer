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


def test_shared_sha_keeps_each_official_check_on_its_own_pr():
    other = dict(PR, number=28)
    linked = [
        {"number": number, "url": f"https://api.github.com/repos/{REPO}/pulls/{number}"}
        for number in [27, 28]
    ]
    run = dict(
        RUN,
        pull_requests=linked,
        details_url=f"https://app.coderabbit.ai/change-stack/{REPO}/pull/27",
    )
    assert policy.pr_check(REPO, PR, [run]) == run
    assert policy.pr_check(REPO, other, [run]) is None
    assert policy.pr_check(REPO, other, [dict(run, details_url=None)]) is None


def test_comment_token_can_retry_an_ignored_actions_request():
    comment = {
        "body": policy.request_body(HEAD),
        "author_association": "NONE",
        "user": {"id": 41898282},
        "created_at": "2026-01-02T10:00:00Z",
    }
    assert policy.already_requested([comment], HEAD, comment["created_at"])
    assert not policy.already_requested(
        [comment], HEAD, comment["created_at"], user_fallback=True
    )
    human = dict(comment, author_association="MEMBER", user={"id": 7})
    assert policy.already_requested(
        [comment, human], HEAD, comment["created_at"], user_fallback=True
    )


def test_check_with_unavailable_app_cannot_hide_a_later_official_check():
    assert policy.pr_check(REPO, PR, [dict(RUN, app=None), RUN]) == RUN


def test_status_with_unknown_creator_is_replaced(monkeypatch):
    unowned = {
        "context": "PR title",
        "state": "success",
        "description": "valid",
        "creator": None,
    }
    monkeypatch.setenv("GITHUB_RUN_ID", "12")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    with (
        patch.object(policy, "pages", return_value=[unowned]),
        patch.object(policy, "api") as api,
    ):
        policy.publish(REPO, HEAD, "PR title", "success", "valid")
    assert api.call_args.kwargs["data"]["context"] == "PR title"


def test_title_api_failure_does_not_prevent_approval_revocation():
    from subprocess import CalledProcessError

    writes = []

    def record(repo, head, context, state, description, **kwargs):
        if context == "PR title":
            raise CalledProcessError(1, ["gh"])
        writes.append((context, state))

    with (
        patch.object(
            policy, "reviews_for", return_value=[dict(REVIEW, state="DISMISSED")]
        ),
        patch.object(policy, "checks_for", return_value=[RUN]),
        patch.object(policy, "publish", side_effect=record),
        pytest.raises(CalledProcessError),
    ):
        policy.check_head(REPO, HEAD, [PR])
    assert ("CodeRabbit approval", "failure") in writes


def test_a_revocation_event_invalidates_green_before_reading_the_app():
    activity = []

    def record(repo, head, context, state, description, **kwargs):
        activity.append((context, state))

    def checks(repo, sha):
        activity.append(("read", "checks"))
        return [RUN]

    with (
        patch.object(policy, "reviews_for", return_value=[REVIEW]),
        patch.object(policy, "checks_for", side_effect=checks),
        patch.object(policy, "open_prs", return_value=[PR]),
        patch.object(policy, "publish", side_effect=record),
    ):
        policy.check_head(REPO, HEAD, [PR], invalidate=True)
    assert activity.index(("CodeRabbit approval", "pending")) < activity.index(
        ("read", "checks")
    )


def test_dismissal_between_the_first_read_and_publication_blocks_success():
    with (
        patch.object(
            policy,
            "reviews_for",
            side_effect=[[REVIEW], [dict(REVIEW, state="DISMISSED")]],
        ),
        patch.object(policy, "checks_for", return_value=[RUN]),
        patch.object(policy, "open_prs", return_value=[PR], create=True),
        patch.object(policy, "publish") as publish,
    ):
        policy.check_head(REPO, HEAD, [PR])
    assert [
        c.args[3] for c in publish.call_args_list if c.args[2] == "CodeRabbit approval"
    ] == ["failure"]


def test_new_pr_sharing_an_approved_sha_is_checked_before_success():
    other = dict(PR, number=28)
    with (
        patch.object(policy, "reviews_for", return_value=[REVIEW]),
        patch.object(policy, "checks_for", return_value=[RUN]),
        patch.object(policy, "open_prs", return_value=[PR, other], create=True),
        patch.object(policy, "publish") as publish,
    ):
        policy.check_head(REPO, HEAD, [PR])
    assert [
        c.args[3] for c in publish.call_args_list if c.args[2] == "CodeRabbit approval"
    ] == ["failure"]


def test_manual_retry_of_a_skipped_request_is_idempotent_per_dispatch(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "246")
    monkeypatch.setenv("CODERABBIT_COMMENT_TOKEN", "test-token")
    pr = dict(PR, base={"ref": "main"}, state="open", updated_at="2026-01-02T10:00:00Z")
    comments = [
        {
            "body": policy.request_body(HEAD),
            "author_association": "MEMBER",
            "created_at": pr["updated_at"],
        }
    ]

    def github(path, *args, data=None, token=None):
        if path.endswith("/pulls/27"):
            return pr
        if data and path.endswith("/comments"):
            comments.append(dict(comments[0], body=data["body"]))
            return {}
        assert path == f"repos/{REPO}"
        return {"stargazers_count": 6}

    with (
        patch.object(policy, "api", side_effect=github),
        patch.object(policy, "pages", return_value=comments),
        patch.object(
            policy, "reviews_for", return_value=[dict(REVIEW, state="COMMENTED")]
        ),
        patch.object(
            policy, "checks_for", return_value=[dict(RUN, conclusion="neutral")]
        ),
    ):
        for _ in range(2):
            policy.request_review(REPO, {"inputs": {"pr_number": "27"}})
    assert len(comments) == 2
    assert comments[-1]["body"].startswith("@coderabbitai review\n")
