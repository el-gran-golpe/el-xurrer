# Input: paginated, slurped GitHub App installations for the organization.
[.[].installations[] | select(
  .app_slug == "el-xurrer-pr-policy" and .account.login == "el-gran-golpe"
  and .repository_selection == "selected" and .permissions.statuses == "write"
)]
| if length == 1 and (.[0].app_id | type == "number" and . > 0) then .[0].app_id
  else error("Expected the dedicated el-xurrer-pr-policy installation with commit status write access") end
| . as $publisher_id
| {
  "name": "Main pull request checks",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
  "bypass_actors": [],
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {
      "type": "pull_request",
      "parameters": {
        "required_approving_review_count": 1,
        "dismiss_stale_reviews_on_push": true,
        "require_code_owner_review": false,
        "require_last_push_approval": false,
        "require_extra_approval_for_unattributed_changes": false,
        "required_review_thread_resolution": false,
        "allowed_merge_methods": ["merge", "squash", "rebase"]
      }
    },
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": true,
        "required_status_checks": [
          {"context": "Pre-commit", "integration_id": 15368},
          {"context": "PR title", "integration_id": $publisher_id},
          {"context": "CodeQL (actions)", "integration_id": 15368},
          {"context": "CodeQL (python)", "integration_id": 15368},
          {"context": "CodeRabbit", "integration_id": 347564},
          {"context": "CodeRabbit approval", "integration_id": $publisher_id}
        ]
      }
    },
    {
      "type": "code_scanning",
      "parameters": {
        "code_scanning_tools": [
          {"tool": "CodeQL", "alerts_threshold": "none", "security_alerts_threshold": "high_or_higher"}
        ]
      }
    }
  ]
}
