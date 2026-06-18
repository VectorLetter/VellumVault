"""VideoVault — main entry point.

Supports two modes:
1. CLI mode:  vellumvault add <url>       — manually add a URL to process
2. Daemon mode: vellumvault run           — poll Feishu + process pending tasks
3. Status:    vellumvault status          — show task queue stats
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from .config import load_config
from .db import Database
from .models import TaskStatus
from .utils.logger import setup_logger, get_logger
from .utils.url_parser import detect_platform, is_valid_video_url

app = typer.Typer(
    name="vellumvault",
    help="Download, transcribe, summarize, and archive videos.",
)
console = Console()


def _init(config_path: str | None = None):
    """Initialize config, logger, and database."""
    config = load_config(config_path)
    log_dir = config.archive.root_path / "logs"
    setup_logger(config.logging.level, log_dir)
    db_path = config.archive.root_path / "db" / "archive.db"
    db = Database(db_path)
    return config, db


@app.command()
def add(
    url: str = typer.Argument(help="Video URL to process"),
    config_path: str = typer.Option(None, "--config", "-c", help="Config file path"),
    process_now: bool = typer.Option(True, "--process/--no-process", help="Process immediately"),
    download_only: bool = typer.Option(False, "--download-only", "-d", help="Only download, skip transcription and summary"),
    no_summary: bool = typer.Option(False, "--no-summary", help="Skip AI summary"),
):
    """Add a video URL to the queue and optionally process it now."""
    config, db = _init(config_path)
    log = get_logger()

    if not is_valid_video_url(url):
        console.print(f"[red]Invalid URL: {url}[/red]")
        raise typer.Exit(1)

    import json
    options = {"transcribe": True, "summarize": True}
    if download_only:
        options = {"transcribe": False, "summarize": False}
    elif no_summary:
        options["summarize"] = False

    platform = detect_platform(url)
    task = db.add_task(
        url=url, platform=platform.value, source="cli",
        options=json.dumps(options),
    )

    if task is None:
        console.print(f"[yellow]URL already in queue: {url}[/yellow]")
        raise typer.Exit(0)

    console.print(
        f"[green]Task #{task.id} added:[/green] "
        f"[{platform.value}] {url}"
    )

    if process_now:
        from .pipeline.runner import PipelineRunner

        runner = PipelineRunner(config, db)
        result = runner.process_task(task)

        if result["success"]:
            console.print(f"\n[bold green]✅ Done![/bold green] {result['title']}")
            console.print(f"📂 Archived to: {result.get('archive_dir', '')}")
            console.print(f"\n{result['summary']}")
        else:
            console.print(f"\n[bold red]❌ Failed:[/bold red] {result['error']}")

    db.close()


@app.command()
def run(
    config_path: str = typer.Option(None, "--config", "-c", help="Config file path"),
    once: bool = typer.Option(False, "--once", help="Run once and exit (don't loop)"),
):
    """Run the daemon: poll Feishu for new URLs and process pending tasks."""
    config, db = _init(config_path)
    log = get_logger()

    from .feishu.notifier import FeishuNotifier
    from .feishu.poller import FeishuPoller
    from .pipeline.runner import PipelineRunner

    runner = PipelineRunner(config, db)
    notifier = FeishuNotifier(config.feishu)

    has_feishu = bool(config.feishu.app_id and config.feishu.app_secret)
    poller = None
    if has_feishu:
        state_dir = config.archive.root_path / "db"
        poller = FeishuPoller(config.feishu, db, state_dir)
        log.info("Feishu polling enabled")
    else:
        log.info("Feishu not configured, running in local-only mode")

    log.info("VideoVault daemon started")

    # Reset any tasks stuck in intermediate states (from previous crash/restart)
    stuck = db.conn.execute(
        "UPDATE tasks SET status = 'pending', error_message = NULL "
        "WHERE status IN ('downloading', 'transcribing', 'summarizing', 'archiving')"
    )
    db.conn.commit()
    if stuck.rowcount > 0:
        log.info(f"Reset {stuck.rowcount} stuck task(s) to pending")

    try:
        while True:
            # Poll Feishu for new URLs
            if poller:
                try:
                    poller.poll()
                except Exception as e:
                    log.error(f"Feishu poll error: {e}")

            # Process pending tasks
            tasks = db.get_pending_tasks()
            for task in tasks:
                log.info(f"Processing task #{task.id}: {task.url}")
                result = runner.process_task(task)

                # Notify via Feishu
                if has_feishu and task.feishu_chat_id:
                    if result["success"]:
                        notifier.notify_success(task.feishu_chat_id, result)
                    else:
                        notifier.notify_failure(
                            task.feishu_chat_id, task.url, result["error"]
                        )

            if once:
                break

            # Sleep between polls
            time.sleep(config.feishu.poll_interval)

    except KeyboardInterrupt:
        log.info("Shutting down...")
    finally:
        if poller:
            poller.close()
        notifier.close()
        db.close()


@app.command()
def status(
    config_path: str = typer.Option(None, "--config", "-c", help="Config file path"),
):
    """Show task queue statistics."""
    config, db = _init(config_path)

    stats = db.get_stats()

    table = Table(title="VideoVault Task Queue")
    table.add_column("Status", style="bold")
    table.add_column("Count", justify="right")

    status_styles = {
        "pending": "yellow",
        "downloading": "blue",
        "transcribing": "blue",
        "summarizing": "blue",
        "archiving": "blue",
        "done": "green",
        "failed": "red",
    }

    total = 0
    for status_name, count in stats.items():
        style = status_styles.get(status_name, "")
        table.add_row(f"[{style}]{status_name}[/{style}]", str(count))
        total += count

    table.add_section()
    table.add_row("[bold]Total[/bold]", str(total))

    console.print(table)
    db.close()


@app.command()
def retry(
    config_path: str = typer.Option(None, "--config", "-c", help="Config file path"),
):
    """Retry all failed tasks."""
    config, db = _init(config_path)

    cursor = db.conn.execute(
        "UPDATE tasks SET status = 'pending', error_message = NULL "
        "WHERE status = 'failed'"
    )
    db.conn.commit()
    count = cursor.rowcount

    if count > 0:
        console.print(f"[green]{count} failed task(s) reset to pending[/green]")
        console.print("Run [bold]vellumvault run --once[/bold] to process them")
    else:
        console.print("[yellow]No failed tasks to retry[/yellow]")

    db.close()


@app.command()
def web(
    config_path: str = typer.Option(None, "--config", "-c", help="Config file path"),
):
    """Launch the web UI for managing videos locally."""
    from .web import launch
    launch(config_path=config_path)


def main():
    app()


if __name__ == "__main__":
    main()
