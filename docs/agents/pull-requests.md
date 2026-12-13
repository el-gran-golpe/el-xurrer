# Pull Requests

## PR workflow
- Before opening a PR, ask the user for the assigned Notion task ID if they haven't supplied it. Use an explicit title with `gh pr create --title`, for example `EGG-134 ci: Require verified PR reviews`. The format is `EGG-<positive integer> <type>: <summary>`. Use one of `feat`, `fix`, `chore`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `style`, or `revert` and a nonempty summary. Keep the assigned ID when renaming the PR.
- Use [the PR template](../../.github/pull_request_template.md) for the description, including when supplying the body to `gh pr create`. Report actual test results and check only the items you verified.
- Run `uv run pre-commit run --all-files` before pushing the PR. GitHub runs the four hooks on Python 3.12 and scans Python and Actions workflows with CodeQL.
- Every change to `main` needs a PR and one approval from the two-person maintainer team. For a PR by `yonka404` or `zeferino90`, the other maintainer must approve. New reviewable changes dismiss stale approvals. Leave the final manual merge to either maintainer once all requirements pass.
- CodeRabbit provides optional feedback. Keep automatic approvals disabled. If a review is wanted and hasn't started, check the latest comments and reviews before requesting one with `@coderabbitai review`. Public repositories with fewer than ten stars may need this manual request.

## Choosing a risk level

Choose the level that best reflects what could go wrong and explain the impact in one sentence.

- 🟢 **Low** — Documentation, additional tests, or isolated refactors that preserve behavior.
- 🟡 **Medium** — New CLI options or changes to planning logic or model routing.
- 🔴 **High** — Changes that could publish unintended content, delete synced files, disrupt authentication, break deployments, or block merges. Consider data migrations and permission changes carefully.

## GitHub merge checks
- Change repository rulesets by PR in `.github/rulesets/*.json`. Review the sync script and workflow as carefully as the rules themselves because they can change protection on `main`.
- `main-checks.json` has no bypass. It requires one review from team `20998644` across all paths. The team needs write access or higher. The four required GitHub Actions checks are `PR title`, `Pre-commit`, `CodeQL (actions)` and `CodeQL (python)`. Code scanning also blocks High or Critical alerts when all reported lines are in the PR diff.
- `main-mergers.json` restricts updates to the same team through PRs only. Keep auto-merge and merge queues off.
- The read-only `PR title` job checks the current title format on PR updates, including edits and re-runs. Correcting a title needs no new commit. Review changes to the workflows and validation script alongside the rest of the PR.

## Ruleset synchronization
- After a push to `main` or a manual run on `main`, [the sync workflow](../../.github/workflows/rulesets.yml) compares the latest `main` definitions with GitHub. It matches repository rulesets by their unique `name`, creates missing ones, updates changed ones and verifies the result. It never deletes rulesets. Renaming or removing a definition leaves the old ruleset active until an administrator retires it.
- Restrict the `rulesets` GitHub environment to the branch `main` only. Add `RULESETS_ADMIN_TOKEN` as an environment secret scoped to this repository with **Administration** write access. Keep it out of repository-wide secrets and PR jobs.
- Without the credential, the job reports visible differences and fails on drift. GitHub may hide bypass actors from read-only callers. For a local read-only comparison with an authenticated GitHub CLI, run `python3 -I .github/scripts/sync_rulesets.py` after obtaining approval for the GitHub calls. Use mocked API responses in tests.
