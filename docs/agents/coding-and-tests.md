# Coding Standards And Tests

Split out of the root `AGENTS.md` to keep always-loaded agent instructions small. Read it before writing or changing code or tests.

## Coding Standards
- Follow the existing Python style and module boundaries. Prefer small, focused changes over broad refactors.
- Use Pydantic models and validators for structured data rather than ad hoc dict or string handling.
- Keep Typer CLI behavior explicit and preserve existing option names unless the task is a CLI migration.
- Preserve async boundaries in publishing and FastAPI code. Do not hide blocking network calls inside async flows without a clear reason.
- Keep logging through `loguru` in the AI content app.
- Do not add large generated files, media outputs, credentials, resource snapshots, or cache directories to git.
- Do not reintroduce `requirements.txt`, `pytest.ini`, `mypy.ini`, or app-level dependency files unless the user explicitly asks. Use `pyproject.toml`.


## Tests
- Add or update tests for behavior you change when practical.
- Keep AI content tests inside `apps/ai-content-pipeline/tests/`.
- Keep Fanvue FastAPI tests inside `apps/fanvue-fastapi/tests/`.
- Keep shared Fanvue client tests inside `shared/fanvue-api-client/tests/`.
- Put unit tests close to the subsystem they exercise. Use app/package `tests/integration/` folders only for cross-component behavior.
- Mock filesystem, network, OAuth, Google Drive, Meta, Fanvue, and ComfyUI boundaries by default.
- `apps/ai-content-pipeline/tests/conftest.py` has an autouse `_no_external_network` fixture that makes any non-localhost socket connection raise, so a missing fake fails the test instead of silently calling an LLM provider or another external service. Do not disable it; fake the boundary instead.
- After changes, run the relevant focused tests plus the configured checks: `uv run ruff format --check .`, `uv run ruff check .`, `uv run mypy`, and `uv run pytest -q`. For a final full gate, run `uv run pre-commit run --all-files`.
- If a verification command fails because of a pre-existing issue, report the exact command and failure instead of hiding it.

## GitHub merge checks
- The two repository rulesets in `.github/rulesets/` target `main`. The checks ruleset has no bypass and blocks new High or Critical CodeQL security alerts. Only the two-member merger team has a PR-only bypass on the separate update restriction. Keep auto-merge and merge queues off.
- The `PR policy` workflow reads GitHub metadata from the default branch and publishes `PR title` and `CodeRabbit approval` on each open PR's head commit. Its read-only review event workflow also runs for forks. Multiple PRs sharing a head must each satisfy the policy. When a PR closes or receives a push, the verifier retires both statuses on the former head if no open PR still uses it. A skipped or rate-limited review remains blocked. After the limit resets, request a review and use the manual recheck if needed.
- The private `el-xurrer-pr-policy` GitHub App publishes both metadata statuses. Install it only on this repository with **Commit statuses** write access. Store its private key in the `pr-policy` environment secret `PR_POLICY_PRIVATE_KEY` and its client ID in the environment variable `PR_POLICY_CLIENT_ID`. After bootstrap, restrict this environment to the `main` branch. The verifier uses a read-only workflow token for metadata and a short-lived installation token for status writes. Pre-commit and CodeQL jobs use the GitHub Actions identity.
- `.github/bootstrap/egg-134-bootstrap.yml` is a review copy of the one-time setup workflow. GitHub Actions runs the workflow from the locked `ci/egg-134-bootstrap` branch during setup. Remove that branch from the `pr-policy` environment's branch allowlist after the permanent workflow on `main` publishes both metadata statuses.
- To generate the checks ruleset for GitHub's ruleset API, run `gh api 'orgs/el-gran-golpe/installations?per_page=100' --paginate --slurp | jq -e -f .github/rulesets/main-checks.jq`. This resolves the installed publisher's numeric ID. GitHub can suppress check-run notifications for commits associated with Actions. The verifier polls every 15 minutes to recover missed events, and maintainers can dispatch it immediately.
- In CodeRabbit's repository settings, set **Configuration source** to **Default branch** and turn off **Allow configuration changes from trusted PRs**. If the Actions bot's review request is ignored, configure the optional repository secret `CODERABBIT_COMMENT_TOKEN` with a fine-grained token scoped to commenting on this repository. Only the review-request step uses it. After fixing the reason for a skip or waiting for a rate limit to reset, use `gh workflow run pr-policy.yml --ref main -f pr_number=<number>` for one full review on the same commit. A running review or a verified approval suppresses the request.
