# Pull Requests

## PR workflow
- Before opening a PR, ask the user for the assigned Notion task ID if they haven't supplied it. Use an explicit title with `gh pr create --title`, for example `EGG-134 ci: Require verified PR reviews`. The format is `EGG-<positive integer> <type>: <summary>`. Use one of `feat`, `fix`, `chore`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `style`, or `revert` and a nonempty summary. Keep the assigned ID when renaming the PR.
- Use [the PR template](../../.github/pull_request_template.md) for the description, including when supplying the body to `gh pr create`. Report actual test results and check only the items you verified.
- Run `uv run pre-commit run --all-files` before pushing the PR. GitHub runs the four hooks on Python 3.12 and scans Python and Actions workflows with CodeQL.
- Check the PR comments, CodeRabbit check and reviews on the latest commit before requesting a review. Below ten stars the workflow requests one for ready PRs and new commits. At ten stars native auto-review takes over. If a request is missing, use `gh pr comment "$pr_url" --body '@coderabbitai review'`. To refresh the approval and title statuses, run `gh workflow run pr-policy.yml --ref main`.
- Every change to `main` goes through a PR. Only `yonka404` or `zeferino90` may manually merge, including their own PRs, once all required checks and CodeRabbit's approval on the latest commit pass. Leave the final merge to one of them.

## Choosing a risk level

Choose the level that best reflects what could go wrong and explain the impact in one sentence.

- 🟢 **Low** — Documentation, additional tests, or isolated refactors that preserve behavior.
- 🟡 **Medium** — New CLI options or changes to planning logic or model routing.
- 🔴 **High** — Changes that could publish unintended content, delete synced files, disrupt authentication, break deployments, or block merges. Consider data migrations and permission changes carefully.

## GitHub merge checks
- The two repository rulesets in `.github/rulesets/` target `main`. The checks ruleset has no bypass and blocks new High or Critical CodeQL security alerts. Only the two-member merger team has a PR-only bypass on the separate update restriction. Keep auto-merge and merge queues off.
- The `PR policy` workflow reads GitHub metadata from the default branch and publishes `PR title` and `CodeRabbit approval` on each open PR's head commit. Its read-only review event workflow also runs for forks. Multiple PRs sharing a head must each satisfy the policy. When a PR closes or receives a push, the verifier retires both statuses on the former head if no open PR still uses it. A skipped or rate-limited review remains blocked. After the limit resets, request a review and use the manual recheck if needed.
- The private `el-xurrer-pr-policy` GitHub App publishes both metadata statuses. Install it only on this repository with **Commit statuses** write access. Store its private key in the `pr-policy` environment secret `PR_POLICY_PRIVATE_KEY` and its client ID in the environment variable `PR_POLICY_CLIENT_ID`. After bootstrap, restrict this environment to the `main` branch. The verifier uses a read-only workflow token for metadata and a short-lived installation token for status writes. Pre-commit and CodeQL jobs use the GitHub Actions identity.
- `.github/bootstrap/egg-134-bootstrap.yml` is a review copy of the one-time setup workflow. GitHub Actions runs the workflow from the locked `ci/egg-134-bootstrap` branch during setup. Remove that branch from the `pr-policy` environment's branch allowlist after the permanent workflow on `main` publishes both metadata statuses.
- To generate the checks ruleset for GitHub's ruleset API, run `gh api 'orgs/el-gran-golpe/installations?per_page=100' --paginate --slurp | jq -e -f .github/rulesets/main-checks.jq`. This resolves the installed publisher's numeric ID. GitHub can suppress check-run notifications for commits associated with Actions. The verifier polls every 15 minutes to recover missed events, and maintainers can dispatch it immediately.
- In CodeRabbit's repository settings, set **Configuration source** to **Default branch** and turn off **Allow configuration changes from trusted PRs**. If the Actions bot's review request is ignored, configure the optional repository secret `CODERABBIT_COMMENT_TOKEN` with a fine-grained token scoped to commenting on this repository. Only the review-request step uses it. After fixing the reason for a skip or waiting for a rate limit to reset, use `gh workflow run pr-policy.yml --ref main -f pr_number=<number>` for one full review on the same commit. A running review or a verified approval suppresses the request.
