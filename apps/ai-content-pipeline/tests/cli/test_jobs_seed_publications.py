"""
`jobs seed-publications` (temporary, removed after the first deploy of the
publications record) only writes the local jobs DB. Driven through the `jobs` sub-app directly, so the top-level
startup preflight (Drive pull) never runs; profile loading is faked and
`PostingScheduler` is a tripwire, so a regression that would publish fails.
"""

import pytest
from typer.testing import CliRunner

from ai_content_pipeline.cli.commands import jobs as jobs_cli
from ai_content_pipeline.config import settings
from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.jobs import tasks
from ai_content_pipeline.jobs.store import JobStore, JobType

runner = CliRunner()


class _Tripwire:
    def __init__(self, *args, **kwargs):
        raise AssertionError("seed-publications must never publish")


@pytest.fixture(autouse=True)
def _never_publish(monkeypatch):
    monkeypatch.setattr(tasks, "PostingScheduler", _Tripwire)


def test_seed_publications_command_marks_past_days_and_reports_them(
    profile, tmp_path, monkeypatch
):
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(settings, "jobs_db_path", str(db_path))
    monkeypatch.setattr(jobs_cli, "resolve_profiles", lambda *args: [profile])
    week = "2000-01-03"
    folder = tasks._publications_dir(profile, Platform.META) / week / "day_1"
    folder.mkdir(parents=True)
    (folder / "upload_times.txt").write_text("2000-01-03T18:00:00Z", encoding="utf-8")
    store = JobStore(db_path)
    job_id = tasks.schedule_job_id(profile, Platform.META, week)
    store.create(job_id, JobType.SCHEDULE, profile.name, Platform.META)
    store.mark_running(job_id)
    store.close()

    result = runner.invoke(jobs_cli.app, ["seed-publications"])

    assert result.exit_code == 0, result.output
    assert f"haru meta {week} day_1" in result.output
    assert "Seeded 1 day(s)" in result.output
    reopened = JobStore(db_path)
    assert reopened.published_days("haru", Platform.META, week) == {"day_1"}


def test_seed_publications_command_without_a_db_does_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "jobs_db_path", str(tmp_path / "missing.db"))

    result = runner.invoke(jobs_cli.app, ["seed-publications"])

    assert result.exit_code == 0
    assert "No jobs database found" in result.output
    assert not (tmp_path / "missing.db").exists()
