"""
`jobs approve` / `jobs reject` answer an approval request from the command
line, the same commands the Telegram buttons call. Like `jobs status`, they
only touch the local jobs DB: no Drive pull, no profile loading.
"""

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ai_content_pipeline.cli import main as cli_main
from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.story import Arc
from ai_content_pipeline.jobs import approvals
from ai_content_pipeline.jobs.store import JobStore

runner = CliRunner()
WEEK = "2027-01-04"


def _blow_up(*args, **kwargs):
    raise AssertionError("answering an approval must never touch the network")


class _NetworkTripwire:
    def pull(self, *args, **kwargs):
        _blow_up()


def _use_argv(monkeypatch, *args):
    # main_callback's special case keys off the real sys.argv.
    monkeypatch.setattr(sys, "argv", ["main.py", *args])


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(cli_main, "get_gdrive_sync", lambda: _NetworkTripwire())
    monkeypatch.setattr(cli_main.profile_repository, "load_profiles", _blow_up)
    monkeypatch.setattr(settings, "story_approval_required", True)


def _store() -> JobStore:
    path = Path(settings.jobs_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return JobStore(path)


@pytest.fixture
def held_arc():
    store = _store()
    arc = Arc(
        start_week=WEEK,
        weeks=12,
        title="t",
        premise="p",
        goal="g",
        conflict="c",
        starting_point="s",
        ending_point="e",
        summary="sum",
    )
    approval_id = approvals.request_arc_approval(store, "haru", arc)
    store.close()
    return approval_id


def test_jobs_approve_approves_the_arc(monkeypatch, held_arc):
    _use_argv(monkeypatch, "jobs", "approve", str(held_arc))

    result = runner.invoke(cli_main.app, ["jobs", "approve", str(held_arc)])

    assert result.exit_code == 0, result.output
    assert f"#{held_arc} arc haru {WEEK} approved" in result.output
    store = _store()
    assert approvals.is_approved(store, approvals.ARC, "haru", WEEK)
    assert store.approval(held_arc)["decided_by"] == "cli"
    store.close()


def test_jobs_reject_rejects_the_arc(monkeypatch, held_arc):
    _use_argv(monkeypatch, "jobs", "reject", str(held_arc))

    result = runner.invoke(cli_main.app, ["jobs", "reject", str(held_arc)])

    assert result.exit_code == 0, result.output
    store = _store()
    assert approvals.is_rejected(store, approvals.ARC, "haru", WEEK)
    store.close()


def test_answering_an_unknown_or_answered_approval_fails(monkeypatch, held_arc):
    _use_argv(monkeypatch, "jobs", "approve", "999")

    unknown = runner.invoke(cli_main.app, ["jobs", "approve", "999"])
    runner.invoke(cli_main.app, ["jobs", "approve", str(held_arc)])
    again = runner.invoke(cli_main.app, ["jobs", "reject", str(held_arc)])

    assert unknown.exit_code == 1 and "#999 does not exist" in unknown.output
    assert again.exit_code == 1 and "already approved" in again.output


def test_jobs_status_lists_what_waits_for_an_answer(monkeypatch, held_arc):
    _use_argv(monkeypatch, "jobs", "status")

    result = runner.invoke(cli_main.app, ["jobs", "status"])

    assert result.exit_code == 0, result.output
    assert f"Waiting for your approval:\n- #{held_arc} arc haru {WEEK}" in result.output


def test_jobs_approve_after_a_double_dash_skips_the_preflight_too(
    monkeypatch, held_arc
):
    """Click takes `main.py -- jobs approve 1` as the same command."""
    _use_argv(monkeypatch, "--", "jobs", "approve", str(held_arc))

    result = runner.invoke(cli_main.app, ["--", "jobs", "approve", str(held_arc)])

    assert result.exit_code == 0, result.output
    store = _store()
    assert approvals.is_approved(store, approvals.ARC, "haru", WEEK)
    store.close()
