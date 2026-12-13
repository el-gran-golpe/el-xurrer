"""Check GitHub rulesets against the reviewed JSON files. Writes require --apply."""

import argparse
import difflib
import json
import subprocess
from pathlib import Path

REPO = "el-gran-golpe/el-xurrer"
ENDPOINT = f"repos/{REPO}/rulesets"
RULESETS = Path(__file__).resolve().parents[1] / "rulesets"
MERGERS = "Main manual mergers"
CHECKS = "Main pull request checks"
FIELDS = {"name", "target", "enforcement", "bypass_actors", "conditions", "rules"}


def api(path, *args, body=None):
    return json.loads(
        subprocess.check_output(
            ["gh", "api", path, "-H", "X-GitHub-Api-Version: 2026-03-10", *args],
            input=json.dumps(body) if body is not None else None,
            text=True,
        )
    )


def definitions(directory):
    rulesets = {}
    for path in sorted(directory.glob("*.json")):
        data = json.loads(path.read_text())
        if set(data) != FIELDS or not data["name"] or not data["rules"]:
            raise ValueError(f"{path}: incomplete or unexpected ruleset fields")
        if data["name"] in rulesets:
            raise ValueError(f"{path}: duplicate ruleset name")
        rulesets[data["name"]] = data
    if not rulesets:
        raise ValueError(f"No ruleset definitions in {directory}")
    return rulesets


def comparable(data):
    """Ignore response metadata and normalize defaults returned by GitHub."""
    result = {key: data[key] for key in FIELDS if key in data}
    result["rules"] = []
    for rule in sorted(data["rules"], key=lambda r: r["type"]):
        params = dict(rule.get("parameters", {}))
        if rule["type"] == "pull_request":
            params.setdefault("required_reviewers", [])
            params.setdefault(
                "dismissal_restriction", {"enabled": False, "allowed_actors": []}
            )
        if rule["type"] == "required_status_checks":
            params.setdefault("do_not_enforce_on_create", False)
            params["required_status_checks"] = sorted(
                params["required_status_checks"], key=lambda check: check["context"]
            )
        result["rules"].append({"type": rule["type"], "parameters": params})
    return result


def differences(desired, *, require_bypasses=False):
    pages = api(
        f"{ENDPOINT}?includes_parents=false&per_page=100", "--paginate", "--slurp"
    )
    ids = {}
    for page in pages:
        for item in page:
            name = item["name"]
            if name not in desired or item["source_type"] != "Repository":
                continue
            if item["source"] != REPO or name in ids:
                raise ValueError(f"Ambiguous repository ruleset: {name}")
            ids[name] = item["id"]

    changes = []
    for name, config in desired.items():
        if name not in ids:
            print(f"Missing: {name}")
            changes.append((None, config))
            continue
        path = f"{ENDPOINT}/{ids[name]}"
        live = api(f"{path}?includes_parents=false")
        if live["name"] != name or live["target"] != config["target"]:
            raise ValueError(f"Unexpected ruleset name or target at {path}")
        local = comparable(config)
        remote = comparable(live)
        # GitHub hides bypasses from callers without ruleset write access.
        if "bypass_actors" not in remote:
            if require_bypasses:
                raise ValueError(f"{name}: cannot verify bypass permissions")
            print(
                f"::warning::{name}: GitHub omitted bypass actors from the comparison"
            )
            del local["bypass_actors"]
        if remote != local:
            print(f"Different: {name}")
            print(
                "\n".join(
                    difflib.unified_diff(
                        json.dumps(remote, indent=2, sort_keys=True).splitlines(),
                        json.dumps(local, indent=2, sort_keys=True).splitlines(),
                        fromfile="GitHub",
                        tofile="repository",
                        lineterm="",
                    )
                )
            )
            changes.append((path, config))
        else:
            print(f"Matches: {name}")
    return changes


def sync(desired, *, apply=False):
    if apply and CHECKS in desired and MERGERS not in desired:
        raise ValueError(f"{CHECKS} requires the {MERGERS} definition")
    changes = differences(desired, require_bypasses=apply)
    if not changes:
        return
    if not apply:
        raise SystemExit("GitHub rulesets differ from .github/rulesets/")

    # Verify the team restriction before lifting the temporary lock on main.
    changes.sort(key=lambda change: change[1]["name"] != MERGERS)
    for index, (path, config) in enumerate(changes, start=1):
        method = "PUT" if path else "POST"
        api(path or ENDPOINT, "--method", method, "--input", "-", body=config)
        verify = desired if index == len(changes) else {config["name"]: config}
        if differences(verify, require_bypasses=True):
            raise SystemExit(
                f"GitHub rulesets still differ after applying {config['name']}"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="Create or update rulesets"
    )
    sync(definitions(RULESETS), apply=parser.parse_args().apply)
