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
    # GitHub associates checks by SHA. CodeRabbit's URL identifies the actual PR,
    # including when GitHub lists multiple PRs or omits fork associations.
    if check.get("details_url"):
        url = urlsplit(check["details_url"])
        return (
            url.scheme == "https"
            and url.netloc == "app.coderabbit.ai"
            and url.path == f"/change-stack/{repo}/pull/{number}"
        )
    linked = check.get("pull_requests") or []
    return (
        len(linked) == 1
        and linked[0]["number"] == number
        and linked[0]["url"] == f"https://api.github.com/repos/{repo}/pulls/{number}"
    )


def pr_check(repo, pr, checks):
    matches = (
        run
        for run in checks
        if run["name"] == "CodeRabbit"
        and (run.get("app") or {}).get("id") == APP_ID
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


def request_body(head, retry_id=None):
    body = f"{REQUEST}\n\n<!-- coderabbit-review:{head} -->"
    return f"{body}\n<!-- retry:{retry_id} -->" if retry_id else body


def already_requested(comments, head, since, *, user_fallback=False, retry_id=None):
    for comment in comments:
        actions_bot = (comment.get("user") or {}).get("id") == 41898282
        if actions_bot and user_fallback:
            continue
        if not actions_bot and comment["author_association"] not in {
            "OWNER",
            "MEMBER",
            "COLLABORATOR",
        }:
            continue
        body = comment["body"].strip()
        if retry_id:
            if body == request_body(head, retry_id):
                return True
            continue
        if body.startswith(request_body(head)):
            return True
        if (
            body.lower() in {REQUEST, "@coderabbitai full review"}
            and comment["created_at"] >= since
        ):
            return True
    return False


def request_review(repo, event):
    original = event.get("pull_request")
    number = str(original["number"] if original else event["inputs"]["pr_number"])
    if not re.fullmatch(r"[1-9][0-9]*", number):
        raise ValueError("Expected a positive pull request number")
    pr = api(f"repos/{repo}/pulls/{number}")
    head = pr["head"]["sha"]
    if (
        pr["state"] != "open"
        or pr["draft"]
        or pr["base"]["ref"] != "main"
        or (original and head != original["head"]["sha"])
    ):
        return
    if original and api(f"repos/{repo}")["stargazers_count"] >= 10:
        return  # CodeRabbit's native auto-review is enabled in .coderabbit.yaml.
    check = pr_check(repo, pr, checks_for(repo, head))
    if check and check["status"] != "completed":
        return
    reviews = reviews_for(repo, pr["number"])
    if original and (
        completed(check)
        or any(bot_review(r) and r["commit_id"] == head for r in reviews)
    ):
        return
    if not original and approval_problem(pr, reviews, check) is None:
        return
    path = f"repos/{repo}/issues/{pr['number']}/comments"
    token = os.getenv("CODERABBIT_COMMENT_TOKEN")
    retry_id = None if original else os.environ["GITHUB_RUN_ID"]
    if not already_requested(
        pages(f"{path}?per_page=100"),
        head,
        (original or pr)["updated_at"],
        user_fallback=bool(token),
        retry_id=retry_id,
    ):
        api(
            path,
            data={"body": request_body(head, retry_id)},
            token=token,
        )
        print(f"Requested CodeRabbit review for #{pr['number']} at {head[:12]}")


def publish(repo, head, context, state, description):
    try:
        statuses = pages(f"repos/{repo}/commits/{head}/statuses?per_page=100")
    except subprocess.CalledProcessError:
        if state == "success":
            raise
        # Still attempt to revoke a previous success if the history read failed.
        statuses = []
    current = next((s for s in statuses if s["context"] == context), None)
    if state == "pending" and current and current["state"] != "success":
        return
    if (
        current
        and (current.get("creator") or {}).get("login") == "github-actions[bot]"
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


def open_prs(repo):
    return pages(f"repos/{repo}/pulls?state=open&base=main&per_page=100")


def head_problem(repo, head, prs):
    if not prs:
        return "No open pull request targets main with this head"
    checks = checks_for(repo, head)
    for pr in prs:
        problem = approval_problem(
            pr, reviews_for(repo, pr["number"]), pr_check(repo, pr, checks)
        )
        if problem:
            return f"PR #{pr['number']}: {problem}"
    return None


def check_head(repo, head, prs, *, invalidate=False):
    if invalidate:
        publish(
            repo,
            head,
            "CodeRabbit approval",
            "pending",
            "Rechecking current CodeRabbit approval",
        )
    # Commit statuses are shared by every PR with this SHA, even across forks.
    try:
        problem = head_problem(repo, head, prs)
        if not problem:
            # Catch a dismissal, rerun, or another PR attaching to the SHA while
            # the first pass was reading decisions. Only fresh evidence can pass.
            prs = [pr for pr in open_prs(repo) if pr["head"]["sha"] == head]
            problem = head_problem(repo, head, prs)
        publish(
            repo,
            head,
            "CodeRabbit approval",
            "failure" if problem else "success",
            problem or "CodeRabbit reviewed and approved this commit",
        )
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        publish(
            repo,
            head,
            "CodeRabbit approval",
            "error",
            "Could not verify GitHub review metadata",
        )
        raise
    finally:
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


def reconcile(repo, event):
    by_head = defaultdict(list)
    for pr in open_prs(repo):
        by_head[pr["head"]["sha"]].append(pr)
    failures = []
    for head, prs in by_head.items():
        try:
            # A fork signal can lack PR associations. Re-read every head, but
            # only mark an affected head pending before its checks are read.
            run = event.get("workflow_run") or {}
            invalidate = (
                run.get("head_sha") == head
                or any(p["head"]["sha"] == head for p in run.get("pull_requests") or [])
                or event.get("check_run", {}).get("head_sha") == head
                or event.get("pull_request", {}).get("head", {}).get("sha") == head
            )
            check_head(repo, head, prs, invalidate=invalidate)
        except (
            subprocess.CalledProcessError,
            KeyError,
            TypeError,
            ValueError,
        ) as error:
            print(f"PR policy failed for {head}: {error}", file=sys.stderr)
            failures.append(head)
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if sys.argv[1:] == ["request"]:
        request_review(repo, event)
    elif sys.argv[1:] == ["check"]:
        reconcile(repo, event)
    else:
        raise SystemExit("Expected request or check")
