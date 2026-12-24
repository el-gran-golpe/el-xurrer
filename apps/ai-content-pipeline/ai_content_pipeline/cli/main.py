import sys
import typer
from loguru import logger

from ai_content_pipeline.cli.commands.utils import profile_repository, get_gdrive_sync
from ai_content_pipeline.cli.commands.meta import app as meta_app
from ai_content_pipeline.cli.commands.fanvue import app as fanvue_app
from ai_content_pipeline.cli.commands.all import (
    app as all_app,
    configure_run_all_logging,
)
from ai_content_pipeline.cli.commands.jobs import app as jobs_app
from ai_content_pipeline.cli.commands.arc import app as arc_app
from ai_content_pipeline.cli.commands.chapter import app as chapter_app

# Baseline DEBUG for everything (only run_all command overwrites this internally)
logger.remove()
logger.add(sys.stderr, level="DEBUG")

STARTUP_PREFLIGHT_BANNER = r"""
+------------------------------------------------------------+
|        __    CLI STARTUP PREFLIGHT                         |
|       / /    Google Drive sync -> profile/config checks    |
|   ___/ /     selected command runs after this block        |
+------------------------------------------------------------+
""".strip()

STARTUP_PREFLIGHT_COMPLETE = (
    "+------------------- PREFLIGHT COMPLETE --------------------+"
)

app = typer.Typer(help="Top‑level CLI: meta, fanvue, or all")


def _print_startup_preflight_banner() -> None:
    typer.echo(f"\n{STARTUP_PREFLIGHT_BANNER}", err=True)


def _print_startup_preflight_complete() -> None:
    typer.echo(STARTUP_PREFLIGHT_COMPLETE, err=True)


_LOCAL_JOBS_COMMANDS = {("jobs", "status"), ("jobs", "approve"), ("jobs", "reject")}


def _command() -> tuple[str, ...]:
    """The first two words of the command line (e.g. `jobs approve`), past
    a leading `--`, which Click also accepts before the command."""
    words = sys.argv[1:]
    while words[:1] == ["--"]:
        words = words[1:]
    return tuple(words[:2])


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context):
    """
    1) Sync resources from Google Drive
    2) Load & validate profiles
    """
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        return

    # `jobs status` (a read-only report) and `jobs approve`/`jobs reject`
    # (one row of the jobs DB) only touch the local jobs DB: they must never
    # pull from Google Drive or load profiles (no network, no dependency on
    # resources/ being in any particular state), so they skip this whole
    # preflight instead of just no-opping it.
    if _command() in _LOCAL_JOBS_COMMANDS:
        return

    # If running the full pipeline, switch to INFO before sync/load.
    if _command() in {
        ("all", "run_all"),
        ("jobs", "run"),
        ("jobs", "serve"),
    }:
        configure_run_all_logging()

    _print_startup_preflight_banner()

    # `jobs seed-publications` only writes the local jobs DB and promises
    # that no API is called: it needs the profiles, which load from the
    # local resources, but never a Drive pull (temporary, goes away with the
    # command).
    seeding = _command() == ("jobs", "seed-publications")
    try:
        if not seeding:
            get_gdrive_sync().pull(profile_repository.resource_path)
    except Exception as e:
        logger.error("Failed to sync resources from Google Drive: {}", e)
        raise typer.Exit(1)

    try:
        profile_repository.load_profiles()
    except Exception as e:
        logger.error("Failed to load profiles: {}", e)
        raise typer.Exit(1)

    _print_startup_preflight_complete()


app.add_typer(
    meta_app,
    name="meta",
    help="Instagram publishing commands with Facebook Page auth and shared staging",
)
app.add_typer(fanvue_app, name="fanvue", help="FANVUE pipeline commands")
app.add_typer(
    all_app,
    name="all",
    help="End-to-end Instagram Page-token posting and Fanvue pipelines",
)
app.add_typer(
    jobs_app,
    name="jobs",
    help="Resumable DAG pipeline (story -> plan -> generate -> schedule)",
)
app.add_typer(arc_app, name="arc", help="Season-level story arc commands")
app.add_typer(chapter_app, name="chapter", help="Chapter-level story commands")

if __name__ == "__main__":
    app()
