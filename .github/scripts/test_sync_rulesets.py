import json
from copy import deepcopy
from unittest.mock import call, patch

import pytest

import sync_rulesets as sync


@pytest.fixture
def configs():
    desired = sync.definitions(sync.RULESETS)
    return {
        key: desired[key] for key in ("Main pull request checks", "Main manual mergers")
    }


@pytest.fixture
def api():
    with patch.object(sync, "api") as mock:
        yield mock


def summary(config, number):
    return {
        "id": number,
        "name": config["name"],
        "source": sync.REPO,
        "source_type": "Repository",
    }


def test_github_defaults_and_rule_order_do_not_trigger_writes(configs, api):
    checks = deepcopy(configs["Main pull request checks"])
    mergers = configs["Main manual mergers"]
    checks["rules"].reverse()
    for rule in checks["rules"]:
        if rule["type"] == "pull_request":
            rule["parameters"]["dismissal_restriction"] = {
                "enabled": False,
                "allowed_actors": [],
            }
        if rule["type"] == "required_status_checks":
            rule["parameters"]["do_not_enforce_on_create"] = False
            rule["parameters"]["required_status_checks"].reverse()

    api.side_effect = [
        [[summary(mergers, 2)], [summary(checks, 1)]],
        {**checks, **summary(checks, 1), "updated_at": "2026-01-01"},
        {**mergers, **summary(mergers, 2)},
    ]
    sync.sync(configs, apply=True)
    assert api.call_count == 3


def test_extra_update_restriction_is_detected(configs, api):
    checks = configs["Main pull request checks"]
    mergers = configs["Main manual mergers"]
    api.side_effect = [
        [[summary(checks, 1), summary(mergers, 2)]],
        {**checks, "rules": [*checks["rules"], {"type": "update"}]},
        mergers,
    ]
    assert sync.differences(configs) == [(f"{sync.ENDPOINT}/1", checks)]


def test_unmanaged_and_inherited_rulesets_are_untouched(configs, api):
    checks = configs["Main pull request checks"]
    other = {**summary(checks, 7), "name": "Unrelated"}
    inherited = {**summary(checks, 8), "source_type": "Organization"}
    api.return_value = [[other, inherited]]
    assert sync.differences({checks["name"]: checks}) == [(None, checks)]
    api.assert_called_once()


def test_ambiguous_remote_name_fails_before_changes(configs, api):
    checks = configs["Main pull request checks"]
    api.return_value = [[summary(checks, 1), summary(checks, 2)]]
    with pytest.raises(ValueError, match="Ambiguous"):
        sync.differences(configs)
    api.assert_called_once()


def test_duplicate_local_name_is_rejected(configs, tmp_path):
    data = json.dumps(configs["Main manual mergers"])
    for name in ("a.json", "b.json"):
        (tmp_path / name).write_text(data)
    with pytest.raises(ValueError, match="duplicate"):
        sync.definitions(tmp_path)


def test_default_mode_reports_missing_ruleset_without_writing(configs, api):
    api.return_value = [[]]
    with pytest.raises(SystemExit, match="differ"):
        sync.sync(configs)
    api.assert_called_once()


def mock_locked_main(api, configs, *, ignore_merger_update=False):
    checks = configs["Main pull request checks"]
    live = {11: {**checks, "rules": [*checks["rules"], {"type": "update"}]}}
    if ignore_merger_update:
        live[12] = {**configs["Main manual mergers"], "enforcement": "disabled"}

    def request(path, *args, body=None):
        endpoint = path.split("?")[0]
        if endpoint == sync.ENDPOINT and body is None:
            return [[summary(config, number) for number, config in live.items()]]
        number = 12 if endpoint == sync.ENDPOINT else int(endpoint.rsplit("/", 1)[1])
        if body is None:
            return live[number]
        if number != 12 or not ignore_merger_update:
            live[number] = body
        return {**body, "id": number}

    api.side_effect = request
    return live


def test_apply_verifies_mergers_before_unlocking_checks(configs, api):
    live = mock_locked_main(api, configs)
    sync.sync(configs, apply=True)
    assert [c for c in api.call_args_list if "body" in c.kwargs] == [
        call(
            sync.ENDPOINT,
            "--method",
            "POST",
            "--input",
            "-",
            body=configs["Main manual mergers"],
        ),
        call(
            f"{sync.ENDPOINT}/11",
            "--method",
            "PUT",
            "--input",
            "-",
            body=configs["Main pull request checks"],
        ),
    ]
    assert live == {
        11: configs["Main pull request checks"],
        12: configs["Main manual mergers"],
    }


def test_failed_merger_verification_keeps_checks_locked(configs, api):
    live = mock_locked_main(api, configs, ignore_merger_update=True)
    with pytest.raises(SystemExit, match="still differ"):
        sync.sync(configs, apply=True)
    assert {"type": "update"} in live[11]["rules"]


def test_missing_merger_definition_cannot_unlock_checks(configs, api):
    live = mock_locked_main(api, configs)
    del configs["Main manual mergers"]
    with pytest.raises(ValueError, match="Main manual mergers"):
        sync.sync(configs, apply=True)
    assert {"type": "update"} in live[11]["rules"]


def test_apply_fails_if_github_does_not_reflect_the_change(configs, api):
    mergers = configs["Main manual mergers"]
    api.side_effect = [[[]], {}, [[]]]
    with pytest.raises(SystemExit, match="still differ"):
        sync.sync({mergers["name"]: mergers}, apply=True)


def test_read_only_comparison_warns_if_bypasses_are_hidden(configs, api, capsys):
    checks = configs["Main pull request checks"]
    hidden = {k: v for k, v in checks.items() if k != "bypass_actors"}
    api.side_effect = [[[summary(checks, 1)]], hidden]
    sync.sync({checks["name"]: checks})
    assert "omitted bypass actors" in capsys.readouterr().out


def test_apply_stops_before_writing_if_bypasses_are_hidden(configs, api):
    mergers = configs["Main manual mergers"]
    hidden = {k: v for k, v in mergers.items() if k != "bypass_actors"}
    api.side_effect = [[[summary(mergers, 2)]], hidden]
    with pytest.raises(ValueError, match="bypass"):
        sync.sync(configs, apply=True)
    assert api.call_count == 2
