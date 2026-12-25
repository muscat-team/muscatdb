from __future__ import annotations

import dataclasses
import getpass
import logging
import os
import re
import signal
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import click
import typer
from typer.main import TyperCommand
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
)
from rich.table import Table

from muscat_db import __version__
from muscat_db.db_backup import backup_dir
from muscat_db.instruments import INSTRUMENTS, OBSLOG_BASE
from muscat_db.obsdate_normalize import (
    LCO_INSTRUMENTS,
    apply_plan,
    dedupe_conflicts,
    plan_all,
)
from muscat_db.build_status import build_age
from muscat_db.propid_backfill import PROPID_INSTRUMENTS
from muscat_db import scan_failures, scanner
from muscat_db.audit import DEFAULT_MIN_AGE_DAYS
from muscat_db.sweep import DEFAULT_WORKERS as SWEEP_DEFAULT_WORKERS
from muscat_db.scanner import scan_date, scan_missing_dates, scan_yesterday
from muscat_db.summarizer import summarize_csv

_INST_CHOICES = click.Choice(list(INSTRUMENTS))
_CCD_CHOICES = click.Choice(["0", "1", "2", "3"])


class _Cmd(TyperCommand):
    """Command that shows valid choices for missing arguments."""

    def main(self, *args, **kwargs):
        try:
            return super().main(*args, **kwargs)
        except click.MissingParameter as e:
            param = e.param
            if param is not None:
                ptype = param.type
                choices = getattr(ptype, "choices", None)
                if choices:
                    msg = f"Missing argument '{param.name}'. Choose from: {', '.join(choices)}"
                    raise click.UsageError(msg) from e
                if isinstance(ptype, click.IntRange):
                    r = f"{ptype.min or 0}-{ptype.max or '?'}"
                    msg = f"Missing argument '{param.name}'. Valid range: {r}"
                    raise click.UsageError(msg) from e
            raise


app = typer.Typer(
    name="muscat-db",
    help="MuSCAT observation log pipeline",
    no_args_is_help=True,
)
# highlight=False: rich's automatic repr-highlighting inserts its own ANSI
# spans around anything that looks like a Python literal (numbers, quoted
# strings, list brackets) *inside* an already-styled message, splitting a
# plain substring like "unknown pipeline" or "0 frames remain" across several
# escape-coded fragments. That only matters when color is actually emitted --
# but rich decides whether to color at Console-construction time from the
# ambient environment (this module-level singleton is built once, at import),
# so a later per-invocation override (e.g. a test passing NO_COLOR) cannot
# undo it. Disabling highlighting keeps our own explicit "[red]"/"[green]"
# markup intact while making every message's substrings contiguous
# regardless of the ambient FORCE_COLOR/NO_COLOR/TTY state.
console = Console(highlight=False)

_WORKER_OPTION = typer.Option(None, "--workers", "-w", help="Parallel worker count (default: cpu_count)")


def _db_option() -> typer.models.OptionInfo:
    """``--db`` option whose default comes from ``MUSCAT_DB_PATH``.

    The web server and ``db_path()`` already resolve the database from
    ``MUSCAT_DB_PATH`` (loaded from the checkout's ``.env``), but the CLI
    ``--db`` flags hard-coded ``muscat.db`` relative to cwd. That only worked by
    accident (cwd happened to be a tree that held ``muscat.db``) and breaks once
    a command runs from a dedicated deploy checkout (issue #26) where the real
    DB lives elsewhere. Default the option from the same env the rest of the app
    reads so every command targets the configured DB from anywhere *under* that
    checkout (``find_dotenv(usecwd=True)`` searches upward from cwd for its
    ``.env``) -- run from an unrelated directory with ``MUSCAT_DB_PATH`` unset
    and this still falls back to creating an empty ``./muscat.db`` there, same
    as before this fix. Callers (the nightly cron, deploy.yml) must still cd
    into the checkout.
    """
    return typer.Option(
        os.environ.get("MUSCAT_DB_PATH", "muscat.db"),
        "--db",
        help="SQLite database path (default: $MUSCAT_DB_PATH or muscat.db)",
    )


def _require_existing_db(ctx: typer.Context, db: str, action: str) -> None:
    """Refuse when ``--db`` fell through to the bare cwd-relative default.

    ``_db_option()`` defaults to ``$MUSCAT_DB_PATH`` and only falls back to a
    cwd-relative ``muscat.db`` when that is unset. A command that resolves to
    the fallback, in a directory with no database, is almost always a
    misconfiguration (wrong working directory, or a deploy checkout whose
    ``.env`` is missing) rather than a request to start a fresh database there,
    and every caller of this writes to whatever it resolves (issue #122, #134).

    ``get_parameter_source`` lets an explicit ``--db <path>`` through even when
    that path does not exist yet, since typing it out is deliberate. A set
    ``MUSCAT_DB_PATH`` is likewise treated as deliberate configuration.

    Only the write-side commands call this. ``serve``, ``restart`` and
    ``build-static-site`` are left unguarded on purpose: an empty database
    there is visible within seconds and nothing is damaged by finding out that
    way.
    """
    if (
        ctx.get_parameter_source("db") != click.ParameterSource.DEFAULT
        or os.environ.get("MUSCAT_DB_PATH")
        or os.path.exists(db)
    ):
        return
    console.print(
        f"[red]Refusing to {action}: no database exists at the default path "
        f"'{db}', and MUSCAT_DB_PATH is not set.[/]"
    )
    console.print(
        "[red]This usually means the command ran from the wrong working "
        "directory, or the deploy checkout's .env is missing -- continuing "
        "here would act on a new, near-empty database instead of the real "
        "one.[/]"
    )
    console.print(f"[dim]Pass --db <path> explicitly to {action} against a genuinely new database.[/]")
    raise typer.Exit(1)


def _log_startup_banner(command: str) -> None:
    """Print a versioned startup header so log files show exactly which build ran and when.

    The banner is written to *stdout* so it is captured alongside the rest of
    the command output when the caller redirects stdout (e.g. via cron >>=).
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    separator = "=" * 60
    console.print(f"[bold]{separator}[/]")
    console.print(f"[bold cyan]muscat-db v{__version__}[/]  |  [dim]{now}[/]")
    console.print(f"[dim]command:[/] [green]{command}[/]")
    console.print(f"[bold]{separator}[/]")


def _complete_instrument() -> list[str]:
    return list(INSTRUMENTS)


def _complete_ccd() -> list[str]:
    return ["0", "1", "2", "3"]


def _complete_year() -> list[str]:
    this_year = date.today().year
    return ["all", *(str(y)[2:] for y in range(this_year, this_year - 5, -1))]


def _complete_obsdate(ctx: typer.Context) -> list[str]:
    instrument = ctx.params.get("instrument")
    if not instrument or instrument not in INSTRUMENTS:
        return _complete_year()
    basedir = f"{OBSLOG_BASE}/{instrument}"
    if not os.path.isdir(basedir):
        return _complete_year()
    return sorted(
        (d for d in os.listdir(basedir) if os.path.isdir(f"{basedir}/{d}") and d.isdigit()),
        reverse=True,
    )[:50]


def _obsdate_callback(value: str) -> str:
    if not re.fullmatch(r"\d{6}", value):
        raise typer.BadParameter(f"must be 6-digit yymmdd, got '{value}'")
    return value


@app.command(cls=_Cmd)
def scan(
    instrument: str = typer.Argument(
        ..., help="Instrument name", autocompletion=_complete_instrument,
        click_type=_INST_CHOICES,
    ),
    obsdate: str = typer.Argument(
        ..., help="Observation date (yymmdd)", autocompletion=_complete_obsdate,
        callback=_obsdate_callback,
    ),
    workers: int | None = _WORKER_OPTION,
):
    """Scan FITS files and generate observation log CSV for a single date."""
    try:
        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("[bold]{task.fields[filename]}"),
            TimeRemainingColumn(),
            console=console,
        ) as progress:
            result = scan_date(instrument, obsdate, max_workers=workers, progress=progress)
        if not result:
            console.print(f"[yellow]No FITS files found for {instrument} {obsdate}[/]")
        else:
            per_ccd = result["per_ccd"]
            parts = [f"CCD{c}: {n}" for c, n in sorted(per_ccd.items())]
            console.print(f"[green]{instrument} {obsdate}: {result['total']} frames ({', '.join(parts)})[/]")
            removed_ccds = result.get("removed_ccds") or []
            if removed_ccds:
                ccd_list = ", ".join(f"CCD{c}" for c in removed_ccds)
                console.print(f"[yellow]Removed stale obslog CSV(s) with no current matches: {ccd_list}[/]")
    except Exception as e:
        console.print(f"[red]Error: {e}[/]")
        raise typer.Exit(1)


@app.command(cls=_Cmd)
def scan_missing(
    instrument: str = typer.Argument(
        ..., help="Instrument name", autocompletion=_complete_instrument,
        click_type=_INST_CHOICES,
    ),
    year: str = typer.Argument(
        ..., help="Year prefix (e.g. 25) or 'all' for every date dir",
        autocompletion=_complete_year,
    ),
    workers: int | None = _WORKER_OPTION,
    force: bool = typer.Option(
        False, "--force", "-f",
        help="Rescan every date with FITS data, overwriting existing obslog CSVs.",
    ),
):
    """Scan all dates for an instrument that don't yet have an obslog (or all, with --force)."""
    _log_startup_banner(f"scan-missing {instrument} {year}")
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[bold]{task.fields[filename]}"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        dates = scan_missing_dates(
            instrument, year, max_workers=workers, progress=progress, force=force,
        )
    label = "Rescanned" if force else "Scanned"
    if dates:
        console.print(f"[green]{label} {len(dates)} dates for {instrument}[/]")
    else:
        console.print(f"[yellow]No dates found for {instrument} {year}[/]")


@app.command(cls=_Cmd)
def scan_all(
    year: str = typer.Argument(
        ..., help="Year prefix (e.g. 25) or 'all' for every date dir",
        autocompletion=_complete_year,
    ),
    workers: int | None = _WORKER_OPTION,
):
    """Scan missing dates for all instruments."""
    _log_startup_banner(f"scan-all {year}")
    from muscat_db.scanner import scan_all_instruments
    result = scan_all_instruments(year, max_workers=workers)
    total = sum(len(v) for v in result.values())
    if result:
        for name, dates in result.items():
            for d in dates:
                console.print(f"  [green]{name} {d}[/]")
        console.print(f"[green]Scanned {total} dates across {len(result)} instruments[/]")
    else:
        console.print("[yellow]No new dates found[/]")


@app.command(name="scan-yesterday", cls=_Cmd)
def scan_yesterday_cmd(
    workers: int | None = _WORKER_OPTION,
):
    """Scan yesterday's data for all instruments, then rescan late or partial
    deliveries from the days before (cron-friendly)."""
    _log_startup_banner("scan-yesterday")
    obsdate = scanner.yesterday_obsdate()
    scanned = scan_yesterday(max_workers=workers)
    if scanned:
        console.print(f"[green]Scanned yesterday for: {', '.join(scanned)}[/]")
    else:
        console.print("[yellow]No data found for yesterday[/]")
    # Exit 0 regardless: the cron runs `scan-yesterday && build-db`, and one
    # instrument's failure must not also skip everyone else's rebuild (#196).
    failed = sorted(
        e["instrument"] for e in scan_failures.pending(scanner.OBSLOG_BASE)
        if e["obsdate"] == obsdate
    )
    if failed:
        console.print(
            f"[red]Scan failed for {obsdate}: {', '.join(failed)} "
            "-- recorded for retry; see `muscat-db scan-failures`[/]"
        )
    _report_recent_rescan(workers)


def _report_recent_rescan(workers: int | None) -> None:
    from muscat_db.sweep import rescan_recent

    try:
        result = rescan_recent(max_workers=workers)
    except Exception as exc:  # same reason as above: never stop the rebuild
        logging.getLogger(__name__).warning("lookback rescan failed", exc_info=True)
        console.print(f"[red]Lookback rescan failed: {type(exc).__name__}: {exc}[/]", soft_wrap=True)
        return
    for name, dates in result.scanned.items():
        for obsdate in dates:
            console.print(f"[green]Rescanned {name} {obsdate}[/]")
    for name, obsdate in result.failed:
        console.print(f"[red]Rescan of {name} {obsdate} failed; it is retried next run[/]")
    for name, obsdate, why in result.held:
        console.print(f"[yellow]Held {name} {obsdate}, not rescanned: {why}[/]", soft_wrap=True)


@app.command(name="build-status", cls=_Cmd)
def build_status_cmd(
    db: str = _db_option(),
    max_age_hours: float = typer.Option(
        36.0, "--max-age-hours", min=0.0,
        help="Exit 1 if the last build-db is older than this (default 36)",
    ),
):
    """Report the age of the last build-db; exit 1 if stale or unknown (#237)."""
    age = build_age(db)
    if age is None:
        console.print(
            f"[red]No last_build_at in {db}: cannot tell when it was last built[/]",
            soft_wrap=True,
        )
        raise typer.Exit(1)
    hours = age.total_seconds() / 3600
    if hours > max_age_hours:
        console.print(
            f"[red]{db} was last built {hours:.1f} h ago (limit {max_age_hours:g} h)[/]",
            soft_wrap=True,
        )
        raise typer.Exit(1)
    console.print(f"[green]{db} was last built {hours:.1f} h ago[/]", soft_wrap=True)


@app.command(name="backup-control-plane", cls=_Cmd)
def backup_control_plane_cmd():
    """pg_dump the Postgres control plane (MUSCAT_POSTGRES_DSN) next to the
    muscat.db snapshots; exit 1 on failure (issue #51 step C)."""
    from muscat_db import pg_backup

    try:
        dest = pg_backup.dump_control_plane()
    except pg_backup.ControlPlaneBackupError as exc:
        console.print(f"[red]Control-plane backup failed: {exc}[/]", soft_wrap=True)
        raise typer.Exit(1)
    console.print(f"[green]Control-plane backup written to {dest}[/]", soft_wrap=True)


@app.command(name="scan-failures", cls=_Cmd)
def scan_failures_cmd():
    """List obslog scans that failed and have not since succeeded."""
    entries = scan_failures.pending(scanner.OBSLOG_BASE)
    if not entries:
        console.print("[green]No open scan failures[/]")
        return
    table = Table(title=f"Open scan failures ({scan_failures.ledger_path(scanner.OBSLOG_BASE)})")
    for col in ("instrument", "obsdate", "attempts", "first failed", "last failed", "data root", "reason"):
        table.add_column(col)
    for e in sorted(entries, key=lambda e: (e["instrument"], e["obsdate"])):
        table.add_row(
            e["instrument"], e["obsdate"], str(e.get("attempts", 1)),
            e.get("first_failed", ""), e.get("last_failed", ""), e.get("data_root", ""),
            e.get("reason", ""),
        )
    console.print(table)


@app.command(cls=_Cmd)
def summary(
    instrument: str = typer.Argument(
        ..., help="Instrument name", autocompletion=_complete_instrument,
        click_type=_INST_CHOICES,
    ),
    obsdate: str = typer.Argument(
        ..., help="Observation date (yymmdd)", autocompletion=_complete_obsdate,
        callback=_obsdate_callback,
    ),
    ccd: int = typer.Argument(
        ..., help="CCD number", autocompletion=_complete_ccd,
        click_type=_CCD_CHOICES,
    ),
):
    """Print summary of an observation log (table layout)."""
    rows = summarize_csv(instrument, obsdate, ccd)
    if not rows:
        console.print(f"[red]No obslog for {instrument} {obsdate} ccd{ccd}[/]")
        return
    table = Table(title=f"{instrument} {obsdate} CCD{ccd} — Summary")
    table.add_column("OBJECT", style="cyan")
    table.add_column("EXPTIME", justify="right")
    table.add_column("READ_MODE")
    table.add_column("FRAME#1", justify="right")
    table.add_column("FRAME#2", justify="right")
    table.add_column("UT-STRT1")
    table.add_column("UT-STRT2")
    table.add_column("NFRAMES", justify="right")
    for r in rows:
        table.add_row(
            r.object, r.exptime, r.read_mode,
            r.frame_start, r.frame_end,
            r.ut_start, r.ut_end,
            str(r.nframes),
        )
    console.print(table)


@app.command(cls=_Cmd)
def build_db(
    ctx: typer.Context,
    db: str = _db_option(),
):
    """Build SQLite database from all CSV observation logs."""
    _log_startup_banner(f"build-db --db {db}")
    _require_existing_db(ctx, db, "build")
    _run_build_db(db)


def _run_build_db(db: str) -> None:
    from muscat_db.database import build_db as _build_db
    console.print("[cyan]Scanning observation logs...[/]")
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[bold]{task.fields[filename]}"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        count = _build_db(db, progress=progress)
    console.print(f"[green]Database built: {count} frames indexed in {db}[/]")


@app.command(name="sweep", cls=_Cmd)
def sweep_cmd(
    ctx: typer.Context,
    workers: int = typer.Option(
        SWEEP_DEFAULT_WORKERS, "--workers", "-w",
        help="Parallel worker count (default leaves most of the host to photometry)",
    ),
    build: bool = typer.Option(
        False, "--build-db",
        help="Rebuild the database afterwards, only if the sweep wrote any obslog CSVs",
    ),
    db: str = _db_option(),
):
    """Backfill: scan every missing date of every instrument, then retry open scan failures.

    Meant for a weekly cron entry. Skips itself while photometry/fit jobs are
    active. Never rescans a date with a known cause (see `audit`) or one where
    it would leave fewer rows than the existing CSV, and skips incomplete dates
    whose raw files have not changed since the last sweep.
    """
    from muscat_db.sweep import run_sweep

    _log_startup_banner(f"sweep --workers {workers}{' --build-db' if build else ''}")
    if build:
        _require_existing_db(ctx, db, "build")
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[bold]{task.fields[filename]}"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        result = run_sweep(max_workers=workers, progress=progress)
    if result.skipped:
        console.print(f"[yellow]Sweep skipped: {result.skipped}[/]")
        return
    for name, dates in result.scanned.items():
        console.print(f"[green]Scanned {len(dates)} missing date(s) for {name}: {', '.join(dates)}[/]")
    for inst, obsdate in result.retried:
        console.print(f"[green]Retried {inst} {obsdate}: scanned cleanly[/]")
    for inst, obsdate in result.failed:
        console.print(f"[red]Retried {inst} {obsdate}: still failing (see `muscat-db scan-failures`)[/]")
    for inst, obsdate, why in result.held:
        console.print(f"[yellow]Held {inst} {obsdate}, not rescanned: {why}[/]")
    if result.unchanged:
        console.print(f"[dim]{result.unchanged} incomplete date(s) skipped: raw files unchanged since the last sweep[/]")
    if not result.changed:
        console.print("[green]Nothing to rescan[/]")
        return
    if build:
        _run_build_db(db)


@app.command(name="audit", cls=_Cmd)
def audit_cmd(
    db: str = _db_option(),
    min_age_days: int = typer.Option(
        DEFAULT_MIN_AGE_DAYS, "--min-age-days", help="Skip dates younger than this; their delivery may still be arriving",
    ),
    notify: bool = typer.Option(
        True, "--notify/--no-notify",
        help="Post new or changed mismatches to Slack and remember them for the next run",
    ),
):
    """Compare raw files on disk with database rows per instrument/date/CCD; report differences.

    Read-only: never rescans. Known causes (#197, #198) are tagged and never alert.
    """
    from muscat_db.audit import report, run_audit

    _log_startup_banner(f"audit --db {db}")
    if not os.path.exists(db):
        console.print(f"[red]No database at {db}; nothing to audit against.[/]")
        raise typer.Exit(1)
    report(run_audit(db, min_age_days=min_age_days), notify=notify)


@app.command(cls=_Cmd, name="build-static-site")
def build_static_site(
    out: str = typer.Option("site", "--out", "-o", help="Output directory for the static site"),
    db: str = _db_option(),
    scrub_notes: bool = typer.Option(
        True, "--scrub-notes/--keep-notes",
        help="Blank private notes/usernames and redact host home paths",
    ),
    base_path: str = typer.Option(
        "", "--base-path",
        help="Force root-absolute links under this base (default: depth-relative links that work anywhere)",
    ),
    examples: int = typer.Option(
        2, "--examples", min=0,
        help="Max example detail pages per parametric route",
    ),
    figures: bool = typer.Option(
        True, "--figures/--no-figures",
        help="Copy referenced photometry/transit-fit figures into the site",
    ),
):
    """Build a static, navigable snapshot of the web UI for GitHub Pages."""
    _log_startup_banner(f"build-static-site --out {out}")
    from muscat_db.static_site import build_site
    console.print(f"[cyan]Building static site into {out}/ from {db}...[/]")
    stats = build_site(
        out,
        db_path=db,
        scrub_notes=scrub_notes,
        base_path=base_path,
        n_examples=examples,
        include_figures=figures,
        log=lambda m: console.print(f"[dim]{m}[/]"),
    )
    console.print(
        f"[green]Static site built: {stats.pages} pages, {stats.figures} figures in {out}/[/]"
    )
    if stats.figures_missing:
        console.print(f"[yellow]{stats.figures_missing} referenced figures could not be copied[/]")
    if stats.skipped:
        console.print(f"[yellow]{len(stats.skipped)} pages skipped:[/]")
        for item in stats.skipped:
            console.print(f"  [dim]{item}[/]")
    if scrub_notes:
        console.print("[dim]Notes/usernames/host paths scrubbed. Review site/ before publishing.[/]")
    else:
        console.print("[yellow]--keep-notes: real user notes/usernames are included. Review before publishing.[/]")


@app.command(cls=_Cmd)
def ingest_date(
    ctx: typer.Context,
    instrument: str = typer.Argument(
        ..., help="Instrument name", autocompletion=_complete_instrument,
        click_type=_INST_CHOICES,
    ),
    obsdate: str = typer.Argument(
        ..., help="Observation date (yymmdd)", autocompletion=_complete_obsdate,
        callback=_obsdate_callback,
    ),
    db: str = _db_option(),
):
    """Ingest one instrument/date from obslog CSVs into the database."""
    _log_startup_banner(f"ingest-date {instrument} {obsdate} --db {db}")
    _require_existing_db(ctx, db, "ingest")
    from muscat_db.database import ingest_date as _ingest_date
    console.print(f"[cyan]Refreshing {instrument} {obsdate} from obslog CSVs...[/]")
    try:
        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("[bold]{task.fields[filename]}"),
            TimeRemainingColumn(),
            console=console,
        ) as progress:
            count = _ingest_date(db, instrument, obsdate, progress=progress)
    except Exception as e:
        console.print(f"[red]Error: {e}[/]")
        raise typer.Exit(1)
    console.print(f"[green]Ingested {count} frames for {instrument} {obsdate} into {db}[/]")


@app.command(name="lco-sync", cls=_Cmd)
def lco_sync_cmd(
    ctx: typer.Context,
    proposal_ids: list[str] = typer.Argument(
        ..., help="LCO proposal ID(s), e.g. KEY2026B-001",
    ),
    days: int = typer.Option(
        7, "--days", min=1,
        help="Sync nights with frames in the last N days of DATE_OBS (overlap catches late reductions)",
    ),
    start: str = typer.Option("", "--start", help="Window start, ISO UTC (overrides --days)"),
    end: str = typer.Option("", "--end", help="Window end, ISO UTC (default: now)"),
    user: str = typer.Option(
        "", "--user",
        help="Use this muscat-db user's saved LCO token instead of $LCO_API_TOKEN",
    ),
    workers: int = typer.Option(4, "--workers", "-w", min=1, max=16, help="Concurrent downloads"),
    max_nights: int = typer.Option(
        0, "--max-nights", min=0,
        help="Download at most N incomplete nights per proposal per run, oldest first (0 = no cap)",
    ),
    ingest: bool = typer.Option(
        True, "--ingest/--no-ingest",
        help="Ingest scanned nights now; --no-ingest leaves it to a following build-db",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Query and plan only; download nothing"),
    db: str = _db_option(),
):
    """Download LCO proposal datasets (whole nights), then scan and ingest them (cron-friendly).

    Any night with a frame in the window is synced whole. Re-running resumes:
    each night's missing frames are fetched and stale obslogs rescanned.
    """
    from rich.markup import escape

    from muscat_db import lco_sync

    window_args = f"--start {start}" if start else f"--days {days}"
    if end:
        window_args += f" --end {end}"
    flags = [
        f"--user {user}" if user else "",
        f"--max-nights {max_nights}" if max_nights else "",
        "--no-ingest" if not ingest else "",
        "--dry-run" if dry_run else "",
    ]
    _log_startup_banner(" ".join(["lco-sync", *proposal_ids, window_args, *filter(None, flags)]))
    write_db = ingest and not dry_run
    if write_db:
        _require_existing_db(ctx, db, "ingest")
    try:
        window = lco_sync.archive_window(days, start, end)
        proposals = [lco_sync.validate_proposal_id(p) for p in proposal_ids]
        root = lco_sync.require_download_root()
    except lco_sync.SyncError as e:
        console.print(f"[red]Error: {escape(str(e))}[/]")
        raise typer.Exit(1)

    def log(message: str) -> None:
        console.print(message, markup=False, soft_wrap=True)

    failed = False
    try:
        with lco_sync.sync_lock(root):
            for proposal_id in proposals:
                try:
                    report = lco_sync.sync_proposal(
                        proposal_id,
                        start=window[0],
                        end=window[1],
                        data_root=root,
                        db=db if write_db else None,
                        user_name=user or None,
                        workers=workers,
                        max_nights=max_nights,
                        dry_run=dry_run,
                        log=log,
                    )
                except Exception as e:  # keep going so one proposal can't block the rest
                    failed = True
                    console.print(f"[red]{proposal_id}: {escape(str(e))}[/]")
                    continue
                failed = failed or not report.ok
                if dry_run:
                    continue
                color = "green" if report.ok else "yellow"
                complete = sum(1 for d in report.datasets if d.complete)
                scanned = sum(1 for d in report.datasets if d.scanned is not None)
                console.print(
                    f"[{color}]{proposal_id}: {complete}/{len(report.datasets)} nights complete, "
                    f"{report.downloaded} frames downloaded, {report.failed} failed, "
                    f"{scanned} nights scanned, {report.deferred} deferred[/]",
                    soft_wrap=True,
                )
    except KeyboardInterrupt:
        console.print("[yellow]Interrupted. Re-run the same command to resume; "
                      "finished frames are kept and only missing ones are fetched.[/]")
        raise typer.Exit(130)
    except lco_sync.SyncError as e:
        console.print(f"[red]Error: {escape(str(e))}[/]")
        raise typer.Exit(1)
    if failed:
        raise typer.Exit(1)


_PROPID_INST_CHOICES = click.Choice([*PROPID_INSTRUMENTS, "all"])


@app.command(name="backfill-propid", cls=_Cmd)
def backfill_propid_cmd(
    ctx: typer.Context,
    instrument: str = typer.Argument(
        ..., help="LCO instrument to backfill, or 'all'", click_type=_PROPID_INST_CHOICES,
    ),
    db: str = _db_option(),
    workers: int | None = _WORKER_OPTION,
    sleep_s: float = typer.Option(
        1.0, "--sleep-s", min=0.0,
        help="Pause between dates (throttles load on the live server)",
    ),
    max_dates: int | None = typer.Option(
        None, "--max-dates", min=1,
        help="Process at most N dates this run, then stop (resumable next run)",
    ),
    restart: bool = typer.Option(
        False, "--restart",
        help="Discard this instrument's checkpoint and rescan every date from scratch",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run",
        help="Report what would be rescanned without scanning, ingesting, or checkpointing",
    ),
):
    """Backfill PROPID for a LCO instrument's historical frames (issue #144).

    Rescans each already-ingested date's raw FITS (now capturing PROPID, per
    issue #144 PR1) and re-ingests it -- never the full build-db rebuild. See
    muscat_db/propid_backfill.py for why. Safe to interrupt and re-run:
    progress is checkpointed per instrument under $MUSCAT_TMPDIR.
    """
    _log_startup_banner(f"backfill-propid {instrument} --db {db}")
    _require_existing_db(ctx, db, "backfill-propid")
    from muscat_db.propid_backfill import backfill_propid_for_instrument

    instruments = list(PROPID_INSTRUMENTS) if instrument == "all" else [instrument]
    any_integrity_failure = False
    for inst in instruments:
        console.print(f"[cyan]Backfilling PROPID for {inst}...[/]")
        try:
            stats = backfill_propid_for_instrument(
                inst,
                db_path=db,
                sleep_s=sleep_s,
                max_workers=workers,
                max_dates=max_dates,
                restart=restart,
                dry_run=dry_run,
                progress_log=lambda m: console.print(f"[dim]{m}[/]"),
            )
        except Exception as e:
            console.print(f"[red]Error backfilling {inst}: {e}[/]")
            raise typer.Exit(1)
        console.print(
            f"[green]{inst}: {stats.dates_done} date(s) done, "
            f"{len(stats.dates_skipped_no_raw_files)} skipped (no raw files), "
            f"{len(stats.dates_failed)} failed, {stats.frames_ingested} frames ingested[/]"
        )
        for d, err in stats.dates_failed:
            console.print(f"  [yellow]{d}: {err}[/]")
        if not stats.integrity_ok_after:
            any_integrity_failure = True
            console.print(
                f"[red]PRAGMA integrity_check FAILED for {db} after backfilling {inst} "
                "-- stop and investigate before running this again.[/]"
            )
            break
    if any_integrity_failure:
        raise typer.Exit(1)


@app.command(name="backfill-products", cls=_Cmd)
def backfill_products_cmd(
    ctx: typer.Context,
    db: str = _db_option(),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would be written without writing any record",
    ),
):
    """Write product records for runs made before they existed (issue #208).

    Rebuilds each photometry, transit-fit and TTV run's record from its job
    row, then from the run directories on disk for runs with no job row
    (transit-fit inputs come from the run's fit.yaml). Runs whose inputs
    cannot be established exactly get a record with undetermined inputs and
    stay admin-only. Idempotent; never overwrites.
    """
    _log_startup_banner(f"backfill-products --db {db}")
    _require_existing_db(ctx, db, "backfill-products")
    from muscat_db.product_backfill import backfill_products

    stats = backfill_products(db, dry_run=dry_run)
    verb = "would write" if dry_run else "wrote"
    n = (stats.determined + stats.undetermined) if dry_run else stats.written
    console.print(
        f"{verb} {n} record(s): {stats.determined} with inputs, "
        f"{stats.undetermined} undetermined ({stats.from_disk} found by walking "
        f"run directories); {stats.already} already had one, "
        f"{stats.missing_dir} run dir(s) missing, {stats.errors} error(s)"
    )
    for reason, count in sorted(stats.by_reason.items(), key=lambda kv: -kv[1]):
        console.print(f"  [yellow]undetermined[/] x{count}: {reason}")
    if stats.errors:
        raise typer.Exit(1)


_LCO_INST_CHOICES = click.Choice([*LCO_INSTRUMENTS, "all"])


def _render_plan(plan) -> None:
    """Print one instrument's plan; silent when it has nothing to report."""
    if not plan.moves and not plan.issues:
        return
    if plan.moves:
        by_pair: dict[tuple[str, str], int] = {}
        for move in plan.moves:
            key = (move.src_date, move.dst_date)
            by_pair[key] = by_pair.get(key, 0) + 1
        table = Table(title=f"{plan.instrument} — frames to relocate")
        table.add_column("From", style="yellow")
        table.add_column("To", style="green")
        table.add_column("Frames", justify="right")
        for (src, dst), count in sorted(by_pair.items()):
            table.add_row(src, dst, str(count))
        console.print(table)
    for issue in plan.issues:
        console.print(
            f"[yellow]skip[/] {issue.instrument} {issue.obsdate} "
            f"({issue.reason}): {issue.detail}"
        )


@app.command(cls=_Cmd, name="normalize-obsdates")
def normalize_obsdates(
    ctx: typer.Context,
    instrument: str = typer.Argument(
        "all", help="LCO-fed instrument, or 'all'", click_type=_LCO_INST_CHOICES,
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Perform the moves (default is a dry run)",
    ),
    dedupe: bool = typer.Option(
        False, "--dedupe",
        help="Also delete redundant copies whose destination has the same DATASUM",
    ),
    dedupe_only: bool = typer.Option(
        False, "--dedupe-only",
        help="Delete verified duplicates and stop; relocate nothing",
    ),
    rescan: bool = typer.Option(
        True, "--rescan/--no-rescan",
        help="Rescan and re-ingest affected dates after moving",
    ),
    db: str = _db_option(),
):
    """Repair midnight-split date directories in the raw LCO data tree.

    LCO stamps the observing night into every filename; a frame whose directory
    disagrees with that token belongs to a night that was cut at 00:00 UTC. This
    moves such frames back together, clears the obslog CSVs they invalidate, and
    rescans the affected dates.

    Runs as a dry run unless ``--apply`` is passed. Whole-directory relabels and
    frames more than a day from their directory are reported, never moved.
    """
    from muscat_db.database import clear_stale_date as _clear_stale_date
    from muscat_db.database import ingest_date as _ingest_date

    _log_startup_banner(f"normalize-obsdates {instrument} apply={apply}")
    _require_existing_db(ctx, db, "normalize")
    names = tuple(LCO_INSTRUMENTS) if instrument == "all" else (instrument,)
    plans = plan_all(instruments=names)

    for plan in plans:
        _render_plan(plan)

    total_moves = sum(len(p.moves) for p in plans)

    if dedupe or dedupe_only:
        # Deleting science data is irreversible, so log exactly what went and
        # why anything was spared. Runs before the moves: clearing a duplicate
        # resolves the conflict that blocked its frame.
        audit = backup_dir() / f"dedupe-{datetime.now():%Y%m%d-%H%M%S}.log"
        audit.parent.mkdir(parents=True, exist_ok=True)
        with audit.open("w") as fh:
            for plan in plans:
                result = dedupe_conflicts(plan, dry_run=not apply)
                verb = "would delete" if not apply else "deleted"
                console.print(
                    f"[{'cyan' if not apply else 'green'}]{plan.instrument}: "
                    f"{verb} {len(result.deleted)} redundant copy(ies); "
                    f"kept {len(result.kept)}[/]"
                )
                kept_reasons: dict[str, int] = {}
                for path, reason in result.kept:
                    kept_reasons[reason] = kept_reasons.get(reason, 0) + 1
                    fh.write(f"KEPT\t{plan.instrument}\t{path}\t{reason}\n")
                for reason, count in sorted(kept_reasons.items()):
                    console.print(f"    [yellow]kept[/] {count} × {reason}")
                for path in result.deleted:
                    fh.write(f"{verb.upper()}\t{plan.instrument}\t{path}\n")
        console.print(f"[cyan]Audit log: {audit}[/]")
        if dedupe_only:
            if not apply:
                console.print("[cyan]Dry run: re-run with --apply to delete.[/]")
            return
        # Conflicts may now be resolved, so re-plan before moving anything.
        plans = plan_all(instruments=names)
        total_moves = sum(len(p.moves) for p in plans)

    if not total_moves:
        console.print("[green]Nothing to relocate.[/]")
        return
    if not apply:
        console.print(
            f"[cyan]Dry run: {total_moves} frame(s) would move. "
            "Re-run with --apply to perform it.[/]"
        )
        return

    for plan in plans:
        if not plan.moves:
            continue
        result = apply_plan(plan)
        console.print(
            f"[green]{plan.instrument}: moved {result.moved} frame(s); "
            f"cleared {len(result.removed_csvs)} obslog CSV(s); "
            f"removed {len(result.removed_dirs)} emptied dir(s)[/]"
        )
        if not rescan:
            continue
        for obsdate in result.touched_dates:
            console.print(f"[cyan]Rescanning {plan.instrument} {obsdate}...[/]")
            scan_date(plan.instrument, obsdate)
            try:
                count = _ingest_date(db, plan.instrument, obsdate)
            except FileNotFoundError:
                # Every frame that used to live here belonged to a different
                # night and has moved on; nothing left to ingest, but the
                # pre-move rows for this date are now stale and must go too.
                _clear_stale_date(db, plan.instrument, obsdate)
                console.print(f"[green]  {obsdate}: 0 frames remain (fully consolidated elsewhere)[/]")
                continue
            except Exception as e:
                console.print(f"[red]Ingest failed for {obsdate}: {e}[/]")
                raise typer.Exit(1)
            console.print(f"[green]  {obsdate}: {count} frames ingested[/]")


def _pids_listening_on(port: int) -> list[int]:
    """PIDs of processes holding a LISTEN socket on ``port`` (Linux /proc).

    Reads the listening-socket inodes for the port from ``/proc/net/tcp{,6}``,
    then maps them to owning PIDs via each process's ``/proc/<pid>/fd`` links.
    Dependency-free; returns an empty list if nothing is listening.
    """
    listen_state = "0A"  # TCP_LISTEN in /proc/net/tcp
    inodes: set[str] = set()
    for proto in ("tcp", "tcp6"):
        try:
            with open(f"/proc/net/{proto}") as fh:
                next(fh, None)  # skip header
                for line in fh:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != listen_state:
                        continue
                    local_port = int(parts[1].rsplit(":", 1)[1], 16)
                    if local_port == port:
                        inodes.add(parts[9])
        except OSError:
            continue
    if not inodes:
        return []

    pids: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    target = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    pids.append(int(entry))
                    break
        except OSError:
            continue  # process vanished or not ours to inspect
    return pids


def _stop_running_servers(port: int, *, timeout: float = 5.0) -> list[int]:
    """Terminate any servers listening on ``port``. Returns the PIDs signalled.

    Sends SIGTERM first (catches uvicorn's reloader parent and worker, both of
    which hold the socket), waits up to ``timeout`` for a clean exit, then
    SIGKILLs any straggler still bound to the port.
    """
    me = os.getpid()
    pids = [p for p in _pids_listening_on(port) if p != me]
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not [p for p in _pids_listening_on(port) if p != me]:
            return pids
        time.sleep(0.2)

    for pid in _pids_listening_on(port):
        if pid == me:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return pids


# ---------------------------------------------------------------------------
# htpasswd management  (nginx HTTP Basic Auth)
# ---------------------------------------------------------------------------

def _htpasswd_path() -> Path:
    """Return the htpasswd file path, preferring /etc/nginx but falling back
    to a writable project-local path when nginx is not installed (dev mode)."""
    env_path = os.environ.get("MUSCAT_HTPASSWD_FILE", "").strip()
    if env_path:
        return Path(env_path)
    default = Path("/etc/nginx/.htpasswd-muscatdb")
    if default.parent.is_dir():
        return default
    return Path("data/.htpasswd-muscatdb")


def _nginx_group() -> str:
    """Group allowed to read the htpasswd file (nginx's worker-process group).

    Debian/Ubuntu's nginx package (installed by deploy/setup-nginx.sh) runs
    workers as www-data by default; override via MUSCAT_NGINX_GROUP on
    distros where nginx uses a different group (e.g. "nginx" on RHEL-based
    systems).
    """
    return os.environ.get("MUSCAT_NGINX_GROUP", "www-data")


def _openssl_apr1(password: str) -> str:
    """Hash *password* with Apache MD5 (``$apr1$``) via ``openssl passwd``.

    The password is piped over stdin rather than passed as an argv element:
    argv is visible to every local account via ``ps``/``/proc/<pid>/cmdline``
    for the life of the subprocess, which would leak the plaintext password
    on a shared server regardless of whether it came from an interactive
    prompt or ``--password``.
    """
    result = subprocess.run(
        ["openssl", "passwd", "-apr1", "-stdin"],
        input=password, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def _read_htpasswd() -> dict[str, str]:
    """Parse the htpasswd file into ``{username: hash}``."""
    ht_path = _htpasswd_path()
    if not ht_path.is_file():
        return {}
    entries: dict[str, str] = {}
    with open(ht_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" in line:
                user, pw = line.split(":", 1)
                entries[user] = pw
    return entries


def _write_htpasswd(entries: dict[str, str]) -> None:
    """Atomically write the htpasswd file, readable only by root and nginx.

    The file holds password hashes for every user, so it must not be
    world-readable on a shared server: 0640 + group ownership of nginx's
    worker-process group (root:www-data by default) lets nginx authenticate
    requests while blocking every other local account from reading it.
    """
    ht_path = _htpasswd_path()
    ht_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ht_path.with_suffix(".tmp")
    tmp.write_text(
        "# managed by muscat-db htpasswd\n"
        + "\n".join(f"{u}:{h}" for u, h in sorted(entries.items()))
        + "\n"
    )
    try:
        tmp.chmod(0o640)
    except OSError:
        pass  # best-effort on non-Linux or permission-limited
    try:
        import grp
        gid = grp.getgrnam(_nginx_group()).gr_gid
        os.chown(tmp, -1, gid)
    except (KeyError, OSError, ImportError):
        pass  # group missing (dev mode) or caller lacks chown privilege
    tmp.rename(ht_path)  # atomic on same filesystem


def _access_email_of(username: str) -> str | None:
    """The Cloudflare Access email mapped to *username*, if any (``None`` also
    when the database predates the column)."""
    import sqlite3

    from muscat_db.database import db_path, get_conn

    try:
        with get_conn(db_path()) as conn:
            row = conn.execute(
                "SELECT email FROM users WHERE username = ?", (username,)
            ).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and row[0] else None


def _refuse_admin_with_access_email(username: str) -> None:
    """Admins sign in over SSH + htpasswd only (#50): an admin with an Access
    email would let a one-time PIN to that mailbox stand in for admin rights."""
    email = _access_email_of(username)
    if email:
        console.print(
            f"[red]Error: '{username}' signs in through Cloudflare Access as {email}; "
            f"admins cannot. Run `muscat-db htpasswd set-email {username} --clear` first[/]"
        )
        raise typer.Exit(1)


htpasswd_app = typer.Typer(
    name="htpasswd",
    help="Manage nginx HTTP Basic Auth users",
    no_args_is_help=True,
)
app.add_typer(htpasswd_app)


@htpasswd_app.command("add")
def htpasswd_add(
    username: str = typer.Argument(..., help="Username"),
    admin: bool = typer.Option(False, "--admin", help="Mark user as admin"),
    password: str | None = typer.Option(
        None, "--password",
        help=(
            "Password (omit for interactive prompt). AVOID in scripts: visible "
            "to other local users via `ps`/`/proc` while running, and lands in "
            "shell history. Use --password-stdin for scripting instead."
        ),
    ),
    password_stdin: bool = typer.Option(
        False, "--password-stdin",
        help="Read the password as a single line from stdin (safe for scripting).",
    ),
    group: str | None = typer.Option(
        None, "--group", "-g",
        help=(
            "Group a new account joins (e.g. muscatjp for the team). Required for a new "
            "non-admin account, which otherwise sees nothing (#354)."
        ),
    ),
    no_group: bool = typer.Option(
        False, "--no-group",
        help="Create the account in no group on purpose: it sees nothing until added to one.",
    ),
):
    """Add or update a user in the nginx htpasswd file."""
    if group and no_group:
        console.print("[red]Error: --group and --no-group are mutually exclusive[/]")
        raise typer.Exit(1)
    if "@" in username:
        console.print(
            "[red]Error: usernames cannot contain '@'; a forwarded value with '@' is "
            "treated as a Cloudflare Access email (see `htpasswd set-email`)[/]"
        )
        raise typer.Exit(1)
    if admin:
        _refuse_admin_with_access_email(username)
    if password_stdin:
        if password is not None:
            console.print("[red]Error: --password and --password-stdin are mutually exclusive[/]")
            raise typer.Exit(1)
        password = sys.stdin.readline().rstrip("\n")
        if not password:
            console.print("[red]Error: password cannot be empty[/]")
            raise typer.Exit(1)
    elif password is None:
        password = getpass.getpass(f"Password for {username}: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            console.print("[red]Error: passwords do not match[/]")
            raise typer.Exit(1)
    elif not password:
        console.print("[red]Error: password cannot be empty[/]")
        raise typer.Exit(1)

    from muscat_db import auth
    from muscat_db.database import _apply_schema, db_path, get_conn

    hashed = _openssl_apr1(password)
    ht_path = _htpasswd_path()
    try:
        with get_conn(db_path()) as conn:
            _apply_schema(conn)
            # Serialize account creation with dashboard and set-email writes.
            conn.execute("BEGIN IMMEDIATE")
            entries = _read_htpasswd()
            auth.reject_username_collision(username, entries)
            auth.reject_username_collision(
                username, (row[0] for row in conn.execute("SELECT username FROM users")))
            is_new = username not in entries and conn.execute(
                "SELECT 1 FROM users WHERE username = ?", (username,)).fetchone() is None
            _check_initial_group(conn, group, no_group, is_new=is_new, admin=admin)
            conn.execute(
                "INSERT OR IGNORE INTO users (username, display_name, is_admin) VALUES (?, ?, ?)",
                (username, username, 1 if admin else 0),
            )
            if group:
                _join_initial_group(conn, username, group)
            if admin:
                conn.execute("UPDATE users SET is_admin = 1 WHERE username = ?", (username,))
            entries[username] = hashed
            _write_htpasswd(entries)
            conn.commit()
    except Exception as exc:
        console.print(f"[red]Error: could not update account: {exc}[/]")
        raise typer.Exit(1) from exc

    console.print(f"[green]User '{username}' added to {ht_path}[/]")
    if group:
        console.print(f"[green]{username} is in group {group}[/]")
    elif no_group:
        console.print(f"[yellow]{username} is in no group and sees nothing until added to one[/]")


class _GroupRefused(ValueError):
    pass


def _check_initial_group(conn, group: str | None, no_group: bool, *, is_new: bool, admin: bool) -> None:
    """A new non-admin account must name its group (or opt out with
    --no-group): under explicit membership (#354) an account in no group sees
    nothing, which is too easy to do by mistake."""
    from muscat_db import access_groups

    if group is None:
        # Before #354 a new account is implicitly on the team, so it is not
        # left seeing nothing; the requirement starts with explicit membership.
        if is_new and not admin and not no_group and access_groups.explicit_membership(conn):
            raise _GroupRefused(
                "a new account needs --group <name> (e.g. --group "
                f"{access_groups.TEAM_GROUP} for the team), or --no-group to create it "
                "seeing nothing"
            )
        return
    if group.lower() == access_groups.TEAM_GROUP:
        return  # joins through set_in_team, before or after #354
    problem = access_groups.check_group_name(group)
    if problem:
        raise _GroupRefused(problem)
    if not access_groups.group_exists(conn, group):
        raise _GroupRefused(f"no group '{group}'; create it with `muscat-db access group create`")


def _join_initial_group(conn, username: str, group: str) -> None:
    from muscat_db import access_groups

    access_groups.ensure_seeded(conn)
    if group.lower() == access_groups.TEAM_GROUP:
        access_groups.set_in_team(conn, username, True, by="htpasswd add")
    else:
        access_groups.add_member(conn, group, username, "htpasswd add")


@htpasswd_app.command("set-email")
def htpasswd_set_email(
    username: str = typer.Argument(..., help="Stable username (grants and scopes hang off it)"),
    email: str = typer.Argument(..., help="Email as it appears in the Cloudflare Access identity"),
    clear: bool = typer.Option(False, "--clear", help="Remove the email instead of setting it"),
):
    """Map a Cloudflare Access email to a username (#50).

    Creates the user row (no htpasswd entry, no password) when it does not
    exist, so an Access-only collaborator never has a Basic Auth credential.
    An unknown email is refused with 403; it is never auto-provisioned.
    """
    from muscat_db import auth
    from muscat_db.database import _apply_schema, db_path, get_conn

    username = username.strip()
    if not username or "@" in username:
        console.print("[red]Error: username must be non-empty and contain no '@'[/]")
        raise typer.Exit(1)
    normalized = None
    if not clear:
        normalized = auth.normalize_email(email)
        if normalized is None:
            console.print(f"[red]Error: {email!r} is not an email address[/]")
            raise typer.Exit(1)
    with get_conn(db_path()) as conn:
        _apply_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            auth.reject_username_collision(
                username, (row[0] for row in conn.execute("SELECT username FROM users")))
        except ValueError as exc:
            console.print(f"[red]Error: {exc}[/]")
            raise typer.Exit(1) from exc
        if normalized is not None:
            admin_row = conn.execute(
                "SELECT is_admin FROM users WHERE username = ?", (username,)
            ).fetchone()
            if admin_row and admin_row[0]:
                console.print(
                    f"[red]Error: '{username}' is an admin; admins sign in over SSH and "
                    "htpasswd only, never through Cloudflare Access[/]"
                )
                raise typer.Exit(1)
            owner = conn.execute(
                "SELECT username FROM users WHERE lower(email) = ?", (normalized,)
            ).fetchone()
            if owner and owner[0] != username:
                console.print(f"[red]Error: {normalized} already belongs to '{owner[0]}'[/]")
                raise typer.Exit(1)
        conn.execute(
            "INSERT OR IGNORE INTO users (username, display_name) VALUES (?, ?)",
            (username, username),
        )
        conn.execute("UPDATE users SET email = ? WHERE username = ?", (normalized, username))
        conn.commit()
    if clear:
        console.print(f"[green]Cleared the email of '{username}'[/]")
    else:
        console.print(f"[green]'{username}' now maps from {normalized}[/]")


@htpasswd_app.command("delete")
def htpasswd_delete(
    username: str = typer.Argument(..., help="Username"),
):
    """Remove a user from the nginx htpasswd file."""
    entries = _read_htpasswd()
    if username not in entries:
        console.print(f"[yellow]User '{username}' not found[/]")
        raise typer.Exit(1)
    del entries[username]
    _write_htpasswd(entries)
    ht_path = _htpasswd_path()
    console.print(f"[green]User '{username}' removed from {ht_path}[/]")

    try:
        from muscat_db.database import db_path, get_conn
        with get_conn(db_path()) as conn:
            conn.execute("DELETE FROM users WHERE username = ?", (username,))
            conn.commit()
    except Exception:
        pass


@htpasswd_app.command("promote")
def htpasswd_promote(
    username: str = typer.Argument(..., help="Username"),
):
    """Mark an existing user as admin without touching their password.

    ``htpasswd add --admin`` also resets the password, so it cannot promote
    someone else. This only flips ``users.is_admin``, so it needs write access
    to the database but not to the htpasswd file.
    """
    from muscat_db.database import _ensure_users_schema, db_path, get_conn

    try:
        entries: dict[str, str] | None = _read_htpasswd()
    except PermissionError:
        # 0640 root:www-data in production; the database check below still
        # catches a typo'd name.
        entries = None
        console.print(
            f"[yellow]Cannot read {_htpasswd_path()}; checking the users table only[/]"
        )
    if entries is not None and username not in entries:
        console.print(f"[red]Error: '{username}' is not in {_htpasswd_path()}[/]")
        raise typer.Exit(1)

    with get_conn(db_path()) as conn:
        _ensure_users_schema(conn)
        row = conn.execute(
            "SELECT is_admin FROM users WHERE username = ?", (username,)
        ).fetchone()
        if row is None and entries is None:
            console.print(
                f"[red]Error: '{username}' has no users row; add them with "
                "`muscat-db htpasswd add` first[/]"
            )
            raise typer.Exit(1)
        if row is not None and row[0]:
            console.print(f"[yellow]'{username}' is already an admin[/]")
            return
        _refuse_admin_with_access_email(username)
        # In the htpasswd file but never logged in: create the row the same
        # way `htpasswd add` does, then promote it.
        conn.execute(
            "INSERT OR IGNORE INTO users (username, display_name) VALUES (?, ?)",
            (username, username),
        )
        conn.execute("UPDATE users SET is_admin = 1 WHERE username = ?", (username,))
        conn.commit()
    console.print(f"[green]'{username}' is now an admin[/]")


@htpasswd_app.command("list")
def htpasswd_list():
    """List password logins: users who sign in through nginx with a password,
    after opening an SSH tunnel to the server (`ssh -L`).

    Reads the nginx htpasswd file, which only root can read on the server.
    Users with a Cloudflare Access email are listed by `htpasswd list-emails`;
    a user can appear in both lists.
    """
    entries = _read_htpasswd()
    if not entries:
        console.print("[yellow]No users configured[/]")
        return
    ht_path = _htpasswd_path()
    console.print(f"Password sign-in through nginx, over an SSH tunnel (ssh -L). File: {ht_path}")
    table = Table(title="Password logins")
    table.add_column("Username", style="cyan")
    for user in sorted(entries):
        table.add_row(user)
    console.print(table)


@htpasswd_app.command("list-emails")
def htpasswd_list_emails(
    plain: bool = typer.Option(False, "--plain", help="Print only the emails, one per line, sorted"),
):
    """List users who can sign in through Cloudflare Access (#50) with an
    email one-time PIN.

    Reads `users.email` in the database, read-only, so it needs no sudo and no
    write access. Password logins over an SSH tunnel and nginx are listed by
    `htpasswd list`; a user can appear in both lists, so removing an email
    does not remove a password login. A user gets in only if their email is
    also on the Access policy; use `--plain` to compare against that allowlist.
    """
    from muscat_db.database import db_path, get_conn

    with get_conn(db_path(), readonly=True) as conn:
        rows = conn.execute(
            "SELECT username, email FROM users "
            "WHERE email IS NOT NULL AND email != '' ORDER BY lower(email)"
        ).fetchall()
    if plain:
        for _username, email in rows:
            print(email)
        return
    if not rows:
        console.print("[yellow]No users have a Cloudflare Access email[/]")
        return
    console.print(
        f"Can sign in through Cloudflare Access (email one-time PIN): {len(rows)} users. "
        "A user can also have a password login; see `htpasswd list`."
    )
    table = Table(title="Cloudflare Access emails")
    table.add_column("Username", style="cyan")
    table.add_column("Email")
    for username, email in rows:
        table.add_row(username, email)
    console.print(table)


# ---------------------------------------------------------------------------
# Proposal access control (issue #144)
# ---------------------------------------------------------------------------

access_app = typer.Typer(
    name="access",
    help="Restrict LCO proposals and grant nginx users access to them.",
    no_args_is_help=True,
)
app.add_typer(access_app)

group_app = typer.Typer(
    name="group",
    help="Access groups (issue #228): create groups, add members, grant data to them.",
    no_args_is_help=True,
)
access_app.add_typer(group_app)


def _warn_restriction_gaps(db: str, proposal_id: str) -> None:
    """Say loudly what a new restriction does not yet cover."""
    from muscat_db import access

    blank = access.blank_propid_frames(db)
    if blank:
        detail = ", ".join(f"{inst}: {n}" for inst, n in sorted(blank.items()))
        console.print(
            f"[bold yellow]WARNING: some frames have no PROPID ({detail} frame(s)).[/]\n"
            "[yellow]Those frames carry an empty proposal_id, so any of "
            f"them taken under {proposal_id} stay visible to everyone until "
            "`muscat-db backfill-propid` covers them.[/]"
        )
    console.print(
        "[yellow]Already-published GitHub Pages content is not retracted; the "
        "next static-site build stops publishing it.[/]"
    )


@access_app.command("restrict")
def access_restrict(
    proposal_id: str = typer.Argument(..., help="LCO proposal id, e.g. KEY2026B-001"),
    revoked_by: str = typer.Option(
        None, "--by", help="Recorded as the revoking admin (default: your OS user)"
    ),
):
    """Hide a proposal's observations from everyone without a grant.

    Revokes the proposal's `everyone` grant; grants to other groups and users
    are kept."""
    from muscat_db import access
    from muscat_db.database import db_path

    proposal_id = proposal_id.strip()
    if not proposal_id:
        console.print("[red]Error: proposal id cannot be empty[/]")
        raise typer.Exit(1)
    db = db_path()
    observed = access.observed_spelling(db, proposal_id)
    if observed is None:
        console.print(
            f"[yellow]No observation in the database carries {proposal_id} yet "
            "(typo, or not yet backfilled?). Restricting it anyway.[/]"
        )
    else:
        proposal_id = observed
    if access.restrict(db, proposal_id, revoked_by or getpass.getuser()):
        console.print(f"[green]{proposal_id} restricted[/]")
    else:
        console.print(f"[yellow]{proposal_id} was already hidden from everyone[/]")
    _warn_restriction_gaps(db, proposal_id)


@access_app.command("unrestrict")
def access_unrestrict(
    proposal_id: str = typer.Argument(..., help="LCO proposal id"),
):
    """Make a proposal's observations visible to everyone (grants are kept).

    This is also how a newly ingested proposal is shared: the groups are
    allow-only, so until then it is hidden from every non-admin."""
    from muscat_db import access
    from muscat_db.database import db_path

    db = db_path()
    proposal_id = proposal_id.strip()
    proposal_id = access.observed_spelling(db, proposal_id) or proposal_id
    if not access.unrestrict(db, proposal_id, getpass.getuser()):
        console.print(f"[yellow]{proposal_id} is already visible to everyone[/]")
        raise typer.Exit(1)
    console.print(f"[green]{proposal_id} is visible to everyone[/]")


@access_app.command("grant")
def access_grant(
    username: str = typer.Argument(..., help="nginx username"),
    proposal_id: str = typer.Argument(..., help="LCO proposal id"),
    granted_by: str = typer.Option(
        None, "--by", help="Recorded as the granting admin (default: your OS user)"
    ),
):
    """Let a user see a restricted proposal's observations."""
    from muscat_db import access
    from muscat_db.database import db_path

    db = db_path()
    proposal_id = proposal_id.strip()
    if not access.user_exists(db, username):
        console.print(
            f"[yellow]{username} has no users row yet (not added via `muscat-db "
            "htpasswd add`, or has never logged in). Granting anyway.[/]"
        )
    if access.grant(db, username, proposal_id, granted_by or getpass.getuser()):
        console.print(f"[green]{username} granted {proposal_id}[/]")
    else:
        console.print(f"[yellow]{username} already has {proposal_id}[/]")


@access_app.command("revoke")
def access_revoke(
    username: str = typer.Argument(..., help="nginx username"),
    proposal_id: str = typer.Argument(..., help="LCO proposal id"),
    revoked_by: str = typer.Option(
        None, "--by", help="Recorded as the revoking admin (default: your OS user)"
    ),
):
    """Remove a user's grant."""
    from muscat_db import access
    from muscat_db.database import db_path

    if not access.revoke(
        db_path(), username, proposal_id.strip(), revoked_by or getpass.getuser()
    ):
        console.print(f"[yellow]{username} had no grant for {proposal_id}[/]")
        raise typer.Exit(1)
    console.print(f"[green]{username} revoked from {proposal_id}[/]")


@access_app.command("scope")
def access_scope(
    username: str = typer.Argument(..., help="nginx username"),
    off: bool = typer.Option(False, "--off", help="Return the user to `everyone`"),
):
    """Make a user a scoped viewer: they see only the proposals granted to them
    (`access grant`), and nothing else, including frames with no PROPID."""
    from muscat_db import access
    from muscat_db.database import db_path

    db = db_path()
    if access.is_admin_user(db, username):
        console.print(f"[red]Error: '{username}' is an admin; admins are never scoped[/]")
        raise typer.Exit(1)
    changed = access.set_scoped(db, username, not off)
    if off:
        verb = "is no longer scoped" if changed else "was not scoped"
        console.print(f"[green]{username} {verb}[/]")
        return
    console.print(
        f"[green]{username} is scoped[/]" if changed else f"[yellow]{username} is already scoped[/]"
    )
    grants = access.list_grants(db, username)
    if not grants:
        console.print(
            f"[yellow]{username} has no grants, so they see nothing. Add one with "
            f"`muscat-db access grant {username} <PROPOSAL>`.[/]"
        )


@access_app.command("limit")
def access_limit(
    username: str = typer.Argument(..., help="nginx username"),
    running: int = typer.Option(None, "--running", min=0, help="Jobs the user may run at once (0 = unlimited)"),
    queued: int = typer.Option(None, "--queued", min=0, help="Jobs the user may have waiting (0 = unlimited)"),
    reset: bool = typer.Option(False, "--reset", help="Clear the user's overrides (back to the site defaults)"),
):
    """Set a user's caps on running and queued jobs (#265).

    Photometry, transit fit and TTV fit count together. With no options, show
    the user's current caps. A user with no override gets the site defaults
    (MUSCAT_USER_MAX_RUNNING / MUSCAT_USER_MAX_QUEUED); admins are not exempt.
    """
    from muscat_db import job_limits
    from muscat_db.database import db_path

    if reset or running is not None or queued is not None:
        limits = job_limits.set_limits(db_path(), username, running=running, queued=queued, reset=reset)
    else:
        limits = job_limits.limits_for(username)
    console.print(
        f"[green]{username}: running {job_limits.describe(limits.running)}, "
        f"queued {job_limits.describe(limits.queued)}[/]"
    )


_TARGET_HELP = (
    "Target name, matched by target key: case, spaces, hyphens, leading zeros, "
    "candidate suffixes (.01) and planet letters (b) are ignored"
)


@access_app.command("grant-target")
def access_grant_target(
    username: str = typer.Argument(..., help="nginx username (must be a scoped viewer)"),
    target: str = typer.Argument(..., help=_TARGET_HELP),
    granted_by: str = typer.Option(
        None, "--by", help="Recorded as the granting admin (default: your OS user)"
    ),
):
    """Let a scoped viewer see one target under any proposal (#228).

    Everything else in the target's proposals stays hidden. Only scoped viewers
    (`access scope`) take target grants; for anyone else the grant would have no
    effect, so it is refused.
    """
    from muscat_db import access
    from muscat_db.database import db_path

    db = db_path()
    target = target.strip()
    if not access.is_scoped(db, username):
        console.print(
            f"[red]Error: '{username}' is not a scoped viewer, so a target grant would have "
            f"no effect. Run `muscat-db access scope {username}` first.[/]"
        )
        raise typer.Exit(1)
    if not access.target_matches_observations(db, target):
        console.print(
            f"[yellow]{target} matches no observed object, so it shows {username} nothing "
            "until one is ingested.[/]"
        )
    if access.grant_target(db, username, target, granted_by or getpass.getuser()):
        console.print(f"[green]{username} granted target {target}[/]")
    else:
        console.print(f"[yellow]{username} already has target {target}[/]")


@access_app.command("revoke-target")
def access_revoke_target(
    username: str = typer.Argument(..., help="nginx username"),
    target: str = typer.Argument(..., help="Target name"),
):
    """Remove a scoped viewer's target grant."""
    from muscat_db import access
    from muscat_db.database import db_path

    if not access.revoke_target(db_path(), username, target.strip(), getpass.getuser()):
        console.print(f"[yellow]{username} had no target grant for {target}[/]")
        raise typer.Exit(1)
    console.print(f"[green]{username} revoked from target {target}[/]")


@access_app.command("list")
def access_list(
    username: str | None = typer.Option(None, "--user", "-u", help="Show one user's grants"),
):
    """List restricted proposals and their grantees, or one user's grants."""
    from muscat_db import access
    from muscat_db.database import db_path

    db = db_path()
    if username is not None:
        grants = access.list_grants(db, username)
        if not grants:
            console.print(f"[yellow]{username} has no grants[/]")
            return
        table = Table(title=f"Grants for {username}")
        table.add_column("Proposal", style="cyan")
        table.add_column("Restricted")
        table.add_column("Granted by")
        table.add_column("Granted at")
        for g in grants:
            table.add_row(
                g["proposal_id"], "yes" if g["restricted"] else "no",
                g["granted_by"], g["granted_at"],
            )
        console.print(table)
        return

    rows = access.list_restrictions(db)
    if not rows:
        console.print("[yellow]No proposals are restricted[/]")
        return
    table = Table(title="Proposals hidden from everyone")
    table.add_column("Proposal", style="cyan")
    table.add_column("Hidden since")
    table.add_column("Granted to")
    for r in rows:
        table.add_row(
            r["proposal_id"], r["since"] or "never shared",
            ", ".join(r["grantees"]) or "-",
        )
    console.print(table)


@access_app.command("explicit-groups")
def access_explicit_groups(
    apply: bool = typer.Option(
        False, "--apply", help="Write the migration (default: dry run, nothing written)"
    ),
) -> None:
    """Make every user's access explicit group membership (#354).

    Moves `everyone`'s grants to the team group `muscatjp` (every user not
    excluded from `everyone`, htpasswd accounts included) and to the built-in
    `public` group (the anonymous viewer of the static site), gathers the
    KEY2026B-001 collaborators into `lcokey`, and removes `everyone`. After it,
    a user sees only what their groups grant, and a new account sees nothing.

    It runs in one transaction and compares every user's and the anonymous
    viewer's visible summaries before and after; any difference rolls it back,
    with or without --apply.
    """
    from muscat_db import access_explicit
    from muscat_db.database import db_path

    try:
        report = access_explicit.run(db_path(), extra_users=_read_htpasswd().keys(), apply=apply)
    except access_explicit.MigrationRefused as exc:
        console.print(f"[red]Error: {exc}[/]")
        raise typer.Exit(1) from exc
    verb = "Moved" if report.applied else "Would move"
    console.print(
        f"{verb} {report.copied_grants} `everyone` grant(s) to "
        f"`{access_explicit.ag.TEAM_GROUP}` and `{access_explicit.ag.PUBLIC}`"
    )
    console.print(f"  {access_explicit.ag.TEAM_GROUP}: {', '.join(report.team_members) or '-'}")
    console.print(f"  {access_explicit.KEY_GROUP}: {', '.join(report.key_members) or '-'}")
    if report.key_grants_revoked:
        console.print(
            f"  {access_explicit.KEY_PROPOSAL} grant moved from: {', '.join(report.key_grants_revoked)}"
        )
    if report.removed_exclusions:
        console.print(f"  no longer on the team (were scoped): {', '.join(report.removed_exclusions)}")
    console.print(f"Checked {report.viewers_checked} viewer(s), anonymous included.")
    if report.differences:
        for viewer, (before, after) in sorted(report.differences.items()):
            console.print(f"[red]  {viewer or '(anonymous)'}: {before} -> {after} visible rows[/]")
        console.print("[red]Visibility would change, so nothing was written.[/]")
        raise typer.Exit(1)
    if report.applied:
        console.print("[green]Applied: membership is now explicit.[/]")
    else:
        console.print("[yellow]Dry run: nothing written. Re-run with --apply.[/]")


@access_app.command("groups-seed")
def access_groups_seed(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be added, write nothing"),
    force: bool = typer.Option(
        False, "--force", help="Seed again although the groups already decide visibility"
    ),
) -> None:
    """Express the proposal blocklist as allow-only groups and grants (#228).

    This is the one-time migration of a database that predates the groups:
    the first run switches visibility onto them without changing what anyone
    sees, and is the only reader of the old blocklist tables. After that the
    groups are allow-only, and seeding again would grant `everyone`
    every proposal ingested since, so it needs --force. Share one new proposal
    with `access unrestrict <PROPOSAL>` instead.
    """
    from muscat_db import access_groups
    from muscat_db.database import db_path, get_conn

    db = db_path()
    with get_conn(db) as conn:
        active = access_groups.is_active(conn)
        explicit = access_groups.explicit_membership(conn)
    if explicit:
        console.print(
            "[red]Membership is explicit (#354): there is no `everyone` to seed. "
            "Share a proposal with `muscat-db access unrestrict <PROPOSAL>`.[/]"
        )
        raise typer.Exit(1)
    if active and not dry_run and not force:
        console.print(
            "[red]Groups are already seeded and decide visibility. Seeding again would "
            "grant `everyone` every proposal ingested since.[/]\n"
            "Share one proposal with `muscat-db access unrestrict <PROPOSAL>`, preview with "
            "--dry-run, or pass --force to reseed."
        )
        raise typer.Exit(1)
    report = access_groups.seed_from_blocklist(db, dry_run=dry_run)
    verb = "Would add" if dry_run else "Added"
    console.print(
        f"{verb}: {report.groups} group(s), {len(report.everyone_grants)} `everyone` grant(s), "
        f"{len(report.user_grants)} user grant(s), {len(report.exclusions)} exclusion(s)"
    )
    for line in report.everyone_grants:
        console.print(f"  everyone  {line}")
    for user, pid in report.user_grants:
        console.print(f"  user:{user}  proposal_id={pid}")
    for user in report.exclusions:
        console.print(f"  everyone excludes {user} (scoped)")
    if report.blank_lco_instruments:
        console.print(
            "[yellow]LCO instruments with frames that have no PROPID: "
            f"{', '.join(report.blank_lco_instruments)}; `everyone` got a blank-PROPID grant "
            "to match the blocklist.[/]"
        )
    if not report.changes:
        console.print("[green]Already seeded; nothing to do.[/]")


@access_app.command("target-keys")
def access_target_keys(
    dry_run: bool = typer.Option(False, "--dry-run", help="Report what would change, write nothing"),
) -> None:
    """Re-key observed objects and target grants with the current rule (#228).

    Ingest and `build-db` already do this; run it by hand after deploying a
    change to the target-key rule, with --dry-run first, to see which grants it
    re-keys before it does. Also lists target grants that match no object, and
    name overrides that show an object under a target whose key differs (a
    grant on the shown name leaves those rows out).
    """
    from muscat_db import target_keys
    from muscat_db.database import _apply_schema, db_path, get_conn

    with get_conn(db_path()) as conn:
        _apply_schema(conn)
        report = target_keys.refresh(conn)
        gaps = target_keys.override_gaps(conn)
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    verb = "Would" if dry_run else "Did"
    console.print(
        f"{verb} add {report.objects_added}, re-key {len(report.objects_rekeyed)} and drop "
        f"{report.objects_removed} object key(s); re-key {len(report.grants_rekeyed)} grant(s) "
        f"(rule v{target_keys.TARGET_KEY_VERSION})"
    )
    for gid, group, target, old, new in report.grants_rekeyed:
        console.print(f"  grant #{gid} {group} target={target}: {old or '(none)'} -> {new}")
    for gid, group, target in report.dead_grants:
        console.print(
            f"[yellow]  grant #{gid} {group} target={target} matches no observed object[/]"
        )
    _print_override_gaps(gaps)


def _print_override_gaps(gaps, granted_name: str | None = None) -> None:
    """One line per override a target grant does not follow (#311 review)."""
    for g in gaps:
        covered = (
            f"not covered by a grant on {granted_name}" if granted_name
            else f"a grant on {g.target} leaves it out"
        )
        console.print(
            f"[yellow]  {g.object}: shown under {g.target} but keys as {g.object_key}; "
            f"{covered} ({g.rows} summary row(s)). Grant it by its own name to include it.[/]"
        )


def _refuse_implicit_group(group: str, action: str) -> None:
    """Exit 1 for a group whose membership is implied, saying what to use."""
    from muscat_db import access_groups

    name = group.lower()
    if name == access_groups.EVERYONE:
        console.print(
            "[red]Every user is in `everyone`. To take one out of it, make them a "
            "scoped viewer with `muscat-db access scope <user>`.[/]"
        )
    elif name == access_groups.ADMIN:
        console.print(
            f"[red]`admin` mirrors users.is_admin, so it cannot be {action}. "
            "Use `muscat-db htpasswd promote <user>`.[/]"
        )
    elif name.startswith(access_groups.USER_PREFIX):
        console.print(
            f"[red]`{group}` holds one user's direct grants and has no other members "
            f"(`user:` groups are made by `access group grant user:<name> ...`).[/]"
        )
    else:
        return
    raise typer.Exit(1)


@group_app.command("create")
def access_group_create(
    name: str = typer.Argument(..., help="Group name, e.g. toi6109-team"),
    description: str = typer.Option("", "--description", "-d", help="Free-text note"),
):
    """Create a group. Add members with `group add`, data with `group grant`."""
    from muscat_db import access, access_groups
    from muscat_db.database import db_path

    problem = access_groups.check_group_name(name)
    if problem:
        console.print(f"[red]Error: {problem}[/]")
        raise typer.Exit(1)
    if not access.create_group(db_path(), name, description):
        console.print(f"[yellow]Group {name} already exists[/]")
        raise typer.Exit(1)
    console.print(f"[green]Group {name} created[/]")


@group_app.command("add")
def access_group_add(
    group: str = typer.Argument(..., help="Group name"),
    username: str = typer.Argument(..., help="nginx username"),
):
    """Add a user to a group, so they see everything granted to it."""
    from muscat_db import access
    from muscat_db.database import db_path

    _refuse_implicit_group(group, "joined")
    db = db_path()
    if not access.group_exists(db, group):
        console.print(f"[red]Error: no group {group}; create it with `access group create`[/]")
        raise typer.Exit(1)
    if not access.user_exists(db, username):
        console.print(
            f"[yellow]{username} has no users row yet (not added via `muscat-db "
            "htpasswd add`, or has never logged in). Adding anyway.[/]"
        )
    if access.add_group_member(db, group, username, getpass.getuser()):
        console.print(f"[green]{username} added to {group}[/]")
    else:
        console.print(f"[yellow]{username} is already in {group}[/]")


@group_app.command("remove")
def access_group_remove(
    group: str = typer.Argument(..., help="Group name"),
    username: str = typer.Argument(..., help="nginx username"),
):
    """Remove a user from a group."""
    from muscat_db import access
    from muscat_db.database import db_path

    _refuse_implicit_group(group, "left")
    if not access.remove_group_member(db_path(), group, username):
        console.print(f"[yellow]{username} is not in {group}[/]")
        raise typer.Exit(1)
    console.print(f"[green]{username} removed from {group}[/]")


@group_app.command("grant")
def access_group_grant(
    group: str = typer.Argument(..., help="Group name, `everyone`, or `user:<name>` for one user"),
    proposal_id: str | None = typer.Option(None, "--proposal", help="LCO proposal id"),
    instrument: str | None = typer.Option(None, "--instrument", help="Instrument, e.g. sinistro"),
    target: str | None = typer.Option(None, "--target", help=_TARGET_HELP),
    date: str | None = typer.Option(None, "--date", help="One obsdate, YYMMDD"),
    date_from: str | None = typer.Option(None, "--from", help="First obsdate, YYMMDD (inclusive)"),
    date_to: str | None = typer.Option(None, "--to", help="Last obsdate, YYMMDD (inclusive)"),
    note: str = typer.Option("", "--note", help="Why, for the record"),
    granted_by: str = typer.Option(
        None, "--by", help="Recorded as the granting admin (default: your OS user)"
    ),
):
    """Grant a group the observations matching every given field.

    Fields are ANDed: `--proposal CON2025B-002 --target TOI-6109` is that
    target within that proposal only. Prints the grant id for `group revoke`.
    """
    from muscat_db import access, access_groups
    from muscat_db.database import db_path
    from muscat_db.instruments import INSTRUMENTS

    if group.lower() == access_groups.ADMIN:
        _refuse_implicit_group(group, "granted data")
    if group.lower() == access_groups.PUBLIC:
        console.print(
            f"[red]Error: the public site mirrors {access_groups.TEAM_GROUP}; "
            "grant to that group instead[/]"
        )
        raise typer.Exit(1)
    db = db_path()
    is_user_group = group.lower().startswith(access_groups.USER_PREFIX)
    if not is_user_group and not access.group_exists(db, group):
        console.print(f"[red]Error: no group {group}; create it with `access group create`[/]")
        raise typer.Exit(1)
    try:
        selector = access_groups.check_selector(
            proposal_id=proposal_id,
            instrument=instrument,
            target=target,
            date=date,
            date_from=date_from,
            date_to=date_to,
            instruments=INSTRUMENTS,
        )
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/]")
        raise typer.Exit(1) from exc
    if selector.proposal_id is not None:
        observed = access.observed_spelling(db, selector.proposal_id)
        if observed is not None:
            selector = dataclasses.replace(selector, proposal_id=observed)
    grant_id = access.grant_group(db, group, selector, note, granted_by or getpass.getuser())
    label = access_groups.grant_label(dataclasses.asdict(selector))
    if grant_id is None:
        console.print(f"[yellow]{group} already has {label}[/]")
        raise typer.Exit(1)
    console.print(f"[green]Grant #{grant_id}: {group} sees {label}[/]")
    if not access_groups.matching_summaries(db, access_groups.load_grant(db, grant_id)):
        console.print(
            f"[yellow]Grant #{grant_id} matches no observation yet (typo, renamed "
            "target, or not yet ingested?), so it shows its group nothing.[/]"
        )


@group_app.command("revoke")
def access_group_revoke(
    grant_id: int = typer.Argument(..., help="Grant id, from `group list` or `group grant`"),
    revoked_by: str = typer.Option(
        None, "--by", help="Recorded as the revoking admin (default: your OS user)"
    ),
):
    """Revoke one grant. It is kept in the revoked-grant history."""
    from muscat_db import access, access_groups
    from muscat_db.database import db_path

    row = access.revoke_group_grant(db_path(), grant_id, revoked_by or getpass.getuser())
    if row is None:
        console.print(f"[yellow]No grant #{grant_id}[/]")
        raise typer.Exit(1)
    console.print(
        f"[green]Grant #{grant_id} revoked: {row['groupname']} no longer sees "
        f"{access_groups.grant_label(row)}[/]"
    )


@group_app.command("list")
def access_group_list(
    group: str | None = typer.Argument(None, help="Only this group"),
):
    """List groups with their members and grants (read-only)."""
    from muscat_db import access_groups
    from muscat_db.database import db_path

    groups = access_groups.list_groups(db_path(), group)
    if not groups:
        console.print(f"[yellow]No group {group}[/]" if group else "[yellow]No groups yet[/]")
        raise typer.Exit(1 if group else 0)
    for g in groups:
        kind = " (built-in)" if g["builtin"] else ""
        desc = f" -- {g['description']}" if g["description"] else ""
        console.print(f"[bold cyan]{g['name']}[/]{kind}{desc}")
        if g["name"].lower() == access_groups.EVERYONE:
            console.print("  members: every user" + (
                f", except {', '.join(g['excluded'])}" if g["excluded"] else ""
            ))
        else:
            console.print(f"  members: {', '.join(g['members']) or '-'}")
        for grant in g["grants"]:
            by = f" (by {grant['granted_by']})" if grant["granted_by"] else ""
            note = f" -- {grant['note']}" if grant["note"] else ""
            console.print(f"  #{grant['id']} {access_groups.grant_label(grant)}{by}{note}")
        if not g["grants"]:
            console.print("  no grants")


@access_app.command("explain")
def access_explain(
    username: str = typer.Argument(..., help="nginx username"),
    target: str | None = typer.Option(
        None, "--target", "-t", help="Also list this target's nights and their visibility"
    ),
):
    """Show what a user sees and why, per proposal (read-only).

    Uses the same computation as the web, so run it before and after a
    `restrict`, `grant` or `revoke` to check nothing went dark by mistake.
    """
    from muscat_db import access
    from muscat_db.database import db_path

    db = db_path()
    info = access.explain_user(db, username)
    if not access.user_exists(db, username):
        console.print(
            f"[yellow]{username} has no users row; explained as an ordinary viewer "
            "with no grants.[/]"
        )
    if info["admin"]:
        console.print(f"[green]{username} is an admin: nothing is hidden.[/]")

    table = Table(title=f"Proposals as seen by {username}")
    table.add_column("Proposal", style="cyan")
    table.add_column("Restricted")
    table.add_column("Granted")
    table.add_column("Sees")
    table.add_column("Target-nights", justify="right")
    table.add_column("Targets", justify="right")
    for p in info["proposals"]:
        table.add_row(
            p["proposal_id"] or "(blank)",
            "yes" if p["restricted"] else "no",
            "yes" if p["granted"] else "no",
            "[green]yes[/]" if p["visible"] else "[red]no[/]",
            str(p["target_nights"]),
            str(p["objects"]),
        )
    console.print(table)
    total = sum(p["target_nights"] for p in info["proposals"])
    visible = info["visible_target_nights"]
    console.print(f"{visible} of {total} target-nights visible, {total - visible} hidden")
    for g in info["target_grants"]:
        console.print(f"Target grant: {g['target']} (by {g['granted_by'] or '-'}, {g['granted_at']})")
    for pid in info["unmatched_grants"]:
        console.print(
            f"[yellow]Grant {pid} matches no observation, so it shows {username} nothing.[/]"
        )
    for pid in info["unmatched_restrictions"]:
        console.print(f"[yellow]Restriction {pid} matches no observation.[/]")
    for g in info["dead_group_grants"]:
        console.print(
            f"[yellow]Group grant #{g['id']} ({g['group']}: {g['label']}) matches no "
            f"observation, so it shows {username} nothing.[/]"
        )

    if target is not None:
        from muscat_db import target_keys
        from muscat_db.database import get_conn

        with get_conn(db) as conn:
            _print_override_gaps(target_keys.override_gaps(conn, target=target), target)
        rows = access.explain_target(db, username, target)
        if not rows:
            console.print(f"[yellow]No observation of {target!r} (spaces and case ignored).[/]")
            return
        detail = Table(title=f"{target}")
        detail.add_column("Instrument")
        detail.add_column("Date")
        detail.add_column("Proposal", style="cyan")
        detail.add_column("Sees")
        for r in rows:
            detail.add_row(
                r["instrument"], r["obsdate"], r["proposal_id"] or "(blank)",
                "[green]yes[/]" if r["visible"] else "[red]no[/]",
            )
        console.print(detail)
        seen = any(r["visible"] for r in rows)
        console.print(
            f"{target}: " + ("visible" if seen else "hidden (answers as an unknown target)")
        )


# ---------------------------------------------------------------------------
# Serve / Restart (nginx-aware defaults)
# ---------------------------------------------------------------------------


def _prepare_nginx_auth() -> None:
    """Enable fail-closed proxy auth and verify its secret is readable."""
    from muscat_db.auth import configured_proxy_secret
    if not configured_proxy_secret():
        raise RuntimeError(
            "nginx mode requires /etc/muscat-db/proxy-secret (run "
            "deploy/setup-nginx.sh) or MUSCAT_PROXY_SECRET"
        )
    os.environ["MUSCAT_REQUIRE_AUTH"] = "1"


def _run_server(
    db: str, host: str, port: int, reload: bool, workers: int,
    nginx: bool,
) -> None:
    if nginx:
        print(f"nginx mode: uvicorn bound to {host}:{port} (nginx on :8000 expected)")
        _prepare_nginx_auth()
    os.environ["MUSCAT_DB_PATH"] = db
    import uvicorn
    if reload:
        uvicorn.run("muscat_db.web:sio_app", host=host, port=port, reload=True)
    else:
        uvicorn.run("muscat_db.web:sio_app", host=host, port=port, workers=workers)


@app.command(cls=_Cmd)
def serve(
    db: str = _db_option(),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address"),
    port: int | None = typer.Option(
        None, "--port", "-p",
        help="Port number (default: 8001 with --nginx, else 8000)",
    ),
    reload: bool = typer.Option(False, "--reload", help="Auto-reload on code changes"),
    workers: int = typer.Option(1, "--workers", "-w", help="Number of worker processes"),
    nginx: bool = typer.Option(
        False, "--nginx",
        help="Set safe defaults for nginx reverse proxy (127.0.0.1:8001 unless --port overrides it)",
    ),
):
    """Start the web frontend."""
    if port is None:
        port = 8001 if nginx else 8000
    if nginx:
        host = "127.0.0.1"
    _run_server(db, host, port, reload, workers, nginx)


@app.command(cls=_Cmd)
def restart(
    db: str = _db_option(),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address"),
    port: int | None = typer.Option(
        None, "--port", "-p",
        help="Port number (default: 8001 with --nginx, else 8000)",
    ),
    reload: bool = typer.Option(False, "--reload", help="Auto-reload on code changes"),
    workers: int = typer.Option(1, "--workers", "-w", help="Number of worker processes"),
    nginx: bool = typer.Option(
        False, "--nginx",
        help="Set safe defaults for nginx reverse proxy (127.0.0.1:8001 unless --port overrides it)",
    ),
):
    """Stop any server already running on the port, then start a fresh one."""
    if port is None:
        port = 8001 if nginx else 8000
    if nginx:
        host = "127.0.0.1"
        # Validate before stopping the healthy process.  A missing/unreadable
        # proxy secret must fail the restart without causing an outage.
        _prepare_nginx_auth()
    stopped = _stop_running_servers(port)
    if stopped:
        console.print(f"[yellow]Stopped running server (pid {', '.join(map(str, stopped))}) on port {port}[/]")
    else:
        console.print(f"[dim]No server running on port {port}[/]")
    console.print(f"[green]Starting server on {host}:{port}[/]")
    _run_server(db, host, port, reload, workers, nginx)


@app.command(cls=_Cmd)
def worker(
    ctx: typer.Context,
    pipeline: str = typer.Option(
        ..., "--pipeline",
        help='Pipeline(s) to run: photometry, transit_fit, ttv_fit, lco_archive_download '
             '(comma-separated for more than one), or "all".',
    ),
    db: str = _db_option(),
    interval: float = typer.Option(
        None, "--interval",
        help="Seconds between claim/reconcile passes -- the fallback poll "
             "interval when MUSCAT_JOB_NOTIFY=1, the only cadence otherwise "
             "(default: $MUSCAT_JOB_RECONCILE_INTERVAL_S, else 2.0)",
    ),
    once: bool = typer.Option(
        False, "--once", help="Run a single claim/reconcile pass and exit (for scripting/tests)",
    ),
):
    """Run a standalone job-queue worker against the existing SQLite job store.

    Claims <pipeline>'s pending jobs and reconciles jobs already launched,
    using the same job_store.py seam (claim_slot/pending/enqueue) the web
    server's own background reconciliation loop already uses -- from a
    separate OS process instead of the web process's asyncio task.
    Single-host, SQLite-backed, no new infrastructure: this validates the
    claim/lease/finalize machinery decoupled from serving HTTP, the first
    step toward eventually running it on a separate host (architecture
    issue #51). With MUSCAT_JOB_NOTIFY=1, an idle pass is also woken early
    by any enqueue instead of waiting out the full interval -- see
    job_store.wait_for_work_or_sleep.
    """
    # Before the assignment below: that line sets MUSCAT_DB_PATH from `db`, so
    # a guard placed after it would always see the variable set and never fire.
    _require_existing_db(ctx, db, "start a worker")
    os.environ["MUSCAT_DB_PATH"] = db
    if interval is None:
        interval = float(os.environ.get("MUSCAT_JOB_RECONCILE_INTERVAL_S", "2"))
    from muscat_db import job_store
    from muscat_db.worker import resolve_pipelines
    from muscat_db.worker import run as run_worker

    try:
        fns = resolve_pipelines(pipeline)
    except ValueError as e:
        console.print(f"[red]Error: {e}[/]")
        raise typer.Exit(1)

    console.print(
        f"[green]worker started[/] pipeline={','.join(n for n, _ in fns)} "
        f"db={db} interval={interval}s "
        f"notify={'on' if job_store.notify_enabled() else 'off'} pid={os.getpid()}"
    )
    run_worker(pipeline, interval=interval, once=once)


@app.command()
def calibrate_precision(
    manifest: Path = typer.Argument(..., exists=True, dir_okay=False),
    db: str = _db_option(),
):
    """Fit MuSCAT3 precision factors from reviewed archive products."""
    from muscat_db.database import get_conn
    from muscat_db.precision_calibration import calibrate

    if not Path(db).is_file():
        raise typer.BadParameter(f"Database does not exist: {db}")
    try:
        with get_conn(db) as conn:
            calibrate(conn, manifest)
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo("Calibration saved. See /exposure/precision-calibration for the comparison.")


if __name__ == "__main__":
    app()
