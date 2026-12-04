"""Reconcile PR metadata using gh on a trusted GitHub-hosted runner."""

import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

TITLE = re.compile(
    r"EGG-[1-9][0-9]* (?:feat|fix|chore|docs|refactor|perf|test|build|ci|style|revert): \S[^\r\n]*"
)
APP_ID = 347564
BOT_ID = 136622811
REQUEST = "@coderabbitai review"


def api(path, *args, data=None, token=None):
    command = ["gh", "api", path, *args]
    if data is not None:
        command.extend(["--method", "POST", "--input", "-"])
    result = subprocess.run(
        command,
        input=json.dumps(data) if data is not None else None,
        env={**os.environ, "GH_TOKEN": token} if token else None,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def pages(path, key=None):
    responses = api(path, "--paginate", "--slurp")
    return [item for page in responses for item in (page[key] if key else page)]


def valid_title(title):
    return TITLE.fullmatch(title) is not None


def reviews_for(repo, number):
    return pages(f"repos/{repo}/pulls/{number}/reviews?per_page=100")


def checks_for(repo, head):
    return pages(
        f"repos/{repo}/commits/{head}/check-runs?check_name=CodeRabbit&filter=all&per_page=100",
        "check_runs",
    )


def belongs_to_pr(repo, number, check):
    linked = check.get("pull_requests") or []
    if linked:
        return any(
            pr["number"] == number
            and pr["url"] == f"https://api.github.com/repos/{repo}/pulls/{number}"
            for pr in linked
        )
    # GitHub can omit pull_requests for forks. CodeRabbit sets this URL itself.
    url = urlsplit(check.get("details_url") or "")
    return (
        url.scheme == "https"
        and url.netloc == "app.coderabbit.ai"
        and url.path == f"/change-stack/{repo}/pull/{number}"
    )


def pr_check(repo, pr, checks):
    matches = (
        run
        for run in checks
        if run["name"] == "CodeRabbit"
        and run["app"]["id"] == APP_ID
        and run["head_sha"] == pr["head"]["sha"]
        and belongs_to_pr(repo, pr["number"], run)
    )
    return max(matches, key=lambda run: run["id"], default=None)


def completed(check):
    if not check or check["status"] != "completed" or check["conclusion"] != "success":
        return False
    output = check.get("output") or {}
    return (
        output.get("title") == "Finished"
        and (output.get("summary") or "").partition("\n")[0].strip()
        == "Result: Success - Review completed"
    )


def bot_review(review):
    user = review.get("user") or {}
    return (user.get("id"), user.get("login"), user.get("type")) == (
        BOT_ID,
        "coderabbitai[bot]",
        "Bot",
    )


def approval_problem(pr, reviews, check):
    if pr["draft"]:
        return "pull request is a draft"
    if not completed(check):
        return "waiting for a completed CodeRabbit review on this commit"
    # Comments do not revoke approval. A later dismissal or change request does.
    decisions = (
        r
        for r in reviews
        if bot_review(r)
        and r["state"] in {"APPROVED", "DISMISSED", "CHANGES_REQUESTED"}
    )
    latest = max(decisions, key=lambda r: (r["submitted_at"], r["id"]), default=None)
    if (
        not latest
        or latest["state"] != "APPROVED"
        or latest["commit_id"] != pr["head"]["sha"]
    ):
        return "waiting for CodeRabbit to approve this commit"
    return None


def request_body(head):
    return f"{REQUEST}\n\n<!-- coderabbit-review:{head} -->"


def already_requested(comments, head, since):
    for comment in comments:
        if (
            comment["author_association"] not in {"OWNER", "MEMBER", "COLLABORATOR"}
            and (comment.get("user") or {}).get("id") != 41898282  # github-actions[bot]
        ):
            continue
        body = comment["body"].strip()
        if body == request_body(head):
            return True
        if (
            body.lower() in {REQUEST, "@coderabbitai full review"}
            and comment["created_at"] >= since
        ):
            return True
    return False


def request_review(repo, event):
    original = event["pull_request"]
    pr = api(f"repos/{repo}/pulls/{original['number']}")
    head = pr["head"]["sha"]
    if (
        pr["state"] != "open"
        or pr["draft"]
        or pr["base"]["ref"] != "main"
        or head != original["head"]["sha"]
    ):
        return
    if api(f"repos/{repo}")["stargazers_count"] >= 10:
        return  # CodeRabbit's native auto-review is enabled in .coderabbit.yaml.
    check = pr_check(repo, pr, checks_for(repo, head))
    if completed(check) or (check and check["status"] != "completed"):
        return
    if any(
        bot_review(r) and r["commit_id"] == head
        for r in reviews_for(repo, pr["number"])
    ):
        return
    path = f"repos/{repo}/issues/{pr['number']}/comments"
    if not already_requested(
        pages(f"{path}?per_page=100"), head, original["updated_at"]
    ):
        api(
            path,
            data={"body": request_body(head)},
            token=os.getenv("CODERABBIT_COMMENT_TOKEN"),
        )
        print(f"Requested CodeRabbit review for #{pr['number']} at {head[:12]}")


def publish(repo, head, context, state, description):
    # Reconciliation (including missed-event recovery) only writes transitions.
    statuses = pages(f"repos/{repo}/commits/{head}/statuses?per_page=100")
    current = next((s for s in statuses if s["context"] == context), None)
    if (
        current
        and current["creator"]["login"] == "github-actions[bot]"
        and (current["state"], current["description"]) == (state, description)
    ):
        return
    api(
        f"repos/{repo}/statuses/{head}",
        data={
            "state": state,
            "context": context,
            "description": description,
            "target_url": f"{os.environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
        },
    )
    print(f"{head[:12]} {context} {state} ({description})")


def check_head(repo, head, prs):
    # Commit statuses are shared by every PR with this SHA, even across forks.
    invalid = next((pr for pr in prs if not valid_title(pr["title"])), None)
    publish(
        repo,
        head,
        "PR title",
        "failure" if invalid else "success",
        f"PR #{invalid['number']} needs EGG-<id> <type>: <summary>"
        if invalid
        else "Pull request title follows the convention",
    )
    try:
        checks = checks_for(repo, head)
        for pr in prs:
            reason = approval_problem(
                pr, reviews_for(repo, pr["number"]), pr_check(repo, pr, checks)
            )
            if reason:
                publish(
                    repo,
                    head,
                    "CodeRabbit approval",
                    "failure",
                    f"PR #{pr['number']}: {reason}",
                )
                return
    except (subprocess.CalledProcessError, KeyError, ValueError):
        publish(
            repo,
            head,
            "CodeRabbit approval",
            "error",
            "Could not verify GitHub review metadata",
        )
        raise
    publish(
        repo,
        head,
        "CodeRabbit approval",
        "success",
        "CodeRabbit reviewed and approved this commit",
    )


def reconcile(repo):
    by_head = defaultdict(list)
    for pr in pages(f"repos/{repo}/pulls?state=open&base=main&per_page=100"):
        by_head[pr["head"]["sha"]].append(pr)
    failures = []
    for head, prs in by_head.items():
        try:
            check_head(repo, head, prs)
        except subprocess.CalledProcessError as error:
            print(
                f"GitHub API request failed for {head}: {error.stderr.strip()}",
                file=sys.stderr,
            )
            failures.append(head)
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    if sys.argv[1:] == ["request"]:
        request_review(
            repo, json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        )
    elif sys.argv[1:] == ["check"]:
        reconcile(repo)
    else:
        raise SystemExit("Expected request or check")
