from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import datetime
import contextvars
import json
import logging
import math
import os
import pathlib
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated

import socketio

from muscat_db.exposure_recommend import RecommendationRequest

sio = socketio.AsyncServer(async_mode="asgi")

_DB_LOCK = threading.Lock()

# frames.jd_start is stored as truncated JD ("JD - 2450000"; see scanner.py's
# jd = mjd - 49999.5, i.e. MJD + 2400000.5 - 2450000). Add this back to get
# the full JD run_photometry.py's --exclude_after_jd/--exclude_before_jd
# (and header_jd()) actually compare against.
_JD_START_TO_FULL_JD = 2_450_000.0

# JD 2440587.5 = 1970-01-01T00:00:00 UTC (the Unix epoch), so this offset
# converts a full JD straight to a Unix timestamp without pulling in astropy
# just for display formatting.
_JD_UNIX_EPOCH = 2_440_587.5


def _jd_to_utc_minute(jd: float) -> str:
    """Format a full JD as a UTC calendar timestamp, rounded to the nearest
    minute (e.g. '2026-08-11 00:58 UTC') -- for human-readable display only,
    never for anything that round-trips back into --exclude_after_jd/
    --exclude_before_jd (those stay full JD)."""
    unix_seconds = (jd - _JD_UNIX_EPOCH) * 86400.0
    dt = datetime.datetime.fromtimestamp(
        round(unix_seconds / 60.0) * 60.0, tz=datetime.timezone.utc
    )
    return dt.strftime("%Y-%m-%d %H:%M %Z")

import csv
import io
from contextlib import asynccontextmanager
from urllib.parse import quote, urlencode

import httpx
import markdown
import nh3
from collections.abc import AsyncIterator, Callable, Sequence

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import (
    http_exception_handler as fastapi_http_exception_handler,
    request_validation_exception_handler as fastapi_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.gzip import GZipMiddleware
from muscat_db import image_delivery
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader

from muscat_db import photometry as phot
from muscat_db import photometry_api as phot_api
from muscat_db import transit_fit_api as fit_api
from muscat_db import ttv_fit_api as ttv_api
from muscat_db import ref_time as ref_time_lib
from muscat_db import postprocess as postproc
from muscat_db import rediff as rediff_mod
from muscat_db import exposure as exp_calc
from muscat_db.admin import router as admin_router
from muscat_db.access import (
    NightVisibility,
    denied_proposal_ids_for,
    is_admin_user,
    hidden_obsdates as _hidden_obsdates,
    is_denied as _is_denied,
    object_hidden as _object_hidden,
    sql_not_denied as _sql_not_denied,
)
from muscat_db.product_visibility import ProductVisibility, default_run_dir
from muscat_db import product_record, run_events, run_overwrite, run_ownership
from muscat_db.auth import (
    ADMIN_EMAIL,
    PROXY_SECRET_HEADER,
    UNKNOWN_EMAIL,
    admin_email_message,
    is_email_identity,
    authentication_required as _authentication_required,
    resolve_forwarded_identity,
    unauthenticated_message,
    unprovisioned_message,
    request_user as _request_user,
    settings_auth_error as _settings_auth_error,
    is_same_origin as _is_same_origin,
    csrf_error as _csrf_error,
)
from muscat_db import staging_imports
from muscat_db import transit_fit as fit
from muscat_db import target_precision
from muscat_db import lc_upload
from muscat_db.instruments import EXTERNAL_INSTRUMENT
from muscat_db import ttv_fit as ttv
from muscat_db import ttv_selection
from muscat_db import lco
from muscat_db.lco import _annotate_lco_archive_results
from muscat_db import exofop, target_archive
from muscat_db import transit_obs
from muscat_db import fov as fov_opt
from muscat_db import ephemeris_math
from muscat_db import ephemeris_import
from muscat_db import gsheet_ephemeris
from muscat_db import test_analysis, test_observations
from muscat_db import lco_monitor
from muscat_db import midtimes
from muscat_db import http_client
from muscat_db import chat
from muscat_db.catalog import (
    _adql_literal,
    _angular_sep_arcsec,
    _ads_token_for_request,
    _catalog_source_cache_key,
    _db_mtime,
    _global_ads_token,
    _harps_coord_membership,
    _harps_data_for_target,
    _HARPS_MATCH_ARCSEC,
    _lamost_coord_membership,
    _lamost_rv_data_for_target,
    _LAMOST_MATCH_ARCSEC,
    _load_jwst_targets,
    _load_jwst_targets_aliases,
    _load_nexsci_catalog,
    _load_spectra_targets,
    _load_spectra_targets_aliases,
    _load_toi_catalog,
    _matched_jwst_targets,
    _matched_spectra_targets,
    _merge_boyle_columns,
    _nasa_confirmed_toi_membership,
    _nexsci_db_membership,
    _normalize_target_name,
    _query_target_planets_catalog,
    _query_target_planets_nasa,
    _query_target_planets_toi,
    _resolve_all_aliases,
    _resolve_archive_coords,
    resolve_target_astrometry,
    resolve_lco_key_project_name,
    _target_tic_id,
    _toi_db_membership,
    # Test-only compatibility: tests.test_web reach into these via
    # `web.<name>` (e.g. `web._boyle_cache.clear()`) even though no route
    # handler here reads them directly any more; they're the same dict/list
    # objects catalog.py's functions read, so mutating them in place (not
    # reassigning) still works through this alias.
    _BOYLE_COLUMNS,  # noqa: F401 -- tests read web._BOYLE_COLUMNS
    _NEXSCI_COLUMNS,  # noqa: F401 -- tests import web._NEXSCI_COLUMNS
    _boyle_cache,  # noqa: F401 -- tests call web._boyle_cache.clear()
    _harps_cache,  # noqa: F401 -- tests call web._harps_cache.clear()
    _toi_db_cache,  # noqa: F401 -- tests call web._toi_db_cache.clear()
)
from muscat_db.database import (
    _apply_schema as _apply_database_schema,
    ScopedDenied,
    UserSettingsError,
    ensure_user,
    get_conn,
    delete_note as _delete_note,
    format_elapsed,
    get_dates as _get_dates,
    get_frames as _get_frames,
    get_target_frames as _get_target_frames,
    get_lco_request_ids as _get_lco_request_ids,
    get_frame_objects as _get_frame_objects,
    get_observed_pointing as _get_observed_pointing,
    get_exposure_log_for_objects as _get_exposure_log_for_objects,
    get_instruments as _get_instruments,
    get_instruments_summary as _get_instruments_summary,
    job_row_key,
    get_objects as _get_objects,
    get_summaries as _get_summaries,
    get_targets as _get_targets,
    objects_with_restricted_proposal as _objects_with_restricted_proposal,
    visible_targets as _visible_target_rows,
    visible_target_rollup as _visible_target_rollup,
    get_identified_overrides as _get_identified_overrides,
    get_norm_name_overrides as _get_norm_name_overrides,
    set_identified as _set_identified,
    set_norm_name_override as _set_norm_name_override,
    set_note as _set_note,
    save_ephemeris_view,
    get_ephemeris_view,
    get_last_build_date,
    get_user_ads_token,
    get_user_eso_credentials,
    get_user_lco_token,
    get_user_ephem_sheet,
    set_user_ads_token,
    set_user_eso_credentials,
    set_user_lco_token,
    set_user_ephem_sheet,
    _normalize_filters,
    create_tag as _create_tag,
    delete_tag as _delete_tag,
    rename_tag as _rename_tag,
    get_tag_description as _get_tag_description,
    set_tag_description as _set_tag_description,
    list_project_tags as _list_project_tags,
    add_target_tag as _add_target_tag,
    remove_target_tag as _remove_target_tag,
    get_targets_for_tag as _get_targets_for_tag,
    project_memberships,
    get_tags_for_targets,
)
from muscat_db.jobs import fit_params
from muscat_db.job_store import get_job_store, notify_enabled, set_owner, uses_shared_control_plane, wait_for_work_or_sleep
from muscat_db.target_refresh import FinishedJobWatcher, refresh_worker_finished_targets
from muscat_db.cache import LRUCache, TTLCache
from muscat_db import request_watch
from muscat_db.instruments import INSTRUMENTS

logger = logging.getLogger(__name__)

_CATALOG_BATCH_MAX_ITEMS = max(1, int(os.environ.get("MUSCAT_CATALOG_BATCH_MAX_ITEMS", "200")))
_CATALOG_BATCH_MAX_BYTES = max(1024, int(os.environ.get("MUSCAT_CATALOG_BATCH_MAX_BYTES", "262144")))
_CATALOG_BATCH_MAX_ACTIVE = max(1, int(os.environ.get("MUSCAT_CATALOG_BATCH_MAX_ACTIVE", "4")))
_CATALOG_BATCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(os.environ.get("MUSCAT_CATALOG_GLOBAL_WORKERS", "8"))),
    thread_name_prefix="catalog-lookup",
)
_CATALOG_BATCH_SLOTS = threading.BoundedSemaphore(_CATALOG_BATCH_MAX_ACTIVE)
_CATALOG_BATCH_USERS: set[str] = set()
_CATALOG_BATCH_USERS_LOCK = threading.Lock()

_ZIP_MAX_FILES = max(1, int(os.environ.get("MUSCAT_ZIP_MAX_FILES", "10000")))
_ZIP_MAX_INPUT_BYTES = max(1 << 20, int(os.environ.get("MUSCAT_ZIP_MAX_INPUT_BYTES", str(2 << 30))))
_ZIP_FREE_RESERVE_BYTES = max(0, int(os.environ.get("MUSCAT_ZIP_FREE_RESERVE_BYTES", str(5 << 30))))
_ZIP_CACHE_TTL_S = max(60, int(os.environ.get("MUSCAT_ZIP_CACHE_TTL_S", "900")))
_ZIP_BUILD_SLOTS = threading.BoundedSemaphore(
    max(1, int(os.environ.get("MUSCAT_ZIP_BUILD_WORKERS", "1")))
)

HERE = pathlib.Path(__file__).parent
TEMPLATE_DIR = HERE / "templates"
STATIC_DIR = HERE / "static"

# Externally-synced MuSCAT2 live-observation dashboard (obslog, quicklook,
# airmass plot). Generated on the observing host and synced here by a job
# outside muscat-db; not present on hosts without that mount (e.g. dev boxes).
MUSCAT2_HTML_DIR = pathlib.Path(os.environ.get("MUSCAT2_HTML_DIR", "/ut2/muscat/html"))


_FINISHED_JOB_WATCHER = FinishedJobWatcher()


def _reconcile_all_jobs() -> None:
    """Advance every in-process pipeline from one server-owned cadence."""
    phot.sync_jobs()
    fit.sync_jobs()
    ttv.sync_jobs()
    _lco_archive_download_rows()
    # Workers on a shared control plane leave target status to this process
    # (#298); on SQLite they refresh it themselves.
    if uses_shared_control_plane():
        from muscat_db import lco_download

        # Isolated like the worker's run_pass: an archive problem must not stop
        # target status for finished science jobs.
        try:
            lco_download.sync_jobs()
        except Exception as exc:
            logger.warning("archive download sync failed: %s", type(exc).__name__)
        refresh_worker_finished_targets(_FINISHED_JOB_WATCHER, get_job_store())


async def _job_reconciliation_loop() -> None:
    interval = max(0.5, float(os.environ.get("MUSCAT_JOB_RECONCILE_INTERVAL_S", "2")))
    while True:
        try:
            await asyncio.to_thread(_reconcile_all_jobs)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("background job reconciliation failed")
        # Instant dispatch (architecture issue #51, "Signalling & live
        # logs"): with MUSCAT_JOB_NOTIFY=1, wait_for_work_or_sleep wakes this
        # loop the moment any request handler in this same process enqueues
        # a job (SQLite: in-process only) or, on Postgres, the moment any
        # host sharing the control plane does (a real cross-host NOTIFY) --
        # in either case falling back to waiting out the full interval if
        # nothing signals. It's a blocking call, so it runs off the event
        # loop via to_thread, same as _reconcile_all_jobs above; unlike that
        # call, its own wait already accounts for the full interval, so no
        # further asyncio.sleep follows it. The plain `else` branch below
        # is what makes an unconfigured deployment run the *exact* line it
        # always has -- swapping every process's sleep for a thread-blocking
        # call regardless of the flag would be a real behavioral change
        # (executor-thread occupancy, cancellation semantics) even at an
        # identical duration.
        if notify_enabled():
            # A cancelled task's await returns promptly, but the executor
            # thread this call runs on cannot be force-stopped -- it keeps
            # running to completion regardless, bounded by roughly
            # `interval` (PostgresJobStore.wait_for_work budgets any
            # reconnect against the same timeout rather than adding to it).
            # So shutdown (_lifespan's `reconcile_task.cancel()`) can be
            # delayed by up to about one interval when this branch is live
            # -- unlike the disabled branch's cancellable asyncio.sleep,
            # which stops instantly. Accepted: bounded, and only relevant to
            # process shutdown/--reload timing, never to correctness.
            await asyncio.to_thread(wait_for_work_or_sleep, interval)
        else:
            await asyncio.sleep(interval)


def _resolve_stale_cancelling() -> None:
    """Startup sweep for rows a restart left mid-cancel (issue #182, finding 4)."""
    from muscat_db.job_store import get_job_store
    from muscat_db.jobs import PIPELINE_JOB_TYPES

    try:
        n = get_job_store().resolve_stale_cancelling(PIPELINE_JOB_TYPES)
    except Exception:
        logger.exception("startup: could not resolve stale 'cancelling' job rows")
        return
    if n:
        print(f"[startup] resolved {n} stale 'cancelling' job row(s) to 'cancelled'")


async def _orphan_fit_scan_loop() -> None:
    """Rescan the fit tree for fits run outside the web UI, so request
    handlers read the last scan instead of each walking the tree."""
    while True:
        try:
            await asyncio.to_thread(fit.refresh_orphan_fits)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("background scan for fits run outside the web UI failed")
        await asyncio.sleep(fit.ORPHAN_SCAN_INTERVAL_S)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Create the database and schema on startup if they don't exist."""
    db = _db_path()
    with get_conn(db, timeout=10) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        _apply_database_schema(conn)
    print(f"[startup] database ready at {db}")

    from muscat_db.config import config_status, missing_required_secret

    print("[startup] env config:")
    for name, state, value in config_status():
        suffix = f" -> {value}" if state == "default" and value is not None else ""
        print(f"  {name}={state}{suffix}")
    missing = missing_required_secret()
    if missing is not None:
        print(
            f"[startup] WARNING: {missing.name} is unset. "
            "muscat/muscat2 calibration with --wcs_method astrometry.net will fail; "
            "use --wcs_method twirl (no API key) or export the key."
        )
    from muscat_db import lco_download

    for warning in lco_download.config_warnings():
        print(f"[startup] WARNING: {warning}")

    from muscat_db import proxy, http_client
    await proxy.startup()
    await http_client.startup()
    # Let the chat's job-finished hook (which runs in the sync job-poll thread)
    # schedule broadcasts back onto this event loop.
    chat.set_event_loop(asyncio.get_running_loop())
    # "web" is job_store's default owner tag already; set it explicitly so a
    # future change to that default can't silently make this process's own
    # launches collide with a standalone `muscatdb worker` process's.
    set_owner("web")
    _resolve_stale_cancelling()
    request_watch.configure_logging()
    try:
        if request_watch.install_stack_dump():
            print(f"[startup] `kill -USR1 {os.getpid()}` dumps every thread's stack")
    except OSError as exc:
        print(f"[startup] WARNING: thread stack dumps unavailable: {exc}")
    reconcile_task = asyncio.create_task(_job_reconciliation_loop())
    background = [
        reconcile_task,
        asyncio.create_task(_orphan_fit_scan_loop()),
        asyncio.create_task(request_watch.watch_loop()),
    ]
    observation_monitor = None
    if os.environ.get("MUSCAT_LCO_MONITOR_ENABLED", "1") == "1":
        observation_monitor = lco_monitor.ObservationMonitor(db)
        observation_monitor.start()
        app.state.lco_observation_monitor = observation_monitor
    try:
        yield
    finally:
        for task in background:
            task.cancel()
        for task in background:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if observation_monitor is not None:
            observation_monitor.stop()
        if uses_shared_control_plane():
            from muscat_db import lco_download

            # Hand back a registration job this process is running, so a
            # graceful restart does not leave it claimed until its lease ends.
            try:
                await asyncio.to_thread(lco_download.shutdown)
            except Exception as exc:
                logger.warning("archive shutdown failed: %s", type(exc).__name__)
        await http_client.shutdown()
        await proxy.shutdown()


app = FastAPI(title="MuSCAT Observation Log", lifespan=_lifespan)
sio_app = socketio.ASGIApp(sio, app)
# The targets page is ~2.8 MB of highly repetitive HTML; gzip shrinks it ~16x,
# which is the dominant cost when serving over an SSH port-forward tunnel.
app.add_middleware(GZipMiddleware, minimum_size=1000)
# Outermost, so its timing covers every other middleware as well.
app.add_middleware(request_watch.RequestWatch)

from fastapi import APIRouter
from muscat_db.directory_listing import ListingStaticFiles
from muscat_db.proxy import router as proxy_router
from muscat_db.cf_access import AUTH_PATH as _CF_AUTH_PATH, router as cf_access_router

photometry_router = APIRouter(prefix="/api/photometry", tags=["photometry"])
transit_fit_router = APIRouter(prefix="/api/transit-fit", tags=["transit-fit"])
lc_upload_router = APIRouter(prefix="/api/lc-upload", tags=["lc-upload"])
ttv_fit_router = APIRouter(prefix="/api/ttv-fit", tags=["ttv-fit"])
exposure_router = APIRouter(prefix="/api/exposure", tags=["exposure"])
# Upper bound accepted for the exposure calculator's seeing input (arcsec).
_MAX_SEEING_ARCSEC = 10.0
jobs_router = APIRouter(prefix="/api/jobs", tags=["jobs"])
target_router = APIRouter(prefix="/api/targets", tags=["targets"])
tags_router = APIRouter(prefix="/api/tags", tags=["tags"])
ephemeris_router = APIRouter(prefix="/api/ephemeris", tags=["ephemeris"])
fov_router = APIRouter(prefix="/api/fov", tags=["fov"])
lco_router = APIRouter(prefix="/api/lco", tags=["lco"])
settings_router = APIRouter(prefix="/api/settings", tags=["settings"])
ads_router = APIRouter(prefix="/api/ads", tags=["ads"])

_MAX_STATUS_BATCH = 100
_MAX_STATUS_FIELD_LEN = 256


# --------------------------- SSE log streaming (architecture issue #51, step 4) ---------------------------
#
# Wraps each pipeline's existing job_status()/sync_jobs() pair -- the same pair
# the polling /status and /status-batch endpoints below already use -- so the
# finalizing grace-window state machine, ANSI log tails, and pending/persisted
# DB fallbacks (muscat_db.jobs) stay the single source of truth. This only
# changes the transport from repeated client-initiated fetches to one
# held-open, server-pushed connection; nothing here reads the process or the
# log file directly. Per the architecture doc (issue #51), pipeline logs live
# on the NFS mount every host shares, so this streams correctly whether the
# job ran on this host or (once workers exist) a remote compute node.
_SSE_POLL_INTERVAL_S = float(os.environ.get("MUSCAT_SSE_POLL_INTERVAL_S", 1.0))
# Sent whenever the payload hasn't changed for this long, so a proxy's idle
# read timeout (nginx default 60s) never fires while a job sits queued/silent.
_SSE_HEARTBEAT_S = 15.0
_SSE_ACTIVE_STATES = frozenset({"running", "cancelling", "finalizing", "pending"})


async def _sse_job_stream(
    request: Request,
    status_fn: Callable[[], dict],
) -> AsyncIterator[bytes]:
    """Yield one SSE ``data:`` event per status change until the job is terminal.

    Ends the stream outright (rather than yielding a final event and idling)
    once ``status_fn()`` reports a state outside :data:`_SSE_ACTIVE_STATES`, or
    as soon as the client disconnects -- an open tab per job would otherwise
    leak one polling loop per tab for the life of the server process. A closed
    stream is not itself a signal to stop reconnecting (a browser's
    ``EventSource`` retries by default), so the frontend must close its side on
    the first terminal event rather than rely on the server not restarting it.

    ``status_fn`` reads the job store and the log file, both blocking, so it
    runs on a worker thread: a slow read then delays only this stream, not
    every other request sharing the event loop (issue #325, item 7). The
    stream never reconciles jobs itself; ``_job_reconciliation_loop`` owns
    that on its own cadence, so an open tab no longer adds a reconciliation
    pass per second. A failure inside ``status_fn`` is logged and ends the
    stream; the browser's ``EventSource`` reconnects and gets a fresh read.
    """
    last_payload: str | None = None
    last_sent = time.monotonic()
    while True:
        if await request.is_disconnected():
            return
        try:
            status = await asyncio.to_thread(status_fn)
        except Exception:
            logger.exception("SSE job stream: status read failed, closing the stream")
            return
        payload = json.dumps(status, separators=(",", ":"))
        now = time.monotonic()
        if payload != last_payload:
            yield f"data: {payload}\n\n".encode()
            last_payload = payload
            last_sent = now
        elif now - last_sent >= _SSE_HEARTBEAT_S:
            yield b": keep-alive\n\n"
            last_sent = now
        if status.get("state") not in _SSE_ACTIVE_STATES:
            return
        await asyncio.sleep(_SSE_POLL_INTERVAL_S)


def _sse_response(generator: AsyncIterator[bytes]) -> StreamingResponse:
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Disable nginx response buffering for this route specifically, in
            # case a future proxy layer (e.g. issue #51's multi-host review
            # comment) omits the blanket `proxy_buffering off` deploy/*.conf
            # already sets -- without it a buffered SSE response arrives all
            # at once at job end instead of streaming.
            "X-Accel-Buffering": "no",
        },
    )

# API errors in the shape the pages read. FastAPI answers an HTTPException with
# ``{"detail": ...}`` and a malformed body with a list of pydantic errors, but
# the templates read ``res.error``, so a refusal raised that way showed only a
# generic fallback ("Error: failed to start"). ``detail`` stays for any client
# that reads it; HTML pages keep FastAPI's default handling.
def _is_api_request(request: Request) -> bool:
    return request.url.path.startswith("/api/")


@app.exception_handler(StarletteHTTPException)
async def _api_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if not _is_api_request(request) or not isinstance(exc.detail, str):
        return await fastapi_http_exception_handler(request, exc)
    return JSONResponse(
        {"ok": False, "error": exc.detail, "detail": exc.detail},
        status_code=exc.status_code, headers=getattr(exc, "headers", None),
    )


@app.exception_handler(run_overwrite.RunConflict)
async def _run_conflict_handler(request: Request, exc: run_overwrite.RunConflict):
    """409 for a launch over an existing run that was not confirmed (#317)."""
    return JSONResponse(exc.payload, status_code=409)


def _describe_validation_errors(errors: list) -> str:
    parts = []
    for err in errors:
        loc = [str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path")]
        parts.append(f"{'.'.join(loc) or 'request'}: {err.get('msg', 'invalid value')}")
    return "invalid request (" + "; ".join(parts) + ")" if parts else "invalid request"


@app.exception_handler(RequestValidationError)
async def _api_validation_exception_handler(request: Request, exc: RequestValidationError):
    if not _is_api_request(request):
        return await fastapi_validation_exception_handler(request, exc)
    errors = jsonable_encoder(exc.errors())
    return JSONResponse(
        {"ok": False, "error": _describe_validation_errors(errors), "detail": errors}, status_code=422,
    )


# Validated identities refused once per process, so a refused collaborator's
# every page load and asset does not log another WARNING. Capped: an Access
# allowlist is short, and the set starts over rather than grow without bound.
_REFUSALS_LOGGED: set[tuple[str, str]] = set()
_REFUSALS_LOGGED_MAX = 1024


def _log_identity_refusal(identity: str, forwarded: str) -> None:
    key = (identity, forwarded)
    if key in _REFUSALS_LOGGED:
        return
    if len(_REFUSALS_LOGGED) >= _REFUSALS_LOGGED_MAX:
        _REFUSALS_LOGGED.clear()
    _REFUSALS_LOGGED.add(key)
    logger.warning("rejecting Access identity %r (%s)", forwarded, identity)


def _identity_refusal(request: Request, raw_path: str, message: str):
    """403 for a validated identity the app will not admit: a page a person can
    read in the browser, JSON for API clients and scripts."""
    wants_html = "text/html" in request.headers.get("accept", "")
    if wants_html and not raw_path.startswith("/api/"):
        page = jinja.get_template("access_refused.html").render(message=message)
        return HTMLResponse(page, status_code=403)
    return JSONResponse({"ok": False, "error": message}, status_code=403)


# Middleware: extract the authenticated user from the nginx reverse proxy.
# The trust rule (only honor X-Forwarded-User from a loopback proxy peer) lives
# in muscat_db.auth so the companion-app gateway applies it identically.
@app.middleware("http")
async def _nginx_auth_middleware(request: Request, call_next):
    # Decide public vs protected from the raw ASGI path, never from
    # request.url.path. Starlette builds request.url from the Host header
    # (GHSA-86qp-5c8j-p5mr), so a Host of "evil/static/" collapses
    # url.path to "/static/" and would flip this flag off while routing
    # still dispatches on the real path, skipping both gates below.
    # scope["path"] is set by the ASGI server and the Host header cannot
    # reach it. The starlette>=1.0.1 floor in pyproject.toml fixes the URL
    # parsing itself; this keeps the decision correct regardless.
    raw_path = request.scope.get("path", "")
    protected = not (
        raw_path == "/healthz"
        or raw_path.startswith("/static/")
        # nginx auth_request target: it carries no user yet (it produces the
        # identity) and does its own loopback + shared-secret check.
        or raw_path == _CF_AUTH_PATH
    )
    if not protected:
        # Served to anyone, so no identity: behind Access every asset carries
        # an email, and mapping it would cost a database connection each.
        request.state.user = None
        return await call_next(request)
    client_host = request.client.host if request.client else None
    forwarded = request.headers.get("X-Forwarded-User")
    user, identity = resolve_forwarded_identity(
        forwarded, client_host, request.headers.get(PROXY_SECRET_HEADER)
    )
    if forwarded and user is None and identity not in (UNKNOWN_EMAIL, ADMIN_EMAIL):
        logger.warning(
            "ignoring untrusted X-Forwarded-User=%r from peer %s "
            "(proxy address or shared secret did not validate)",
            forwarded, client_host,
        )
    from muscat_db import staging_access

    if staging_access.configured() and not await asyncio.to_thread(staging_access.remaining_access, user):
        return JSONResponse({"error": "Staging requires a current production grant mirror and account"}, status_code=403)
    request.state.user = user
    request.state.auth_method = (
        None if not user else ("cloudflare" if is_email_identity(forwarded) else "basic")
    )
    token = _CURRENT_USER.set(user)
    try:
        if identity in (UNKNOWN_EMAIL, ADMIN_EMAIL):
            # A validated Access identity with no users row, or one that maps
            # to an admin: refuse it rather than fall through as anonymous,
            # and never auto-provision (#50).
            _log_identity_refusal(identity, forwarded)
            message = (
                unprovisioned_message(forwarded) if identity == UNKNOWN_EMAIL
                else admin_email_message(forwarded)
            )
            return _identity_refusal(request, raw_path, message)
        if _authentication_required() and not user:
            return JSONResponse(
                {"ok": False, "error": unauthenticated_message(forwarded)},
                status_code=401,
            )
        if (
            request.method.upper() not in {"GET", "HEAD", "OPTIONS", "TRACE"}
            and not _is_same_origin(request)
        ):
            return _csrf_error()
        if user:
            try:
                ensure_user(user)
            except (UserSettingsError, sqlite3.Error) as exc:
                logger.warning("could not ensure user row for %s: %s", user, exc)
        response = await call_next(request)
        return response
    finally:
        _CURRENT_USER.reset(token)

# Register the companion-application gateway before the broad observation-page
# routes below (``/{instrument}``, ``/{instrument}/{obsdate}``, ...). Starlette
# resolves routes in registration order, so adding this router at the end makes
# a request such as ``/tess-quicklook/available-sectors`` look like an
# instrument/date page and returns HTML where the QuickLook client expects JSON.
app.include_router(proxy_router)
app.include_router(cf_access_router)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class _StaticFilesWhenPresent:
    """ASGI app that serves *directory* with *static* once it exists.

    ``StaticFiles(check_dir=False)`` only defers its directory check to the
    first request and then answers 500 while the directory is missing, so
    this wrapper answers 404 instead and hands over as soon as the tree is
    there. One ``stat`` per request, the same cost as the page link check.
    """

    def __init__(self, directory: pathlib.Path, static: StaticFiles) -> None:
        self.directory = directory
        self.static = static

    async def __call__(self, scope, receive, send) -> None:
        if not self.directory.is_dir():
            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            return
        await self.static(scope, receive, send)


def _mount_muscat2_quicklook(target_app: FastAPI, html_dir: pathlib.Path) -> bool:
    """Mount the externally-synced MuSCAT2 live-observation dashboard.

    ``html_dir`` is generated on the MuSCAT2 observing host (obslog, quicklook,
    airmass plot) and synced here by a job outside muscat-db, so it may be
    absent on hosts without that mount (e.g. a dev machine or CI) and may
    appear after this server started. The mounts are therefore registered
    unconditionally: a request under them answers 404 until the tree exists
    and serves it from then on, without a restart. Returns whether the tree
    exists right now, for the startup log only; the pages ask
    :func:`_lc_monitor_available` per request.
    """
    # obslog/ and quicklook/archive/ have no index.html; their original host
    # serves them with a plain directory autoindex that Starlette's StaticFiles
    # does not, so use the listing-capable subclass for the dashboard itself.
    target_app.mount(
        "/lc-monitor",
        _StaticFilesWhenPresent(
            html_dir, ListingStaticFiles(directory=str(html_dir), html=True, check_dir=False),
        ),
        name="lc_monitor",
    )
    # airmass_plot/index.html is regenerated by the remote observing host and
    # hardcodes an absolute image src of /airmass_plot/png/<date>/...png, so it
    # needs its own root-level mount alongside the prefixed one above.
    airmass_dir = html_dir / "airmass_plot"
    target_app.mount(
        "/airmass_plot",
        _StaticFilesWhenPresent(
            airmass_dir, StaticFiles(directory=str(airmass_dir), check_dir=False),
        ),
        name="lc_monitor_airmass_plot",
    )
    return html_dir.is_dir()


def _lc_monitor_available() -> bool:
    """Whether the synced dashboard tree exists at this moment.

    One ``stat`` per page render, so the link shows up as soon as the sync
    job delivers the tree instead of waiting for the next restart.
    """
    return MUSCAT2_HTML_DIR.is_dir()


@app.get("/lc-monitor/lc_monitor", include_in_schema=False)
def _lc_monitor_redirect() -> RedirectResponse:
    """index.html (regenerated by the remote observing host) links to this
    path under the label "Quicklook", but lc_monitor has never existed in the
    synced tree; the real content lives at quicklook/. Redirect instead of
    editing the synced file, which the next sync overwrites anyway."""
    return RedirectResponse(url="/lc-monitor/quicklook/")


if not _mount_muscat2_quicklook(app, MUSCAT2_HTML_DIR):
    logger.info(
        "MUSCAT2_HTML_DIR %s not found; LC monitor link hidden until it appears", MUSCAT2_HTML_DIR,
    )


@app.get("/api/staging/observations")
def staging_observations(request: Request, target: str = Query(min_length=1)):
    """Find visible production nights for the staging import selector."""
    from muscat_db import staging_access

    if not staging_access.configured():
        raise HTTPException(404)
    user = _request_user(request)
    if not user:
        raise HTTPException(403)
    return staging_imports.observations(user, target)


def _staging_import_user(request, level="transit_fit"):
    if not os.environ.get("MUSCAT_STAGING_SOURCE_DB") or not os.environ.get(staging_imports.SOURCE_DIR[level]):
        raise HTTPException(404)
    user = _request_user(request)
    if not user:
        raise HTTPException(403)
    return user


@app.get("/api/staging/transit-fits")
def staging_transit_fits(request: Request, inst: str, date: str, target: str):
    user = _staging_import_user(request)
    try:
        return staging_imports.available_products(user, inst, date, target)
    except (FileNotFoundError, ValueError):
        return []


@app.post("/api/staging/transit-fits")
def import_staging_transit_fit(request: Request, inst: str = Body(), date: str = Body(),
                              target: str = Body(), run: str = Body()):
    user = _staging_import_user(request)
    try:
        imported = staging_imports.import_product(user, inst, date, target, run)
    except FileNotFoundError:
        raise HTTPException(404, "Fit unavailable")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"url": "/transit-fit?" + urlencode(dict(inst=inst, date=date, target=target, run=imported))}


@app.get("/api/staging/photometry")
def staging_photometry(request: Request, inst: str, date: str, target: str):
    user = _staging_import_user(request, "photometry")
    try:
        return staging_imports.available_products(user, inst, date, target, "photometry")
    except (ValueError, FileNotFoundError):
        return []


@app.post("/api/staging/photometry")
def import_staging_photometry(request: Request, inst: str = Body(), date: str = Body(),
                              target: str = Body(), run: str = Body()):
    user = _staging_import_user(request, "photometry")
    try:
        imported = staging_imports.import_product(user, inst, date, target, run, "photometry")
    except FileNotFoundError:
        raise HTTPException(404, "Reduction unavailable")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"url": "/photometry?" + urlencode(dict(inst=inst, date=date, target=target, run=imported))}


@app.get("/api/staging/ephemeris")
def staging_ephemeris(request: Request, target: str):
    user = _staging_import_user(request)
    times = bool(staging_imports.timing_fits(user, target))
    runs = []
    if os.environ.get("MUSCAT_STAGING_SOURCE_TTV_DIR"):
        try:
            runs = staging_imports.available_products(user, "_", "_", target, "ttv_fit")
        except FileNotFoundError:
            pass
    return {"timings": times, "runs": runs}


@app.post("/api/staging/ephemeris")
def import_staging_ephemeris(request: Request, targets: list[str] = Body(), run: str = Body("")):
    user = _staging_import_user(request)
    targets = list(dict.fromkeys(t.strip() for t in targets if t.strip()))
    if not targets:
        raise HTTPException(400, "Select a target")
    try:
        fits = [staging_imports.timing_fits(user, t) for t in targets]
        if any(not rows for i, rows in enumerate(fits) if i or not run):
            raise FileNotFoundError
        selected = ""
        if run:
            _staging_import_user(request, "ttv_fit")
            if run not in staging_imports.available_products(user, "_", "_", targets[0], "ttv_fit"):
                raise FileNotFoundError
        fit_runs = {}
        for rows in fits:
            for args in rows:
                fit_runs[args] = staging_imports.import_product(user, *args)
        if run:
            selected = staging_imports.import_product(user, "_", "_", targets[0], run, "ttv_fit", fit_runs=fit_runs)
    except FileNotFoundError:
        raise HTTPException(404, "Timing data unavailable")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    url = "/ephemeris?targets=" + ",".join(quote(t, safe="") for t in targets)
    return {"url": url + ("&run=" + quote(selected, safe="") if selected else "")}


@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Minimal public liveness probe; it deliberately exposes no app state.

    ``async`` so it answers on the event loop: as a plain ``def`` it queued
    for a worker thread, and when slow requests held them all it timed out
    although the server was still running (2026-11-07)."""
    return {"ok": True}

jinja = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=True,
)
jinja.globals["format_elapsed"] = format_elapsed


def _static_url(name: str) -> str:
    """URL for a bundled static asset, cache-busted by its mtime.

    StaticFiles sends no Cache-Control, so browsers fall back to heuristic
    freshness and can serve a stale styles.css long after it changed on disk.
    The mtime query forces a new URL whenever the file is edited.
    """
    try:
        stamp = int((STATIC_DIR / name).stat().st_mtime)
    except OSError:
        return f"/static/{name}"
    return f"/static/{name}?v={stamp}"


jinja.globals["static_url"] = _static_url
jinja.globals["staging_photometry_import"] = bool(os.environ.get("MUSCAT_STAGING_SOURCE_DB") and os.environ.get("MUSCAT_STAGING_SOURCE_PROSE_DIR"))
jinja.globals["staging_fit_import"] = bool(os.environ.get("MUSCAT_STAGING_SOURCE_DB") and os.environ.get("MUSCAT_STAGING_SOURCE_TIMER_DIR"))
jinja.globals["staging_commit"] = os.environ.get("MUSCAT_STAGING_COMMIT")


def _is_static_site() -> bool:
    """True while rendering pages for the static documentation build.

    Read at render time rather than import time: ``static_site.build`` sets the
    variable after this module is imported. Used to omit live-only features that
    cannot work from a file-served snapshot (chat needs a socket.io server).
    """
    return os.environ.get("MUSCAT_STATIC_SITE") == "1"


jinja.globals["is_static_site"] = _is_static_site


def _datetime_from_timestamp(ts: int) -> str:
    dt = datetime.datetime.fromtimestamp(ts)
    now = datetime.datetime.now()
    if dt.year == now.year:
        return dt.strftime("%b %d %H:%M")
    return dt.strftime("%b %d %Y")


jinja.filters["datetime_from_timestamp"] = _datetime_from_timestamp


def _wiki_url(inst: str, target: str) -> str | None:
    if inst != "muscat2" or not target:
        return None
    m = re.match(r"^TOI-?(\d+)(\.\d+)?$", target, re.IGNORECASE)
    if m:
        num, suf = m.groups()
        return f"https://research.iac.es/proyecto/muscat/stars/view/TOI{int(num):05d}{suf or ''}"
    return f"https://research.iac.es/proyecto/muscat/stars/view/{target}"


def _db_path() -> str:
    return str(pathlib.Path(os.environ.get("MUSCAT_DB_PATH", "muscat.db")).resolve())


async def _async_get(url: str, *, headers: dict | None = None, timeout: float | None = None) -> httpx.Response:
    """GET via the shared async httpx client, raising on non-2xx status
    (mirrors urllib.request.urlopen's implicit HTTPError-on-bad-status).

    Backs routes whose entire job is a single external archive call, so they
    can be ``async def`` and free FastAPI's threadpool while awaiting; tests
    monkeypatch this name directly."""
    response = await http_client.get_async_client().get(
        url,
        headers=headers,
        timeout=timeout if timeout is not None else http_client.DEFAULT_TIMEOUT_S,
    )
    response.raise_for_status()
    return response


_CURRENT_USER: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_user",
    default=None,
)


def _viewer_denied() -> frozenset[str]:
    """Restricted proposals the current request's viewer may not see (issue
    #144); empty for admins and whenever nothing is restricted."""
    # Target grants match by stored target key (issue #228), never through the
    # name overrides: a rename on the target page does not change access.
    return denied_proposal_ids_for(_db_path(), _CURRENT_USER.get())


def _night_visibility(denied: frozenset[str] | None = None) -> NightVisibility:
    """Per-request night/target visibility for photometry, transit-fit and job
    resources (issue #144 PR5); see :class:`muscat_db.access.NightVisibility`."""
    db = _db_path()
    denied = _viewer_denied() if denied is None else denied
    overrides = _get_norm_name_overrides(db) if denied else {}
    return NightVisibility(db, denied, lambda name: _normalize_target_name(name, overrides))


def _night_hidden(inst: str, date: str, target: str) -> bool:
    return _night_visibility().hidden(inst, date, target)


def _require_visible_night(inst: str, date: str, target: str) -> None:
    """404 an action on a night's target the viewer may not see, as PR4 does
    for note writes on a hidden object."""
    if _night_hidden(inst, date, target):
        raise HTTPException(404, f"target {target!r} not found")


def _require_no_denied_night(inst: str, date: str) -> None:
    """404 a whole-night action (LCO archive scan or ingest) when any object on
    the night is under a proposal the viewer may not see: the action touches
    every object on the night, and its raw-file counts would reveal the night's
    existence and size. Same 404 as a night that was never observed."""
    if _night_visibility().night_has_denied(inst, date):
        raise HTTPException(404, f"night {inst} {date} not found")


def _product_visibility(denied: frozenset[str] | None = None) -> ProductVisibility:
    """Per-request product visibility (issue #144, #208): who may see a run is
    computed from its ``_product.json``; see :mod:`muscat_db.product_visibility`."""
    denied = _viewer_denied() if denied is None else denied
    return ProductVisibility(_CURRENT_USER.get(), denied, _night_visibility(denied))


def _run_hidden(level: str, inst: str, date: str, target: str, run_id: str = "") -> bool:
    return _product_visibility().hidden(level, inst, date, target, run_id)


def _require_visible_run(level: str, inst: str, date: str, target: str, run_id: str = "") -> None:
    """404 an action on a run the viewer may not see, as for a missing run."""
    if _run_hidden(level, inst, date, target, run_id):
        raise HTTPException(404, f"target {target!r} not found")


def _photometry_run_of_csv(csv: pathlib.Path) -> str:
    """Run id of a light-curve CSV: its directory under ``_runs``, else the
    legacy night directory (``""``)."""
    return csv.parent.name if phot._RUNS_DIR_NAME in csv.parts else ""


def _launch_response(result: dict) -> JSONResponse:
    """A launch result as JSON: 429 when a per-user job cap refused it (issue
    #265), 400 for any other refusal."""
    if result.get("ok"):
        return JSONResponse(result)
    return JSONResponse(result, status_code=429 if result.get("limit_exceeded") else 400)


def _fit_curve_hidden(products, inst, date, target, curve):
    if curve in fit.imported_fit_curves(inst, date, target, curve.parent.name):
        return products.hidden("transit_fit", inst, date, target, curve.parent.name)
    return products.hidden("photometry", inst, date, target, _photometry_run_of_csv(curve))


def _restrict_csv_selection(inst: str, date: str, target: str, selected: list | None) -> list | None:
    """The light curves a transit fit may read: *selected* (all when None)
    minus those from photometry runs the viewer may not see. Without this a
    viewer could author a fit whose inputs include a hidden run, and the
    author rule would then show them the result (#144)."""
    denied = _viewer_denied()
    if not denied:
        return selected
    products = _product_visibility(denied)
    chosen = None if selected is None else {str(p) for p in selected}
    return [
        str(c) for c in fit.fit_curve_candidates(inst, date, target, selected)
        if (chosen is None or str(c) in chosen)
        and not _fit_curve_hidden(products, inst, date, target, c)
    ]


def _ttv_run_hidden(target: str, run_name: str = "", products: ProductVisibility | None = None) -> bool:
    """Whether the viewer may not see one TTV run, from its record (a TTV fit
    has no instrument or night of its own)."""
    products = _product_visibility() if products is None else products
    return products.hidden("ttv_fit", "", "", target.strip(), (run_name or "").strip())


def _require_visible_ttv_run(target: str, run_name: str = "") -> None:
    if _ttv_run_hidden(target, run_name):
        raise HTTPException(404, f"target {target!r} not found")


def _viewer_may_modify_run(level: str, inst: str, date: str, target: str, run_id: str = "") -> bool:
    """Whether the viewer may delete or cancel this run (issue #272); see
    :mod:`muscat_db.run_ownership`. Seeing the run is checked separately."""
    user = _CURRENT_USER.get()
    owner = run_ownership.run_owner(level, inst, date, target, run_id)
    return run_ownership.may_modify_run(_db_path(), user, _jobs_user_is_admin(user), owner)


def _require_may_modify_run(
    level: str, inst: str, date: str, target: str, run_id: str = "",
    *, action: str = "change", offer_new_run: bool = False,
) -> str:
    """403 a delete or cancel of a run the viewer neither owns nor shares a
    group with the owner of. Call after the run is known to be visible. The
    message says who the viewer was taken to be and whose run it is; see
    :func:`muscat_db.run_ownership.refusal_message`. Returns the run's owner
    (``""`` if unowned), read before the change so a delete can still name it."""
    user = _CURRENT_USER.get()
    owner = run_ownership.run_owner(level, inst, date, target, run_id)
    if not run_ownership.may_modify_run(_db_path(), user, _jobs_user_is_admin(user), owner):
        raise HTTPException(403, run_ownership.refusal_message(
            user, run_ownership.viewer_groups(_db_path(), user), owner, action, offer_new_run,
        ))
    return owner


def _record_run_change(
    action: str, level: str, inst: str, date: str, target: str, run_id: str, owner: str,
) -> None:
    """Audit a change to a run and tell its owner when someone else made it
    (issue #307). Call once the change has happened."""
    actor = _CURRENT_USER.get()
    run_events.record(
        _db_path(), action=action, level=level, inst=inst, date=date, target=target,
        run_id=run_id, actor=actor, owner=owner,
    )
    chat.notify_run_changed(
        owner=owner, actor=actor, action=action, level=level,
        target=target, inst=inst, date=date, run_id=run_id,
    )


def _run_id_taken(level: str, inst: str, date: str, target: str, run_id: str = "") -> bool:
    """Whether a launch under this run id would replace an existing run: the run
    directory exists, or a record or job row names an owner. A legacy
    photometry run (no run id) shares the night's directory, so only an owner
    makes it taken."""
    if run_ownership.run_owner(level, inst, date, target, run_id):
        return True
    if level == "photometry" and not run_id:
        return False
    try:
        return default_run_dir(level, inst, date, target, run_id).is_dir()
    except ValueError:
        return False


def _run_record(level: str, inst: str, date: str, target: str, run_id: str) -> dict:
    try:
        record = product_record.read_record(default_run_dir(level, inst, date, target, run_id))
    except ValueError:
        record = None
    return record or {}


def _require_may_replace_run(
    level: str, inst: str, date: str, target: str, run_id: str = "", confirm: str = "",
) -> str | None:
    """Refuse a launch over an existing run unless it may and was meant to replace it.

    A run id nobody has used yet stays open to everyone who can see the night,
    so starting a new run needs no ownership: returns None. A taken run id
    whose run the viewer may not see answers 409 with only a free name to use
    instead, and is never overwritten, whatever *confirm* says. Over a visible
    run the viewer must be allowed to change it (403 otherwise, issue #272)
    and must have confirmed the overwrite of this run, owner and record
    version (409 with :class:`~muscat_db.run_overwrite.RunConflict` otherwise,
    issue #317). Returns the owner of the run being replaced (``""`` if unowned).
    """
    if not _run_id_taken(level, inst, date, target, run_id):
        return None
    viewer = _CURRENT_USER.get()

    def suggest(owner: str | None) -> str | None:
        return run_overwrite.suggest_run_name(
            level, run_id, viewer, owner,
            lambda candidate: _run_id_taken(level, inst, date, target, candidate),
        )

    if _product_visibility().job_hidden(level, inst, date, target, run_id):
        raise run_overwrite.RunConflict(run_overwrite.hidden_conflict_payload(
            level=level, run_id=run_id, suggested=suggest(None),
        ))
    owner = _require_may_modify_run(level, inst, date, target, run_id, action="overwrite", offer_new_run=True)
    record = _run_record(level, inst, date, target, run_id)
    version = run_overwrite.record_version(record)
    if confirm == run_overwrite.confirm_token(run_id, owner, version):
        return owner
    raise run_overwrite.RunConflict(run_overwrite.conflict_payload(
        level=level, run_id=run_id, viewer=viewer, owner=owner,
        created_at=str(record.get("created_at") or ""), suggested=suggest(owner), version=version,
    ))


class _ReplaceGuard:
    """Callback for ``start_run`` / ``start_fit`` / ``start_ttv_fit``: they call it
    with the run id they derived, so the check covers the directory they will
    clear and not a second derivation of it here. *confirm* is the request's
    ``confirm_overwrite``. Call :meth:`after` with the launch result to audit
    an overwrite that went ahead or was queued."""

    def __init__(self, level: str, inst: str, date: str, target: str, confirm: str = ""):
        self.level, self.inst, self.date, self.target = level, inst, date, target
        self.confirm = (confirm or "").strip()
        self.replaced: tuple[str, str] | None = None

    def __call__(self, run_id: str) -> None:
        owner = _require_may_replace_run(self.level, self.inst, self.date, self.target, run_id, self.confirm)
        self.replaced = None if owner is None else (run_id, owner)

    def after(self, result: dict) -> dict:
        """Audit the overwrite when *result* says the launch went ahead; a
        relaunch of a live run is ignored by the launcher, so it changed
        nothing. A queued launch has replaced nothing yet and may still be
        cancelled, so it is recorded as ``overwrite_queued``. Returns *result*."""
        if self.replaced and result.get("ok") and not result.get("already_running"):
            run_id, owner = self.replaced
            action = "overwrite_queued" if result.get("queued") else "overwrite"
            _record_run_change(action, self.level, self.inst, self.date, self.target, run_id, owner)
        return result


def _confirm_of(payload: dict) -> str:
    return str(payload.get("confirm_overwrite") or "")


# What a job-status poll returns for a run that does not exist; a hidden run
# answers the same.
_NO_JOB_STATUS = {"state": "none", "log": "", "returncode": None, "elapsed": 0}


def _job_hidden(job: dict, products: ProductVisibility) -> bool:
    """Whether a Jobs-page row belongs to data the viewer may not see.

    An LCO archive download lists every instrument, night and object it
    fetched (comma-joined); it is hidden if any of those combinations is.
    Nights not yet ingested have no summaries and so hide nothing.
    """
    job_type = job.get("type", "photometry")
    target = str(job.get("target") or "")
    run_id = str(job.get("run_id") or "")
    if job_type == "ttv_fit":
        return products.job_hidden("ttv_fit", "", "", target, run_id)
    inst = str(job.get("inst") or job.get("instrument") or "")
    date = str(job.get("date") or job.get("obsdate") or "")
    if job_type in ("photometry", "transit_fit"):
        return products.job_hidden(job_type, inst, date, target, run_id)
    insts = [i.strip() for i in inst.split(",") if i.strip() in INSTRUMENTS]
    dates = [d.strip() for d in date.split(",") if phot.valid_date(d.strip())]
    objects = [o.strip() for o in target.split(",") if o.strip()]
    return any(
        products.nights.hidden(i, d, o) for i in insts for d in dates for o in objects
    )


def _visible_jobs(jobs: list[dict]) -> list[dict]:
    denied = _viewer_denied()
    if not denied:
        return jobs
    nights = _night_visibility(denied)
    products = ProductVisibility(_CURRENT_USER.get(), denied, nights)
    return [j for j in jobs if not _job_hidden(j, products)]


def _visible_obsdates(db: str, inst: str, denied: frozenset[str]) -> list[str]:
    """Date picker for the photometry and transit-fit pages: obslog nights
    plus nights with products on disk, minus nights the viewer may not see."""
    date_set = {d["obsdate"] for d in _get_dates(db, inst, denied=denied)}
    # A scoped viewer fails closed: a product night with no summaries cannot be
    # tied to an allowlisted proposal, so only obslog nights are offered.
    if not isinstance(denied, ScopedDenied):
        date_set.update(phot.output_dates(inst))
    date_set -= _hidden_obsdates(db, inst, denied)
    return sorted(date_set, reverse=True)


def _visible_targets(db: str, denied: frozenset[str]) -> list[dict]:
    """``_get_targets`` narrowed to what a viewer denied *denied* may see.

    Goes through the module-level ``_get_targets`` name so the static site's
    scrub wrapper still applies underneath.
    """
    return _visible_target_rows(db, _get_targets(db), denied)


def _denied_cache_suffix(denied: frozenset[str]) -> str:
    """Rendered-HTML caches are shared across viewers, so any page built from
    a filtered view keys on the denied set too."""
    # repr() of the sorted tuple, not a join: no proposal id can make two
    # different sets collide.
    if not denied:
        return ""
    # A scoped viewer's target grants change what they see without changing the
    # denied proposals, so they key the cache too.
    rules = [r.sql() for r in getattr(denied, "rules", ())]
    return "|" + repr(tuple(sorted(denied))) + (repr(rules) if rules else "")


def _render(name: str, **kwargs) -> str:
    tpl = jinja.get_template(name)
    kwargs.setdefault("current_user", _CURRENT_USER.get())
    return HTMLResponse(tpl.render(**kwargs))


def _float_or_none(val):
    """Parse a catalog CSV cell to float, treating blanks/junk as missing."""
    if not val or val.strip() == "":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _script_json(obj) -> str:
    """Serialize ``obj`` for safe embedding inside an inline ``<script>`` block.

    ``json.dumps`` does not escape ``<``, ``>`` or ``&``, so a value containing
    ``</script>`` (or ``<!--``) would break out of the script element and allow
    HTML/JS injection (XSS) when the result is emitted via ``{{ ... | safe }}``.
    Escape those, plus the U+2028/U+2029 JS line separators, to their ``\\uXXXX``
    forms — which parse back to the identical characters. This mirrors Jinja's
    ``|tojson`` filter (used by every other template); the TOI/NExSci pages
    pre-serialize server-side, so they need the same protection applied here.
    """
    text = json.dumps(obj, separators=(",", ":"), allow_nan=False)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


# Rendering the ~2.85 MB targets page costs ~1.3s. Cache the rendered HTML
# keyed on the DB mtime so repeat loads are instant until the data changes.
# Each entry is a multi-MB HTML blob, so the cache is bounded (LRU) to keep
# memory flat over a long-lived server; sizes are env-overridable for tuning.
_INDEX_CACHE_MAX = int(os.environ.get("MUSCAT_INDEX_CACHE_MAX", "64"))
_index_cache = LRUCache(maxsize=_INDEX_CACHE_MAX)


@app.get("/", response_class=HTMLResponse)
def home_page():
    # sbig is archival-only (no longer schedulable), so it is excluded from the
    # summary table of currently operating instruments; it stays in
    # INSTRUMENT_PARAMS itself for exposure-calculator/photometry use.
    instruments = {k: v for k, v in exp_calc.INSTRUMENT_PARAMS.items() if k != "sbig"}
    return _render("home.html", instruments=instruments)


@app.get("/targets", response_class=HTMLResponse)
def index():
    db = _db_path()
    tpl_path = TEMPLATE_DIR / "index.html"
    tpl_mtime = str(tpl_path.stat().st_mtime_ns) if tpl_path.is_file() else ""
    key = (tpl_mtime, _db_mtime(db))
    denied = _viewer_denied()
    cache_key = "index" + _denied_cache_suffix(denied)
    cached = _index_cache.get(cache_key)
    if cached is not None and cached[0] == key:
        return HTMLResponse(cached[1])

    targets = _visible_targets(db, denied)

    # Apply user overrides on top of computed is_identified and norm_name
    overrides = _get_identified_overrides(db)
    norm_overrides = _get_norm_name_overrides(db)
    for t in targets:
        if t["object"] in overrides:
            t["is_identified"] = overrides[t["object"]]
        t["norm_name"] = _normalize_target_name(t["object"], norm_overrides)

    # Sum each raw OBJECT's dataset-date count across every other raw name
    # that normalizes to the same target, so the Ndataset column can show
    # "this row's count (total across the normalized target)".
    norm_date_totals: dict[str, int] = {}
    for t in targets:
        norm_date_totals[t["norm_name"]] = norm_date_totals.get(t["norm_name"], 0) + t["n_dates"]
    for t in targets:
        t["norm_n_dates"] = norm_date_totals[t["norm_name"]]

    tags_by_norm = get_tags_for_targets(db, [t["norm_name"] for t in targets])
    for t in targets:
        t["tags"] = tags_by_norm.get(t["norm_name"], [])

    # Per-date frame counts and filters for the Dates column's inline "(N)"
    # frame count and the #Frames filter (mirrors the Project Detail page).
    frames_by_object_date, filters_by_object_date, cameras_by_night = _target_night_summaries(
        db, denied=denied
    )
    for t in targets:
        t["date_cameras"] = {
            d: cameras_by_night.get((t["object"], d), {t["date_to_inst"].get(d, ""): []})
            for d in t["dates"]
        }
        t["date_frames"] = {d: frames_by_object_date.get((t["object"], d), 0) for d in t["dates"]}
        t["date_filter_chips"] = {
            d: _normalize_filters(filters_by_object_date.get((t["object"], d), []))
            for d in t["dates"]
        }

    last_updated = get_last_build_date(db)

    html = jinja.get_template("index.html").render(
        targets=targets,
        last_updated=last_updated,
    )
    _index_cache[cache_key] = (key, html)
    return HTMLResponse(html)


def _night_photometry_status(
    inst: str, date: str, target: str, telescopes: Sequence[str], visibility: ProductVisibility,
) -> str:
    """Photometry status for one dataset: per observed telescope when the
    obslog names physical LCO units, otherwise across all of its runs."""
    if telescopes:
        return phot.telescope_photometry_status(
            inst, date, target, telescopes, lambda rid: visibility.hidden("photometry", inst, date, target, rid),
        )
    return phot.get_photometry_status(inst, date, target)


def _get_datasets_for_normalized_target(
    db: str, normalized_name: str, denied: frozenset[str] = frozenset()
) -> tuple[list[dict], str]:
    """Get all datasets for targets that match a normalized name.

    ``denied`` (issue #144) drops every summary under a proposal the viewer
    may not see; a target with nothing left comes back exactly like a name
    that was never observed.

    Returns (datasets_list, last_updated_date).
    """
    targets = _visible_targets(db, denied)
    norm_overrides = _get_norm_name_overrides(db)

    matching_objects = [
        t["object"] for t in targets
        if _normalize_target_name(t["object"], norm_overrides) == normalized_name
    ]
    if not matching_objects:
        return [], get_last_build_date(db)

    # Query per-(inst, date, object) stats from the obslog (summaries table)
    # and per-dataset notes from target_notes.
    placeholders = ",".join("?" for _ in matching_objects)
    stats_by_night: dict[tuple[str, str], dict[str, dict]] = {}
    dataset_notes: dict[tuple, str] = {}
    object_notes: dict[str, str] = {}
    visible_clause, visible_params = _sql_not_denied(denied)
    with get_conn(db) as conn:
        cur = conn.execute(
            f"""SELECT instrument, obsdate, object,
                       SUM(nframes)              AS n_frames,
                       GROUP_CONCAT(DISTINCT filter) AS filters,
                       MIN(NULLIF(airmass_min, 0))   AS airmass_min,
                       MAX(NULLIF(airmass_max, 0))   AS airmass_max,
                       MAX(NULLIF(proposal_id, ''))  AS proposal_id,
                       GROUP_CONCAT(DISTINCT telescope) AS telescopes
                FROM summaries
                WHERE object IN ({placeholders}) AND {visible_clause}
                GROUP BY instrument, obsdate, object ORDER BY instrument""",
            [*matching_objects, *visible_params],
        )
        for row in cur.fetchall():
            raw_filters = sorted(f for f in (row[4] or "").split(",") if f)
            stats_by_night.setdefault((row[2], row[1]), {})[row[0]] = {
                "telescopes": _summary_telescopes(row[0], row[8]),
                "n_frames": row[3] or 0,
                "filters": raw_filters,
                "filter_chips": _normalize_filters(raw_filters),
                "airmass_min": row[5],
                "airmass_max": row[6],
                "proposal_id": row[7] or "",
            }
        # Fetch notes: per-dataset (obsdate+instrument set) and per-object (both empty)
        cur = conn.execute(
            f"""SELECT object, obsdate, instrument, note FROM target_notes
                WHERE object IN ({placeholders})""",
            matching_objects,
        )
        for obj, od, inst, note in cur.fetchall():
            if od and inst:
                dataset_notes[(obj, od, inst)] = note
            elif not note:
                pass
            else:
                object_notes[obj] = note

    visibility = _product_visibility(denied)
    datasets = []
    for target in targets:
        if _normalize_target_name(target["object"], norm_overrides) != normalized_name:
            continue

        obj_name = target["object"]
        date_to_inst = target["date_to_inst"]

        for date in target["dates"]:
            instruments = stats_by_night.get((obj_name, date), {})
            if not instruments and date_to_inst.get(date):
                instruments = {date_to_inst[date]: {}}
            for inst, stats in instruments.items():
                telescopes = stats.get("telescopes", [])
                phot_status = _night_photometry_status(inst, date, obj_name, telescopes, visibility)

                fit_status = "full" if fit.has_fit_outputs(inst, date, obj_name) else "none"

                note = dataset_notes.get((obj_name, date, inst),
                                         object_notes.get(obj_name, ""))
                dataset = {
                    "object": obj_name,
                    "date": date,
                    "instrument": inst,
                    "telescopes": telescopes,
                    "filters": stats.get("filters", target["filters"]),
                    "filter_chips": stats.get("filter_chips", target["filter_chips"]),
                    "airmass_min": stats.get("airmass_min", target["airmass_min"]),
                    "airmass_max": stats.get("airmass_max", target["airmass_max"]),
                    "n_frames": stats.get("n_frames", target["n_frames"]),
                    "ra": target["ra"],
                    "dec": target["declination"],
                    "phot": phot_status,
                    "fit": fit_status,
                    "note": note,
                    "proposal_id": stats.get("proposal_id", ""),
                }
                datasets.append(dataset)

    datasets.sort(key=lambda d: d["date"], reverse=True)
    last_updated = get_last_build_date(db)
    return datasets, last_updated


def _summary_telescopes(inst: str, values: str | None) -> list[str]:
    """Physical LCO identifiers stored in the visible summaries for a dataset."""
    if inst not in phot.MULTISITE_INSTRUMENTS:
        return []
    prefix = _lco_telescope_filename_re(inst)
    return sorted(t for t in (values or "").split(",") if prefix.fullmatch(t + "-"))


NightKey = tuple[str, str]  # (object, obsdate)


def _target_night_summaries(
    db: str, objects: list[str] | None = None, denied: frozenset[str] = frozenset()
) -> tuple[dict[NightKey, int], dict[NightKey, list[str]], dict[NightKey, dict[str, list[str]]]]:
    """Batched per-(object, obsdate) frame totals, filter lists and cameras.

    Returns ``(frames, filters, cameras)``. Frames and filters are summed over
    every instrument that observed the night; ``cameras`` maps each instrument
    to its physical LCO telescope ids (empty for single-site instruments). They
    feed the Dates column and the #Frames filter (which recomputes
    Ndataset/Filters from whatever dates currently pass) on both the homepage
    and the Project Detail page.

    Pass `objects` to scope the query to a specific set (e.g. one project's
    members); omit it to fetch every (object, obsdate) in one query -- cheaper
    than a large IN-list when nearly every object is wanted anyway, as on the
    homepage.
    """
    frames: dict[NightKey, int] = {}
    filters: dict[NightKey, set[str]] = {}
    cameras: dict[NightKey, dict[str, list[str]]] = {}
    if objects is not None and not objects:
        return frames, filters, cameras
    visible_clause, params = _sql_not_denied(denied)
    query = (
        "SELECT object, obsdate, instrument, SUM(nframes), GROUP_CONCAT(DISTINCT filter), "
        "GROUP_CONCAT(DISTINCT telescope) "
        f"FROM summaries WHERE {visible_clause}"
    )
    if objects is not None:
        placeholders = ",".join("?" for _ in objects)
        query += f" AND object IN ({placeholders})"
        params = [*params, *objects]
    query += " GROUP BY object, obsdate, instrument ORDER BY object, obsdate, instrument"
    with get_conn(db) as conn:
        for obj, date, inst, count, bands, telescopes in conn.execute(query, params):
            key = (obj, date)
            frames[key] = frames.get(key, 0) + (count or 0)
            filters.setdefault(key, set()).update(f for f in (bands or "").split(",") if f)
            cameras.setdefault(key, {})[inst] = _summary_telescopes(inst, telescopes)
    return frames, {key: sorted(values) for key, values in filters.items()}, cameras


def _project_target_rows(
    db: str, tag: str, denied: frozenset[str] = frozenset()
) -> list[dict]:
    """One aggregated row per norm_name attached to `tag`, for the Project
    Detail table. Deliberately does not call _get_datasets_for_normalized_target
    per target (N+1 queries, and that helper returns one row per
    (instrument, obsdate), not one row per target). Instead reuses the
    already-loaded per-raw-object rows from _get_targets (which already carry
    n_dates/n_frames/dates/filters aggregated at raw-object level) and unions/
    sums them across every raw-object spelling that shares a norm_name.
    """
    wanted = set(_get_targets_for_tag(db, tag))
    if not wanted:
        return []

    norm_overrides = _get_norm_name_overrides(db)
    groups: dict[str, list[dict]] = {}
    for t in _visible_targets(db, denied):
        norm = _normalize_target_name(t["object"], norm_overrides)
        if norm in wanted:
            groups.setdefault(norm, []).append(t)

    # Per-date frame counts and filters (for the Dates column's Nframe filter,
    # which also has to recompute Ndataset/Filters/#Frames from whatever dates
    # currently pass) aren't on the per-raw-object dicts above -- those only
    # carry object-wide totals -- so fetch them in one batched query across
    # every backing object, mirroring get_tags_for_targets' one-query/
    # fan-out-in-Python template.
    all_objects = sorted({m["object"] for members in groups.values() for m in members})
    frames_by_object_date, filters_by_object_date, _ = _target_night_summaries(
        db, all_objects, denied=denied
    )

    rows = []
    for norm, members in groups.items():
        dates = sorted(set().union(*(m["dates"] for m in members)))
        date_to_inst: dict[str, str] = {}
        for m in sorted(members, key=lambda x: x["object"]):
            date_to_inst.update(m["date_to_inst"])
        filters = sorted(set().union(*(m["filters"] for m in members)))
        date_frames: dict[str, int] = {}
        date_filters: dict[str, list[str]] = {}
        for m in members:
            for d in m["dates"]:
                date_frames[d] = date_frames.get(d, 0) + frames_by_object_date.get((m["object"], d), 0)
                seen = date_filters.setdefault(d, [])
                for f in filters_by_object_date.get((m["object"], d), []):
                    if f not in seen:
                        seen.append(f)

        # Phot done / Fit done: count of this norm_name's (object, date)
        # datasets with full photometry / a transit fit, across every
        # raw-object spelling -- i.e. the total number of "Y" the /target page
        # would show in its Phot/Fit columns for this target. Per-(object,
        # date) rather than per unique date, since two raw-object spellings
        # sharing a calendar date can carry independent run outputs.
        phot_done = 0
        fit_done = 0
        for m in members:
            obj_name = m["object"]
            for d in m["dates"]:
                inst = m["date_to_inst"].get(d)
                if not inst:
                    continue
                if phot.get_photometry_status(inst, d, obj_name) == "full":
                    phot_done += 1
                if fit.has_fit_outputs(inst, d, obj_name):
                    fit_done += 1

        rows.append({
            "norm_name": norm,
            "objects": sorted(m["object"] for m in members),
            "dates": dates,
            "date_to_inst": date_to_inst,
            "date_frames": date_frames,
            "date_filter_chips": {d: _normalize_filters(sorted(fs)) for d, fs in date_filters.items()},
            "n_dates": len(dates),
            "filters": filters,
            "filter_chips": _normalize_filters(filters),
            "n_frames": sum(m["n_frames"] for m in members),
            "instruments": sorted(set().union(*(m["instruments"] for m in members))),
            "phot_done": phot_done,
            "fit_done": fit_done,
            "ttv_done": bool(ttv.list_ttv_runs(norm)),
        })
    planned = set(_get_targets_for_tag(db, tag, planned_only=True))
    for norm in planned - groups.keys():
        rows.append({
            "norm_name": norm, "placeholder": True, "dates": [], "n_dates": 0,
            "filter_chips": [], "n_frames": 0, "phot_done": 0, "fit_done": 0,
            "ttv_done": False,
        })
    rows.sort(key=lambda r: r["norm_name"].casefold())
    return rows


# Project descriptions are stored as raw Markdown source and rendered to HTML
# at request time. markdown.markdown() passes through any raw HTML in the
# input unchanged, so the output is sanitized with nh3 (an allowlist-based
# HTML cleaner) rather than trusted: this is what stops a description of
# "<script>...</script>" or a "[link](javascript:...)" from doing anything
# other than rendering as inert text/a blocked link.
_MARKDOWN_ALLOWED_TAGS = {
    "p", "br", "strong", "em", "a", "ul", "ol", "li",
    "code", "pre", "blockquote", "h1", "h2", "h3", "h4", "hr",
}
_MARKDOWN_ALLOWED_ATTRS = {"a": {"href", "title"}}


def _render_markdown(text: str) -> str:
    html = markdown.markdown(text or "", extensions=["nl2br", "sane_lists"])
    return nh3.clean(
        html,
        tags=_MARKDOWN_ALLOWED_TAGS,
        clean_content_tags={"script", "style"},
        attributes=_MARKDOWN_ALLOWED_ATTRS,
        url_schemes={"http", "https", "mailto"},
    )


def _project_visibility(db: str, denied: frozenset[str]) -> tuple[set[str], set[str]]:
    """Hidden target names and projects with only restricted observed members."""
    if not denied:
        return set(), set()
    visible = _all_norm_names(db, denied)
    hidden = _all_norm_names(db) - visible
    restricted_projects = set()
    visible_projects = set()
    for tag, norm, planned in project_memberships(db):
        if norm in visible:
            visible_projects.add(tag)
        elif not planned and norm in hidden:
            # A planning-only name must look the same as an unobserved name.
            restricted_projects.add(tag)
    return hidden, restricted_projects - visible_projects


# SQLite NOCASE and lower() fold only ASCII letters for project identities.
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _project_hidden(db: str, tag: str) -> bool:
    return tag.strip().translate(_ASCII_LOWER) in _project_visibility(db, _viewer_denied())[1]


def _visible_project_cards(db: str, denied: frozenset[str]) -> list[dict]:
    """``list_project_tags`` narrowed to what a viewer denied *denied* may see.

    A project's target_count counts only targets the viewer may see, and a
    project whose attached targets are all hidden from the viewer is not listed
    (its name and size would otherwise leak). A project with no attached targets
    is listed as before. A target with no observations at all is not hidden,
    the same rule :func:`muscat_db.access.object_hidden` applies.
    """
    projects = _list_project_tags(db)
    if not denied:
        return projects
    hidden, hidden_projects = _project_visibility(db, denied)
    cards = []
    for project in projects:
        if project["tag"].translate(_ASCII_LOWER) in hidden_projects:
            continue
        attached = set(_get_targets_for_tag(db, project["tag"]))
        if not attached:
            cards.append(project)
            continue
        planned = set(_get_targets_for_tag(db, project["tag"], planned_only=True))
        count = len((attached - hidden) | planned)
        if count:
            cards.append({**project, "target_count": count})
    return cards


@app.get("/projects", response_class=HTMLResponse)
def projects_page():
    db = _db_path()
    return _render("projects.html", projects=_visible_project_cards(db, _viewer_denied()))


@app.get("/tags", response_class=RedirectResponse)
def tags_alias_redirect():
    return RedirectResponse(url="/projects", status_code=301)


@app.get("/tag", response_class=HTMLResponse)
def tag_page(name: str = ""):
    tag = name.strip()
    if not tag:
        return RedirectResponse("/projects", status_code=303)
    db = _db_path()
    description = None if _project_hidden(db, tag) else _get_tag_description(db, tag)
    exists = description is not None
    rows = _project_target_rows(db, tag, _viewer_denied()) if exists else []
    description = description or ""
    return _render(
        "tag.html",
        tag=tag,
        description=description,
        description_html=_render_markdown(description),
        targets=rows,
        exists=exists,
    )


@app.get("/target", response_class=HTMLResponse)
def target_page(name: str = ""):
    db = _db_path()
    tpl_path = TEMPLATE_DIR / "target.html"
    tpl_mtime = str(tpl_path.stat().st_mtime_ns) if tpl_path.is_file() else ""

    if not name:
        return RedirectResponse("/targets", status_code=303)
    else:
        # Single target view - normalize the input name
        norm_name = _normalize_target_name(name)
        denied = _viewer_denied()
        key = (tpl_mtime, _db_mtime(db), _catalog_source_cache_key(), _HARPS_MATCH_ARCSEC, _LAMOST_MATCH_ARCSEC, norm_name)
        cache_key = f"target:{norm_name}" + _denied_cache_suffix(denied)
        cached = _index_cache.get(cache_key)
        if cached is not None and cached[0] == key:
            # Workers can finish writing a lightcurve without changing the obslog.
            visibility = _product_visibility(denied)
            if all(_night_photometry_status(*night, visibility) == status for night, status in cached[2].items()):
                return HTMLResponse(cached[1])

        datasets, last_updated = _get_datasets_for_normalized_target(db, norm_name, denied)
        target_tic_id = _target_tic_id(norm_name, datasets)

        has_jwst_data = False
        has_spectra_data = False
        try:
            target_aliases = _resolve_all_aliases(norm_name, datasets)
            jwst_aliases = _load_jwst_targets_aliases()
            has_jwst_data = bool(target_aliases & jwst_aliases)
            spectra_aliases = _load_spectra_targets_aliases()
            has_spectra_data = bool(target_aliases & spectra_aliases)
        except Exception as e:
            logger.warning("failed to check membership for %s: %s", norm_name, e)

        html = jinja.get_template("target.html").render(
            requested_name=name,
            target_name=norm_name,
            datasets=datasets,
            last_updated=last_updated,
            harps_match_arcsec=_HARPS_MATCH_ARCSEC,
            lamost_match_arcsec=_LAMOST_MATCH_ARCSEC,
            precision_min_hours=target_precision.MIN_BINS * target_precision.DEFAULT_BIN_S / 3600,
            target_tic_id=target_tic_id,
            exofop_target_id=target_tic_id or norm_name,
            has_jwst_data=has_jwst_data,
            has_spectra_data=has_spectra_data,
        )

        phot_statuses = {
            (d["instrument"], d["date"], d["object"], tuple(d.get("telescopes", ()))): d["phot"]
            for d in datasets
        }
        _index_cache[cache_key] = (key, html, phot_statuses)
        return HTMLResponse(html)


@target_router.get("/harps-rv", response_class=JSONResponse)
def api_target_harps_rv(name: str = ""):
    norm_name = _normalize_target_name(name)
    if not norm_name:
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)
    datasets, _last_updated = _get_datasets_for_normalized_target(
        _db_path(), norm_name, _viewer_denied()
    )
    harps_rv = _harps_data_for_target(norm_name, datasets)
    return JSONResponse({
        "ok": True,
        "target": norm_name,
        "match_arcsec": _HARPS_MATCH_ARCSEC,
        "has_data": bool(harps_rv.get("total_rows")),
        "harps_rv": harps_rv,
    })


def _dominant_band_settings(
    db: str, datasets: list[dict], denied: frozenset[str]
) -> dict[tuple[str, str, str], dict[tuple[str, str], dict]]:
    """``(inst, date, object) -> (telescope, band label) -> read mode -> {exptime, read_mode, defocus_mm}`` from the obslog.

    A night can mix settings (a few focus or test frames next to the science
    sequence), so each band takes the exposure time and read mode with the
    most frames within each mode, and the most frequent defocus in that mode. Defocus is
    None for instruments that log an absolute focus position (see
    :data:`target_precision.DEFOCUS_INSTRUMENTS`).
    """
    keys = {(d["instrument"], d["date"], d["object"]) for d in datasets}
    if not keys:
        return {}
    objects = sorted({k[2] for k in keys})
    placeholders = ",".join("?" for _ in objects)
    visible_clause, visible_params = _sql_not_denied(denied)
    with get_conn(db) as conn:
        rows = conn.execute(
            f"""SELECT instrument, obsdate, object, COALESCE(telescope, ''), filter, exptime, read_mode, SUM(nframes)
                FROM summaries
                WHERE object IN ({placeholders}) AND {visible_clause}
                GROUP BY instrument, obsdate, object, COALESCE(telescope, ''), filter, exptime, read_mode
                ORDER BY SUM(nframes) DESC, read_mode, exptime""",
            [*objects, *visible_params],
        ).fetchall()
        step = target_precision.DEFOCUS_STEP_MM
        # Frame filenames carry the same physical LCO prefix as summaries.telescope.
        scope = """CASE WHEN instrument IN ('sinistro', 'sbig', 'qhy600') AND instr(filename, '-') > 0
                        THEN substr(filename, 1, instr(filename, '-') - 1) ELSE '' END"""
        focus_rows = conn.execute(
            f"""SELECT instrument, obsdate, object, {scope}, filter, LOWER(COALESCE(read_mode, '')), ROUND(ABS(focus) / ?) * ?, COUNT(*)
                FROM frames
                WHERE object IN ({placeholders}) AND focus IS NOT NULL AND {visible_clause}
                GROUP BY instrument, obsdate, object, {scope}, filter, LOWER(COALESCE(read_mode, '')), ROUND(ABS(focus) / ?)""",
            [step, step, *objects, *visible_params, step],
        ).fetchall()
    defocus = {}
    for inst, date, obj, telescope, filt, mode, focus_mm, nframes in focus_rows:
        if (inst, date, obj) not in keys or not filt or inst not in target_precision.DEFOCUS_INSTRUMENTS:
            continue
        key = (inst, date, obj, telescope, target_precision.band_label(filt), mode)
        if key not in defocus or nframes > defocus[key][0]:
            defocus[key] = (nframes, focus_mm)

    settings = {}
    for inst, date, obj, telescope, filt, exptime, read_mode, _count in rows:
        if (inst, date, obj) not in keys or not filt:
            continue
        label = target_precision.band_label(filt)
        mode = (read_mode or "").lower()
        bands = settings.setdefault((inst, date, obj), {})
        modes = bands.setdefault((telescope, label), {})
        if mode not in modes:
            focus = defocus.get((inst, date, obj, telescope, label, mode))
            modes[mode] = {"exptime": exptime, "read_mode": read_mode or "", "defocus_mm": focus[1] if focus else None}
    return settings


@target_router.get("/precision", response_class=JSONResponse)
def api_target_precision(name: str = ""):
    """Achieved photometric precision per dataset and per observing setting."""
    norm_name = _normalize_target_name(name)
    if not norm_name:
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)
    db = _db_path()
    denied = _viewer_denied()
    datasets, _last_updated = _get_datasets_for_normalized_target(db, norm_name, denied)
    reduced = [d for d in datasets if d["phot"] in {"partial", "full"}]
    settings = _dominant_band_settings(db, reduced, denied)
    rows = []
    visibility = _product_visibility(denied)
    for d in reduced:
        key = (d["instrument"], d["date"], d["object"])
        try:
            rows.extend(target_precision.dataset_rows(*key, settings.get(key, {}), visibility))
        except Exception:
            logger.exception("precision rows failed for %s %s %s", *key)
    return JSONResponse({
        "ok": True,
        "target": norm_name,
        "bin_minutes": target_precision.DEFAULT_BIN_S / 60,
        "min_science_points": target_precision.MIN_SCIENCE_POINTS,
        "n_test": sum(1 for r in rows if r["is_test"]),
        "settings": target_precision.summarize(rows),
        "rows": rows,
    })


@target_router.get("/lamost-rv", response_class=JSONResponse)
def api_target_lamost_rv(name: str = ""):
    """Return LAMA_stars.csv (Li+2024) rows matched to the target's coordinates."""
    norm_name = _normalize_target_name(name)
    if not norm_name:
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)
    datasets, _last_updated = _get_datasets_for_normalized_target(
        _db_path(), norm_name, _viewer_denied()
    )
    rv_data = _lamost_rv_data_for_target(norm_name, datasets)
    return JSONResponse({
        "ok": True,
        "target": norm_name,
        "lamost_rv": rv_data,
    })


# ESO Science Archive TAP constants
_ESO_TOKEN_URL = "https://www.eso.org/sso/oidc/token"
_ESO_TAP_URL = "https://archive.eso.org/tap_obs/sync"
_ESO_CONE_RADIUS_DEG = 1.0 / 60.0
# nginx's default proxy_read_timeout is 60 s; past it the browser gets an HTML
# 504 instead of our JSON. Bound the entire lookup, including alias/coordinate
# resolution: HTTPX's per-operation timeouts are not wall-clock deadlines.
_ESO_TOTAL_TIMEOUT_S = 55.0
_ESO_TOKEN_TIMEOUT_S = 8.0
_ESO_NAME_TIMEOUT_S = 20.0
_ESO_CONE_TIMEOUT_S = 12.0


def _eso_cone_box_where(ra_deg: float, dec_deg: float, radius_deg: float) -> str:
    """ADQL WHERE clause for an s_ra/s_dec bounding box enclosing a cone.

    ESO's ObsCore answers s_ra/s_dec range filters from an index in ~1 s, while
    CONTAINS(POINT('ICRS', s_ra, s_dec), CIRCLE(...)) is not index-backed and
    routinely exceeds 120 s. The box over-selects its corners, so callers trim
    rows to the true circle afterwards.
    """
    dec_lo = max(dec_deg - radius_deg, -90.0)
    dec_hi = min(dec_deg + radius_deg, 90.0)
    dec_clause = f"s_dec BETWEEN {dec_lo:.6f} AND {dec_hi:.6f}"
    # RA half-width grows as 1/cos(dec); use the box edge nearest the pole.
    cos_edge = math.cos(math.radians(max(abs(dec_lo), abs(dec_hi))))
    if cos_edge <= 0.0 or radius_deg / cos_edge >= 180.0:
        return dec_clause
    half_width = radius_deg / cos_edge
    ra_lo, ra_hi = ra_deg - half_width, ra_deg + half_width
    if ra_lo < 0.0:
        ra_clause = f"(s_ra >= {ra_lo + 360.0:.6f} OR s_ra <= {ra_hi:.6f})"
    elif ra_hi >= 360.0:
        ra_clause = f"(s_ra >= {ra_lo:.6f} OR s_ra <= {ra_hi - 360.0:.6f})"
    else:
        ra_clause = f"s_ra BETWEEN {ra_lo:.6f} AND {ra_hi:.6f}"
    return f"{ra_clause} AND {dec_clause}"


def _rows_within_radius(rows: list[dict], ra_deg: float, dec_deg: float, radius_deg: float) -> list[dict]:
    """Keep TAP rows whose s_ra/s_dec lie within radius_deg of (ra_deg, dec_deg)."""
    limit_arcsec = radius_deg * 3600.0
    kept = []
    for row in rows:
        try:
            sep = _angular_sep_arcsec(ra_deg, dec_deg, float(row["s_ra"]), float(row["s_dec"]))
        except (KeyError, TypeError, ValueError):
            continue
        if sep <= limit_arcsec:
            kept.append(row)
    return kept

# LAMOST DR11 TAP constants
_LAMOST_TAP_URL = "https://www.lamost.org/dr11/v2.0/voservice/tap"
_LAMOST_ARCHIVE_TABLE = "public.med_combined"


@target_router.get("/eso-archive", response_class=JSONResponse)
async def api_target_eso_archive(name: str = "", request: Request = None):
    """Return ESO archive results or a JSON timeout before nginx's deadline."""
    try:
        async with asyncio.timeout(_ESO_TOTAL_TIMEOUT_S):
            return await _query_eso_archive(name, request)
    except TimeoutError:
        return JSONResponse(
            {"ok": False, "error": "ESO archive lookup timed out; please try again later."},
            status_code=504,
        )


async def _query_eso_archive(name: str, request: Request | None):
    """Query ESO Science Archive TAP for observations of the given target.

    Strategy:
    1. Try name-based ADQL (LIKE match on target_name).
    2. If zero rows: resolve RA/Dec via _resolve_archive_coords() and retry with
       a 1-arcmin cone-search.
    Auth: obtain a short-lived Bearer token from ESO OIDC if credentials are
    configured (user > global env), otherwise query anonymously (public data).
    """
    norm_name = _normalize_target_name(name)
    if not norm_name:
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)

    # Resolve credentials: per-user > global env fallback > anonymous
    user = await asyncio.to_thread(_request_user, request) if request else None
    eso_username: str | None = None
    eso_password: str | None = None
    if user:
        try:
            eso_username, eso_password = await asyncio.to_thread(get_user_eso_credentials, user)
        except UserSettingsError:
            pass
    if not (eso_username and eso_password):
        eso_username = os.environ.get("ESO_USERNAME") or None
        eso_password = os.environ.get("ESO_PASSWORD") or None

    # Obtain a Bearer token if credentials are available
    headers: dict[str, str] = {}
    auth_used = False
    if eso_username and eso_password:
        try:
            tok_resp = await http_client.get_async_client().get(
                _ESO_TOKEN_URL,
                params={
                    "response_type": "id_token token",
                    "grant_type": "password",
                    "client_id": "clientid",
                    "username": eso_username,
                    "password": eso_password,
                },
                timeout=_ESO_TOKEN_TIMEOUT_S,
            )
            if tok_resp.status_code == 200:
                tok_data = tok_resp.json()
                id_token = tok_data.get("id_token", "")
                if id_token:
                    # ESO id_token is base64url-encoded; append == for padding
                    headers["Authorization"] = f"Bearer {id_token}=="
                    auth_used = True
                else:
                    logger.warning("ESO token response missing id_token field: %s", list(tok_data.keys()))
            else:
                logger.warning(
                    "ESO token request returned %s: %s",
                    tok_resp.status_code,
                    tok_resp.text[:300],
                )
        except Exception as exc:  # network error, timeout, parse failure
            logger.warning("ESO token acquisition failed: %s", exc)

    # Helper: run a single TAP ADQL query and return raw JSON
    async def _tap_query(adql: str, timeout: float = 30.0) -> dict:
        resp = await http_client.get_async_client().get(
            _ESO_TAP_URL,
            params={
                "REQUEST": "doQuery",
                "LANG": "ADQL",
                "FORMAT": "json",
                "QUERY": adql.strip(),
            },
            headers=headers,
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # Helper: parse ESO TAP JSON → (column_names, list_of_row_dicts)
    def _parse_tap(raw: dict) -> tuple[list[str], list[dict]]:
        cols = [col["name"] for col in raw.get("metadata", [])]
        rows = [dict(zip(cols, r)) for r in raw.get("data", [])]
        return cols, rows

    import asyncio as _asyncio

    # --- Build name query ADQL (fast: local alias lookup) ---
    safe_name = norm_name.replace("'", "''")
    name_conditions = [f"target_name LIKE '%{safe_name}%'"]
    try:
        from muscat_db.catalog import _resolve_all_aliases
        for alias in await _asyncio.to_thread(_resolve_all_aliases, norm_name):
            if alias.upper() != norm_name.upper() and alias.strip():
                safe_alias = alias.replace("'", "''")
                name_conditions.append(f"target_name LIKE '%{safe_alias}%'")
    except Exception:
        pass

    _SELECT = (
        "SELECT TOP 200 "
        "target_name, instrument_name, obs_collection, dataproduct_type, "
        "t_min, t_max, s_fov, proposal_id, obs_release_date, obs_id, "
        "access_url, s_ra, s_dec "
        "FROM ivoa.ObsCore "
    )
    adql_name = _SELECT + f"WHERE ({' OR '.join(name_conditions)}) ORDER BY t_min DESC"

    # --- Step 1: name-based query (fast path) ---
    columns: list = []
    rows: list = []
    query_method = "name"
    try:
        name_data = await _tap_query(adql_name, timeout=_ESO_NAME_TIMEOUT_S)
        columns, rows = _parse_tap(name_data)
    except httpx.HTTPStatusError as exc:
        eso_msg = ""
        try:
            eso_msg = exc.response.text[:500]
        except Exception:
            pass
        return JSONResponse(
            {
                "ok": False,
                "error": f"ESO TAP returned HTTP {exc.response.status_code}",
                "detail": eso_msg,
            },
            status_code=502,
        )
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "error": f"ESO TAP query failed: {type(exc).__name__}: {exc}".rstrip(": ")},
            status_code=502,
        )

    # --- Step 2: coordinate cone-search, only when the name query found nothing ---
    # Keep the fallback lazy to avoid unnecessary ESO queries. The indexed box
    # narrows the spatial work; DISTANCE filters corners before TOP 200, so
    # newer off-circle rows cannot hide older observations inside the cone.
    # Retry once on an HTTP timeout, within the whole-lookup deadline.
    cone_warning = ""
    if not rows:
        try:
            resolved = await _asyncio.to_thread(_resolve_archive_coords, norm_name)
        except Exception as exc:
            logger.debug("ESO coordinate resolution failed for %s: %s", norm_name, exc)
            resolved = None
        if resolved:
            ra_deg, dec_deg, coord_source = resolved
            radius_deg = _ESO_CONE_RADIUS_DEG
            adql_cone = (
                _SELECT
                + f"WHERE {_eso_cone_box_where(ra_deg, dec_deg, radius_deg)} "
                + "AND DISTANCE(POINT('ICRS', s_ra, s_dec), "
                + f"POINT('ICRS', {ra_deg}, {dec_deg})) <= {radius_deg} "
                + "ORDER BY t_min DESC"
            )
            for attempt in range(2):
                try:
                    cone_data = await _tap_query(adql_cone, timeout=_ESO_CONE_TIMEOUT_S)
                    columns, box_rows = _parse_tap(cone_data)
                    rows = _rows_within_radius(box_rows, ra_deg, dec_deg, radius_deg)
                    if rows:
                        query_method = f"cone ({coord_source}, 1 arcmin)"
                    cone_warning = ""
                    break
                except httpx.TimeoutException:
                    cone_warning = "ESO cone-search timed out (service slow); results may be incomplete."
                    logger.warning("ESO cone-search timeout for %s (attempt %d/2)", norm_name, attempt + 1)
                except Exception as exc2:
                    cone_warning = f"ESO cone-search failed: {type(exc2).__name__}"
                    logger.warning("ESO cone-search fallback failed for %s: %s", norm_name, repr(exc2))
                    break

    payload = {
        "ok": True,
        "target": norm_name,
        "authenticated": auth_used,
        "query_method": query_method,
        "total": len(rows),
        "columns": columns,
        "rows": rows,
    }
    if cone_warning and not rows:
        payload["warning"] = cone_warning
    return JSONResponse(payload)


# ── LAMOST DR11 TAP helper ──────────────────────────────────────────────


def _parse_votable(xml_text: str) -> tuple[list[str], list[dict]]:
    """Parse a VOTable XML response into (column_names, list_of_row_dicts)."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml_text)
    ns = {"v": "http://www.ivoa.net/xml/VOTable/v1.3"}
    fields = root.findall(".//v:FIELD", ns)
    cols = [f.get("name") for f in fields]
    data_rows = root.findall(".//v:TABLEDATA/v:TR", ns)
    rows = []
    for tr in data_rows:
        vals = [td.text or "" for td in tr.findall("v:TD", ns)]
        if len(vals) == len(cols):
            rows.append(dict(zip(cols, vals)))
    return cols, rows


@target_router.get("/lamost-archive", response_class=JSONResponse)
async def api_target_lamost_archive(name: str = "", request: Request = None):
    """Query LAMOST DR11 MRS TAP for observations near the given target.

    Uses coordinate-based cone search only (LAMOST does not support
    name-resolution in TAP).  Falls back to the local catalog resolution.
    """
    norm_name = _normalize_target_name(name)
    if not norm_name:
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)

    # Resolve RA/Dec from local catalogs
    try:
        import asyncio as _asyncio
        from muscat_db.catalog import _resolve_archive_coords
        resolved = await _asyncio.to_thread(_resolve_archive_coords, norm_name)
    except Exception as exc:
        logger.debug("LAMOST coordinate resolution failed for %s: %s", norm_name, exc)
        resolved = None

    if not resolved:
        return JSONResponse({
            "ok": False,
            "error": f"Could not resolve coordinates for '{norm_name}'",
        }, status_code=404)

    ra_deg, dec_deg, coord_source = resolved
    radius_deg = 1.0 / 60.0  # 1 arcmin

    adql = (
        "SELECT TOP 200 "
        "obsid, ra, dec, obsdate, band, snr, designation, planid, spid, fiberid, spec "
        f"FROM {_LAMOST_ARCHIVE_TABLE} "
        "WHERE CONTAINS("
        f"POINT(ra, dec), "
        f"CIRCLE({ra_deg}, {dec_deg}, {radius_deg})"
        ") = 1 "
        "ORDER BY obsdate DESC"
    )

    # LAMOST TAP is normally sub-second, but the long-lived server occasionally
    # sees a transient timeout (service blip or connection-pool contention while a
    # concurrent slow query holds connections). Retry once — a fresh request gets a
    # new connection. Bounded to a single retry so we never hammer the service.
    columns: list = []
    rows: list = []
    timeout_exc: httpx.TimeoutException | None = None
    for attempt in range(2):
        try:
            resp = await http_client.get_async_client().get(
                _LAMOST_TAP_URL + "/sync",
                params={"REQUEST": "doQuery", "LANG": "ADQL", "QUERY": adql},
                timeout=30.0,
            )
            resp.raise_for_status()
            columns, rows = _parse_votable(resp.text)
            timeout_exc = None
            break
        except httpx.TimeoutException as exc:
            timeout_exc = exc
            logger.warning("LAMOST TAP timeout for %s (attempt %d/2)", norm_name, attempt + 1)
        except httpx.HTTPStatusError as exc:
            return JSONResponse({
                "ok": False,
                "error": f"LAMOST TAP returned HTTP {exc.response.status_code}",
            }, status_code=502)
        except Exception as exc:
            # Non-empty message even for exceptions that stringify to "" (timeouts).
            return JSONResponse({
                "ok": False,
                "error": f"LAMOST TAP query failed: {type(exc).__name__}: {exc}".rstrip(": "),
            }, status_code=502)
    if timeout_exc is not None:
        return JSONResponse({
            "ok": False,
            "error": "LAMOST TAP query timed out after two attempts (service slow or unreachable); please retry.",
        }, status_code=504)

    return JSONResponse({
        "ok": True,
        "target": norm_name,
        "query_method": f"cone ({coord_source}, 1 arcmin)",
        "total": len(rows),
        "columns": columns,
        "rows": rows,
    })


@app.get("/obs", response_class=HTMLResponse)
def logs_page(min_frames: int = 1000):
    db = _db_path()
    denied = _viewer_denied()
    with_data = {row["name"] for row in _get_instruments(db, denied=denied)}
    instruments = [
        {"name": name, "has_data": name in with_data}
        for name in INSTRUMENTS
    ]
    summaries = _get_instruments_summary(db, min_frames=min_frames, denied=denied)
    return _render(
        "logs.html",
        instruments=instruments,
        summaries=summaries,
        min_frames=min_frames,
    )


# Legacy redirect for backward compatibility
@app.get("/logs", response_class=RedirectResponse)
def logs_redirect():
    return RedirectResponse(url="/obs", status_code=301)


@app.get("/guide", response_class=HTMLResponse)
def guide_page():
    return _render("guide.html")

# Legacy redirect for backward compatibility
@app.get("/workflow", response_class=RedirectResponse)
def workflow_redirect():
    return RedirectResponse(url="/guide", status_code=301)


def _mask_unseen_catalog_rows(
    indb: list[int], tname: list[str], fallback: Callable[[int], str]
) -> tuple[list[int], list[str]]:
    """Clear the "in muscat-db" flag of catalog rows whose matched target the
    viewer may not see (issue #202), so /toi and /nexsci neither link a target
    outside their scope nor count it. A no-op for a viewer denied nothing."""
    denied = _viewer_denied()
    if not denied or not any(indb):
        return indb, tname
    visible = _all_norm_names(_db_path(), denied)
    indb = list(indb)
    tname = list(tname)
    for i, flag in enumerate(indb):
        if flag and tname[i] not in visible:
            indb[i] = 0
            tname[i] = fallback(i)
    return indb, tname


@app.get("/toi", response_class=HTMLResponse)
def toi_page():
    cat = _load_toi_catalog()
    indb, tname = _toi_db_membership(cat["data"], _db_path())
    tois, nms = cat["data"]["toi"], cat["data"]["name"]
    indb, tname = _mask_unseen_catalog_rows(
        indb,
        tname,
        lambda i: _normalize_target_name(f"TOI-{tois[i]}" if tois[i] else nms[i] or ""),
    )
    boyle, n_boyle = _merge_boyle_columns(cat["data"])
    harps, n_harps = _harps_coord_membership(cat["data"])
    lamost, n_lamost = _lamost_coord_membership(cat["data"])
    nasa_confirmed, nasa_planet_name, n_nasa_confirmed = _nasa_confirmed_toi_membership(cat["data"])
    payload = dict(cat["data"])
    payload.update(boyle)
    payload["indb"] = indb
    payload["tname"] = tname
    payload["has_harps_rv"] = harps
    payload["has_lamost_rv"] = lamost
    payload["nasa_confirmed"] = nasa_confirmed
    payload["nasa_planet_name"] = nasa_planet_name
    return _render(
        "toi.html",
        toi_json=_script_json(payload),
        n_rows=cat["n"],
        n_indb=sum(indb),
        n_boyle=n_boyle,
        n_harps=n_harps,
        n_lamost=n_lamost,
        n_nasa_confirmed=n_nasa_confirmed,
        toi_updated=cat["updated"],
    )


@app.get("/whoami", response_class=JSONResponse)
def whoami(request: Request):
    """Return the current nginx-authenticated user for this request.

    The chat widget calls this to label messages. It cannot rely on the
    server-rendered ``current_user`` on every page: the index and target pages
    are served from a globally-cached HTML blob (keyed on DB mtime), so a
    per-user identity must never be baked into their markup. This endpoint is
    per-request and uncached, so it is correct on every page and never leaks one
    user's name into another's cached page. Not placed under ``/api/`` so it
    doesn't trip the global fetch/loading-bar tracker on every navigation.
    """
    return JSONResponse({"user": getattr(request.state, "user", None)})


CF_ACCESS_LOGOUT_PATH = "/cdn-cgi/access/logout"
_LOGGED_OUT_HTML = (
    "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"UTF-8\">"
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
    "<title>Logged out</title></head><body style=\"font-family:sans-serif;margin:2rem\">"
    "<h1>Logged out</h1><p>{detail}</p><p><a href=\"/\">Back to MuSCAT-db</a></p></body></html>"
)


@app.get("/logout", response_class=HTMLResponse)
def logout(request: Request):
    """End the session, per sign-in path.

    * Cloudflare Access (identity is an email): redirect to Access's own
      ``/cdn-cgi/access/logout`` on the same hostname, which clears the
      ``CF_Authorization`` cookie.
    * htpasswd / HTTP Basic: a link cannot clear cached Basic credentials, so
      answer 401 with a Basic challenge for the nginx realm. Browsers drop the
      cached credentials on a 401 challenge and show this page if the prompt
      is cancelled; it carries no username.
    * Not signed in: just the logged-out page.
    """
    method = getattr(request.state, "auth_method", None)
    if method == "cloudflare":
        return RedirectResponse(CF_ACCESS_LOGOUT_PATH, status_code=302)
    if method == "basic":
        return HTMLResponse(
            _LOGGED_OUT_HTML.format(detail=(
                "Your browser will ask for a password again. Cancel the prompt to stay "
                "logged out; if it does not, close the browser to end the session."
            )),
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="MuSCAT-db"', "Cache-Control": "no-store"},
        )
    return HTMLResponse(_LOGGED_OUT_HTML.format(detail="You are not logged in."))


@app.get("/chat/users", response_class=JSONResponse)
def chat_users(request: Request, room: str = "chat:public"):
    """Known usernames for chat @-mention autocomplete. Requires an
    authenticated request; returns only usernames (no other user data). Not
    under /api/ so it doesn't trip the global loading-bar fetch tracker."""
    if not _request_user(request):
        return JSONResponse({"users": []})
    try:
        from muscat_db.database import get_known_chat_usernames
        from muscat_db import chat_agent
        from muscat_db import chat
        if room not in chat._allowed_rooms(_request_user(request)):
            return JSONResponse({"users": [chat_agent.DISPLAY_NAME]})
        users = chat._room_users(get_known_chat_usernames(), room)
        # Surface the codebase assistant so @bot autocompletes, even though it is
        # never a real (notifiable) chat user.
        if chat_agent.DISPLAY_NAME not in {u.lower() for u in users}:
            users = [chat_agent.DISPLAY_NAME, *users]
        return JSONResponse({"users": users})
    except Exception:
        logger.exception("failed to list chat users")
        return JSONResponse({"users": []})


@app.get("/chat/popout", response_class=HTMLResponse)
def chat_popout_page():
    """Standalone chat-only window (opened via the widget's pop-out button).

    Reuses the same #chat-window markup, styles.css, and chat.js as the
    floating widget on every other page; ``chat_popout=True`` just tells
    base.html to hide the nav/page chrome and let the chat fill the window.
    """
    return _render("chat_popout.html", chat_popout=True)


@app.get("/api/exofop/check_confirmed")
async def check_confirmed_planets(tics: str):
    import urllib.parse
    from .database import get_conn, SCHEMA

    tic_list = [t.strip() for t in tics.split(",") if t.strip()]
    if not tic_list:
        return {}

    results = {}
    missing_tics = []

    # 1. Query the cache
    with get_conn() as conn:
        conn.executescript(SCHEMA)  # Ensure schema updated
        placeholders = ",".join("?" for _ in tic_list)
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT tic_id, has_confirmed_planets FROM exofop_cache WHERE tic_id IN ({placeholders})",
            tic_list
        )
        for row in cursor.fetchall():
            results[row[0]] = bool(row[1])

    # 2. Identify missing ones
    for t in tic_list:
        if t not in results:
            missing_tics.append(t)

    if missing_tics:
        # Cap concurrent ExoFOP requests at 10, same as the previous
        # ThreadPoolExecutor(max_workers=10).
        semaphore = asyncio.Semaphore(10)

        async def fetch_one(tic):
            encoded_tic = urllib.parse.quote(tic)
            url = f"https://exofop.ipac.caltech.edu/tess/target.php?id={encoded_tic}&json"
            try:
                async with semaphore:
                    resp = await _async_get(url, headers={"User-Agent": "MuSCAT-db/0.1.0"})
                data = resp.json()
                bi = data.get("basic_info", {})
                confirmed_val = bi.get("confirmed_planets") or ""
                has_confirmed = len(confirmed_val.strip()) > 0
                return tic, has_confirmed, confirmed_val
            except Exception as e:
                logger.warning("Failed to fetch ExoFOP for TIC %s: %s", tic, e)
                return tic, None, None

        fetched_results = await asyncio.gather(*(fetch_one(tic) for tic in missing_tics))

        # 3. Write new entries to cache
        with get_conn() as conn:
            cursor = conn.cursor()
            for tic, has_confirmed, confirmed_val in fetched_results:
                if has_confirmed is not None:
                    cursor.execute(
                        "INSERT OR REPLACE INTO exofop_cache (tic_id, has_confirmed_planets, confirmed_planets, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                        (tic, 1 if has_confirmed else 0, confirmed_val)
                    )
                    results[tic] = has_confirmed
            conn.commit()

    return results


@target_router.get("/jwst", response_class=JSONResponse)
async def api_target_jwst(name: str = ""):
    norm_name = _normalize_target_name(name)
    if not norm_name:
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)

    db = _db_path()
    datasets, _last_updated = _get_datasets_for_normalized_target(db, norm_name, _viewer_denied())
    matched = _matched_jwst_targets(norm_name, datasets)

    if not matched:
        return JSONResponse({
            "ok": True,
            "target": norm_name,
            "jwst": {
                "columns": [],
                "rows": []
            }
        })

    import urllib.parse
    import csv
    import io
    import datetime

    names_str = ", ".join("'" + n.replace("'", "''") + "'" for n in matched)
    query = f"SELECT program, observation_num, instrument, observingmode, gratinggrism, event, status, starttime, observation_dur FROM nexolist WHERE pl_name IN ({names_str})"
    params = {
        "query": query,
        "format": "csv"
    }
    url = "https://exoplanetarchive.ipac.caltech.edu/TAP/sync?" + urllib.parse.urlencode(params)

    try:
        response = await _async_get(url, headers={"User-Agent": "MuSCAT-db/0.1.0"})
        content = response.text
        f = io.StringIO(content)
        reader = csv.DictReader(f)
        col_map = {
            "program": "Program",
            "observation_num": "Obs #",
            "instrument": "Instrument",
            "observingmode": "Observing Mode",
            "gratinggrism": "Grating/Grism",
            "event": "Event",
            "status": "Status",
            "starttime": "Start Time (UTC)",
            "observation_dur": "Duration (h)"
        }
        columns = ["Program", "Obs #", "Instrument", "Observing Mode", "Grating/Grism", "Event", "Status", "Start Time (UTC)", "Duration (h)"]
        rows = []
        for row in reader:
            if not row or "ERROR" in row:
                continue
            mapped_row = {}
            for orig_col, new_col in col_map.items():
                val = row.get(orig_col)
                if val is None:
                    val = ""
                else:
                    val = val.strip()
                    if orig_col == "observation_dur":
                        try:
                            float_val = float(val)
                            val = f"{float_val:.2f}"
                        except ValueError:
                            pass
                mapped_row[new_col] = val
            rows.append(mapped_row)

        def get_start_time(r):
            t_str = r.get("Start Time (UTC)", "")
            try:
                return datetime.datetime.strptime(t_str, "%b %d, %Y %H:%M:%S")
            except Exception:
                return datetime.datetime.min

        rows.sort(key=get_start_time, reverse=True)

        return JSONResponse({
            "ok": True,
            "target": norm_name,
            "jwst": {
                "columns": columns,
                "rows": rows
            }
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Failed to query JWST observations: {str(e)}"}, status_code=500)


@target_router.get("/spectra", response_class=JSONResponse)
async def api_target_spectra(name: str = ""):
    norm_name = _normalize_target_name(name)
    if not norm_name:
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)

    db = _db_path()
    datasets, _last_updated = _get_datasets_for_normalized_target(db, norm_name, _viewer_denied())
    matched = _matched_spectra_targets(norm_name, datasets)

    if not matched:
        return JSONResponse({
            "ok": True,
            "target": norm_name,
            "spectra": {
                "columns": [],
                "rows": []
            }
        })

    import urllib.parse
    import csv
    import io

    names_str = ", ".join("'" + n.replace("'", "''") + "'" for n in matched)
    query = f"SELECT spec_type, facility, instrument, minwavelng, maxwavelng, num_datapoints, authors, bibcode FROM spectra WHERE pl_name IN ({names_str})"
    params = {
        "query": query,
        "format": "csv"
    }
    url = "https://exoplanetarchive.ipac.caltech.edu/TAP/sync?" + urllib.parse.urlencode(params)

    try:
        response = await _async_get(url, headers={"User-Agent": "MuSCAT-db/0.1.0"})
        content = response.text
        f = io.StringIO(content)
        reader = csv.DictReader(f)
        col_map = {
            "spec_type": "Type",
            "facility": "Facility",
            "instrument": "Instrument",
            "minwavelng": "Min Wavelng (μm)",
            "maxwavelng": "Max Wavelng (μm)",
            "num_datapoints": "# Points",
            "authors": "Authors",
            "bibcode": "Bibcode"
        }
        columns = ["Type", "Facility", "Instrument", "Min Wavelng (μm)", "Max Wavelng (μm)", "# Points", "Authors", "Bibcode"]
        rows = []
        for row in reader:
            if not row or "ERROR" in row:
                continue
            mapped_row = {}
            for orig_col, new_col in col_map.items():
                val = row.get(orig_col)
                if val is None:
                    val = ""
                else:
                    val = val.strip()
                    if orig_col in ("minwavelng", "maxwavelng"):
                        try:
                            float_val = float(val)
                            val = f"{float_val:.4f}"
                        except ValueError:
                            pass
                mapped_row[new_col] = val
            rows.append(mapped_row)

        rows.sort(key=lambda r: (r.get("Type", ""), r.get("Authors", "")))

        return JSONResponse({
            "ok": True,
            "target": norm_name,
            "spectra": {
                "columns": columns,
                "rows": rows
            }
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Failed to query spectra observations: {str(e)}"}, status_code=500)


@app.get("/nexsci", response_class=HTMLResponse)
def nexsci_page():
    cat = _load_nexsci_catalog()
    indb, tname = _nexsci_db_membership(cat["data"], _db_path())
    indb, tname = _mask_unseen_catalog_rows(indb, tname, lambda i: "")
    harps, n_harps = _harps_coord_membership(cat["data"])
    lamost, n_lamost = _lamost_coord_membership(cat["data"])
    jwst_targets = _load_jwst_targets()
    jwst = [1 if p in jwst_targets else 0 for p in cat["data"]["name"]]
    spectra_targets = _load_spectra_targets()
    spectra = [1 if p in spectra_targets else 0 for p in cat["data"]["name"]]

    payload = dict(cat["data"])
    payload["indb"] = indb
    payload["tname"] = tname
    payload["has_harps_rv"] = harps
    payload["has_lamost_rv"] = lamost
    payload["has_jwst"] = jwst
    payload["has_spectra"] = spectra
    return _render(
        "nexsci.html",
        nexsci_json=_script_json(payload),
        n_rows=cat["n"],
        n_indb=sum(indb),
        n_harps=n_harps,
        n_lamost=n_lamost,
        n_jwst=sum(jwst),
        n_spectra=sum(spectra),
        nexsci_updated=cat["updated"],
    )


def _spreadsheet_cell(value):
    """Export formula-like text literally, preserving signed numbers and sky coordinates."""
    if not isinstance(value, str):
        return value
    if value.startswith(("\t", "\r", "\n")):
        return "'" + value
    if value.lstrip().startswith(("=", "+", "-", "@")):
        if not re.fullmatch(r"[+-]\d+(?::\d{2}:\d{2})?(?:\.\d+)?", value):
            return "'" + value
    return value


@target_router.get("/observations.csv")
def export_target_observations_csv(name: str):
    target = _normalize_target_name(name)
    datasets, _ = _get_datasets_for_normalized_target(_db_path(), target, _viewer_denied())
    if not datasets:
        raise HTTPException(404, "No photometric observations for this target")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "date", "object", "instrument", "proposal_id", "filters", "airmass_min",
        "airmass_max", "n_frames", "photometry_run_status", "fit", "note", "telescopes",
    ])
    for row in datasets:
        writer.writerow(_spreadsheet_cell(value) for value in (
            row["date"], row["object"], row["instrument"], row["proposal_id"],
            ", ".join(c["label"] for c in row["filter_chips"]),
            *(f"{row[k]:.2f}" if row[k] is not None else "" for k in ("airmass_min", "airmass_max")),
            row["n_frames"],
            "test_run" if row["phot"] == "test" else row["phot"], row["fit"], row["note"],
            ", ".join(row["telescopes"]),
        ))
    filename = quote(f"{target}-observations.csv", safe="")
    return Response(
        content=buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@target_router.get("/export.csv")
def export_targets_csv():
    db = _db_path()
    targets = _visible_targets(db, _viewer_denied())
    norm_overrides = _get_norm_name_overrides(db)
    for t in targets:
        t["norm_name"] = _normalize_target_name(t["object"], norm_overrides)
    tags_by_norm = get_tags_for_targets(db, [t["norm_name"] for t in targets])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "object", "ra", "dec", "filters", "airmass_min", "airmass_max",
        "n_dates", "n_frames", "instruments", "dates",
        "total_exptime_hr", "note", "is_identified", "tags",
    ])
    for t in targets:
        filters = ", ".join(c["label"] for c in t["filter_chips"])
        w.writerow(_spreadsheet_cell(value) for value in (
            t["object"],
            t["ra"],
            t["declination"],
            filters,
            t["airmass_min"] if t["airmass_min"] is not None else "",
            t["airmass_max"] if t["airmass_max"] is not None else "",
            t["n_dates"],
            t["n_frames"],
            ", ".join(t["instruments"]),
            ", ".join(t["dates"]),
            t["total_exptime_hr"],
            t["note"],
            "yes" if t["is_identified"] else "no",
            ", ".join(tags_by_norm.get(t["norm_name"], [])),
        ))
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=targets.csv"},
    )


def _lco_telescope_filename_re(inst: str) -> re.Pattern:
    """Filename-prefix regex for an instrument's TELESCOP-style unit token."""
    return phot.telescope_filename_re(inst)


def _multisite_obslog(db: str, inst: str, date: str, target: str, denied: frozenset[str] = frozenset()):
    """Sites, physical telescope pairs and readout modes observed for this target."""
    if inst not in phot.MULTISITE_INSTRUMENTS or not (date and target):
        return [], [], []
    try:
        tel_prefix = phot._TELESCOPE_PREFIX.get(inst, "1m0")
        tel_re = _lco_telescope_filename_re(inst)
        inst_sites = phot.MULTISITE_SITES.get(inst, ())
        inst_modes = phot.MULTISITE_MODES.get(inst, ())
        visible, params = _sql_not_denied(denied)
        with get_conn(db) as conn:
            cur = conn.execute(
                f"SELECT DISTINCT filename FROM frames WHERE {visible} AND instrument = ? AND obsdate = ? AND object = ? AND filename IS NOT NULL AND filename != ''",
                (*params, inst, date, target),
            )
            filenames = [row[0].lower() for row in cur.fetchall() if row[0]]
            sites = sorted({fn[:3] for fn in filenames} & set(inst_sites))
            pairs = sorted({
                (fn[:3], f"{tel_prefix}-{m.group(1)}")
                for fn in filenames if (m := tel_re.match(fn))
            })
            cur = conn.execute(
                f"SELECT DISTINCT read_mode FROM frames WHERE {visible} AND instrument = ? AND obsdate = ? AND object = ? AND read_mode IS NOT NULL AND read_mode != ''",
                (*params, inst, date, target),
            )
            modes = sorted({row[0].lower() for row in cur.fetchall() if row[0]} & set(inst_modes))
        return sites, pairs, modes
    except Exception:
        return [], [], []


def _sinistro_obslog_choices(
    db: str, inst: str, date: str, target: str, site: str = ""
) -> tuple[list[str], list[str], list[str]]:
    sites, pairs, modes = _multisite_obslog(db, inst, date, target)
    return sites, sorted({tel for s, tel in pairs if not site or s == site}), modes


def _site_required_error(db: str, inst: str, date: str, target: str, options: dict) -> str | None:
    """Block a multi-site instrument run that would silently merge multiple sites.

    When the obslog holds more than one site for this target+date and no site is
    chosen, prose would combine frames from different telescopes into one
    mislabeled reduction (prose2 now aborts on this too). Require a choice.
    """
    if inst not in phot.MULTISITE_INSTRUMENTS:
        return None
    if (options.get("site") or "").strip():
        return None
    sites, _telescopes, _modes = _sinistro_obslog_choices(db, inst, date, target)
    if len(sites) > 1:
        return f"select a site to run — {date} has {len(sites)} sites ({', '.join(sites)})"
    return None


def _telescope_required_error(db: str, inst: str, date: str, target: str, options: dict) -> str | None:
    """Block a multi-site instrument run that would silently merge multiple
    physical telescopes.

    Mirrors :func:`_site_required_error`: when the obslog (scoped to the chosen
    site, if any) holds more than one physical telescope for this
    target+date and none is chosen, prose would combine frames from different
    telescopes into one mislabeled reduction (prose2 aborts on this too).
    """
    if inst not in phot.MULTISITE_INSTRUMENTS:
        return None
    if (options.get("telescope") or "").strip():
        return None
    site = (options.get("site") or "").strip().lower()
    _sites, telescopes, _modes = _sinistro_obslog_choices(db, inst, date, target, site=site)
    if len(telescopes) > 1:
        return f"select a telescope to run — {date} has {len(telescopes)} telescopes ({', '.join(telescopes)})"
    return None


def _resolve_dataset_target(requested: str, candidates: list[str]) -> str:
    """Resolve a canonical target name to one unambiguous raw dataset key.

    Photometry products and obslog rows are keyed by the original OBJECT value,
    while catalog/target-page links use normalized identities.  Preserve exact
    raw requests; otherwise translate only when normalization yields one match.
    Ambiguous aliases remain unresolved so the route never selects the wrong
    observation or reduction products.
    """
    if not requested or requested in candidates:
        return requested
    compact_matches = [
        candidate for candidate in candidates
        if candidate.replace(" ", "") == requested
    ]
    if len(compact_matches) == 1:
        return compact_matches[0]
    normalized = _normalize_target_name(requested)
    matches = [
        candidate for candidate in candidates
        if _normalize_target_name(candidate) == normalized
    ]
    return matches[0] if len(matches) == 1 else requested


@app.get("/photometry", response_class=HTMLResponse)
def photometry_page(inst: str = "", date: str = "", target: str = "", site: str = "", telescope: str = "", mode: str = "", run: str = "", overwrite: str = ""):
    db = _db_path()
    inst = inst if inst in INSTRUMENTS else ""
    date = date if phot.valid_date(date) else ""
    target = (target or "").strip()
    # Site/telescope/mode are multi-site-instrument-only view filters (which
    # LCO site/physical telescope/readout mode's products to show). Site/mode
    # are validated against the instrument's known sets here; telescope is
    # open-ended (no fixed whitelist, LCO's fleet changes over time) so only
    # its shape is checked. Whether any of them are actually present is
    # decided by list_outputs from the filenames.
    site = site.strip().lower()
    if inst not in phot.MULTISITE_INSTRUMENTS or site not in phot.MULTISITE_SITES.get(inst, ()):
        site = ""
    telescope = telescope.strip().lower()
    if inst not in phot.MULTISITE_INSTRUMENTS or not phot.TELESCOPE_RE.match(telescope):
        telescope = ""
    mode = mode.strip().lower()
    if inst not in phot.MULTISITE_MODES or mode not in phot.MULTISITE_MODES.get(inst, ()):
        mode = ""

    route_target = target.replace(" ", "")
    if route_target != target:
        query = {
            key: value for key, value in (
                ("inst", inst),
                ("date", date),
                ("target", route_target),
                ("site", site),
                ("telescope", telescope),
                ("mode", mode),
                ("run", run),
                ("overwrite", overwrite),
            )
            if value
        }
        return RedirectResponse(f"/photometry?{urlencode(query)}", status_code=307)
    target = route_target

    # Parse overwrite from query parameter (overrides defaults for this session)
    run_defaults_override = {}
    if overwrite.lower() in ("0", "false", "no"):
        run_defaults_override["overwrite"] = False
    elif overwrite.lower() in ("1", "true", "yes"):
        run_defaults_override["overwrite"] = True

    dates: list[str] = []
    targets: list[str] = []
    # Instrument-specific fallback shown only until the real obslog query
    # (below) narrows it; must not leak sinistro's site/mode codes into an
    # sbig/qhy600 page (or vice versa) when that query comes back empty.
    available_sites: list[str] = list(phot.MULTISITE_SITES.get(inst, ()))
    available_telescopes: list[str] = []
    available_modes: list[str] = list(phot.MULTISITE_MODES.get(inst, ()))
    outputs = None
    runs: list = []
    scopes = []
    active_scope = None
    sel_run: str | None = None
    missing_run = ""
    previews: dict[str, dict] = {}
    nearby_preview: dict | None = None
    post_jd_range: dict | None = None
    command = ""
    raw_missing = False

    denied = _viewer_denied()
    if inst:
        dates = _visible_obsdates(db, inst, denied)
    if inst and date:
        raw_targets = sorted(_get_objects(db, inst, date, denied=denied))
        target = _resolve_dataset_target(route_target, raw_targets)
        public_targets = {name.replace(" ", "") for name in raw_targets}
        if route_target and target in raw_targets:
            public_targets.discard(target.replace(" ", ""))
            public_targets.add(route_target)
        targets = sorted(public_targets)
    obs_type = ""
    is_narrowband = False
    available_bands: list[str] = []
    jd_range: dict[str, float] | None = None
    lco_request_ids: list[int] = []
    if inst and date and target and _night_visibility(denied).hidden(inst, date, target):
        # Issue #144: render exactly what a never-observed name gets -- no
        # runs, no products, no obslog metadata.
        outputs = phot.empty_outputs()
        command = phot.command_str(inst, date, target, test_run=False)
        raw_missing = not phot.raw_data_dir(inst, date).is_dir()
    elif inst and date and target:
        runs, run_outputs = phot.list_photometry_runs(inst, date, target)
        if denied:
            # Issue #144: a run's own record decides whether it is shown.
            products = _product_visibility(denied)
            runs = [r for r in runs if not products.hidden("photometry", inst, date, target, r.run_id)]
            run_outputs = {
                rid: out for rid, out in run_outputs.items()
                if not products.hidden("photometry", inst, date, target, rid or "")
            }
        if inst in phot.MULTISITE_INSTRUMENTS:
            db_sites, pairs, db_modes = _multisite_obslog(db, inst, date, target, denied)
            available_sites = db_sites or available_sites
            available_modes = db_modes or available_modes
            scopes = phot.telescope_scopes(pairs, runs, run_outputs)
            requested = next((r for r in runs if (r.run_id or "__legacy__") == run), None)

            def matches(r, scope):
                return phot.run_in_scope(r, run_outputs[r.run_id or None], scope.site, scope.telescope)

            candidates = scopes
            if requested:
                candidates = [scope for scope in scopes if matches(requested, scope)]
                # An explicitly requested run takes precedence over a stale mode filter.
                mode = requested.mode or mode
            elif site:
                candidates = [scope for scope in scopes if scope.site == site]
            active_scope = next((scope for scope in candidates if scope.telescope == telescope), None)
            if active_scope is None:
                for r in ([requested] if requested else runs):
                    preferred = run_outputs[r.run_id or None].get("telescope") or r.telescope
                    choices = [scope for scope in candidates if matches(r, scope)]
                    if choices:
                        active_scope = next((scope for scope in choices if scope.telescope == preferred), choices[0])
                        break
            if active_scope is None and candidates:
                active_scope = candidates[0]
            if active_scope:
                site, telescope = active_scope.site, active_scope.telescope
                runs = [r for r in runs if matches(r, active_scope)]
            elif site:
                runs = [r for r in runs if r.is_legacy or not r.site or r.site == site]
            available_telescopes = sorted({tel for s, tel in pairs if not site or s == site})
            if mode:
                runs = [r for r in runs if r.is_legacy or r.mode == mode or not r.mode]
        run_ids = {r.run_id for r in runs}
        newest = runs[0].run_id if runs else None
        if not run:
            sel_run = newest
        elif run == "__legacy__":
            sel_run = "" if "" in run_ids else None
        elif run in run_ids:
            sel_run = run
        elif run in run_outputs and not run_outputs[run].get("has_any"):
            # The run directory exists (list_photometry_runs() scanned it and
            # populated run_outputs for it) but produced no output files --
            # still running, or it failed before writing anything, so
            # has_any is False and it was excluded from `runs`/`run_ids`.
            # Keep its id selected anyway so the page's live status/log/error
            # for THIS run is not silently swapped for a different one.
            sel_run = run
        elif (_run_has_active_job("photometry", inst, date, target, run)
              and not (denied and _product_visibility(denied).hidden(
                  "photometry", inst, date, target, run))):
            sel_run = run
        else:
            # No such run directory (deleted, or never existed): say so rather
            # than silently showing another run under this URL.
            missing_run = run

        sel_run_desc = next((r for r in runs if r.run_id == (sel_run or "")), None)
        if sel_run_desc and sel_run_desc.run_type == "test":
            runs = [sel_run_desc]

        if sel_run is not None:
            run_key = sel_run or None  # "" → None for legacy
            if not (site or telescope or mode) and run_key in run_outputs:
                # Reuse the outputs already computed by list_photometry_runs.
                # Only skip the cache when sinistro site/telescope/mode filters
                # are active, since those affect which files are selected.
                outputs = run_outputs[run_key]
            else:
                outputs = phot.list_outputs(inst, date, target, site=site or None, telescope=telescope or None, mode=mode or None, run_id=sel_run or None)
        elif missing_run or active_scope:
            outputs = phot.empty_outputs()
        else:
            outputs = phot.list_outputs(inst, date, target, site=site or None, telescope=telescope or None, mode=mode or None)
        command = phot.command_str(inst, date, target, test_run=False)
        raw_missing = not phot.raw_data_dir(inst, date).is_dir()
        lco_request_ids = _get_lco_request_ids(db, inst, date, target, denied=denied)

        try:
            with get_conn(db) as conn:
                cur = conn.execute(
                    "SELECT DISTINCT filter FROM frames WHERE instrument = ? AND obsdate = ? AND object = ? AND filter IS NOT NULL AND filter != ''",
                    (inst, date, target),
                )
                filters = [row[0] for row in cur.fetchall()]
                if filters:
                    is_narrowband = any("narrow" in f.lower() or f.lower() == "na_d" for f in filters)
                    obs_type = "(narrowband)" if is_narrowband else "(broadband)"
                    available_bands = phot.bands_from_filters(filters)

                cur = conn.execute(
                    "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ? AND object = ?",
                    (inst, date, target),
                )
                total_frames = cur.fetchone()[0]
                if obs_type and total_frames < 100:
                    obs_type += " (test)"

                # frames.jd_start is stored truncated ("JD - 2450000", see
                # scanner.py's jd = mjd - 49999.5) for compactness; convert
                # back to full JD here so it lines up with what
                # --exclude_after_jd/--exclude_before_jd actually compare
                # against (run_photometry.py's header_jd(), full JD).
                cur = conn.execute(
                    "SELECT MIN(jd_start), MAX(jd_start) FROM frames "
                    "WHERE instrument = ? AND obsdate = ? AND object = ? "
                    "AND jd_start IS NOT NULL AND jd_start > 0",
                    (inst, date, target),
                )
                jd_min, jd_max = cur.fetchone()
                if jd_min is not None and jd_max is not None and jd_max > jd_min:
                    full_min = round(jd_min + _JD_START_TO_FULL_JD, 6)
                    full_max = round(jd_max + _JD_START_TO_FULL_JD, 6)
                    jd_range = {
                        "min": full_min,
                        "max": full_max,
                        "min_utc": _jd_to_utc_minute(full_min),
                        "max_utc": _jd_to_utc_minute(full_max),
                    }
        except Exception:
            logger.debug("failed to load obs metadata for photometry page %s/%s/%s", inst, date, target, exc_info=True)

        # fall through; previews computed below when outputs exist
        if outputs["has_any"]:
            rdir = phot.run_output_dir(inst, date, target, sel_run or None)
            for band, prods in outputs["bands"].items():
                csv_info = prods.get("csv")
                if csv_info:
                    headers, rows = phot.csv_preview(rdir / csv_info["file"], n=8)
                    previews[band] = {"headers": headers, "rows": rows}
            # Slider bounds for the post-processing Exclude JD Range: the
            # band CSVs' own BJD_TDB, the axis prose2's cut compares against.
            span = phot.lightcurve_time_range(
                rdir / p["csv"]["file"] for p in outputs["bands"].values() if p.get("csv")
            )
            if span:
                lo, hi = round(span[0], 6), round(span[1], 6)
                post_jd_range = {
                    "min": lo,
                    "max": hi,
                    "min_utc": _jd_to_utc_minute(lo),
                    "max_utc": _jd_to_utc_minute(hi),
                }
            nearby_info = outputs.get("summary", {}).get("nearby_stars")
            if nearby_info:
                nb_headers, nb_rows = phot.csv_preview(rdir / nearby_info["file"], n=100)
                nearby_preview = {"headers": nb_headers, "rows": nb_rows}

    # Presentation metadata is separate from the photometry product contract.
    image_info = {}
    csv_time_note = ""
    if outputs:
        rdir = phot.run_output_dir(inst, date, target, sel_run or None)
        csv_time_note = phot.csv_time_note(
            rdir / prods["csv"]["file"] for prods in outputs.get("bands", {}).values() if prods.get("csv")
        )
        for item in outputs.get("summary_items", []):
            image_info[item["file"]] = image_delivery.metadata(rdir / item["file"])
        for prods in outputs.get("bands", {}).values():
            for key in ("ref", "apertures", "cutouts", "alignment", "covariates", "gif"):
                if key in prods:
                    name = prods[key]["file"]
                    image_info[name] = image_delivery.metadata(rdir / name)
        for name in outputs.get("masters", []):
            path = phot.safe_artifact_path(inst, date, name)
            image_info[name] = image_delivery.metadata(path) if path else {}

    # Merge URL parameter overrides with defaults
    # Sinistro's site/telescope/mode selectors double as page view filters and
    # reduction options.  Seed the option controls from the validated URL so a
    # route reached through one of those selectors remains visibly selected on
    # reload, rather than being overwritten by the generic defaults.
    merged_defaults = {
        **phot.RUN_DEFAULTS,
        **run_defaults_override,
        "site": site,
        "telescope": telescope,
        "mode": mode,
    }

    # "To Target" should land on the same page /targets links to for this
    # star, not a raw/decorated spelling like "TIC110795273.01(TOI7504.01)"
    # -- apply the same override-aware normalization used everywhere else.
    target_norm_name = _normalize_target_name(route_target, _get_norm_name_overrides(db)) if route_target else ""
    resp = _render(
        "photometry.html",
        staging_raw_available=staging_imports.raw_inputs_available(inst, date, target, sel_run or "", _CURRENT_USER.get()) if os.environ.get("MUSCAT_STAGING_SOURCE_DB") else None,
        instruments=list(INSTRUMENTS),
        sel_inst=inst, sel_date=date, sel_target=route_target,
        target_norm_name=target_norm_name,
        dataset_target=target,
        sel_site=(outputs.get("site") if outputs else "") or "",
        sel_telescope=telescope if active_scope else (outputs or {}).get("telescope") or "",
        telescope_scopes=scopes, active_scope=active_scope,
        sel_mode=(outputs.get("mode") if outputs else "") or "",
        runs=runs,
        run_labels=phot.run_chip_labels(runs),
        sel_run=sel_run or "",
        missing_run=missing_run,
        can_modify_run=_viewer_may_modify_run("photometry", inst, date, route_target, sel_run or ""),
        dates=dates, targets=targets,
        outputs=outputs, previews=previews, image_info=image_info,
        nearby_preview=nearby_preview,
        command=command, raw_missing=raw_missing,
        default_bands=phot.DEFAULT_BANDS,
        run_defaults=merged_defaults,
        target_coord_preview=phot.target_coord_preview(target) if target else "",
        csv_time_note=csv_time_note,
        noise_columns=phot.NOISE_COLUMNS,
        postproc_defaults=phot.POSTPROCESS_DEFAULTS,
        cmap_choices=phot.CMAP_CHOICES,
        nan_imputation_methods=phot.NAN_IMPUTATION_METHODS,
        wiki_url=_wiki_url(inst, target),
        obs_type=obs_type,
        lco_request_ids=lco_request_ids,
        is_narrowband=is_narrowband,
        available_bands=available_bands,
        available_sites=available_sites,
        available_telescopes=available_telescopes,
        available_modes=available_modes,
        jd_range=jd_range,
        post_jd_range=post_jd_range,
    )
    # The run buttons' enabled/disabled state is JavaScript-driven and reflects
    # the live job state. A cached or back/forward-restored snapshot can show
    # them stuck disabled after a failed run, so never let the browser reuse a
    # stale copy of this page.
    resp.headers["Cache-Control"] = "no-store"
    if missing_run:
        resp.status_code = 404
    return resp


@app.get("/transit-fit", response_class=HTMLResponse)
def transit_fit_page(inst: str = "", date: str = "", target: str = "", site: str = "", telescope: str = "", mode: str = "", run: str = ""):
    db = _db_path()
    inst = inst if inst in fit.FIT_INSTRUMENTS else ""
    date = date if phot.valid_date(date) else ""
    target = (target or "").strip()
    # Multi-site-instrument-only view filters (which site / physical
    # telescope / readout mode's lightcurves to list). Telescope is
    # open-ended (no fixed whitelist) so only its shape is checked.
    site = site.strip().lower()
    if inst not in phot.MULTISITE_INSTRUMENTS or site not in phot.MULTISITE_SITES.get(inst, ()):
        site = ""
    telescope = telescope.strip().lower()
    if inst not in phot.MULTISITE_INSTRUMENTS or not phot.TELESCOPE_RE.match(telescope):
        telescope = ""
    mode = mode.strip().lower()
    if inst not in phot.MULTISITE_MODES or mode not in phot.MULTISITE_MODES.get(inst, ()):
        mode = ""

    run = (run or "").strip()

    # prose filenames, timer result directories, and pipeline job keys all use
    # the target with spaces removed.  Canonicalize the public route the same
    # way so raw obslog names (``HIP 67522``) and discovered product stems
    # (``HIP67522``) cannot create duplicate dropdown entries or URL aliases.
    compact_target = target.replace(" ", "")
    if compact_target != target:
        query = {
            key: value for key, value in (
                ("inst", inst),
                ("date", date),
                ("target", compact_target),
                ("site", site),
                ("telescope", telescope),
                ("mode", mode),
                ("run", run),
            )
            if value
        }
        return RedirectResponse(f"/transit-fit?{urlencode(query)}", status_code=307)
    target = compact_target

    dates: list[str] = []
    targets: list[str] = []
    outputs = None
    csvs = []
    target_params = {}
    csv_sites: list[str] = []
    csv_telescopes: list[str] = []
    csv_modes: list[str] = []
    sel_site = ""
    sel_telescope = ""
    sel_mode = ""
    runs: list = []
    sel_run = ""
    missing_run = ""

    denied = _viewer_denied()
    nights = _night_visibility(denied)
    if inst == EXTERNAL_INSTRUMENT:
        # Uploads have no obslog nights: the nights are the ones holding an
        # upload (#382); each upload is gated by its own record below.
        dates = phot.output_dates(inst)
    elif inst:
        dates = _visible_obsdates(db, inst, denied)
    if inst and date:
        obs_objects = _get_objects(db, inst, date, denied=denied)
        obj_set = set(obs_objects) | set(phot.discovered_targets(inst, date))
        targets = sorted({
            name.replace(" ", "") for name in obj_set if not nights.hidden(inst, date, name)
        })
        if inst == EXTERNAL_INSTRUMENT and denied:
            # An upload has no obslog night to gate it: list a target only
            # when one of its uploads on this date is visible.
            products = _product_visibility(denied)
            targets = [
                t for t in targets
                if any(
                    not products.hidden("photometry", inst, date, t, _photometry_run_of_csv(c))
                    for c in fit.get_csv_lightcurves(inst, date, t)
                )
            ]
    # Issue #144: a hidden target renders like a never-observed name, which
    # has no lightcurves and no runs.
    if inst and date and target and not nights.hidden(inst, date, target):
        import datetime
        rows = []
        products = _product_visibility(denied)
        curves = fit.imported_fit_curves(inst, date, target, run)
        for c in curves or fit.get_csv_lightcurves(inst, date, target):
            if denied and _fit_curve_hidden(products, inst, date, target, c):
                continue
            try:
                mtime = c.stat().st_mtime
                created_at = datetime.datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M:%S')
            except Exception:
                mtime, created_at = 0.0, "Unknown"
            csite, ctelescope, cmode = fit.csv_site_mode(c.name, inst) if inst in phot.MULTISITE_INSTRUMENTS else (None, None, None)
            crun = _photometry_run_of_csv(c)
            # The flare table defaults a new peak time to the middle of the
            # selected data, so each card carries its curve's time span.
            trange = fit.lightcurve_time_range([c])
            rows.append({"path": str(c), "name": c.name, "created_at": created_at,
                         "_mtime": mtime, "_site": csite, "_telescope": ctelescope, "_mode": cmode, "run_id": crun,
                         "t_min": trange[0] if trange else None, "t_max": trange[1] if trange else None})

        # Existing runs (each isolated in its own dir); show one run's results at
        # a time, defaulting to the newest, selectable via the results-run chips.
        # ``run`` unspecified -> newest; ``__legacy__`` -> the legacy single-dir
        # run (run_id ""); an explicit run_id -> that run.
        runs = [
            r for r in fit.list_fit_runs(inst, date, target)
            if not products.hidden("transit_fit", inst, date, target, r.run_id)
        ]
        if inst in phot.MULTISITE_INSTRUMENTS:
            # A multi-site instrument's date+target can hold multiple sites /
            # physical telescopes / readout modes with identical bands. The
            # picker defaults to showing ALL lightcurves (so the user can fit
            # one site/telescope or deliberately combine several); the
            # Site/Telescope/Mode chips optionally narrow the list. The run's
            # identity is derived from whatever is actually selected at launch.
            requested = next((r for r in runs if (r.run_id or "__legacy__") == run), None)
            if requested:
                site = requested.site if requested.site in phot.MULTISITE_SITES.get(inst, ()) else ""
                telescope = requested.telescope if requested.telescope != "mixed" else ""
                mode = requested.mode if requested.mode in phot.MULTISITE_MODES.get(inst, ()) else ""
            raw_target = _resolve_dataset_target(target, obs_objects)
            obs_sites, pairs, _ = _multisite_obslog(db, inst, date, raw_target, denied)
            pairs = set(pairs)
            pairs.update((r["_site"], r["_telescope"]) for r in rows)
            pairs.update((r.site, r.telescope) for r in runs)
            csv_sites = sorted(set(obs_sites) | {s for s, _ in pairs if s in phot.MULTISITE_SITES[inst]})
            sel_site = site
            csv_telescopes = sorted({
                tel for s, tel in pairs if tel and tel != "mixed" and (not site or s == site)
            })
            sel_telescope = telescope
            csv_modes = sorted({
                r["_mode"] for r in rows
                if r["_mode"] and (not sel_site or r["_site"] == sel_site)
                and (not sel_telescope or r["_telescope"] == sel_telescope)
            })
            sel_mode = mode  # "" == all
            rows = [r for r in rows
                    if (not sel_site or r["_site"] == sel_site)
                    and (not sel_telescope or r["_telescope"] == sel_telescope)
                    and (not sel_mode or r["_mode"] == sel_mode)]

        csvs = [{"path": r["path"], "name": r["name"], "created_at": r["created_at"], "run_id": r["run_id"],
                 "selection": rediff_mod.input_selection(pathlib.Path(r["path"]), inst),
                 "t_min": r["t_min"], "t_max": r["t_max"]} for r in rows]

        if inst in phot.MULTISITE_INSTRUMENTS:
            if sel_site:
                runs = [r for r in runs if r.is_legacy or r.site == sel_site or not r.site]
            if sel_telescope:
                runs = [r for r in runs if r.is_legacy or r.telescope == sel_telescope or not r.telescope]
            if sel_mode:
                runs = [r for r in runs if r.is_legacy or r.mode == sel_mode or not r.mode]

        run_ids = {r.run_id for r in runs}
        newest = runs[0].run_id if runs else None

        if not run:
            sel_run = newest
        elif run == "__legacy__":
            sel_run = "" if "" in run_ids else None
        elif run in run_ids:
            sel_run = run
        elif ((_fit_run_dir_exists(inst, date, target, run)
               or _run_has_active_job("transit_fit", inst, date, target, run))
              and not products.hidden("transit_fit", inst, date, target, run)):
            # A queued or running fit may have no result files yet.
            sel_run = run
        else:
            # No such run directory (deleted, or never existed), or one this
            # viewer may not see (as on /photometry): say so rather than
            # silently showing another run under this URL.
            sel_run = None
            missing_run = run

        if sel_run is not None:
            outputs = fit.get_fit_outputs(inst, date, target, run_id=sel_run or None)
            if outputs.get("has_any"):
                saved = fit._read_run_meta(fit.fit_output_dir(inst, date, target, sel_run or None))
                outputs = {**outputs, "input_selections": saved.get("input_selections", {})}
        else:
            outputs = None

    if target:
        target_params = fit.get_target_parameters(target)

    # Collect all runs for this target across all instruments/dates,
    # so "Previous Fit" source options are available regardless of which
    # instrument and date the user currently has selected.
    all_runs: list[dict] = []
    seen_run_keys: set = set()
    all_runs_products = _product_visibility(denied)
    if target:
        import yaml as _yaml
        for inst_name in fit.FIT_INSTRUMENTS:
            candidate_dates = fit.target_fit_dates(inst_name, target)
            if not candidate_dates:
                continue
            # Keep obslog/prose date eligibility without querying unrelated nights.
            inst_dates = set() if inst_name == EXTERNAL_INSTRUMENT else {d["obsdate"] for d in _get_dates(db, inst_name)}
            inst_dates.update(phot.output_dates(inst_name))
            for d in candidate_dates:
                if d not in inst_dates:
                    continue
                previous_runs = fit.list_fit_runs(inst_name, d, target)
                if not previous_runs or nights.hidden(inst_name, d, target):
                    continue
                for r in previous_runs:
                    if all_runs_products.hidden("transit_fit", inst_name, d, target, r.run_id):
                        continue
                    key = (inst_name, d, r.run_id)
                    if key not in seen_run_keys:
                        seen_run_keys.add(key)
                        planets_fitted = "b"
                        try:
                            rdir = fit.fit_output_dir(inst_name, d, target, r.run_id or None)
                            fpath = rdir / "fit.yaml"
                            if fpath.is_file():
                                with open(fpath) as f:
                                    cfg = _yaml.safe_load(f) or {}
                                planets_fitted = str(cfg.get("planets", "b"))
                        except Exception:
                            pass
                        all_runs.append({
                            "run_id": r.run_id,
                            "run_name": r.run_name,
                            "date": d,
                            "inst": inst_name,
                            "planets_fitted": planets_fitted,
                            "site": r.site,
                            "telescope": r.telescope,
                            "mode": r.mode,
                            "is_legacy": r.is_legacy,
                        })
        all_runs.sort(key=lambda r: r["date"], reverse=True)

    runs_json = all_runs
    # "To Target" should land on the same page /targets links to for this
    # star, not a raw/decorated spelling like "TIC110795273.01(TOI7504.01)"
    # -- apply the same override-aware normalization used everywhere else.
    target_norm_name = _normalize_target_name(target, _get_norm_name_overrides(db)) if target else ""
    resp = _render(
        "transit_fit.html",
        instruments=list(fit.FIT_INSTRUMENTS),
        upload_bands=list(lc_upload.BANDS),
        upload_time_systems=list(lc_upload.TIME_SYSTEMS),
        upload_max_bytes=lc_upload.MAX_UPLOAD_BYTES,
        sel_inst=inst, sel_date=date, sel_target=target,
        target_norm_name=target_norm_name,
        sel_site=sel_site, sel_telescope=sel_telescope, sel_mode=sel_mode,
        csv_sites=csv_sites, csv_telescopes=csv_telescopes, csv_modes=csv_modes,
        runs=runs, run_labels=phot.run_chip_labels(runs), sel_run=sel_run,
        run_warnings={r.run_id: (fit.get_fit_outputs(inst, date, target, r.run_id).get("health") or {}).get("warnings", [])
                      for r in runs if len(runs) > 1},
        missing_run=missing_run,
        can_modify_run=_viewer_may_modify_run("transit_fit", inst, date, target, sel_run or ""),
        runs_json=runs_json,
        dates=dates, targets=targets,
        csvs=csvs, outputs=outputs,
        target_params=target_params,
        wiki_url=_wiki_url(inst, target),
    )
    if missing_run:
        resp.status_code = 404
    return resp


_ACTIVE_JOB_STATES = frozenset({"pending", "running", "cancelling"})


def _run_has_active_job(type_: str, inst: str, date: str, target: str, run_id: str) -> bool:
    """Whether the job store holds a queued or running job for this run.

    ``start_run`` and ``start_fit`` return ``queued`` before they create the run
    directory, so a job waiting for a slot or a worker has a row but no files.
    """
    row = get_job_store().get(job_row_key(type_, inst, date, target, run_id))
    return bool(row) and row.get("state") in _ACTIVE_JOB_STATES


def _fit_run_dir_exists(inst: str, date: str, target: str, run_id: str) -> bool:
    """Whether a named fit run's directory is on disk (an invalid id is not)."""
    try:
        return fit.fit_output_dir(inst, date, target, run_id).is_dir()
    except ValueError:
        return False


@transit_fit_router.get("/query-archive")
async def transit_fit_query_archive(target: str, source: str = "nasa", inst: str = "", date: str = "", run_id: str = ""):
    if not (target or "").strip():
        return JSONResponse({"ok": False, "error": "Target name is required"}, status_code=400)

    import urllib.parse
    import csv
    import pathlib
    import re

    target = target.strip()
    # LCO key-project OBJECT names decorate a primary designation with a
    # parenthesized alias, e.g. "TIC245728942.01(TOI5012.01)". Treated as one
    # token, its leading TIC digit run defeats every TOI-number regex below
    # (split_toi grabs the TIC digits as if they were the TOI host number),
    # so every catalog match below is built from this resolved designation
    # instead -- ``target`` itself is kept for display/error messages, where
    # the user's original spelling should still show through.
    query_target = resolve_lco_key_project_name(target)

    def clean_archive_name(value: str) -> str:
        return re.sub(r"[^0-9a-zA-Z]", "", value or "").lower()

    def split_toi(value: str) -> tuple[int | None, int | None]:
        """Split a TOI designation into ``(host number, candidate index)``.

        ``TOI-1404.02`` -> ``(1404, 2)`` and ``toi01404`` -> ``(1404, None)``.
        The candidate index is the only thing distinguishing two planets around
        one star, so it must survive the comparison; int() normalizes the zero
        padding on both halves.
        """
        match = re.search(r'(\d+)(?:\.(\d+))?', value or "")
        if not match:
            return None, None
        sub = match.group(2)
        return int(match.group(1)), (int(sub) if sub is not None else None)

    # The candidate a query resolves to when it names a star, not a planet, and
    # the rank given to a row whose designation carries no candidate index.
    DEFAULT_CANDIDATE = 1
    _UNRANKED_CANDIDATE = 10**6

    def candidate_letter(sub: int | None) -> str:
        """Map a TOI candidate index to a planet letter: ``.01`` -> ``b``."""
        if sub is None or not 1 <= sub <= 25:
            return "b"
        return chr(ord("b") + sub - 1)

    def is_planet_of_lookup_name(clean_planet_name: str) -> bool:
        """Match ``HOST b`` while rejecting arbitrary prefix continuations."""
        return any(
            clean_planet_name.startswith(name)
            and clean_planet_name[len(name):] in set("bcdefgh")
            for name in nasa_lookup_names
            if name
        )

    # NASA's confirmed-planet name may differ from its TOI designation
    # (TOI-179 is HD 18599 b).  Resolve the exact TIC alias so the NASA lookup
    # can cross-match identities without accepting unsafe numeric prefixes.
    # Both the raw and LCO-resolved spellings are included: an un-decorated
    # target cleans to the same string either way, so this only widens
    # matching for the decorated case.
    nasa_lookup_names = {clean_archive_name(target), clean_archive_name(query_target)}
    normalized_target = _normalize_target_name(target)
    resolved_tic_id = ""
    if re.fullmatch(r"TOI\d+", normalized_target):
        resolved_tic_id = _target_tic_id(normalized_target)
        if resolved_tic_id:
            nasa_lookup_names.add(clean_archive_name(f"TIC {resolved_tic_id}"))

    def get_unc(err1, err2):
        if err1 is None and err2 is None:
            return None
        val1 = abs(err1) if err1 is not None else 0.0
        val2 = abs(err2) if err2 is not None else 0.0
        return max(val1, val2)

    def query_local_tois(target: str) -> dict | None:
        csv_path = pathlib.Path(HERE.parent.parent / "data" / "TOIs.csv")
        if not csv_path.is_file():
            return None

        def extract_number(s: str) -> int | None:
            """Extract the numeric part and return as int to normalize leading zeros."""
            match = re.search(r'\d+', s)
            return int(match.group(0)) if match else None

        target_lower = target.lower()
        target_clean = re.sub(r"[^0-9a-zA-Z]", "", target_lower)
        target_num, target_sub = split_toi(target_lower)
        # split_toi pulls the same digits out of "TIC 2876" and "TOI 2876"; a
        # numeric-only comparison can't tell the catalogs apart, and a TIC ID
        # can equal an unrelated star's TOI host number (or vice versa). A
        # query naming its catalog explicitly must stay in that catalog rather
        # than resolving to whichever row the file happens to list first.
        is_tic_query = target_lower.strip().startswith("tic")
        best_row = None
        best_sub = None

        def prefer(row: dict, sub: int | None) -> bool:
            """Track the best star-level match; True once it is settled.

            A query naming a star rather than a planet (a bare host number or a
            TIC ID) resolves to the ``.01`` candidate, never to whichever row the
            file lists first -- TOI-1726 and TOI-1772 store ``.02`` ahead of
            ``.01``. Every host in the catalog has a ``.01``, so the lowest-index
            fallback only guards against a future one that does not.
            """
            nonlocal best_row, best_sub
            if best_row is None or (sub is not None and (best_sub is None or sub < best_sub)):
                best_row, best_sub = row, sub
            return best_sub == DEFAULT_CANDIDATE

        with open(csv_path, mode='r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                row = {k.lower(): v for k, v in row.items()}
                toi = (row.get("toi") or "").strip()
                planet_name = (row.get("planet name") or "").strip()
                tic_id = (row.get("tic id") or "").strip()

                # Match TOI by numeric value (handles leading zeros like toi02688 vs TOI-688)
                if toi:
                    toi_num, toi_sub = split_toi(toi)
                    if not is_tic_query and target_num is not None and toi_num is not None and target_num == toi_num:
                        if target_sub is None:
                            # Bare host number: resolve to the .01 candidate.
                            if prefer(row, toi_sub):
                                break
                        elif target_sub == toi_sub:
                            # An explicit ".NN" must match exactly; a sibling
                            # candidate is a different planet, not a near miss.
                            best_row, best_sub = row, toi_sub
                            break
                        continue
                    # Also try exact prefix match for formats like toi688 or toi-688
                    toi_clean = re.sub(r"[^0-9a-zA-Z]", "", toi.lower())
                    if target_clean == toi_clean or (toi_num and target_clean == f"toi{toi_num}"):
                        best_row, best_sub = row, toi_sub
                        break

                # Match planet name (exact or prefix)
                if planet_name:
                    planet_clean = re.sub(r"[^0-9a-zA-Z]", "", planet_name.lower())
                    if target_clean == planet_clean:
                        best_row = row
                        break

                # Match TIC ID by numeric value. A bare TIC query names a star,
                # not a planet, so it inherits the lowest-candidate rule above --
                # but an explicit ".NN" on the query (e.g. "TIC 12345.02") must
                # still be honored exactly, same as the TOI branch above.
                if tic_id:
                    tic_num = extract_number(tic_id)
                    tic_clean = re.sub(r"[^0-9a-zA-Z]", "", tic_id.lower())
                    matches_tic = (
                        (is_tic_query and target_num is not None and tic_num is not None and target_num == tic_num)
                        or (is_tic_query and target_clean == tic_clean)
                        or (tic_num and target_clean == f"tic{tic_num}")
                    )
                    if matches_tic:
                        toi_sub = split_toi(toi)[1]
                        if target_sub is None:
                            if prefer(row, toi_sub):
                                break
                        elif target_sub == toi_sub:
                            best_row, best_sub = row, toi_sub
                            break
                        continue

        if not best_row:
            return None

        toi_val = best_row.get("toi", "")
        toi_display = f"TOI-{toi_val}" if toi_val else target
        
        teff = _float_or_none(best_row.get("stellar eff temp (k)"))
        teff_err = _float_or_none(best_row.get("stellar eff temp (k) err"))
        logg = _float_or_none(best_row.get("stellar log(g) (cm/s^2)"))
        logg_err = _float_or_none(best_row.get("stellar log(g) (cm/s^2) err"))
        period = _float_or_none(best_row.get("period (days)"))
        period_err = _float_or_none(best_row.get("period (days) err"))
        t0 = _float_or_none(best_row.get("epoch (bjd)"))
        t0_err = _float_or_none(best_row.get("epoch (bjd) err"))
        dur = _float_or_none(best_row.get("duration (hours)"))
        dur_err = _float_or_none(best_row.get("duration (hours) err"))
        
        params = {
            "planets": candidate_letter(split_toi(toi_val)[1]),
            "teff": teff,
            "teff_unc": teff_err,
            "logg": logg,
            "logg_unc": logg_err,
            "feh": "",
            "feh_unc": "",
            "period": period,
            "period_unc": period_err,
            "t0": t0,
            "t0_unc": t0_err,
            "dur": dur,
            "dur_unc": dur_err,
            "ror": "",
            "ror_unc": "",
            "b": "",
            "b_unc": "",
            "st_ref": "TOI Catalog",
            "pl_ref": "TOI Catalog"
        }
        for k, v in params.items():
            if v is None:
                params[k] = ""
        return {"params": params, "pl_name": toi_display}

    def query_local_nasa(target: str) -> dict | None:
        csv_path = pathlib.Path(HERE.parent.parent / "data" / "nexsci_ps.csv")
        if not csv_path.is_file():
            return None
            
        best_row_line = None
        best_score = -1
        
        with open(csv_path, mode='r', encoding='utf-8', errors='ignore') as f:
            header_line = f.readline()
            for line in f:
                parts = line.split(',', 9)
                if len(parts) < 9:
                    continue
                pl_name = parts[0].strip('"')
                hostname = parts[2].strip('"')
                hd_name = parts[3].strip('"')
                hip_name = parts[4].strip('"')
                tic_id = parts[5].strip('"')
                
                pl_clean = clean_archive_name(pl_name)
                host_clean = clean_archive_name(hostname)
                hip_clean = clean_archive_name(hip_name)
                hd_clean = clean_archive_name(hd_name)
                tic_clean = clean_archive_name(tic_id)
                
                score = -1
                if pl_clean in nasa_lookup_names:
                    score = 3
                elif nasa_lookup_names.intersection(
                    (host_clean, hip_clean, hd_clean, tic_clean),
                ):
                    score = 2
                elif is_planet_of_lookup_name(pl_clean):
                    score = 1
                    
                if score > -1:
                    is_default = (parts[8].strip('"') == '1')
                    if score > best_score:
                        best_score = score
                        best_row_line = line
                    elif score == best_score:
                        best_is_default = False
                        if best_row_line:
                            best_parts = best_row_line.split(',', 9)
                            if len(best_parts) > 8:
                                best_is_default = (best_parts[8].strip('"') == '1')
                        if is_default and not best_is_default:
                            best_row_line = line
                            
                    if best_score >= 2 and is_default:
                        break
                        
        if not best_row_line:
            return None
            
        import csv
        header = [h.strip('"') for h in next(csv.reader([header_line]))]
        row_values = next(csv.reader([best_row_line]))
        best_row = dict(zip(header, row_values))

        pl_name = best_row.get("pl_name", "")
        planets = "b"
        if pl_name and len(pl_name) > 2 and pl_name[-2] == " ":
            planets = pl_name[-1]
            
        params = {
            "planets": planets,
            "teff": _float_or_none(best_row.get("st_teff")),
            "teff_unc": get_unc(_float_or_none(best_row.get("st_tefferr1")), _float_or_none(best_row.get("st_tefferr2"))),
            "logg": _float_or_none(best_row.get("st_logg")),
            "logg_unc": get_unc(_float_or_none(best_row.get("st_loggerr1")), _float_or_none(best_row.get("st_loggerr2"))),
            "feh": _float_or_none(best_row.get("st_met")),
            "feh_unc": get_unc(_float_or_none(best_row.get("st_meterr1")), _float_or_none(best_row.get("st_meterr2"))),
            "period": _float_or_none(best_row.get("pl_orbper")),
            "period_unc": get_unc(_float_or_none(best_row.get("pl_orbpererr1")), _float_or_none(best_row.get("pl_orbpererr2"))),
            "t0": _float_or_none(best_row.get("pl_tranmid")),
            "t0_unc": get_unc(_float_or_none(best_row.get("pl_tranmiderr1")), _float_or_none(best_row.get("pl_tranmiderr2"))),
            "dur": _float_or_none(best_row.get("pl_trandur")),
            "dur_unc": get_unc(_float_or_none(best_row.get("pl_trandurerr1")), _float_or_none(best_row.get("pl_trandurerr2"))),
            "ror": _float_or_none(best_row.get("pl_ratror")),
            "ror_unc": get_unc(_float_or_none(best_row.get("pl_ratrorerr1")), _float_or_none(best_row.get("pl_ratrorerr2"))),
            "b": _float_or_none(best_row.get("pl_imppar")),
            "b_unc": get_unc(_float_or_none(best_row.get("pl_impparerr1")), _float_or_none(best_row.get("pl_impparerr2"))),
            "st_ref": best_row.get("st_refname") or "",
            "pl_ref": best_row.get("pl_refname") or ""
        }
        for k, v in params.items():
            if v is None:
                params[k] = ""
        return {"params": params, "pl_name": pl_name}

    if source == "previous":
        if not inst or not date:
            return JSONResponse({"ok": False, "error": "inst and date are required for previous fit source"}, status_code=400)

        import yaml
        from muscat_db.transit_fit import list_fit_runs, fit_output_dir

        products = _product_visibility()
        runs = [
            r for r in list_fit_runs(inst, date, target)
            if not products.hidden("transit_fit", inst, date, target, r.run_id)
        ]
        if not runs:
            return JSONResponse({"ok": False, "error": f"No previous fit runs found for {target} at {inst}/{date}"})

        selected_run_id = run_id or runs[0].run_id
        matched = [r for r in runs if r.run_id == selected_run_id]
        if not matched:
            return JSONResponse({"ok": False, "error": f"Run {selected_run_id!r} not found for {target} at {inst}/{date}"})
        rdir = fit_output_dir(inst, date, target, selected_run_id or None)

        sys_cfg = {}
        sys_yaml = rdir / "sys.yaml"
        if sys_yaml.is_file():
            with open(sys_yaml) as f:
                sys_cfg = yaml.safe_load(f) or {}

        summary_rows: dict[str, dict] = {}
        summary_csv = rdir / "out" / "summary.csv"
        if summary_csv.is_file():
            with open(summary_csv, newline="") as f:
                reader = csv.reader(f)
                headers = next(reader)
                headers[0] = "parameter"
                for row in reader:
                    if not row:
                        continue
                    rd = dict(zip(headers, row))
                    param = rd.get("parameter", "")
                    if "[" not in param or not param.endswith("]"):
                        continue
                    base, _, idx_str = param[:-1].partition("[")
                    try:
                        idx = int(idx_str)
                    except ValueError:
                        continue
                    if idx == 0:
                        summary_rows[base] = rd

        star_cfg = sys_cfg.get("star", {})
        planets_cfg = sys_cfg.get("planets", {})
        pl_key = next(iter(planets_cfg)) if planets_cfg else "b"
        pl_cfg = planets_cfg.get(pl_key, {})

        def _f(v, default=None):
            try:
                return float(v)
            except (TypeError, ValueError):
                return default

        ref_time = None
        log_file = rdir / "timer-fit.log"
        if log_file.is_file():
            with open(log_file) as lf:
                for line in lf:
                    if "ref. time:" in line:
                        try:
                            ref_time = int(line.split("ref. time:")[-1].strip())
                        except ValueError:
                            ref_time = None
                        break

        t0_r = summary_rows.get("t0", {})
        dur_r = summary_rows.get("dur", {})
        ror_r = summary_rows.get("ror", {})
        b_r = summary_rows.get("b", {})

        def _fp(cfg_key, fitted_row):
            val = _f(fitted_row.get("mean")) if fitted_row else (_f(pl_cfg.get(cfg_key, [None])[0]) if isinstance(pl_cfg.get(cfg_key), list) else None)
            unc = _f(fitted_row.get("sd")) if fitted_row else (_f(pl_cfg.get(cfg_key, [None, None])[1]) if isinstance(pl_cfg.get(cfg_key), list) else None)
            return val, unc

        period_pair = pl_cfg.get("period", [None, None])

        def _scalar(key):
            v = star_cfg.get(key)
            return _f(v[0]) if isinstance(v, list) and v else None

        def _unc(key):
            v = star_cfg.get(key)
            return _f(v[1]) if isinstance(v, list) and len(v) > 1 else None

        params = {
            "planets": pl_key,
            "teff": _scalar("teff"),
            "teff_unc": _unc("teff"),
            "logg": _scalar("logg"),
            "logg_unc": _unc("logg"),
            "feh": _scalar("feh"),
            "feh_unc": _unc("feh"),
            "period": _f(period_pair[0]),
            "period_unc": _f(period_pair[1]),
            "t0": (_f(t0_r.get("mean")) + ref_time) if (ref_time is not None and t0_r) else _f(t0_r.get("mean")),
            "t0_unc": _f(t0_r.get("sd")),
            "dur": _f(dur_r.get("mean")) * 24.0 if dur_r else None,
            "dur_unc": _f(dur_r.get("sd")) * 24.0 if dur_r else None,
            "ror": _f(ror_r.get("mean")),
            "ror_unc": _f(ror_r.get("sd")),
            "b": _f(b_r.get("mean")),
            "b_unc": _f(b_r.get("sd")),
            "st_ref": "Previous Fit",
            "pl_ref": "Previous Fit",
        }
        for k, v in params.items():
            if v is None:
                params[k] = ""

        return JSONResponse({"ok": True, "params": params, "pl_name": target, "stored_run_id": selected_run_id})

    urlopen_is_mocked = hasattr(_async_get, "called")

    if source == "toi":
        if not urlopen_is_mocked:
            local_res = query_local_tois(target)
            if local_res:
                return JSONResponse({"ok": True, **local_res})

        cols = [
            "toi", "toidisplay",
            "st_teff", "st_tefferr1", "st_tefferr2",
            "st_logg", "st_loggerr1", "st_loggerr2",
            "pl_orbper", "pl_orbpererr1", "pl_orbpererr2",
            "pl_tranmid", "pl_tranmiderr1", "pl_tranmiderr2",
            "pl_trandurh", "pl_trandurherr1", "pl_trandurherr2",
        ]
        col_str = ", ".join(cols)

        clean_target = query_target.replace("TOI", "").replace("toi", "").replace("-", "").replace(" ", "").lstrip("0").split(".")[0].strip()
        target_lit = _adql_literal(clean_target)
        target_like = _adql_literal(f"%{query_target}%")
        clean_like = _adql_literal(f"%{clean_target}%")

        # ``clean_target`` deliberately drops the ".NN" so the host number can
        # drive the LIKE fallbacks, but a query naming one candidate must not be
        # answerable by a sibling planet of the same star.  Rebuild the canonical
        # designation and both narrow the query and harden the scoring with it.
        toi_host, toi_sub = split_toi(query_target)
        exact_toi = f"{toi_host}.{toi_sub:02d}" if toi_host is not None and toi_sub is not None else ""

        if exact_toi:
            q = (
                f"SELECT {col_str} FROM toi WHERE toi = {_adql_literal(exact_toi)}"
                f" OR toidisplay LIKE {_adql_literal(f'%{exact_toi}%')}"
            )
        else:
            q = f"SELECT {col_str} FROM toi WHERE toi = {target_lit} OR toidisplay LIKE {target_like} OR toi LIKE {clean_like}"
        data = []
        url = 'https://exoplanetarchive.ipac.caltech.edu/TAP/sync?' + urllib.parse.urlencode({'query': q, 'format': 'json'})
        try:
            response = await _async_get(url, headers={'User-Agent': 'Mozilla/5.0'})
            res = response.json()
            if res:
                # Sort to prioritize: toi = clean_target (3), toidisplay LIKE target (2), toi LIKE clean_target (1)
                best_row = None
                best_key = None
                for row in res:
                    r_toi = str(row.get("toi", "")).strip()
                    r_toidisplay = str(row.get("toidisplay", "")).strip()

                    score = -1
                    if exact_toi:
                        # Only the named candidate qualifies; a LIKE hit on a
                        # sibling stays unscored and is discarded below.
                        if split_toi(r_toi) == (toi_host, toi_sub):
                            score = 3
                    elif r_toi == clean_target:
                        score = 3
                    elif query_target.lower() in r_toidisplay.lower():
                        score = 2
                    elif clean_target in r_toi:
                        score = 1

                    if score < 0:
                        continue

                    # A star-level LIKE scores every candidate of the host alike,
                    # so break the tie on the candidate index rather than on the
                    # order the archive happened to return the rows in.
                    r_sub = split_toi(r_toi)[1]
                    key = (score, -(r_sub if r_sub is not None else _UNRANKED_CANDIDATE))
                    if best_key is None or key > best_key:
                        best_key, best_row = key, row
                if best_row:
                    data = [best_row]
        except Exception:
            pass

        if not data:
            return JSONResponse({"ok": False, "error": f"No parameters found for target '{target}' in TOI Catalog."})

        row = data[0]
        toi_display = row.get("toidisplay", "")
        pl_name = toi_display or target

        params = {
            "planets": candidate_letter(split_toi(str(row.get("toi", "")))[1]),
            "teff": row.get("st_teff"),
            "teff_unc": get_unc(row.get("st_tefferr1"), row.get("st_tefferr2")),
            "logg": row.get("st_logg"),
            "logg_unc": get_unc(row.get("st_loggerr1"), row.get("st_loggerr2")),
            "feh": "",
            "feh_unc": "",
            "period": row.get("pl_orbper"),
            "period_unc": get_unc(row.get("pl_orbpererr1"), row.get("pl_orbpererr2")),
            "t0": row.get("pl_tranmid"),
            "t0_unc": get_unc(row.get("pl_tranmiderr1"), row.get("pl_tranmiderr2")),
            "dur": row.get("pl_trandurh") if row.get("pl_trandurh") is not None else None,
            "dur_unc": get_unc(row.get("pl_trandurherr1"), row.get("pl_trandurherr2")),
            "ror": "",
            "ror_unc": "",
            "b": "",
            "b_unc": "",
            "st_ref": "TOI Catalog",
            "pl_ref": "TOI Catalog"
        }

        for k, v in params.items():
            if v is None:
                params[k] = ""

        return JSONResponse({"ok": True, "params": params, "pl_name": pl_name})

    else:
        if not urlopen_is_mocked:
            local_res = query_local_nasa(target)
            if local_res:
                return JSONResponse({"ok": True, **local_res})

        cols = [
            "pl_name", "hostname", "hip_name", "hd_name", "tic_id",
            "st_teff", "st_tefferr1", "st_tefferr2",
            "st_logg", "st_loggerr1", "st_loggerr2",
            "st_met", "st_meterr1", "st_meterr2",
            "pl_orbper", "pl_orbpererr1", "pl_orbpererr2",
            "pl_tranmid", "pl_tranmiderr1", "pl_tranmiderr2",
            "pl_trandur", "pl_trandurerr1", "pl_trandurerr2",
            "pl_ratror", "pl_ratrorerr1", "pl_ratrorerr2",
            "pl_imppar", "pl_impparerr1", "pl_impparerr2",
            "st_teff_reflink", "pl_orbper_reflink"
        ]
        col_str = ", ".join(cols)

        norm_target = re.sub(r'^([A-Za-z]+)(\d)', r'\1 \2', query_target)

        target_lit = _adql_literal(query_target)
        target_like = _adql_literal(f"%{query_target}%")
        conditions = [
            f"pl_name = {target_lit}",
            f"hostname = {target_lit}",
            f"hip_name = {target_lit}",
            f"hd_name = {target_lit}",
            f"pl_name LIKE {target_like}",
            f"hostname LIKE {target_like}",
            f"hip_name LIKE {target_like}",
            f"hd_name LIKE {target_like}"
        ]
        if norm_target != query_target:
            norm_lit = _adql_literal(norm_target)
            conditions.extend([
                f"hostname = {norm_lit}",
                f"hip_name = {norm_lit}",
                f"hd_name = {norm_lit}"
            ])
        if resolved_tic_id:
            conditions.append(f"tic_id = {_adql_literal(f'TIC {resolved_tic_id}')}")

        q = f"SELECT {col_str} FROM pscomppars WHERE " + " OR ".join(conditions)

        data = []
        url = 'https://exoplanetarchive.ipac.caltech.edu/TAP/sync?' + urllib.parse.urlencode({'query': q, 'format': 'json'})
        try:
            response = await _async_get(url, headers={'User-Agent': 'Mozilla/5.0'})
            res = response.json()
            if res:
                # Score and rank matching rows in memory
                best_row = None
                best_score = -1

                for row in res:
                    pl_name = (row.get("pl_name") or "").strip()
                    hostname = (row.get("hostname") or "").strip()
                    hip_name = (row.get("hip_name") or "").strip()
                    hd_name = (row.get("hd_name") or "").strip()
                    tic_id = (row.get("tic_id") or "").strip()

                    pl_clean = clean_archive_name(pl_name)
                    host_clean = clean_archive_name(hostname)
                    hip_clean = clean_archive_name(hip_name)
                    hd_clean = clean_archive_name(hd_name)
                    tic_clean = clean_archive_name(tic_id)

                    score = -1
                    if pl_clean in nasa_lookup_names:
                        score = 3
                    elif nasa_lookup_names.intersection(
                        (host_clean, hip_clean, hd_clean, tic_clean),
                    ):
                        score = 2
                    elif is_planet_of_lookup_name(pl_clean):
                        score = 1

                    if score > best_score:
                        best_score = score
                        best_row = row

                if best_row:
                    data = [best_row]
        except Exception:
            pass

        if not data:
            return JSONResponse({"ok": False, "error": f"No parameters found for target '{target}' in Exoplanet Archive."})

        row = data[0]

        pl_name = row.get("pl_name", "")
        planets = "b"
        if pl_name and len(pl_name) > 2 and pl_name[-2] == " ":
            planets = pl_name[-1]

        params = {
            "planets": planets,
            "teff": row.get("st_teff"),
            "teff_unc": get_unc(row.get("st_tefferr1"), row.get("st_tefferr2")),
            "logg": row.get("st_logg"),
            "logg_unc": get_unc(row.get("st_loggerr1"), row.get("st_loggerr2")),
            "feh": row.get("st_met"),
            "feh_unc": get_unc(row.get("st_meterr1"), row.get("st_meterr2")),
            "period": row.get("pl_orbper"),
            "period_unc": get_unc(row.get("pl_orbpererr1"), row.get("pl_orbpererr2")),
            "t0": row.get("pl_tranmid"),
            "t0_unc": get_unc(row.get("pl_tranmiderr1"), row.get("pl_tranmiderr2")),
            "dur": row.get("pl_trandur") if row.get("pl_trandur") is not None else None,
            "dur_unc": get_unc(row.get("pl_trandurerr1"), row.get("pl_trandurerr2")),
            "ror": row.get("pl_ratror"),
            "ror_unc": get_unc(row.get("pl_ratrorerr1"), row.get("pl_ratrorerr2")),
            "b": row.get("pl_imppar"),
            "b_unc": get_unc(row.get("pl_impparerr1"), row.get("pl_impparerr2")),
            "st_ref": row.get("st_teff_reflink") or "",
            "pl_ref": row.get("pl_orbper_reflink") or ""
        }

        for k, v in params.items():
            if v is None:
                params[k] = ""

        return JSONResponse({"ok": True, "params": params, "pl_name": pl_name})


def _upload_file(payload: dict, key: str, *, required: bool) -> tuple[str, bytes] | None:
    """``(name, bytes)`` of one uploaded file sent as ``{name, content_b64}``."""
    entry = payload.get(key)
    if entry is None and not required:
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("content_b64"), str):
        raise lc_upload.UploadError(f"{key}: send the file as {{name, content_b64}}")
    encoded = entry["content_b64"]
    # base64 is 4/3 the size of the file: refuse before decoding a huge body.
    if len(encoded) > (lc_upload.MAX_UPLOAD_BYTES * 4) // 3 + 4:
        raise lc_upload.UploadError(
            f"{key}: file is larger than {lc_upload.MAX_UPLOAD_BYTES // (1024 * 1024)} MB"
        )
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise lc_upload.UploadError(f"{key}: content is not valid base64") from None
    return str(entry.get("name") or ""), data


def _upload_refused(exc: lc_upload.UploadError, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


class _UploadTooLarge(lc_upload.UploadError):
    pass


async def _upload_payload(request: Request) -> dict:
    """The JSON body of an upload request, read with a size cap.

    The cap is checked before anything is parsed: against the declared
    ``Content-Length``, then while streaming, so a body without one cannot
    get past it either. nginx caps bodies too, but a dev server has no nginx.
    """
    limit = lc_upload.MAX_REQUEST_BYTES
    too_large = _UploadTooLarge(
        f"the upload is larger than {lc_upload.MAX_UPLOAD_BYTES // (1024 * 1024)} MB per file"
    )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise too_large
        chunks.append(chunk)
    try:
        payload = json.loads(b"".join(chunks))
    except ValueError:
        raise lc_upload.UploadError("the request body is not JSON") from None
    if not isinstance(payload, dict):
        raise lc_upload.UploadError("the request body must be a JSON object")
    return payload


@lc_upload_router.post("/inspect")
async def lc_upload_inspect(request: Request):
    """The columns of an uploaded table, for the mapping form (#382).
    Nothing is stored."""
    try:
        payload = await _upload_payload(request)
    except _UploadTooLarge as exc:
        return _upload_refused(exc, 413)
    except lc_upload.UploadError as exc:
        return _upload_refused(exc)
    return await asyncio.to_thread(_lc_upload_inspect, payload)


def _lc_upload_inspect(payload: dict) -> JSONResponse:
    try:
        name, data = _upload_file(payload, "file", required=True)
        table = lc_upload.parse_table(name or "upload", data)
    except lc_upload.UploadError as exc:
        return _upload_refused(exc)
    return JSONResponse({"ok": True, **lc_upload.describe(table)})


@lc_upload_router.post("/save")
async def lc_upload_save(request: Request):
    """Store an uploaded light curve as an ``external`` product (#382).

    Every refusal is a 400 (413 for an oversized body) naming the reason;
    nothing is written then.
    """
    try:
        payload = await _upload_payload(request)
    except _UploadTooLarge as exc:
        return _upload_refused(exc, 413)
    except lc_upload.UploadError as exc:
        return _upload_refused(exc)
    # Parsing and writing are blocking: keep them off the event loop.
    return await asyncio.to_thread(_lc_upload_save, request, payload)


def _lc_upload_save(request: Request, payload: dict) -> JSONResponse:
    target = str(payload.get("target") or "").strip()
    # An upload is filed under a target and seen by whoever may see that target
    # (#382), so only such a viewer may add one. Unobserved targets use team
    # membership or an explicit target grant, without bypassing observed data.
    if not _night_visibility().target_visible(target, request.state.user):
        return _upload_refused(
            lc_upload.UploadError(f"you may not upload under target {target!r}"), 403
        )
    products = _product_visibility()
    try:
        primary_name, primary_data = _upload_file(payload, "primary", required=True)
        ancillary = _upload_file(payload, "ancillary", required=False)
        result = lc_upload.save_upload(
            target=target,
            date=str(payload.get("date") or "").strip(),
            band=str(payload.get("band") or "").strip(),
            facility=payload.get("facility"),
            mapping=lc_upload.Mapping.from_payload(payload.get("mapping")),
            primary_name=primary_name,
            primary_data=primary_data,
            ancillary_name=ancillary[0] if ancillary else None,
            ancillary_data=ancillary[1] if ancillary else None,
            author=request.state.user,
            can_see=lambda date, tgt, run: not products.hidden(
                "photometry", EXTERNAL_INSTRUMENT, date, tgt, run
            ),
        )
    except lc_upload.UploadError as exc:
        return _upload_refused(exc)
    logger.info(
        "light curve uploaded by %s: %s/%s/%s/%s",
        request.state.user or "-", result["inst"], result["date"], result["target"], result["run_id"],
    )
    return JSONResponse({"ok": True, **result})


@lc_upload_router.post("/delete")
def lc_upload_delete(request: Request, payload: dict = Body(...)):
    """Remove an uploaded light curve so a mistaken one (wrong mapping, band,
    night or target) can be uploaded again (#382). Only uploads are deletable
    here, by their uploader, a group-mate or an admin, like any other run."""
    date = str(payload.get("date") or "").strip()
    target = str(payload.get("target") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    try:
        lc_upload.validate_component_bytes(target, "target")
        lc_upload.validate_component_bytes(run_id, "run id")
    except lc_upload.UploadError as exc:
        return _upload_refused(exc)
    if not run_id.startswith(lc_upload.RUN_PREFIX):
        return _upload_refused(lc_upload.UploadError("only an uploaded light curve can be deleted here"))
    if not phot.valid_date(date) or not target:
        return _upload_refused(lc_upload.UploadError("date and target are required"))
    _require_visible_run("photometry", EXTERNAL_INSTRUMENT, date, target, run_id)
    try:
        exists = phot.run_output_dir(EXTERNAL_INSTRUMENT, date, target, run_id).is_dir()
    except ValueError:
        exists = False
    if not exists:
        raise HTTPException(404, f"upload {run_id!r} not found")
    owner = _require_may_modify_run(
        "photometry", EXTERNAL_INSTRUMENT, date, target, run_id, action="delete"
    )
    result = phot.delete_reduction(EXTERNAL_INSTRUMENT, date, target, run_id=run_id)
    if not result.get("ok"):
        return JSONResponse(result, status_code=400)
    _record_run_change("delete", "photometry", EXTERNAL_INSTRUMENT, date, target, run_id, owner)
    return JSONResponse(result)


@transit_fit_router.get("/status", response_model=fit_api.FitJobStatus)
def transit_fit_status(inst: str, date: str, target: str, run: str = ""):
    fit.sync_jobs()
    if _run_hidden("transit_fit", inst, date, target, (run or "").strip()):
        return phot_api.response(fit_api.FitJobStatus, dict(_NO_JOB_STATUS))
    return phot_api.response(fit_api.FitJobStatus, fit.job_status(inst, date, target, run_id=(run or "").strip()))


@transit_fit_router.get("/outputs", response_model=fit_api.FitOutputsResponse)
def transit_fit_outputs(inst: str, date: str, target: str, run: str = ""):
    """The data behind the results page as JSON (plots, summary rows,
    detection SNR), so scripts get it without scraping the page. A hidden run
    reads as empty, as it does for ``/status``."""
    run_id = (run or "").strip()
    if _run_hidden("transit_fit", inst, date, target, run_id):
        return phot_api.response(fit_api.FitOutputsResponse, {"ok": True, "outputs": fit.empty_fit_outputs()})
    outputs = fit.get_fit_outputs(inst, date, target, run_id=run_id or None)
    return phot_api.response(fit_api.FitOutputsResponse, {"ok": True, "outputs": outputs})


@transit_fit_router.get("/log-stream")
async def transit_fit_log_stream(request: Request, inst: str, date: str, target: str, run: str = ""):
    """SSE counterpart to ``/status`` (architecture issue #51, step 4)."""
    run_id = (run or "").strip()
    hidden = await asyncio.to_thread(_run_hidden, "transit_fit", inst, date, target, run_id)
    return _sse_response(_sse_job_stream(
        request,
        lambda: dict(_NO_JOB_STATUS) if hidden else fit.job_status(inst, date, target, run_id=run_id),
    ))


@transit_fit_router.post("/run", response_model=fit_api.FitActionResponse,
                         responses={400: {"model": fit_api.FitActionResponse},
                                    429: {"model": fit_api.FitActionResponse}})
def transit_fit_run(request: Request, payload: fit_api.FitRunRequest):
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    options = payload.get("options") or {}
    test_run = bool(payload.get("test_run", False))
    selected_csvs = payload.get("selected_csvs") if "selected_csvs" in payload else None
    user_name = request.state.user
    _require_visible_night(inst, date, target)
    selected_csvs = _restrict_csv_selection(inst, date, target, selected_csvs)
    guard = _ReplaceGuard("transit_fit", inst, date, target, _confirm_of(payload))
    result = fit.start_fit(inst, date, target, options, test_run=test_run, selected_csvs=selected_csvs, user_name=user_name,
                           authorize_run=guard)
    result = guard.after(result)
    # 429 when a per-user job cap refused the launch (issue #265), 400 otherwise.
    status = 200 if result.get("ok") else 429 if result.get("limit_exceeded") else 400
    return phot_api.response(fit_api.FitActionResponse, result, status_code=status)


@transit_fit_router.post("/logp", response_model=fit_api.FitLogpResponse,
                         responses={400: {"model": fit_api.FitLogpResponse}})
def transit_fit_logp(payload: fit_api.FitLogpRequest):
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    options = payload.get("options") or {}
    selected_csvs = payload.get("selected_csvs") if "selected_csvs" in payload else None
    _require_visible_night(inst, date, target)
    selected_csvs = _restrict_csv_selection(inst, date, target, selected_csvs)
    result = fit.compute_logp(inst, date, target, options, selected_csvs=selected_csvs)
    return phot_api.response(fit_api.FitLogpResponse, result, status_code=200 if result.get("ok") else 400)


@transit_fit_router.post("/cancel", response_model=fit_api.FitActionResponse,
                         responses={400: {"model": fit_api.FitActionResponse}})
def transit_fit_cancel(payload: fit_api.FitCancelRequest):
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    run_id = (payload.get("run_id") or payload.get("run") or "").strip()
    _require_visible_run("transit_fit", inst, date, target, run_id)
    owner = _require_may_modify_run("transit_fit", inst, date, target, run_id, action="cancel")
    result = fit.cancel_fit(inst, date, target, run_id=run_id)
    if not result.get("ok"):
        return phot_api.response(fit_api.FitActionResponse, result, status_code=400)
    _record_run_change("cancel", "transit_fit", inst, date, target, run_id, owner)
    return phot_api.response(fit_api.FitActionResponse, result)


@transit_fit_router.post("/delete", response_model=fit_api.FitActionResponse,
                         responses={400: {"model": fit_api.FitActionResponse},
                                    500: {"model": fit_api.FitActionResponse}})
def transit_fit_delete(payload: fit_api.FitDeleteRequest):
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    run_id = (payload.get("run_id") or "").strip()
    if inst not in fit.FIT_INSTRUMENTS:
        return phot_api.response(fit_api.FitActionResponse, {"ok": False, "error": "unknown instrument"}, status_code=400)
    if not phot.valid_date(date):
        return phot_api.response(fit_api.FitActionResponse, {"ok": False, "error": "invalid date"}, status_code=400)
    if not (target or "").strip():
        return phot_api.response(fit_api.FitActionResponse, {"ok": False, "error": "target is required"}, status_code=400)
    _require_visible_run("transit_fit", inst, date, target, run_id)
    owner = _require_may_modify_run("transit_fit", inst, date, target, run_id, action="delete")
    result = fit.delete_fit(inst, date, target, run_id=run_id)
    if result.get("ok"):
        _record_run_change("delete", "transit_fit", inst, date, target, run_id, owner)
    return phot_api.response(fit_api.FitActionResponse, result, status_code=500 if result.get("delete_failed") else 200)


# Types the transit-fit page links to or offers for download. FileResponse would
# otherwise guess a type from the extension, so an .html or .svg the engine
# wrote into a run directory would render on the app's own origin. Text-like
# types are served as text/plain; configuration links are inspection views, and
# the explicit download links stay separate.
_TRANSIT_FILE_TYPES = {
    ".png": "image/png",
    ".gif": "image/gif",
    ".csv": "text/csv; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".yaml": "text/plain; charset=utf-8",
    ".yml": "text/plain; charset=utf-8",
    ".npz": "application/octet-stream",
}


def _transit_file_media(path: pathlib.Path) -> tuple[str, bool]:
    """``(media_type, as_attachment)`` for a transit-fit output file: the
    allow-listed type for known extensions, an attachment download for the rest."""
    known = _TRANSIT_FILE_TYPES.get(path.suffix.lower())
    if known is None:
        return "application/octet-stream", True
    return known, False


def _serve_transit_file(inst: str, date: str, target: str, name: str, run_id: str | None):
    if inst not in fit.FIT_INSTRUMENTS or not phot.valid_date(date):
        raise HTTPException(404, "invalid parameters")
    if ".." in name or "/" in name:
        raise HTTPException(400, "invalid filename")
    if run_id and (".." in run_id or "/" in run_id):
        raise HTTPException(400, "invalid run id")

    try:
        rdir = fit.fit_output_dir(inst, date, target, run_id or None)
    except ValueError:
        raise HTTPException(400, "invalid target")
    if _run_hidden("transit_fit", inst, date, target, run_id or ""):
        raise HTTPException(404, "file not found")
    out_dir = rdir / "out"

    # ``name`` is already sanitized above (no "/" or ".."), so it can only
    # resolve to a direct child of out_dir or rdir. Serve any output file
    # found there (PNG plots, summary.csv, *.yaml, logs, etc.).
    path = out_dir / name
    if not path.is_file():
        path = rdir / name
    if not path.is_file():
        raise HTTPException(404, "file not found")
    media_type, attachment = _transit_file_media(path)
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "X-Content-Type-Options": "nosniff",
    }
    if attachment:
        headers["Content-Disposition"] = "attachment"
    return FileResponse(str(path), media_type=media_type, headers=headers)


@transit_fit_router.get("/file/{inst}/{date}/{target}/run/{run_id}/{name}")
def transit_fit_file_run(inst: str, date: str, target: str, run_id: str, name: str):
    return _serve_transit_file(inst, date, target, name, run_id)


@transit_fit_router.get("/file/{inst}/{date}/{target}/{name}")
def transit_fit_file(inst: str, date: str, target: str, name: str):
    # Legacy single-dir fits (run_id="").
    return _serve_transit_file(inst, date, target, name, None)


def _create_zip_response(files_to_zip: list[tuple[pathlib.Path, str]], archive_name: str) -> FileResponse:
    import hashlib
    import shutil
    import zipfile

    files = [(path, arcname) for path, arcname in files_to_zip if path.is_file()]
    if not files:
        raise HTTPException(404, "no output files found")
    if len(files) > _ZIP_MAX_FILES:
        raise HTTPException(413, f"archive contains more than {_ZIP_MAX_FILES} files")
    if len({arcname for _path, arcname in files}) != len(files):
        raise HTTPException(400, "archive contains duplicate output names")

    manifest = []
    total_bytes = 0
    for path, arcname in files:
        stat = path.stat()
        total_bytes += stat.st_size
        manifest.append((str(path.resolve()), arcname, stat.st_size, stat.st_mtime_ns))
    if total_bytes > _ZIP_MAX_INPUT_BYTES:
        raise HTTPException(
            413,
            f"archive input is {total_bytes} bytes; limit is {_ZIP_MAX_INPUT_BYTES} bytes",
        )

    tmp_dir = pathlib.Path(phot.prose_tmpdir())
    tmp_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for cached in tmp_dir.glob("muscat-archive-*.zip"):
        try:
            if now - cached.stat().st_mtime > _ZIP_CACHE_TTL_S:
                cached.unlink()
        except OSError:
            logger.debug("failed to prune ZIP cache entry %s", cached, exc_info=True)

    fingerprint = hashlib.sha256(
        json.dumps(manifest, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    cache_path = tmp_dir / f"muscat-archive-{fingerprint}.zip"
    if cache_path.is_file():
        return FileResponse(str(cache_path), media_type="application/zip", filename=archive_name)

    if not _ZIP_BUILD_SLOTS.acquire(blocking=False):
        raise HTTPException(429, "another archive is being generated; retry shortly")

    try:
        if cache_path.is_file():
            return FileResponse(str(cache_path), media_type="application/zip", filename=archive_name)
        free_bytes = shutil.disk_usage(tmp_dir).free
        zip_overhead = max(1 << 20, len(files) * 512)
        required_bytes = total_bytes + zip_overhead + _ZIP_FREE_RESERVE_BYTES
        if free_bytes < required_bytes:
            raise HTTPException(
                507,
                f"insufficient temporary disk space: need {required_bytes} bytes, have {free_bytes}",
            )
        part_path = cache_path.with_suffix(".zip.part")
        try:
            # Most pipeline outputs are already compressed (NPZ, PNG, gzip).
            # ZIP_STORED avoids spending CPU recompressing them and makes the
            # free-space budget an exact upper bound.
            with zipfile.ZipFile(part_path, "w", zipfile.ZIP_STORED, allowZip64=True) as zip_file:
                for filepath, arcname in files:
                    zip_file.write(filepath, arcname)
            part_path.replace(cache_path)
        finally:
            part_path.unlink(missing_ok=True)
    except HTTPException:
        raise
    except Exception:
        # The exception text can carry absolute server paths; keep it in the log.
        logger.exception("failed to create zip archive %s", archive_name)
        raise HTTPException(500, "failed to create zip archive")
    finally:
        _ZIP_BUILD_SLOTS.release()

    return FileResponse(
        str(cache_path),
        media_type="application/zip",
        filename=archive_name,
    )


def _transit_fit_download_all(inst: str, date: str, target: str, run_id: str | None):
    if inst not in fit.FIT_INSTRUMENTS or not phot.valid_date(date):
        raise HTTPException(400, "invalid parameters")
    if run_id and (".." in run_id or "/" in run_id):
        raise HTTPException(400, "invalid run id")

    try:
        rdir = fit.fit_output_dir(inst, date, target, run_id or None)
    except ValueError:
        raise HTTPException(400, "invalid target")

    if not rdir.is_dir() or _run_hidden("transit_fit", inst, date, target, run_id or ""):
        raise HTTPException(404, "no fit directory found")

    files_to_zip = []
    if run_id:
        # Zip all files recursively
        for p in rdir.rglob("*"):
            if p.is_file():
                files_to_zip.append((p, str(p.relative_to(rdir))))
    else:
        # Legacy run: only include files directly in rdir and in rdir / "out"
        for p in rdir.iterdir():
            if p.is_file():
                files_to_zip.append((p, p.name))
        out_dir = rdir / "out"
        if out_dir.is_dir():
            for p in out_dir.iterdir():
                if p.is_file():
                    files_to_zip.append((p, f"out/{p.name}"))

    if not files_to_zip:
        raise HTTPException(404, "no files to download")

    archive_name = f"{target.replace(' ', '')}_fit_{date}"
    if run_id:
        archive_name += f"_{run_id}"
    archive_name += ".zip"

    return _create_zip_response(files_to_zip, archive_name)


@transit_fit_router.get("/download-all/{inst}/{date}/{target}/run/{run_id}")
def transit_fit_download_all_run(inst: str, date: str, target: str, run_id: str):
    return _transit_fit_download_all(inst, date, target, run_id)


@transit_fit_router.get("/download-all/{inst}/{date}/{target}")
def transit_fit_download_all(inst: str, date: str, target: str):
    return _transit_fit_download_all(inst, date, target, None)


# ---------------------------------------------------------------------------
# Exposure Time Calculator
# ---------------------------------------------------------------------------


@app.get("/exposure", response_class=HTMLResponse)
def exposure_page(inst: str = "", target: str = ""):
    inst = inst if inst in INSTRUMENTS else ""
    calibrations = {}
    for name in INSTRUMENTS:
        status = exp_calc.calibration_status(name)
        calibrations[name] = status

    return _render(
        "exposure.html",
        instruments=list(INSTRUMENTS),
        sel_inst=inst,
        sel_target=target,
        calibrations=calibrations,
        inst_params=exp_calc.INSTRUMENT_PARAMS,
        # The LCO focus-offset limits muscat-db enforces when submitting. Only the
        # LCO instruments have one; the page keeps its 0-6 mm range for the rest.
        defocus_limits={name: lco._DEFOCUS_LIMIT_MM[name] for name in ('muscat3', 'muscat4', 'sinistro', 'qhy600')},
        model_summary={name: exp_calc.model_summary(name) for name in INSTRUMENTS},
    )


@app.get("/exposure/precision-calibration", response_class=HTMLResponse)
def precision_calibration_page():
    from muscat_db.precision_calibration import visible_comparisons

    conn = exp_calc._conn()
    try:
        user = _CURRENT_USER.get()
        groups = visible_comparisons(conn, _product_visibility(), is_admin=bool(user) and is_admin_user(_db_path(), user))
    finally:
        conn.close()
    return _render("precision_calibration.html", groups=groups)


@exposure_router.get("/recommend-defaults", response_class=JSONResponse)
def exposure_recommend_defaults(instrument: str, band: str, mode: str, site: str):
    from muscat_db.exposure_recommend import recommendation_defaults

    if instrument not in ('muscat3', 'muscat4', 'sinistro', 'qhy600'):
        return JSONResponse({'ok': False, 'error': 'Unsupported instrument'}, status_code=400)
    try:
        return recommendation_defaults(instrument, band, mode, site)
    except ValueError as exc:
        return JSONResponse({'ok': False, 'error': str(exc)}, status_code=400)


@exposure_router.post("/recommend", response_class=JSONResponse)
def exposure_recommend(payload: RecommendationRequest):
    from muscat_db.exposure_recommend import recommend

    try:
        return recommend(payload)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@exposure_router.post("/calculate", response_class=JSONResponse)
def exposure_calculate(payload: dict = Body(...)):
    inst = (payload.get("instrument") or "").strip()
    if inst not in INSTRUMENTS:
        return JSONResponse({"ok": False, "error": "Invalid instrument"}, status_code=400)
    mags = payload.get("mags") or {}
    focus_mm = float(payload.get("focus_mm", 0))
    airmass = float(payload.get("airmass", 1.1))
    sat_frac = payload.get("sat_frac")
    mode = payload.get("mode", "exptime")
    exptime = payload.get("exptime")
    target_adu = payload.get("target_adu")
    _inst_modes = phot.MULTISITE_MODES.get(inst)
    confmode = payload.get("confmode", _inst_modes[0]) if _inst_modes else None
    if exptime is not None:
        exptime = float(exptime)
    if target_adu is not None:
        target_adu = float(target_adu)
    if sat_frac is not None:
        sat_frac = float(sat_frac)
    else:
        sat_frac = 0.5

    if not mags:
        return JSONResponse({"ok": False, "error": "No magnitudes provided"}, status_code=400)
    seeing = payload.get("seeing")
    if seeing not in (None, ""):
        try:
            seeing = float(seeing)
        except (TypeError, ValueError):
            seeing = math.nan
        if not (0 < seeing <= _MAX_SEEING_ARCSEC):
            return JSONResponse(
                {"ok": False, "error": f"Seeing must be between 0 and {_MAX_SEEING_ARCSEC:g} arcsec"}, status_code=400
            )
    else:
        seeing = None

    extra_sources = None
    raw_extra_sources = payload.get("extra_sources")
    if isinstance(raw_extra_sources, list):
        extra_sources = []
        for entry in raw_extra_sources:
            if not isinstance(entry, dict):
                continue
            entry_mags = entry.get("mags")
            if not isinstance(entry_mags, dict) or not entry_mags:
                continue
            try:
                cleaned_mags = {str(band): float(m) for band, m in entry_mags.items()}
            except (TypeError, ValueError):
                continue
            label = entry.get("label")
            extra_sources.append({"label": str(label) if label else None, "mags": cleaned_mags})

    try:
        result = exp_calc.calc_all_bands(
            instrument=inst,
            mags=mags,
            focus_mm=focus_mm,
            airmass=airmass,
            sat_frac=sat_frac,
            mode=mode,
            exptime=exptime,
            target_adu=target_adu,
            confmode=confmode,
            extra_sources=extra_sources,
            seeing=seeing,
        )
    except exp_calc.UncalibratedBandError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, **result})


@exposure_router.post("/calibrate", response_class=JSONResponse)
def exposure_calibrate(payload: dict = Body(...)):
    inst = (payload.get("instrument") or "").strip()
    if inst not in INSTRUMENTS:
        return JSONResponse({"ok": False, "error": "Invalid instrument"}, status_code=400)
    try:
        job = exp_calc.start_calibration(inst)
    except RuntimeError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return JSONResponse({"ok": True, "message": f"Calibration queued for {inst}", **job})


@exposure_router.get("/calibrate/{job_id}", response_class=JSONResponse)
def exposure_calibration_job(job_id: str):
    try:
        return JSONResponse({"ok": True, **exp_calc.calibration_job(job_id)})
    except KeyError:
        return JSONResponse({"ok": False, "error": "Calibration job not found"}, status_code=404)


@exposure_router.post("/calibrate/{job_id}/cancel", response_class=JSONResponse)
def exposure_calibration_cancel(job_id: str):
    try:
        return JSONResponse({"ok": True, **exp_calc.cancel_calibration(job_id)})
    except KeyError:
        return JSONResponse({"ok": False, "error": "Calibration job not found"}, status_code=404)
    except RuntimeError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)


@exposure_router.post("/lookup-mags", response_class=JSONResponse)
def exposure_lookup_mags(payload: dict = Body(...)):
    target = (payload.get("target") or "").strip()
    if not target:
        return JSONResponse({"ok": False, "error": "Target name required"}, status_code=400)

    coords, mags, source, is_approx, approx_reason = exp_calc.lookup_target_magnitudes(target)
    if not coords:
        return JSONResponse({"ok": False, "error": f"Could not resolve target '{target}'"})
    ra, dec = coords
    if not mags:
        return JSONResponse({
            "ok": False,
            "error": f"No usable magnitudes found for '{target}' in Pan-STARRS, SkyMapper, TIC or SDSS (and no usable Gaia estimate)",
            "ra": ra, "dec": dec,
        })
    return JSONResponse({
        "ok": True, "target": target, "ra": ra, "dec": dec,
        "mags": mags, "source": source, "is_approx": is_approx,
        "approx_reason": approx_reason,
    })


@exposure_router.post("/lookup-mags-batch", response_class=JSONResponse)
def exposure_lookup_mags_batch(request: Request, payload: dict = Body(...)):
    """Griz magnitudes for a batch of stars (e.g. FOV comparison stars).

    Each star tries the same Pan-STARRS/SkyMapper catalog lookup as the
    primary target first, falling back to a Gaia color transform when given
    ``gmag``/``bp_rp`` and no catalog match exists (see
    ``exposure.lookup_magnitudes_with_fallback``). Looked up in parallel
    since each is an independent network round trip.
    """
    stars = payload.get("stars") or []
    if not isinstance(stars, list) or not stars:
        return JSONResponse({"ok": False, "error": "No stars provided"}, status_code=400)
    if len(stars) > _CATALOG_BATCH_MAX_ITEMS:
        return JSONResponse(
            {"ok": False, "error": f"At most {_CATALOG_BATCH_MAX_ITEMS} stars are allowed per request"},
            status_code=413,
        )
    serialized_bytes = len(json.dumps(stars, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
    if serialized_bytes > _CATALOG_BATCH_MAX_BYTES:
        return JSONResponse(
            {"ok": False, "error": f"Star payload exceeds {_CATALOG_BATCH_MAX_BYTES} bytes"},
            status_code=413,
        )
    if any(not isinstance(star, dict) for star in stars):
        return JSONResponse({"ok": False, "error": "Each star must be an object"}, status_code=400)

    user_key = request.state.user or f"peer:{request.client.host if request.client else 'unknown'}"
    if not _CATALOG_BATCH_SLOTS.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "Catalog lookup queue is busy"}, status_code=429)
    with _CATALOG_BATCH_USERS_LOCK:
        if user_key in _CATALOG_BATCH_USERS:
            _CATALOG_BATCH_SLOTS.release()
            return JSONResponse(
                {"ok": False, "error": "A catalog batch is already running for this user"},
                status_code=429,
            )
        _CATALOG_BATCH_USERS.add(user_key)

    def _lookup(star: dict) -> dict:
        try:
            ra = float(star.get("ra"))
            dec = float(star.get("dec"))
        except (TypeError, ValueError):
            return {"mags": None, "source": None, "is_approx": False, "error": "Invalid ra/dec"}
        if not math.isfinite(ra) or not math.isfinite(dec) or not (0 <= ra < 360) or not (-90 <= dec <= 90):
            return {"mags": None, "source": None, "is_approx": False, "error": "Invalid ra/dec"}
        gmag = star.get("gmag")
        bp_rp = star.get("bp_rp")
        try:
            gmag = float(gmag) if gmag not in (None, "") else None
            bp_rp = float(bp_rp) if bp_rp not in (None, "") else None
        except (TypeError, ValueError):
            return {"mags": None, "source": None, "is_approx": False, "error": "Invalid Gaia photometry"}
        mags, source, is_approx = exp_calc.lookup_magnitudes_with_fallback(ra, dec, gmag, bp_rp)
        return {"mags": mags, "source": source, "is_approx": is_approx}

    try:
        results = list(_CATALOG_BATCH_EXECUTOR.map(_lookup, stars))
        return JSONResponse({"ok": True, "results": results})
    finally:
        with _CATALOG_BATCH_USERS_LOCK:
            _CATALOG_BATCH_USERS.discard(user_key)
        _CATALOG_BATCH_SLOTS.release()


@exposure_router.get("/status", response_class=JSONResponse)
def exposure_status():
    calibrations = {}
    for name in INSTRUMENTS:
        calibrations[name] = exp_calc.calibration_status(name)
    return JSONResponse({"calibrations": calibrations, "jobs": exp_calc.calibration_jobs()})


@exposure_router.get("/coeffs/{instrument}", response_class=JSONResponse)
def exposure_coeffs(instrument: str, confmode: str | None = None):
    if instrument not in INSTRUMENTS:
        return JSONResponse({"ok": False, "error": "Invalid instrument"}, status_code=400)
    if instrument in exp_calc.exposure_model.MODEL_INSTRUMENTS:
        return JSONResponse({"ok": True, "instrument": instrument, "coeffs": exp_calc.model_coeff_rows(instrument, confmode)})
    coeffs = exp_calc.load_coeffs(instrument)
    # Convert to serializable format
    rows = []
    for (band, focus_mm), (coef, fwhm, n) in sorted(coeffs.items()):
        rows.append({"band": band, "focus_mm": focus_mm, "coef": round(coef, 4), "fwhm_pix": round(fwhm, 2), "n_frames": n})
    return JSONResponse({"ok": True, "instrument": instrument, "coeffs": rows})


@exposure_router.get("/target/{target}", response_class=JSONResponse)
def api_exposure_target(target: str):
    """Get exposure information for a specific target.

    Returns unique exposure times, filters, instruments, and other details
    for all observations of the given target.
    """
    target = target.strip() if target else ""
    if not target:
        return JSONResponse({"ok": False, "error": "Target name required"}, status_code=400)

    try:
        db = _db_path()
        # Frames under a proposal the viewer is denied are dropped, and a
        # target with none left answers like an unknown name (issue #144).
        denied = _viewer_denied()
        visible_clause, visible_params = _sql_not_denied(denied)
        with get_conn(db, timeout=10, row_factory=sqlite3.Row) as conn:
            frames = conn.execute(
                f"""
                SELECT
                    instrument, obsdate, filter, exptime, read_mode,
                    ra, declination, airmass, focus, ccd
                FROM frames
                WHERE object = ? AND {visible_clause}
                ORDER BY obsdate DESC, instrument, filter, exptime
                """,
                (target, *visible_params),
            ).fetchall()
        target_info = _visible_target_rollup(db, target, denied) if frames else None

        if not frames:
            return JSONResponse({
                "ok": False,
                "error": f"No observations found for target '{target}'"
            }, status_code=404)

        # Aggregate data
        instruments = set()
        filters = set()
        unique_exptimes = {}  # {filter: set of exptimes}
        unique_read_modes = set()
        airmass_values = []
        focus_values = []
        n_observations = len(frames)

        for frame in frames:
            instruments.add(frame["instrument"])
            if frame["filter"]:
                filters.add(frame["filter"])
                if frame["filter"] not in unique_exptimes:
                    unique_exptimes[frame["filter"]] = set()
                if frame["exptime"] is not None:
                    unique_exptimes[frame["filter"]].add(round(frame["exptime"], 3))
            if frame["read_mode"]:
                unique_read_modes.add(frame["read_mode"])
            if frame["airmass"] is not None:
                airmass_values.append(frame["airmass"])
            if frame["focus"] is not None:
                focus_values.append(frame["focus"])

        # Format results
        exptime_summary = {}
        for filt in sorted(filters):
            exptimes = sorted(unique_exptimes.get(filt, []))
            exptime_summary[filt] = exptimes

        result = {
            "ok": True,
            "target": target,
            "n_observations": n_observations,
            "n_unique_dates": target_info["n_dates"] if target_info else None,
            "n_total_frames": target_info["n_frames"] if target_info else None,
            "instruments": sorted(instruments),
            "filters": sorted(filters),
            "unique_read_modes": sorted(unique_read_modes),
            "exposure_times_by_filter": exptime_summary,
            "airmass": {
                "min": min(airmass_values) if airmass_values else None,
                "max": max(airmass_values) if airmass_values else None,
                "mean": sum(airmass_values) / len(airmass_values) if airmass_values else None,
            } if airmass_values else None,
            "focus": {
                "min": min(focus_values) if focus_values else None,
                "max": max(focus_values) if focus_values else None,
                "mean": sum(focus_values) / len(focus_values) if focus_values else None,
            } if focus_values else None,
            "coordinates": {
                "ra": target_info["ra"],
                "dec": target_info["declination"],
            } if target_info else None,
        }

        return JSONResponse(result)

    except Exception as e:
        return JSONResponse(
            {"ok": False, "error": f"Database error: {str(e)}"},
            status_code=500
        )


# ---------------------------------------------------------------------------
# FOV optimization
# ---------------------------------------------------------------------------
# Instruments that have a footprint definition (XML or computed fallback).
_FOV_INSTRUMENTS = [name for name in INSTRUMENTS if fov_opt.has_footprint(name)]


@app.get("/fov", response_class=HTMLResponse)
def fov_page(inst: str = "", target: str = ""):
    inst = inst if inst in _FOV_INSTRUMENTS else ""
    readout_modes: dict[str, list[dict[str, str]]] = {}
    fov_sizes = {}
    for name in _FOV_INSTRUMENTS:
        inst_modes = fov_opt.MULTISITE_MODE_HALFSIZES.get(name)
        if inst_modes:
            # Show the default (first-listed) mode's size; the rest are
            # selectable options.
            default_half = next(iter(inst_modes.values()))
            size_arcmin = default_half * 2.0 / 60.0
            readout_modes[name] = [
                {"value": mode, "label": f"{mode} ({round(half_arcsec * 2.0 / 60.0, 1)}′)"}
                for mode, half_arcsec in inst_modes.items()
            ]
        else:
            size_arcmin = fov_opt.load_fov_halfsize_arcsec(name) * 2.0 / 60.0
            readout_modes[name] = [{"value": "MUSCAT_FAST", "label": "MUSCAT_FAST"}]
        fov_sizes[name] = round(size_arcmin, 2)
    return _render(
        "fov.html",
        instruments=_FOV_INSTRUMENTS,
        sel_inst=inst,
        sel_target=target,
        fov_sizes=fov_sizes,
        readout_modes=readout_modes,
    )


@fov_router.post("/optimize", response_class=JSONResponse)
def api_fov_optimize(payload: dict = Body(...)):
    inst = (payload.get("instrument") or "").strip()
    if inst not in _FOV_INSTRUMENTS:
        return JSONResponse({"ok": False, "error": "Invalid instrument"}, status_code=400)

    target = (payload.get("target") or "").strip()
    ra = payload.get("ra")
    dec = payload.get("dec")
    try:
        ra = float(ra) if ra not in (None, "") else None
        dec = float(dec) if dec not in (None, "") else None
        margin = float(payload.get("margin_arcsec", fov_opt.DEFAULT_MARGIN_ARCSEC))
        comp_margin = payload.get("comp_margin_arcsec")
        comp_margin = float(comp_margin) if comp_margin not in (None, "") else None
        mag_limit = float(payload.get("mag_limit", 18.0))
        
        min_mag = payload.get("mag_min")
        min_mag = float(min_mag) if min_mag not in (None, "") else 0.0
        max_mag = payload.get("mag_max")
        max_mag = float(max_mag) if max_mag not in (None, "") else 18.0
        mag_delta = payload.get("mag_delta")
        mag_delta = float(mag_delta) if mag_delta not in (None, "") else None
        avoid_mag = payload.get("avoid_mag")
        avoid_mag = float(avoid_mag) if avoid_mag not in (None, "") else None
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Invalid numeric parameter"}, status_code=400)

    if not target and (ra is None or dec is None):
        return JSONResponse(
            {"ok": False, "error": "Provide a target name or RA/Dec."}, status_code=400
        )

    allow_rotation = payload.get("allow_rotation", True)
    pa_step_deg = None if allow_rotation else 180.0
    sinistro_mode = payload.get("sinistro_mode")

    try:
        result = fov_opt.optimize(
            instrument=inst,
            target=target,
            ra=ra,
            dec=dec,
            margin_arcsec=margin,
            comp_margin_arcsec=comp_margin,
            mag_limit=mag_limit,
            pa_step_deg=pa_step_deg,
            sinistro_mode=sinistro_mode,
            min_mag=min_mag,
            max_mag=max_mag,
            mag_delta=mag_delta,
            avoid_mag=avoid_mag,
        )
        return JSONResponse(result.to_dict(), status_code=200)
    except Exception as exc:
        logger.error("FOV optimization failed: %s", exc, exc_info=True)
        return JSONResponse(
            {"ok": False, "error": f"FOV optimization failed: {exc}"},
            status_code=500,
        )


@fov_router.post("/resolve-target", response_class=JSONResponse)
def api_fov_resolve_target(payload: dict = Body(...)):
    target = (payload.get("target") or "").strip()
    if not target:
        return JSONResponse({"ok": False, "error": "Target name is required."}, status_code=400)

    coords = resolve_target_astrometry(target)
    if coords is None:
        return JSONResponse(
            {"ok": False, "error": f"Could not resolve '{target}'. Try a different name or enter RA/Dec manually."},
            status_code=200,
        )
    return JSONResponse({"ok": True, "ra": round(coords["ra"], 5), "dec": round(coords["dec"], 5)})


@fov_router.get("/observable", response_class=JSONResponse)
def api_fov_observable():
    """Report observable declination ranges for each instrument."""
    observable = {}
    for inst in _FOV_INSTRUMENTS:
        min_dec, max_dec = fov_opt.get_observable_range(inst)
        observable[inst] = {
            "min_dec": round(min_dec, 1),
            "max_dec": round(max_dec, 1),
            "latitude": fov_opt.OBSERVATORY_LOCATIONS.get(inst, 0.0),
        }
    return JSONResponse({"ok": True, "observable": observable})


def _fov_half_arcsec_for_mode(inst: str, read_mode: str | None) -> float:
    """Field half-width for the specific read_mode a past frame was taken in.

    Falls back to the instrument's default footprint when the mode is
    unknown/unrecorded, mirroring the mode-aware sizing in fov.optimize().
    """
    inst_modes = fov_opt.MULTISITE_MODE_HALFSIZES.get(inst)
    if inst_modes and read_mode in inst_modes:
        return inst_modes[read_mode]
    return fov_opt.load_fov_halfsize_arcsec(inst)


@fov_router.get("/observed-dates", response_class=JSONResponse)
def api_fov_observed_dates(target: str = ""):
    """List previously observed (instrument, date, object) datasets for a target.

    Feeds the FOV page's "overlay an observed pointing" dropdown -- every
    night this target was actually observed, across all instruments, newest
    first (not scoped to the instrument currently selected in the planner:
    seeing where a *different* instrument pointed is often exactly the point).
    """
    target = (target or "").strip()
    if not target:
        return JSONResponse({"ok": False, "error": "Target name is required."}, status_code=400)

    norm_name = _normalize_target_name(target)
    datasets, _last_updated = _get_datasets_for_normalized_target(
        _db_path(), norm_name, _viewer_denied()
    )

    seen: set[tuple[str, str, str]] = set()
    dates = []
    for d in datasets:
        key = (d["instrument"], d["date"], d["object"])
        if key in seen:
            continue
        seen.add(key)
        dates.append({
            "instrument": d["instrument"],
            "date": d["date"],
            "object": d["object"],
            "n_frames": d["n_frames"],
        })
    return JSONResponse({"ok": True, "target": norm_name, "dates": dates})


@fov_router.get("/observed-pointing", response_class=JSONResponse)
def api_fov_observed_pointing(inst: str = "", obsdate: str = "", obj: str = ""):
    """Actual RA/Dec/PA footprint used on one previously observed night.

    Unlike /fov/optimize (which proposes a *new* pointing from Gaia), this
    reads back what the telescope was actually pointed at, so it can be
    overlaid on the same sky view for comparison.
    """
    inst = (inst or "").strip()
    obsdate = (obsdate or "").strip()
    obj = (obj or "").strip()
    if inst not in _FOV_INSTRUMENTS or not obsdate or not obj:
        return JSONResponse(
            {"ok": False, "error": "inst, obsdate, and obj are all required."},
            status_code=400,
        )

    pointing = _get_observed_pointing(_db_path(), inst, obsdate, obj, denied=_viewer_denied())
    if pointing is None:
        return JSONResponse(
            {"ok": False, "error": f"No usable pointing found for {obj!r} on {inst}/{obsdate}."},
        )

    try:
        half = _fov_half_arcsec_for_mode(inst, pointing.get("read_mode"))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    pa_available = pointing["pa_deg"] is not None
    pa_deg = pointing["pa_deg"] if pa_available else 0.0
    footprint = fov_opt.footprint_corners_radec(
        0.0, 0.0, half, pa_deg, pointing["ra_deg"], pointing["dec_deg"]
    )
    return JSONResponse({
        "ok": True,
        "instrument": inst,
        "obsdate": obsdate,
        "object": obj,
        "ccd": pointing["ccd"],
        "ra": pointing["ra_deg"],
        "dec": pointing["dec_deg"],
        "pa_deg": pointing["pa_deg"],
        "pa_available": pa_available,
        "read_mode": pointing.get("read_mode"),
        "fov_arcsec": half * 2.0,
        "footprint": footprint,
        "n_frames": pointing["n_frames"],
        "has_native_wcs": INSTRUMENTS[inst].has_wcs,
    })


@app.get("/ephemeris", response_class=HTMLResponse)
def ephemeris_page():
    return _render("ephemeris.html")


@app.get("/ttv-fit")
def ttv_fit_redirect(target: str = ""):
    """Redirect to ephemeris page (TTV fitting is now integrated there)."""
    params = []
    if target:
        params.append(f"targets={quote(target)}")
    qs = "&".join(params) if params else ""
    return RedirectResponse(url=f"/ephemeris{'?' + qs if qs else ''}", status_code=302)


@ephemeris_router.post("/view", response_class=JSONResponse)
def api_ephemeris_view_save(payload: dict = Body(...)):
    state = payload.get("state") if isinstance(payload, dict) else None
    if not isinstance(state, dict):
        return JSONResponse({"ok": False, "error": "State is required"}, status_code=400)
    targets = state.get("targets")
    if not isinstance(targets, list) or not [t for t in targets if str(t).strip()]:
        return JSONResponse({"ok": False, "error": "At least one target is required"}, status_code=400)
    saved = save_ephemeris_view(state)
    return JSONResponse({"ok": True, **saved})


@ephemeris_router.get("/view/{slug}", response_class=JSONResponse)
def api_ephemeris_view_get(slug: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", slug or ""):
        return JSONResponse({"ok": False, "error": "Invalid view slug"}, status_code=400)
    view = get_ephemeris_view(slug)
    if view is None:
        return JSONResponse({"ok": False, "error": "View not found"}, status_code=404)
    return JSONResponse({"ok": True, **view})


# ---------------------------------------------------------------------------
# LCO scheduling & archive download (see muscat_db/lco.py)
# ---------------------------------------------------------------------------


def _lco_error_response(e: "lco.LcoError") -> JSONResponse:
    headers = {"Retry-After": str(e.retry_after)} if e.retry_after is not None else None
    return JSONResponse(e.to_dict(), status_code=e.status, headers=headers)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    user = _request_user(request)
    return _render("settings.html", is_admin=bool(user) and is_admin_user(_db_path(), user))


@settings_router.get("/lco-token-status", response_class=JSONResponse)
def api_settings_lco_token_status(request: Request):
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    try:
        user_token_configured = get_user_lco_token(user) is not None
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "stored LCO token cannot be read", "detail": str(exc)},
            status_code=503,
        )
    return JSONResponse(
        {
            "ok": True,
            "user": user,
            "user_token_configured": user_token_configured,
            "global_token_configured": bool(os.environ.get("LCO_API_TOKEN")),
            "secret_configured": bool(os.environ.get("MUSCAT_DB_SECRET")),
        }
    )


@settings_router.post("/lco-token", response_class=JSONResponse)
def api_settings_lco_token(request: Request, payload: dict = Body(...)):
    if not _is_same_origin(request):
        return _csrf_error()
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    token = str(payload.get("token") or "").strip()
    try:
        set_user_lco_token(user, token)
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "could not save LCO token", "detail": str(exc)},
            status_code=503,
        )
    return JSONResponse({"ok": True, "user_token_configured": bool(token)})


@settings_router.get("/ephem-sheet-status", response_class=JSONResponse)
def api_settings_ephem_sheet_status(request: Request):
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    try:
        cfg = get_user_ephem_sheet(user)
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "stored ephemeris sheet cannot be read", "detail": str(exc)},
            status_code=503,
        )
    return JSONResponse(
        {
            "ok": True,
            "user": user,
            "configured": cfg is not None,
            "ephem_tab": (cfg or {}).get("ephem_tab") or gsheet_ephemeris.DEFAULT_EPHEM_TAB,
            "tc_tab": (cfg or {}).get("tc_tab") or gsheet_ephemeris.DEFAULT_TC_TAB,
            "ephem_cols": (cfg or {}).get("ephem_cols") or {},
            "tc_cols": (cfg or {}).get("tc_cols") or {},
            "secret_configured": bool(os.environ.get("MUSCAT_DB_SECRET")),
            "shared_with_everyone": user == _shared_ephem_sheet_owner(),
        }
    )


def _clean_payload_col_map(value) -> dict:
    """Keep only known-field -> non-empty-header string pairs from a payload."""
    if not isinstance(value, dict):
        return {}
    allowed = set(gsheet_ephemeris.EPHEM_FIELDS) | set(gsheet_ephemeris.TC_FIELDS)
    cleaned: dict[str, str] = {}
    for key, header in value.items():
        key_s = str(key).strip()
        header_s = str(header or "").strip()
        if key_s in allowed and header_s:
            cleaned[key_s] = header_s
    return cleaned


@settings_router.post("/ephem-sheet", response_class=JSONResponse)
def api_settings_ephem_sheet(request: Request, payload: dict = Body(...)):
    if not _is_same_origin(request):
        return _csrf_error()
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    url = str(payload.get("url") or "").strip()
    keep_url = bool(payload.get("keep_url"))
    ephem_tab = str(payload.get("ephem_tab") or "").strip()
    tc_tab = str(payload.get("tc_tab") or "").strip()
    ephem_cols = _clean_payload_col_map(payload.get("ephem_cols"))
    tc_cols = _clean_payload_col_map(payload.get("tc_cols"))
    # Editing tabs/columns on an already-saved sheet: keep the stored URL so the
    # user need not re-enter (and we need not re-expose) it.
    if not url and keep_url:
        try:
            existing = get_user_ephem_sheet(user)
        except UserSettingsError as exc:
            return JSONResponse(
                {"ok": False, "error": "stored ephemeris sheet cannot be read", "detail": str(exc)},
                status_code=503,
            )
        if not existing:
            return JSONResponse(
                {"ok": False, "error": "no saved sheet to update; provide a URL"},
                status_code=400,
            )
        url = existing["url"]
    # Validate the URL/ID up front (SSRF guard) so a bad reference is rejected
    # at save time rather than silently degrading to "no ephemeris" later.
    if url:
        try:
            gsheet_ephemeris.sheet_id_from(url)
        except gsheet_ephemeris.GsheetError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    try:
        set_user_ephem_sheet(user, url, ephem_tab, tc_tab, ephem_cols, tc_cols)
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "could not save ephemeris sheet", "detail": str(exc)},
            status_code=503,
        )
    return JSONResponse({"ok": True, "configured": bool(url)})


@settings_router.post("/ephem-sheet-columns", response_class=JSONResponse)
def api_settings_ephem_sheet_columns(request: Request, payload: dict = Body(...)):
    """List each tab's columns so the user can map fields to them.

    Uses the URL from the request when provided (validated), else the user's
    saved sheet, so an already-configured sheet can be re-inspected without
    re-exposing the stored URL to the browser.
    """
    if not _is_same_origin(request):
        return _csrf_error()
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    url = str(payload.get("url") or "").strip()
    ephem_tab = str(payload.get("ephem_tab") or "").strip()
    tc_tab = str(payload.get("tc_tab") or "").strip()
    if url:
        try:
            gsheet_ephemeris.sheet_id_from(url)
        except gsheet_ephemeris.GsheetError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    else:
        try:
            saved = get_user_ephem_sheet(user)
        except UserSettingsError as exc:
            return JSONResponse(
                {"ok": False, "error": "stored ephemeris sheet cannot be read", "detail": str(exc)},
                status_code=503,
            )
        if not saved:
            return JSONResponse(
                {"ok": False, "error": "provide a sheet URL first"}, status_code=400
            )
        url = saved["url"]
        ephem_tab = ephem_tab or saved["ephem_tab"]
        tc_tab = tc_tab or saved["tc_tab"]
    ephem_tab = ephem_tab or gsheet_ephemeris.DEFAULT_EPHEM_TAB
    tc_tab = tc_tab or gsheet_ephemeris.DEFAULT_TC_TAB
    ephem_columns = gsheet_ephemeris.tab_columns(url, ephem_tab)
    tc_columns = gsheet_ephemeris.tab_columns(url, tc_tab)
    if not ephem_columns and not tc_columns:
        return JSONResponse(
            {"ok": False, "error": "no columns found (is the sheet published and are the tab names correct?)"},
            status_code=502,
        )
    return JSONResponse(
        {
            "ok": True,
            "ephem_tab": ephem_tab,
            "tc_tab": tc_tab,
            "ephem_columns": ephem_columns,
            "tc_columns": tc_columns,
            "ephem_suggested": gsheet_ephemeris.suggest_ephem_columns(ephem_columns),
            "tc_suggested": gsheet_ephemeris.suggest_tc_columns(tc_columns),
        }
    )


@settings_router.get("/ads-token-status", response_class=JSONResponse)
def api_settings_ads_token_status(request: Request):
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    try:
        user_token_configured = get_user_ads_token(user) is not None
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "stored ADS token cannot be read", "detail": str(exc)},
            status_code=503,
        )
    return JSONResponse(
        {
            "ok": True,
            "user": user,
            "user_token_configured": user_token_configured,
            "global_token_configured": bool(_global_ads_token()),
            "secret_configured": bool(os.environ.get("MUSCAT_DB_SECRET")),
        }
    )


@settings_router.post("/ads-token", response_class=JSONResponse)
def api_settings_ads_token(request: Request, payload: dict = Body(...)):
    if not _is_same_origin(request):
        return _csrf_error()
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    token = str(payload.get("token") or "").strip()
    try:
        set_user_ads_token(user, token)
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "could not save ADS token", "detail": str(exc)},
            status_code=503,
        )
    return JSONResponse({"ok": True, "user_token_configured": bool(token)})


@settings_router.get("/eso-credentials-status", response_class=JSONResponse)
def api_settings_eso_credentials_status(request: Request):
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    try:
        eso_u, eso_p = get_user_eso_credentials(user)
        user_credentials_configured = eso_u is not None and eso_p is not None
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "stored ESO credentials cannot be read", "detail": str(exc)},
            status_code=503,
        )
    global_configured = bool(os.environ.get("ESO_USERNAME") and os.environ.get("ESO_PASSWORD"))
    return JSONResponse(
        {
            "ok": True,
            "user": user,
            "user_credentials_configured": user_credentials_configured,
            "global_credentials_configured": global_configured,
            "secret_configured": bool(os.environ.get("MUSCAT_DB_SECRET")),
        }
    )


@settings_router.post("/eso-credentials-test", response_class=JSONResponse)
async def api_settings_eso_credentials_test(payload: dict = Body(...)):
    """Test ESO credentials against the OIDC token endpoint. Does not save."""
    eso_u = str(payload.get("username") or "").strip()
    eso_p = str(payload.get("password") or "").strip()
    if not eso_u or not eso_p:
        return JSONResponse({"ok": False, "error": "Username and password are required."}, status_code=400)
    try:
        tok_resp = await http_client.get_async_client().get(
            _ESO_TOKEN_URL,
            params={
                "response_type": "id_token token",
                "grant_type": "password",
                "client_id": "clientid",
                "username": eso_u,
                "password": eso_p,
            },
            timeout=15.0,
        )
        if tok_resp.status_code == 200:
            tok_data = tok_resp.json()
            if tok_data.get("id_token"):
                return JSONResponse({"ok": True, "authenticated": True})
            else:
                return JSONResponse(
                    {"ok": False, "error": "ESO returned an unexpected response (missing id_token)."},
                    status_code=502,
                )
        elif tok_resp.status_code == 400:
            return JSONResponse(
                {"ok": False, "error": "ESO rejected the credentials. Check your username and password."},
                status_code=401,
            )
        else:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"ESO authentication failed (HTTP {tok_resp.status_code}).",
                },
                status_code=502,
            )
    except httpx.TimeoutException:
        return JSONResponse(
            {"ok": False, "error": "ESO authentication timed out. Try again later."},
            status_code=504,
        )
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "error": f"ESO authentication error: {exc}"},
            status_code=502,
        )


@settings_router.post("/eso-credentials", response_class=JSONResponse)
def api_settings_eso_credentials(request: Request, payload: dict = Body(...)):
    if not _is_same_origin(request):
        return _csrf_error()
    user = _request_user(request)
    if not user:
        return _settings_auth_error()
    eso_u = str(payload.get("username") or "").strip()
    eso_p = str(payload.get("password") or "").strip()
    try:
        set_user_eso_credentials(user, eso_u or None, eso_p or None)
    except UserSettingsError as exc:
        return JSONResponse(
            {"ok": False, "error": "could not save ESO credentials", "detail": str(exc)},
            status_code=503,
        )
    configured = bool(eso_u and eso_p)
    return JSONResponse({"ok": True, "user_credentials_configured": configured})


@app.get("/lco")
def lco_page():
    return RedirectResponse(url="/lco/schedule", status_code=307)


@app.get("/lco/schedule", response_class=HTMLResponse)
def lco_schedule_page():
    return _render("lco_schedule.html")


@app.get("/lco/archive", response_class=HTMLResponse)
def lco_archive_page():
    return _render("lco_archive.html")


@lco_router.get("/config", response_class=JSONResponse)
def api_lco_config(request: Request):
    """Report whether the token/download-root/submit gate are configured. No secrets."""
    return JSONResponse({"ok": True, **lco.config_state(_request_user(request))})


@lco_router.get("/instruments", response_class=JSONResponse)
def api_lco_instruments(refresh: int = 0):
    """Currently schedulable instrument_type codes per LCO site.

    Backs the schedule page's "currently unavailable" annotation: a site whose
    instrument is temporarily offline (e.g. ELP's 1 m Sinistro during the Sophia
    upgrade, or a telescope down for repairs) is annotated rather than removed,
    so it reappears automatically once LCO re-lists the instrument. Cached
    server-side for a short TTL; ``?refresh=1`` forces a re-fetch, but at most
    once per minimum interval (the endpoint is anonymous, and each fetch is one
    request per LCO site). A failure degrades to ``ok: false`` so the page leaves
    every site enabled instead of hiding options.
    """
    try:
        return JSONResponse({"ok": True, **lco.instrument_availability(force=bool(refresh))})
    except lco.LcoError as e:
        return JSONResponse({"ok": False, "error": e.message, "detail": e.detail})


@lco_router.get("/proposals", response_class=JSONResponse)
def api_lco_proposals(request: Request):
    try:
        return JSONResponse({"ok": True, **lco.get_proposals(_request_user(request))})
    except lco.LcoError as e:
        return _lco_error_response(e)


@lco_router.get("/requestgroups", response_class=JSONResponse)
def api_lco_requestgroups(request: Request, proposal: str = ""):
    try:
        return JSONResponse({"ok": True, **lco.get_requestgroups(proposal, _request_user(request))})
    except lco.LcoError as e:
        return _lco_error_response(e)


def _resolve_lco_requestgroup(identifier: int, user: str | None) -> dict:
    """Fetch an LCO requestgroup, resolving a request id to its parent group.

    Tries the requestgroups endpoint first; if that id is actually a child
    request id (404), fetches the request and follows its parent group id.
    """
    try:
        return lco.get_requestgroup(identifier, user)
    except lco.LcoError as e:
        if e.status != 404:
            raise
    request_obj = lco.get_request(identifier, user)
    group_id = request_obj.get("request_group") or request_obj.get("request_group_id")
    if not group_id:
        raise lco.LcoError("Could not resolve parent request group for that id", status=404)
    return lco.get_requestgroup(group_id, user)


@lco_router.get("/clone/{ident}", response_class=JSONResponse)
def api_lco_clone(ident: str, request: Request):
    """Return schedule-form params cloned from an existing request.

    Local monitor DB first (exact stored params, no round-trip); otherwise fetch
    from LCO and reverse-map. Windows are dropped so the observer regenerates
    them for a new epoch. Accepts a request id or a requestgroup id.
    """
    try:
        identifier = int(ident)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Request ID must be numeric"}, status_code=400)
    try:
        params = lco_monitor.get_request_payload(identifier)
        source = "local"
        if params is None:
            rg = _resolve_lco_requestgroup(identifier, _request_user(request))
            params = lco.requestgroup_to_params(rg)
            source = "lco"
        # Windows are date-specific and regenerated for a new epoch; ``requests``
        # is local monitoring bookkeeping (carries the old windows too), not a
        # form field. Drop both so a clone starts from a clean, future-dated slate.
        if _is_denied(params.get("proposal"), _viewer_denied()):
            return JSONResponse(
                {"ok": False, "error": "Request not found"}, status_code=404
            )
        params.pop("windows", None)
        params.pop("requests", None)
        return JSONResponse({"ok": True, "params": params, "source": source})
    except lco.LcoError as e:
        return _lco_error_response(e)


def _windows_from_midtimes(
    mids: list[tuple[int, float, dict]],
    payload: dict,
    duration_h: float,
    *,
    relabel_epochs: bool = True,
) -> list[dict]:
    """Padded scheduling windows around explicit BJD_TDB mid-times.

    ``mids`` is ``(epoch_abs, mid_bjd, extra)`` per transit; ``extra`` is merged
    into that transit's window (e.g. ``mid_unc_min``). Windows carry the keys
    ``generate_windows`` emits, so ``classify_transits``,
    ``_clip_windows_to_observability`` and ``_repeat_duration`` consume them
    unchanged. With ``relabel_epochs`` the displayed epoch counts from the first
    transit in range, as ``generate_windows`` does; otherwise it is ``epoch_abs``.
    """
    pad_before = float(payload.get("pad_before_min") or 0)
    pad_after = float(payload.get("pad_after_min") or 0)
    half = duration_h / 2.0

    start_jd = _iso_date_to_jd(str(payload.get("range_start")), end_of_day=False)
    end_jd = _iso_date_to_jd(str(payload.get("range_end")), end_of_day=True)

    req_ra = payload.get("ra")
    req_dec = payload.get("dec")
    has_coord = req_ra not in (None, "") and req_dec not in (None, "")
    ra_deg = float(req_ra) if has_coord else None
    dec_deg = float(req_dec) if has_coord else None

    # start_jd/end_jd are calendar JD_UTC; mid_bjd is BJD_TDB, which can be up
    # to ~9 minutes off UTC (see lco._BJD_UTC_BOUNDARY_PAD). Membership can't
    # be decided on the raw BJD_TDB value alone once coordinates make the
    # correction available, so the initial scan is padded (same margin as
    # lco.generate_windows) and re-filtered below once each mid time has been
    # corrected to true JD_UTC.
    pad_days = lco._BJD_UTC_BOUNDARY_PAD.total_seconds() / 86400.0
    scan_start_jd = start_jd - pad_days if has_coord else start_jd
    scan_end_jd = end_jd + pad_days if has_coord else end_jd

    raw_windows = []  # (epoch_abs, mid_bjd, start_jd_win, end_jd_win, extra)
    for epoch_abs, mid_bjd, extra in mids:
        if not (scan_start_jd <= mid_bjd <= scan_end_jd):
            continue
        start_jd_win = mid_bjd - (half / 24.0) - (pad_before / 1440.0)
        end_jd_win = mid_bjd + (half / 24.0) + (pad_after / 1440.0)
        raw_windows.append((epoch_abs, mid_bjd, start_jd_win, end_jd_win, extra))
        if len(raw_windows) > 1000:
            break

    # mid_bjd is BJD_TDB; convert to true JD_UTC when target coordinates are
    # known, same correction as lco.generate_windows. The offset drifts by
    # about a minute per week, negligible over one transit's padded span, so
    # the per-transit correction computed from mid_bjd is reused for that
    # transit's start/end rather than converting all three separately.
    if has_coord and raw_windows:
        mid_jds_utc = transit_obs.bjd_tdb_to_jd_utc(
            [w[1] for w in raw_windows], ra_deg, dec_deg,
        )
    else:
        mid_jds_utc = [w[1] for w in raw_windows]

    windows = []
    for (epoch_abs, mid_bjd, start_jd_win, end_jd_win, extra), mid_jd_utc in zip(raw_windows, mid_jds_utc):
        mid_jd_utc = float(mid_jd_utc)
        # The scan above was padded to not miss a boundary transit; re-filter
        # against the true (unpadded) range now that times are corrected.
        if not (start_jd <= mid_jd_utc <= end_jd):
            continue
        correction = mid_jd_utc - mid_bjd
        windows.append({
            **extra,
            "epoch": epoch_abs,
            "epoch_abs": epoch_abs,
            "mid_bjd": mid_bjd,
            "mid": transit_obs._jd_to_iso_z(mid_jd_utc),
            "start": transit_obs._jd_to_iso_z(start_jd_win + correction),
            "end": transit_obs._jd_to_iso_z(end_jd_win + correction),
        })

    # Match generate_windows: displayed epoch is relative to the first in range.
    if windows and relabel_epochs:
        first = windows[0]["epoch_abs"]
        windows = [{**w, "epoch": w["epoch_abs"] - first} for w in windows]
    return windows


def _ttv_windows(payload: dict, duration_h: float) -> dict:
    """Scheduling windows built from a harmonic TTV model's predicted mid-times.

    ``generate_windows`` extrapolates ``t0 + epoch * period``, which is exactly
    the assumption a TTV fit exists to reject: routing a TTV ephemeris through it
    would collapse it back to a straight line and discard the signal. So the
    predicted transit centres are used directly, padded the same way, and emitted
    with the same window keys the rest of the pipeline consumes
    (``classify_transits``, ``_clip_windows_to_observability``, ``_repeat_duration``).
    """
    target = (payload.get("target") or "").strip()
    run_name = (payload.get("ttv_run") or "").strip()
    planet = (payload.get("planet") or "b").strip().lower() or "b"
    start_dt = payload.get("range_start")
    end_dt = payload.get("range_end")
    if not start_dt or not end_dt:
        return {"ok": False, "error": "date range is required"}

    # Ask the model to extend through the end of the requested range, otherwise
    # it only covers the epochs the fit itself spans.
    model = ttv.get_ttv_model(target, run_name, str(end_dt))
    if not model.get("ok"):
        return model

    points = (model.get("points") or {}).get(planet) or []
    if not points:
        return {"ok": False, "error": f"TTV model has no predicted transits for planet {planet}"}

    # The model's tc is in the fit's own time system; t_offset carries it to BJD.
    t_offset = float(model.get("t_offset") or 0.0)
    mids = []
    for point in points:
        try:
            mids.append((int(point["epoch"]), float(point["tc"]) + t_offset, {}))
        except (KeyError, TypeError, ValueError):
            continue
    windows = _windows_from_midtimes(mids, payload, duration_h)

    result = {"ok": True, "windows": windows, "planet": planet,
              "ttv_run": model.get("run_name", ""), "duration": duration_h}

    # Information gain per transit: which of these are actually worth observing.
    # Best-effort, like observability: a ranking failure must not cost the user
    # their windows, so it is reported and the table simply has no rank column.
    if windows and payload.get("rank"):
        ranking = ttv.get_ttv_ranking(
            target, run_name, str(start_dt), str(end_dt),
            str(payload.get("rank_by") or "total"),
        )
        if ranking.get("ok"):
            by_epoch = {
                row["epoch"]: row for row in ranking.get("rows", [])
                if row.get("planet") == planet
            }
            for w in windows:
                row = by_epoch.get(w["epoch_abs"])
                if row:
                    w["rank"] = row.get("greedy_rank")
                    w["gain_ttv"] = row.get("gain_ttv")
                    w["gain_total"] = row.get("gain_total")
            result["rank_by"] = ranking.get("rank_by")
            result["sigmas"] = ranking.get("sigmas")
        else:
            result["rank_error"] = ranking.get("error", "ranking unavailable")

    return result


def _utc_jd_to_bjd_tdb(utc_jds: list[float], ra_deg: float, dec_deg: float) -> list[float]:
    """Invert ``transit_obs.bjd_tdb_to_jd_utc`` by fixed-point iteration.

    The correction (light travel time plus TDB-UTC) changes by well under a
    second across its own few-minute size, so two passes agree with the
    forward conversion to sub-millisecond.
    """
    import numpy as np

    utc = np.asarray(utc_jds, dtype=float)
    bjd = utc - (np.asarray(transit_obs.bjd_tdb_to_jd_utc(utc, ra_deg, dec_deg)) - utc)
    bjd = bjd + (utc - np.asarray(transit_obs.bjd_tdb_to_jd_utc(bjd, ra_deg, dec_deg)))
    return [float(b) for b in bjd]


def _upload_windows(payload: dict, duration) -> dict:
    """Scheduling windows from an observer's uploaded list of mid-times (#350).

    The list is re-parsed here, whatever the page already checked: it is
    external input. Coordinates are required, since the point of the source is
    each row's visibility and an ISO UTC time needs them to become BJD_TDB.
    """
    if duration in (None, ""):
        return {"ok": False, "error": "transit duration (hours) is required"}
    if not payload.get("range_start") or not payload.get("range_end"):
        return {"ok": False, "error": "date range is required"}
    ra, dec = payload.get("ra"), payload.get("dec")
    if ra in (None, "") or dec in (None, ""):
        return {"ok": False, "error": "target coordinates are required for uploaded mid-times"}
    try:
        parsed = midtimes.parse_midtimes(str(payload.get("midtimes_text") or ""))
    except midtimes.MidtimeError as e:
        return {"ok": False, "error": "uploaded mid-times: " + "; ".join(e.errors),
                "errors": e.errors}

    rows = list(parsed.rows)
    utc_rows = [r for r in rows if r.bjd is None]
    converted = iter(_utc_jd_to_bjd_tdb([r.utc_jd for r in utc_rows], float(ra), float(dec))
                     if utc_rows else [])
    bjds = [r.bjd if r.bjd is not None else next(converted) for r in rows]

    # Without uploaded epochs, number the transits in time order.
    order = sorted(range(len(rows)), key=lambda i: bjds[i])
    mids = []
    for n, i in enumerate(order):
        r = rows[i]
        extra = {"mid_unc_min": r.unc_min} if r.unc_min is not None else {}
        mids.append((n, bjds[i], extra))

    windows = _windows_from_midtimes(mids, payload, float(duration),
                                     relabel_epochs=True)
    return {
        "ok": True,
        "windows": windows,
        "planet": (payload.get("planet") or "").strip().lower(),
        "duration": float(duration),
        "uploaded": {
            "rows": len(rows),
            "in_range": len(windows),
            "out_of_range": len(rows) - len(windows),
            "duplicates_dropped": parsed.duplicates_dropped,
            "time_systems": parsed.time_systems,
        },
    }


def _attach_observability(result: dict, payload: dict, duration_h: float) -> None:
    """Classify each window's observability across the LCO sites, in place.

    Degrades gracefully: a failure here records ``obs_error`` and leaves the
    windows intact, since an unobservable-looking table is worse than no ratings.
    The table is site-driven rather than instrument-driven, so ``kind`` is
    deliberately passed as ``None``; an explicit ``sites`` list narrows it, and
    omitting it evaluates the whole network.
    """
    windows = result.get("windows") or []
    ra = payload.get("ra")
    dec = payload.get("dec")
    if not windows or ra in (None, "") or dec in (None, ""):
        return
    try:
        obs = transit_obs.classify_transits(
            float(ra), float(dec), windows, None, duration_h,
            max_airmass=float(payload.get("obs_airmass") or 2.0),
            twilight=payload.get("twilight") or transit_obs.DEFAULT_TWILIGHT,
            moon_sep_min=float(payload.get("moon_sep_min") or 0.0),
            max_lunar_phase=float(payload.get("max_lunar_phase") or 1.0),
            include_padding=bool(payload.get("include_padding")),
            sites=payload.get("sites") or None,
            pad_before_min=float(payload.get("pad_before_min") or 0.0),
            pad_after_min=float(payload.get("pad_after_min") or 0.0),
        )
        # Booking plans per transit (each useful site alone, either site, a
        # relay), over the padded window: what the schedule page offers in each
        # row's plan dropdown.
        plans = transit_obs.transit_plans(
            float(ra), float(dec), windows, duration_h,
            max_airmass=float(payload.get("obs_airmass") or 2.0),
            twilight=payload.get("twilight") or transit_obs.DEFAULT_TWILIGHT,
            moon_sep_min=float(payload.get("moon_sep_min") or 0.0),
            max_lunar_phase=float(payload.get("max_lunar_phase") or 1.0),
            sites=payload.get("sites") or None,
        )
        for w, o, p in zip(windows, obs, plans):
            w["observability"] = {**o, "plans": p}
    except transit_obs.TransitObsError as e:
        result["obs_error"] = str(e)
    except Exception as e:  # never let astropy break window listing
        result["obs_error"] = f"observability unavailable: {e}"


def _iso_date_to_jd(day: str, end_of_day: bool) -> float:
    """``YYYY-MM-DD`` to JD, at the start or end of that UTC day."""
    parsed = datetime.date.fromisoformat(day)
    moment = datetime.time.max if end_of_day else datetime.time.min
    stamp = datetime.datetime.combine(parsed, moment, tzinfo=datetime.timezone.utc)
    return stamp.timestamp() / 86400.0 + 2440587.5


@lco_router.post("/windows", response_class=JSONResponse)
def api_lco_windows(request: Request, payload: dict = Body(...)):
    """Generate transit windows from explicit t0/period/duration or a catalog lookup."""
    try:
        t0 = payload.get("t0")
        period = payload.get("period")
        duration = payload.get("duration")
        target = (payload.get("target") or "").strip()
        planet = (payload.get("planet") or "").strip().lower()
        # Planets are keyed by letter everywhere (b, c, …). Accept TOI/TFOP
        # candidate forms (".01"/"01" -> b) so a request for ".01" matches the
        # "b" entry the resolvers store.
        planet = gsheet_ephemeris._planet_label(planet) or planet
        source = (payload.get("source") or "catalog").strip().lower()

        # Checked before the t0/period shortcut below: the page always posts a
        # t0/period pair (a linearisation of the TTV fit, shown for reference), so
        # deferring to that shortcut would silently schedule the straight line
        # instead of the TTV model.
        if source == "ttv":
            if duration in (None, ""):
                return JSONResponse(
                    {"ok": False, "error": "transit duration (hours) is required"},
                    status_code=400,
                )
            _require_visible_ttv_run(target, payload.get("ttv_run") or "")
            result = _ttv_windows(payload, float(duration))
            if not result.get("ok"):
                return JSONResponse(result, status_code=400)
            _attach_observability(result, payload, float(duration))
            return JSONResponse(result)

        # Like ttv, checked before the t0/period shortcut: the uploaded list is
        # the ephemeris, and any posted t0/period is only the form's leftover.
        if source == "upload":
            result = _upload_windows(payload, duration)
            if not result.get("ok"):
                return JSONResponse(result, status_code=400)
            _attach_observability(result, payload, float(duration))
            return JSONResponse(result)

        if t0 in (None, "") or period in (None, ""):
            if not target:
                return JSONResponse(
                    {"ok": False, "error": "provide t0+period, or a target to look up"},
                    status_code=400,
                )
            # Only catalog sources resolve server-side. The "linear" fit and
            # individual "dataset_*" sources are computed on the client (via
            # /api/ephemeris/calculate or target-info) and must populate t0/period
            # first, so they can't be looked up here.
            if source == "nasa":
                planets = _query_target_planets_nasa(target)
            elif source == "toi":
                planets = _query_target_planets_toi(target)
            elif source in ("", "catalog"):
                planets = _query_target_planets_catalog(target)
            elif source in ("gsheet", "gsheet_tc", "shared_gsheet", "shared_gsheet_tc"):
                _require_visible_object(_db_path(), target)
                cfg = _user_ephem_sheet_cfg(request, shared=source.startswith("shared_"))
                if not cfg:
                    return JSONResponse(
                        {"ok": False, "error": "no ephemeris Google Sheet configured (see Settings)"},
                        status_code=400,
                    )
                if source in ("gsheet", "shared_gsheet"):
                    planets = _sheet_ephemeris(target, cfg)
                else:
                    # Transit-centers tab -> linear fit; seed epoch assignment
                    # from the sheet ephemeris tab, then the catalog. Duration is
                    # backfilled from that same seed since a fit has none.
                    sheet_ephem = _sheet_ephemeris(target, cfg)
                    seed_planets = _query_target_planets_catalog(target)
                    seed_by_planet = {}
                    for pl in set(sheet_ephem) | set(seed_planets):
                        seed = sheet_ephem.get(pl) or seed_planets.get(pl) or {}
                        if seed.get("t0") is not None and seed.get("period"):
                            seed_by_planet[pl] = seed
                    planets = _sheet_fit_ephemeris(target, cfg, seed_by_planet)
                    for pl, entry in planets.items():
                        seed = sheet_ephem.get(pl) or seed_planets.get(pl) or {}
                        if entry.get("duration") is None and seed.get("duration") is not None:
                            entry["duration"] = seed["duration"]
            else:
                return JSONResponse(
                    {"ok": False, "error": f"click 'Fetch ephemeris' first for the '{source}' source"},
                    status_code=400,
                )
            key = planet if planet in planets else (next(iter(planets)) if planets else None)
            ephem = planets.get(key) if key else None
            if not ephem:
                return JSONResponse(
                    {"ok": False, "error": f"no ephemeris found for {target} {planet}".strip()},
                    status_code=404,
                )
            if ephem.get("error"):
                # The sheet fit explains its own refusal (time scale, too few
                # epochs); pass that on rather than a generic "not found".
                return JSONResponse(
                    {"ok": False, "error": f"{target} {key}: {ephem['error']}"}, status_code=400
                )
            t0 = ephem.get("t0")
            period = ephem.get("period")
            if duration in (None, "") and ephem.get("duration") is not None:
                duration = ephem.get("duration")
            planet = key

        if duration in (None, ""):
            return JSONResponse(
                {"ok": False, "error": "transit duration (hours) is required (none in catalog)"},
                status_code=400,
            )

        req_ra = payload.get("ra")
        req_dec = payload.get("dec")
        windows = lco.generate_windows(
            float(t0),
            float(period),
            float(duration),
            payload.get("range_start"),
            payload.get("range_end"),
            float(payload.get("pad_before_min") or 0),
            float(payload.get("pad_after_min") or 0),
            ra_deg=float(req_ra) if req_ra not in (None, "") else None,
            dec_deg=float(req_dec) if req_dec not in (None, "") else None,
        )
        result = {
            "ok": True,
            "windows": windows,
            "planet": planet,
            "t0": float(t0),
            "period": float(period),
            "duration": float(duration),
        }

        _attach_observability(result, payload, float(duration))

        return JSONResponse(result)
    except lco.LcoError as e:
        return _lco_error_response(e)
    except (TypeError, ValueError) as e:
        return JSONResponse({"ok": False, "error": f"invalid numeric input: {e}"}, status_code=400)


@lco_router.get("/obslog-exposures", response_class=JSONResponse)
def api_lco_obslog_exposures(target: str):
    """Past exposure configurations logged for a target (frames obslog).

    Lists every distinct (instrument, filter, readout, defocus, exp time) the
    target was observed with, newest first, so a recurring observation can reuse
    a prior exposure time. OBJECT values are matched by normalized name, like
    the rest of the app.
    """
    target = (target or "").strip()
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    db = _db_path()
    norm_overrides = _get_norm_name_overrides(db)
    norm = _normalize_target_name(target, norm_overrides)
    try:
        denied = _viewer_denied()
        objects = [
            o for o in _get_frame_objects(db, denied=denied)
            if _normalize_target_name(o, norm_overrides) == norm
        ]
        exposures = _get_exposure_log_for_objects(db, objects, denied=denied)
    except Exception:
        logger.debug("obslog exposure lookup failed for %s", target, exc_info=True)
        return JSONResponse({"ok": False, "error": "obslog lookup failed"}, status_code=500)
    return JSONResponse(
        {"ok": True, "target": target, "objects": sorted(set(objects)), "exposures": exposures}
    )


@lco_router.get("/visibility", response_class=JSONResponse)
def api_lco_visibility(
    ra: float,
    dec: float,
    mid: str,
    duration: float,
    site: str,
    obs_airmass: float = 2.0,
    twilight: str = transit_obs.DEFAULT_TWILIGHT,
    moon_sep_min: float = 0.0,
    max_lunar_phase: float = 1.0,
):
    """Time-series for the inline visibility plot of one transit at one site
    (target + moon altitude, twilight, airmass limit, shaded transit interval)."""
    try:
        series = transit_obs.visibility_series(
            float(ra), float(dec), mid, float(duration), site,
            max_airmass=float(obs_airmass), twilight=twilight,
            moon_sep_min=float(moon_sep_min), max_lunar_phase=float(max_lunar_phase),
        )
        return JSONResponse({"ok": True, **series})
    except transit_obs.TransitObsError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=e.status)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"visibility unavailable: {e}"}, status_code=500)


@lco_router.post("/build", response_class=JSONResponse)
def api_lco_build(payload: dict = Body(...)):
    """Build the LCO requestgroup from the form params without contacting LCO.

    Backs the "Create draft" step: the returned payload is shown in an editable
    editor so the observer can tweak fields (e.g. exposure/requested time) before
    the dry-run. No external call is made here.
    """
    try:
        rg = lco.build_requestgroup(payload.get("kind"), payload)
        _validate_lco_rescue(payload, rg)
        return JSONResponse({"ok": True, "payload": rg, "payload_hash": lco.payload_hash(rg)})
    except lco.LcoError as e:
        return _lco_error_response(e)


def _validate_lco_rescue(payload: dict, requestgroup: dict, user: str | None = None) -> bool:
    from muscat_db.lco_autoschedule import rescue_policy

    try:
        policy = rescue_policy(payload.get("auto_resubmit"), requestgroup.get("proposal", ""))
        if policy is None:
            return False
        children = requestgroup.get("requests") or []
        if len(children) != 1 or len(children[0].get("configurations") or []) != 1 or children[0]["configurations"][0].get("type") != "REPEAT_EXPOSE":
            raise ValueError("Auto-resubmit requires one request with one REPEAT_EXPOSE configuration")
        if not str((children[0].get("location") or {}).get("site") or "").strip():
            raise ValueError("Auto-resubmit requires an explicitly pinned site")
        if int(children[0].get("configuration_repeats", 1)) != 1:
            raise ValueError("Auto-resubmit requires configuration_repeats of 1")
        if user is not None:
            lco._get_lco_api_token(user, require_own_token=True)
        return True
    except (ValueError, TypeError) as exc:
        raise lco.LcoError(str(exc), status=400) from exc


@lco_router.post("/observing-duration", response_class=JSONResponse)
def api_lco_observing_duration(payload: dict = Body(...)):
    """The ``repeat_duration`` a request built from these params would submit.

    Backs the schedule page's Observing duration field: its default, and the
    longest value it accepts, are the number ``build_requestgroup`` derives from
    the request's window, so the rule is not repeated in JavaScript. ``null``
    when the request is not a REPEAT_EXPOSE block. No external call is made.
    """
    try:
        seconds = lco.window_repeat_duration(payload.get("kind"), payload)
        return JSONResponse({"ok": True, "repeat_duration": seconds})
    except lco.LcoError as e:
        return _lco_error_response(e)


def _requestgroup_from_payload(payload: dict) -> dict:
    """The edited requestgroup the observer submitted, else one built from params.

    When the draft editor sends an explicit ``requestgroup`` it is dry-run and
    submitted verbatim (the payload hash then locks submit to exactly what was
    checked); otherwise fall back to building it from the form params.
    """
    edited = payload.get("requestgroup")
    if isinstance(edited, dict) and edited:
        return edited
    return lco.build_requestgroup(payload.get("kind"), payload)


@lco_router.post("/ipp", response_class=JSONResponse)
def api_lco_ipp(request: Request, payload: dict = Body(...)):
    """Run the max-allowable-IPP dry-run on the edited draft (or a params-built
    requestgroup when no edited ``requestgroup`` is supplied)."""
    try:
        user = _request_user(request)
        rg = _requestgroup_from_payload(payload)
        _validate_lco_rescue(payload, rg, user)
        ipp = lco.max_allowable_ipp(rg, user)
        body = {"ok": True}
        # LCO saw less visible time than the request lasts: cut repeat_duration
        # by the overrun it reported and check once more. The fitted payload
        # (and its hash) replaces the draft, so Submit books what passed.
        fit = lco.fit_repeat_duration_to_visibility(rg, ipp)
        if fit is not None:
            rg, body["adjusted"] = fit
            ipp = lco.max_allowable_ipp(rg, user)
        body.update({"payload": rg, "payload_hash": lco.payload_hash(rg), "ipp": ipp})
        return JSONResponse(body)
    except lco.LcoError as e:
        return _lco_error_response(e)


def _record_lco_submission(result: dict, requestgroup: dict, params: dict, user: str | None) -> dict:
    """Persist an accepted booking without ever disguising it as a failed submit.

    Once LCO accepts telescope time it cannot be rolled back here.  A local
    persistence error is therefore returned as an explicit monitoring warning,
    while the enclosing submission response remains successful so a user does
    not retry and accidentally create a duplicate booking.
    """
    monitor_payload = {**params, "requests": requestgroup.get("requests") or [], "_requestgroup": requestgroup}
    try:
        rows = lco_monitor.record_submission(result, monitor_payload, user)
        return {"ok": True, "request_ids": [row["request_id"] for row in rows]}
    except Exception as exc:
        logger.exception("LCO booking accepted but local monitoring registration failed")
        return {"ok": False, "error": str(exc)}


def _submitted_request_ids(result: dict) -> list[int]:
    ids = []
    for child in result.get("requests") or []:
        value = child.get("id") if isinstance(child, dict) else child
        if value is not None:
            ids.append(int(value))
    return ids


def _test_saturation_model(kind: str, ra, dec, focus_mm: float, filter_name: str | None) -> tuple[dict, list[str]]:
    """Predicted target peak rate and full well per plan band, for the plan's saturation pre-check.

    One Pan-STARRS/SkyMapper lookup per plan. Without magnitudes the pre-check
    is skipped and the plan says so, rather than guessing.
    """
    from muscat_db import exposure

    try:
        mags, _source, _approx = exposure.lookup_magnitudes_with_fallback(float(ra), float(dec))
    except Exception as exc:  # noqa: BLE001 - reported in the plan
        logger.warning("target magnitude lookup failed during test plan: %s", exc)
        mags = None
    if not mags:
        return {}, ["no catalog griz magnitudes for the target; saturation pre-check skipped"]
    if kind in test_observations.SINGLE_FILTER_KINDS:
        bands = {filter_name or "rp": test_analysis._calculator_band(kind, filter_name or "rp")}
    else:
        bands = dict(test_analysis.MUSCAT_BAND_CODES)
    model, missing = {}, []
    for key, code in bands.items():
        if not code or code not in mags:
            missing.append(key)
            continue
        peak = exposure.calc_peak(kind, code, float(mags[code]), focus_mm, 1.0)
        model[key] = {"rate": float(peak["peak_electrons"]), "level": exposure._full_well_gain(kind, code)[0]}
    warnings = [f"no magnitude for band(s) {', '.join(missing)}; saturation pre-check skipped there"] if missing else []
    return model, warnings


@lco_router.post("/test-observations/plan", response_class=JSONResponse)
def api_lco_test_plan(request: Request, payload: dict = Body(...)):
    """Generate and persist a deterministic, observer-reviewable test plan.

    Two FOVs are tested, both at PA 0: the optimizer's pointing and the
    target-centred one. The test window never overlaps the selected science
    windows (``test_window_mode``: ``today`` or ``lead``).
    """
    try:
        if not payload.get("fov_candidates"):
            try:
                # pa_step_deg=180 restricts the search to PA 0: rotation is not allowed.
                result = fov_opt.optimize(
                    payload.get("kind"), target=payload.get("target_name") or "",
                    ra=payload.get("ra"), dec=payload.get("dec"),
                    sinistro_mode=payload.get("readout_mode"), pa_step_deg=180.0,
                )
            except Exception as exc:
                # Surface as JSON; an unhandled error would reach the browser as an HTML 500.
                logger.error("FOV optimization failed during test plan: %s", exc, exc_info=True)
                raise test_observations.TestObservationError(f"FOV optimization failed: {exc}") from exc
            if not result.ok:
                raise test_observations.TestObservationError(result.error or "FOV optimization failed")
            best = result.to_dict()
            payload["fov_candidates"] = [
                {"center_ra": best["center_ra"], "center_dec": best["center_dec"], "pa_deg": 0,
                 "comparisons": best.get("comps", []), "edge_margin_arcsec": best.get("margin_arcsec"),
                 "label": "optimized"},
                {"center_ra": best["ra"], "center_dec": best["dec"], "pa_deg": 0,
                 "comparisons": best.get("brightest_in_field", []), "edge_margin_arcsec": best.get("margin_arcsec"),
                 "label": "target-centred"},
            ]
            payload.setdefault("provenance", {})["fov_optimizer"] = {
                "catalog": best.get("catalog"), "fov_arcsec": best.get("fov_arcsec"),
                "margin_arcsec": best.get("margin_arcsec"), "software": test_observations.ANALYSIS_VERSION,
            }
        payload["science_windows"] = payload.get("windows") or []
        if "saturation_model" not in payload:
            model, warnings = _test_saturation_model(
                str(payload.get("kind") or ""), payload.get("ra"), payload.get("dec"),
                float(payload.get("defocus_mm") or 0.0), payload.get("filter"),
            )
            payload["saturation_model"] = model
            payload["plan_warnings"] = [*(payload.get("plan_warnings") or []), *warnings]
        plan = test_observations.generate_plan(payload)
        record = test_observations.create_record(plan, created_by=_request_user(request) or "")
        return JSONResponse({"ok": True, "record": record})
    except test_observations.TestObservationError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


def _test_hidden(record: dict, denied: frozenset[str] | None = None) -> bool:
    """Whether a test observation is on a target the viewer may not see (#144).
    The record carries no proposal, so its target decides, as on /target."""
    denied = _viewer_denied() if denied is None else denied
    return _object_hidden(_db_path(), str(record.get("target") or ""), denied)


def _visible_test_record(observation_id: str) -> dict:
    """The record, or KeyError when it does not exist or the viewer may not see
    it, so a hidden test answers exactly like a missing one."""
    record = test_observations.get_record(observation_id)
    if _test_hidden(record):
        raise KeyError(observation_id)
    return record


def _may_modify_test(record: dict, user: str | None) -> bool:
    """The creator or an admin, with the Jobs page's convention that a record
    without an owner belongs to the ``anonymous`` (local) user."""
    if _jobs_user_is_admin(user):
        return True
    owner = (record.get("created_by") or "anonymous").strip() or "anonymous"
    return owner == ((user or "anonymous").strip() or "anonymous")


def _test_request(record: dict, params: dict, plan_override: dict | None = None) -> tuple[dict, dict]:
    """(request group, merged plan). The editable draft may carry small tweaks
    to the displayed plan; overlay them on the stored plan (which still holds
    the guarded internal keys)."""
    plan = test_observations.merge_plan_override(record["plan"], plan_override)
    base = {**params, "kind": plan["kind"]}
    base["name"] = str(base.get("name") or f"TEST {plan.get('target') or record['id']}")
    if not base["name"].upper().startswith("TEST"):
        base["name"] = "TEST " + base["name"]
    # The test runs only in its own window, never in the science windows the
    # form still carries.
    base["windows"] = [test_observations.request_window(plan)]
    configs = test_observations.request_configurations(plan, base)
    return lco.build_requestgroup(plan["kind"], base, configurations=configs), plan


@lco_router.post("/test-observations/{observation_id}/ipp", response_class=JSONResponse)
def api_lco_test_ipp(observation_id: str, request: Request, payload: dict = Body(...)):
    try:
        record = _visible_test_record(observation_id)
        rg, _plan = _test_request(record, payload, payload.get("plan_override"))
        ipp = lco.max_allowable_ipp(rg, _request_user(request))
        digest = lco.payload_hash(rg)
        record = test_observations.update_record(observation_id, state="validated", payload_hash=digest)
        return JSONResponse({"ok": True, "payload": rg, "payload_hash": digest, "ipp": ipp, "record": record})
    except KeyError:
        return JSONResponse({"ok": False, "error": "test observation not found"}, status_code=404)
    except test_observations.TestObservationError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except lco.LcoError as exc:
        return _lco_error_response(exc)


@lco_router.post("/test-observations/{observation_id}/submit", response_class=JSONResponse)
def api_lco_test_submit(observation_id: str, request: Request, payload: dict = Body(...)):
    if not payload.get("confirm"):
        return JSONResponse({"ok": False, "error": "submission requires explicit confirm"}, status_code=400)
    try:
        record = _visible_test_record(observation_id)
        rg, plan = _test_request(record, payload, payload.get("plan_override"))
        digest = lco.payload_hash(rg)
        if not payload.get("dry_run_hash") or payload["dry_run_hash"] != digest or record["payload_hash"] != digest:
            return JSONResponse({"ok": False, "error": "no matching test-observation dry-run; run the dry-run again"}, status_code=409)
        result = lco.submit_requestgroup(rg, _request_user(request))
        ids = _submitted_request_ids(result)
        # Store the plan as submitted: the analysis matches frames against its
        # exposure times, so draft edits must not be lost here.
        record = test_observations.update_record(observation_id, state="submitted", request_ids=ids, plan=plan)
        params = {**payload, "kind": record["plan"]["kind"], "target_name": record["plan"].get("target") or ""}
        monitoring = _record_lco_submission(result, rg, params, _request_user(request))
        return JSONResponse({"ok": True, "result": result, "record": record, "monitoring": monitoring})
    except KeyError:
        return JSONResponse({"ok": False, "error": "test observation not found"}, status_code=404)
    except test_observations.TestObservationError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except lco.LcoError as exc:
        return _lco_error_response(exc)


@lco_router.get("/test-observations", response_class=JSONResponse)
def api_lco_test_list(target: str | None = None, limit: int = 20):
    """Recent test observations, newest first, optionally for one target.
    Tests on targets the viewer may not see are left out."""
    records = test_observations.list_records(target=target or None, limit=limit, denied=_viewer_denied())
    return JSONResponse({"ok": True, "records": records})


@lco_router.get("/test-observations/{observation_id}", response_class=JSONResponse)
def api_lco_test_status(observation_id: str):
    try:
        return JSONResponse({"ok": True, "record": _visible_test_record(observation_id)})
    except KeyError:
        return JSONResponse({"ok": False, "error": "test observation not found"}, status_code=404)


@lco_router.post("/test-observations/{observation_id}/analyze", response_class=JSONResponse)
def api_lco_test_analyze(observation_id: str, request: Request):
    """Re-run the analysis of a finished test on its ingested frames.

    It overwrites the stored result, so only the test's creator or an admin
    may run it.
    """
    try:
        record = _visible_test_record(observation_id)
        if not _may_modify_test(record, _request_user(request)):
            return JSONResponse({"ok": False, "error": "only the test's creator or an admin may re-analyze it"}, status_code=403)
        return JSONResponse({"ok": True, "record": test_observations.reanalyze(observation_id)})
    except KeyError:
        return JSONResponse({"ok": False, "error": "test observation not found"}, status_code=404)
    except test_observations.TestObservationError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@lco_router.post("/submit", response_class=JSONResponse)
def api_lco_submit(request: Request, payload: dict = Body(...)):
    """Live submission. Guarded: requires explicit confirm AND a payload hash that
    matches a prior successful dry-run, plus the server-side submit switch."""
    try:
        if not payload.get("confirm"):
            return JSONResponse(
                {"ok": False, "error": "submission requires explicit confirm"}, status_code=400
            )
        rg = _requestgroup_from_payload(payload)
        expected = payload.get("dry_run_hash")
        if not expected or expected != lco.payload_hash(rg):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "no matching IPP dry-run for this payload; run the dry-run again",
                },
                status_code=409,
            )
        user = _request_user(request)
        rescue_enabled = _validate_lco_rescue(payload, rg, user)
        if rescue_enabled and not user:
            raise lco.LcoError("Auto-resubmit requires a logged-in submitter with a saved personal token", status=403)
        result = lco.submit_requestgroup(rg, user)
        monitoring = _record_lco_submission(result, rg, payload, user)
        return JSONResponse({"ok": True, "result": result, "monitoring": monitoring})
    except lco.LcoError as e:
        return _lco_error_response(e)


def _lco_split_error_response(e: "lco.LcoError", leg: str) -> JSONResponse:
    body = e.to_dict()
    body["leg"] = leg
    return JSONResponse(body, status_code=e.status)


@lco_router.post("/split-ipp", response_class=JSONResponse)
def api_lco_split_ipp(request: Request, payload: dict = Body(...)):
    """Build+dry-run BOTH legs of a two-site split-transit request (one site
    covering ingress through a handoff, the other the handoff through egress).
    Both legs must pass validation before either can be submitted; this never
    reports a partial pass, naming which leg failed when one does."""
    user = _request_user(request)
    legs = {}
    for key in ("leg_a", "leg_b"):
        try:
            legs[key] = _dry_run_split_leg(payload.get(key) or {}, user)
        except lco.LcoError as e:
            return _lco_split_error_response(e, key)
    return JSONResponse({"ok": True, **legs})


def _dry_run_split_leg(leg: dict, user: str | None) -> dict:
    """Build and dry-run one split leg, fitting repeat_duration to LCO's
    visibility when its dry-run reports the request outlasts it.

    A leg is rebuilt from its params at submit, so a fitted value is returned
    as ``repeat_duration_override`` for the client to send back as the leg's
    explicit ``repeat_duration`` (which ``build_requestgroup`` honours). Each
    build gets a fresh copy: building writes the clipped windows into params.
    """
    kind = leg.get("kind")
    rg = lco.build_requestgroup(kind, copy.deepcopy(leg))
    ipp = lco.max_allowable_ipp(rg, user)
    override = leg.get("repeat_duration") or None
    out = {}
    fit = lco.fit_repeat_duration_to_visibility(rg, ipp)
    if fit is not None:
        override = fit[1][0]["new"]
        rg = lco.build_requestgroup(kind, {**copy.deepcopy(leg), "repeat_duration": override})
        ipp = lco.max_allowable_ipp(rg, user)
        out["adjusted"] = fit[1]
    out.update({
        "payload": rg, "payload_hash": lco.payload_hash(rg), "ipp": ipp,
        "repeat_duration_override": override,
    })
    return out


@lco_router.post("/split-submit", response_class=JSONResponse)
def api_lco_split_submit(request: Request, payload: dict = Body(...)):
    """Live two-site submission. Both legs' dry-run hashes must match before
    either submits. Leg A submits first; leg B only submits if leg A
    succeeds.

    The two submits are NOT atomic -- LCO has no cross-site transactional API
    here, so if leg B's submit fails after leg A's already succeeded, leg A is
    a real, already-committed telescope-time booking. That case is reported as
    ``"partial": true`` (with leg A's booked result included) rather than a
    generic error, so the caller can surface it prominently instead of losing
    track of the committed leg.
    """
    if not payload.get("confirm"):
        return JSONResponse(
            {"ok": False, "error": "submission requires explicit confirm"}, status_code=400
        )
    user = _request_user(request)
    leg_a_params = payload.get("leg_a") or {}
    leg_b_params = payload.get("leg_b") or {}

    try:
        rg_a = lco.build_requestgroup(leg_a_params.get("kind"), leg_a_params)
    except lco.LcoError as e:
        return _lco_split_error_response(e, "leg_a")
    try:
        rg_b = lco.build_requestgroup(leg_b_params.get("kind"), leg_b_params)
    except lco.LcoError as e:
        return _lco_split_error_response(e, "leg_b")

    expected_a = payload.get("dry_run_hash_a")
    if not expected_a or expected_a != lco.payload_hash(rg_a):
        return JSONResponse(
            {"ok": False, "leg": "leg_a", "error": "no matching IPP dry-run for leg A; run the dry-run again"},
            status_code=409,
        )
    expected_b = payload.get("dry_run_hash_b")
    if not expected_b or expected_b != lco.payload_hash(rg_b):
        return JSONResponse(
            {"ok": False, "leg": "leg_b", "error": "no matching IPP dry-run for leg B; run the dry-run again"},
            status_code=409,
        )

    try:
        result_a = lco.submit_requestgroup(rg_a, user)
    except lco.LcoError as e:
        # Neither leg is booked yet.
        return _lco_split_error_response(e, "leg_a")

    monitoring_a = _record_lco_submission(result_a, rg_a, leg_a_params, user)

    try:
        result_b = lco.submit_requestgroup(rg_b, user)
    except lco.LcoError as e:
        return JSONResponse(
            {
                "ok": False,
                "partial": True,
                "error": "leg A booked, leg B failed to submit",
                "leg_a": {"result": result_a, "monitoring": monitoring_a},
                "leg_b": e.to_dict(),
            },
            status_code=e.status,
        )

    monitoring_b = _record_lco_submission(result_b, rg_b, leg_b_params, user)
    if monitoring_a.get("ok") and monitoring_b.get("ok"):
        try:
            lco_monitor.link_relay(result_a["id"], result_b["id"])
        except Exception:
            logger.exception("Could not link the submitted relay request groups")
    return JSONResponse({
        "ok": True,
        "leg_a": {"result": result_a, "monitoring": monitoring_a},
        "leg_b": {"result": result_b, "monitoring": monitoring_b},
    })


@lco_router.get("/monitored-requests", response_class=JSONResponse)
def api_lco_monitored_requests(request: Request):
    """Return locally persisted scheduler requests and pipeline progress."""
    denied = _viewer_denied()
    rows = [
        r for r in lco_monitor.list_requests() if not _is_denied(r.get("proposal"), denied)
    ]
    user = _request_user(request)
    admin = bool(user) and _jobs_user_is_admin(user)
    for row in rows:
        row["can_modify"] = bool(user) and (admin or row["user_name"] == user)
        row["datasets"] = [d for d in row["datasets"] if not _is_denied(
            row["proposal"], denied, instrument=d["instrument"],
            obsdate=d["obsdate"], obj=d["target"],
        )]
    for row in rows:
        row["relay_request_id"] = next((r["request_id"] for r in rows
            if r["requestgroup_id"] == row["relay_requestgroup_id"] and r["can_modify"]
            and r["request_state"] not in lco_monitor.TERMINAL_REQUEST_STATES), None)
    from muscat_db.lco_rescue import proposal_usage

    usage = [r for r in proposal_usage(_db_path()) if not _is_denied(r.get("proposal"), denied)]
    return JSONResponse({"ok": True, "requests": rows, "rescue_usage": usage})


def _modifiable_lco_request(request: Request, request_id: int, payload: dict) -> dict:
    if payload.get("confirm") is not True:
        raise HTTPException(400, "Action requires explicit confirmation")
    row = lco_monitor.get_request(request_id)
    if not row or _is_denied(row["proposal"], _viewer_denied()):
        raise HTTPException(404, "Monitored request not found")
    user = _request_user(request)
    if not user or not (_jobs_user_is_admin(user) or row["user_name"] == user):
        raise HTTPException(403, "Only the submitter or an admin may modify this request")
    return row


@lco_router.delete("/monitored-requests/{request_id}", response_class=JSONResponse)
def api_lco_delete_monitored_request(request: Request, request_id: int, payload: dict = Body(...)):
    _modifiable_lco_request(request, request_id, payload)
    try:
        lco_monitor.delete_request(request_id)
    except lco.LcoError as exc:
        return _lco_error_response(exc)
    return JSONResponse({"ok": True})


@lco_router.post("/monitored-requests/{request_id}/cancel", response_class=JSONResponse)
def api_lco_cancel_monitored_request(request: Request, request_id: int, payload: dict = Body(...)):
    row = _modifiable_lco_request(request, request_id, payload)
    if row["request_state"] in lco_monitor.TERMINAL_REQUEST_STATES:
        return JSONResponse({"ok": False, "error": "Request is already terminal"}, status_code=409)
    # The portal cancels a whole group, so authorize every tracked child.
    with get_conn(_db_path()) as conn:
        children = conn.execute("SELECT request_id FROM lco_observation_requests WHERE requestgroup_id=?",
                                (row["requestgroup_id"],)).fetchall()
    for child in children:
        _modifiable_lco_request(request, child[0], payload)
    try:
        lco.cancel_requestgroup(row["requestgroup_id"], _request_user(request))
    except lco.LcoError as exc:
        return _lco_error_response(exc)
    lco_monitor.mark_group_canceled(row["requestgroup_id"])
    return JSONResponse({"ok": True})


def _require_own_archive_token(request: Request) -> None:
    """Issue #210: a viewer denied any proposal reads the LCO archive with their
    own token, never the shared one (which would bypass the proposal filters)."""
    if _viewer_denied():
        lco.require_own_token_for_archive(_request_user(request))


def _visible_archive_rows(rows, denied):
    if not denied:
        return rows
    visible = []
    for row in rows:
        try:
            inst = lco.infer_archive_instrument(row)
        except lco.LcoError:
            inst = ""
        if not _is_denied(row.get("proposal_id"), denied, instrument=inst,
                          obsdate=target_archive._night(row).replace("-", "")[2:],
                          obj=row.get("OBJECT") or row.get("target_name")):
            visible.append(row)
    return visible


@lco_router.get("/archive/frames", response_class=JSONResponse)
def api_lco_archive_frames(
    request: Request,
    instrument: str = "",
    proposal_id: str = "",
    OBJECT: str = "",
    SITEID: str = "",
    TELID: str = "",
    INSTRUME: str = "",
    FILTER: str = "",
    reduction_level: str = "",
    start: str = "",
    end: str = "",
    limit: str = "all",
    stream: bool = False,
    fuzzy_name: str = "",
    request_id: str = "",
):
    try:
        _require_own_archive_token(request)
    except lco.LcoError as e:
        return _lco_error_response(e)
    # Request-id path: a single observation request (e.g. the id in
    # https://observe.lco.global/requests/4236675) fully specifies a dataset on
    # its own, so it short-circuits the coordinate/name search and pulls every
    # frame for that request (paginated) filtered only by reduction level.
    req = request_id.strip()
    if req:
        if not req.isdigit():
            return JSONResponse(
                {"ok": False, "error": f"Request ID must be numeric, got '{req}'."},
                status_code=400,
            )
        # limit=1000 is the archive's max page size; use it so a multi-thousand
        # frame request paginates in a few calls rather than dozens.
        req_filters = {"request_id": req, "reduction_level": reduction_level, "limit": "1000"}
        try:
            result = lco.archive_search_all(req_filters, _request_user(request))
            rows = result.get("results") or []
            denied = _viewer_denied()
            if isinstance(rows, list):
                rows = _visible_archive_rows(rows, denied)
                if denied:
                    result = {**result, "count": len(rows)}
                annotated, dataset_count = _annotate_lco_archive_results(instrument, rows, denied=denied)
                result = dict(result)
                result["results"] = annotated
                result["dataset_count"] = dataset_count
            return JSONResponse({"ok": True, "match_mode": "request_id", "request_id": req, **result})
        except lco.LcoError as e:
            return _lco_error_response(e)

    use_fuzzy = fuzzy_name.strip().lower() in ("1", "true", "yes", "on")
    tel_class = TELID if TELID in ("0m4", "1m0", "2m0") else ""
    all_frames = limit.strip().lower() in ("", "all")
    try:
        requested_limit = None if all_frames else int(limit)
        if requested_limit is not None and not 1 <= requested_limit <= lco._ARCHIVE_MAX_FRAMES:
            raise ValueError
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Limit must be all or a number from 1 to 10000."}, status_code=400)
    max_frames = requested_limit
    try:
        # The page's End (UTC) is the last day wanted; the archive's is exclusive.
        end = lco.archive_inclusive_end(end)
    except ValueError:
        return JSONResponse({"ok": False, "error": "End (UTC) must be a date, YYYY-MM-DD."}, status_code=400)
    filters = {
        "proposal_id": proposal_id,
        "SITEID": SITEID,
        "TELID": "" if tel_class else TELID,
        "INSTRUME": INSTRUME,
        "FILTER": FILTER,
        "reduction_level": reduction_level,
        "start": start,
        "end": end,
        "limit": str(min(max_frames or 1000, 1000)),
        # A target's coordinates/name also match auto-focus, standard-field,
        # and other engineering frames the telescope happened to take near
        # the same footprint (observed: TOI-1807 turned up "auto_focus"
        # frames at the same RLEVEL as real science). reduction_level alone
        # doesn't distinguish these -- an auto-focus frame can carry RLEVEL
        # 91 same as a real exposure -- but OBSTYPE does, and the archive
        # filters on it server-side, so this is one query, not a client-side
        # pass. This is a search for a target's own observations, not a
        # frame-by-request-id lookup, so it's fine for that request-id path
        # above to keep returning every frame regardless of type.
        "OBSTYPE": "EXPOSE",
    }
    # Default: coordinate-primary. Resolve the target name to RA/Dec (ICRS deg)
    # and return every frame whose footprint covers that position. This is robust
    # to OBJECT-header naming variants (WASP-12 vs Wasp-12 vs WASP12). The
    # 'Fuzzy name match' checkbox falls back to the OBJECT header substring match.
    resolved: tuple[float, float, str] | None = None
    if use_fuzzy:
        filters["OBJECT"] = OBJECT
    else:
        name = OBJECT.strip()
        if not name:
            return JSONResponse(
                {"ok": False, "error": "Enter a target name to resolve its coordinates, or enable 'Fuzzy name match'."},
                status_code=400,
            )
        resolved = _resolve_archive_coords(name)
        if resolved is None:
            return JSONResponse(
                {"ok": False, "error": f"Could not resolve coordinates for '{name}'. Check the name or enable 'Fuzzy name match'."},
                status_code=422,
            )
        ra_deg, dec_deg, _source = resolved
        filters["covers"] = f"POINT({ra_deg} {dec_deg})"
    user, denied = _request_user(request), _viewer_denied()

    def finish(result):
        rows = result.get("results") or []
        if isinstance(rows, list):
            # OBSTYPE=EXPOSE (above) doesn't catch an engineering frame that
            # was itself submitted as a plain EXPOSE block (observed:
            # auto-focus sequences filed with a real "e91" filename) -- this
            # is the narrower, OBJECT-based net for that specific case.
            # `count` stays the archive's own total (from archive_search_all),
            # not len(rows): these are local, post-hoc filters on frames the
            # archive already returned as matches, so overwriting `count` here
            # would make a truncated/filtered search's "of N" total equal
            # whatever's left after filtering -- collapsing the "Showing X of
            # Y" truncation banner and the "archive reports N match" branch
            # the template shows when every returned frame gets filtered out.
            rows = [r for r in rows if not lco.is_engineering_object(r.get("OBJECT") or "")]
            result = dict(result)
            result["results"] = rows
        if tel_class and isinstance(rows, list):
            rows = [r for r in rows if str(r.get("TELID") or "").lower().startswith(tel_class)]
            result = dict(result)
            result["results"] = rows
        if denied:
            rows = _visible_archive_rows(rows, denied)
            result = {**result, "results": rows, "count": len(rows)}
        if isinstance(rows, list):
            annotated, dataset_count = _annotate_lco_archive_results(instrument, rows, denied=denied)
            result = dict(result)
            result["results"] = annotated
            result["dataset_count"] = dataset_count
        payload = {"ok": True, "match_mode": "name" if use_fuzzy else "coord", **result}
        if resolved is not None:
            payload["resolved_ra"] = round(resolved[0], 5)
            payload["resolved_dec"] = round(resolved[1], 5)
            payload["resolved_source"] = resolved[2]
        return payload

    if stream and all_frames:
        def events():
            try:
                rows = []
                yield json.dumps({"progress": "Searching all archive frames…"}) + "\n"
                truncated = False
                try:
                    for page in lco.archive_cursor_pages(filters, user):
                        # Keep useful metadata, excluding large archive payloads.
                        rows.extend({k: v for k, v in row.items() if k not in
                                     {"area", "version_set", "related_frames"}} for row in page)
                        yield json.dumps({"progress": "Searching all archive frames…"}) + "\n"
                except lco.ArchiveSearchLimit:
                    truncated = True
                yield json.dumps(finish({"count": len(rows), "results": rows, "truncated": truncated})) + "\n"
            except lco.LcoError as e:
                yield json.dumps(e.to_dict()) + "\n"
        return StreamingResponse(events(), media_type="application/x-ndjson", headers={
            "Content-Encoding": "identity", "X-Accel-Buffering": "no",
            "Cache-Control": "no-store, no-transform",
        })
    try:
        return JSONResponse(finish(lco.archive_search_all(filters, user, max_frames=max_frames)))
    except lco.LcoError as e:
        return _lco_error_response(e)


@lco_router.get("/archive/target", response_class=JSONResponse)
def api_lco_archive_target(request: Request, target: str = "", start: str = "", end: str = "",
                           stream: bool = False):
    try:
        _require_own_archive_token(request)
        user, denied = _request_user(request), _viewer_denied()
        if stream:
            def events():
                try:
                    for event in target_archive.inventory_events(
                        target.strip(), user, denied=denied, start=start, end=end,
                    ):
                        yield json.dumps(event) + "\n"
                except lco.LcoError as e:
                    yield json.dumps(e.to_dict()) + "\n"
            return StreamingResponse(events(), media_type="application/x-ndjson", headers={
                # Bypass GZip buffering so page progress reaches the browser immediately.
                "Content-Encoding": "identity", "X-Accel-Buffering": "no",
                "Cache-Control": "no-store, no-transform",
            })
        return JSONResponse(target_archive.inventory(
            target.strip(), user, denied=denied, start=start, end=end,
        ))
    except lco.LcoError as e:
        return _lco_error_response(e)


@lco_router.get("/archive/exofop", response_class=JSONResponse)
def api_lco_archive_exofop(
    OBJECT: str = "",
    instrument: str = "",
    tic: str = "",
):
    """Cross-check an ExoFOP target's reported LCO ``time_series`` against the DB.

    When the ``OBJECT`` target names a known TOI (or resolves to one via the
    local catalogs), fetch the ExoFOP ``time_series`` list and flag each entry as
    already in muscat-db or missing. The existence check is entirely local; it
    makes no LCO archive calls.
    """
    target = (OBJECT or "").strip()
    if not target:
        return JSONResponse(
            {"ok": False, "error": "Enter a target name to check ExoFOP time series."},
            status_code=400,
        )
    report = exofop.build_time_series_report(
        target, tic=(tic or "").strip() or None, denied=_viewer_denied()
    )
    if not report.get("ok"):
        return JSONResponse(
            {
                "ok": False,
                "error": report.get("error", "not a TOI"),
                "needs_tic": bool(report.get("needs_tic")),
            }
        )
    return JSONResponse(
        {
            "ok": True,
            "match_mode": "exofop",
            "toi": report["toi"],
            "tic": report.get("tic"),
            "time_series": report["time_series"],
            "total": report["total"],
        }
    )


@lco_router.post("/archive/exofop-download", response_class=JSONResponse)
def api_lco_archive_exofop_download(request: Request, payload: dict = Body(...)):
    """Download the LCO frames behind one ExoFOP time-series entry.

    An ExoFOP ``time_series`` row's ``tstag`` is *not* an LCO request id --
    it's ExoFOP's own internal Data Tag (see ``exofop`` module docstring),
    confirmed against the live archive to resolve to zero frames under
    ``request_id=<tstag>`` for both a 2020 and a 2024 report. So this
    searches the archive by the entry's target name + reported UT date
    instead (``exofop.archive_search_by_target_date``, the same search the
    "Search LCO Archive" tab uses), then starts the standard background
    download + ingest job, so a missing dataset can be fetched in one click.
    """
    try:
        _require_own_archive_token(request)
        target = str(payload.get("target") or "").strip()
        tsdate = str(payload.get("tsdate") or "").strip()
        if not target or not tsdate:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Target name and observation date are required to search "
                             "the LCO archive for this time-series entry.",
                },
                status_code=400,
            )
        reduction_level = str(payload.get("reduction_level") or "91")
        rows = exofop.archive_search_by_target_date(
            target, tsdate, reduction_level=reduction_level, user_name=_request_user(request),
            site=str(payload.get("site") or "").strip(),
            instrument=str(payload.get("exofop_instrument") or "").strip(),
        )
        if not rows:
            return JSONResponse(
                {"ok": False, "error": f"No frames found in the LCO archive for {target!r} around {tsdate}."},
                status_code=404,
            )
        annotated, _dataset_count = _annotate_lco_archive_results(
            str(payload.get("instrument") or ""), rows, denied=_viewer_denied()
        )
        frames = [dict(f) for f in annotated]
        job = lco.start_archive_download(
            frames,
            overwrite=bool(payload.get("overwrite")),
            auto_ingest=True,
            user_name=request.state.user,
            server_side=True,
        )
        _persist_lco_archive_download_row(_lco_archive_download_row(job))
        return JSONResponse({"ok": True, **job})
    except lco.LcoError as e:
        return _lco_error_response(e)


@lco_router.post("/archive/request-download", response_class=JSONResponse)
def api_lco_archive_request_download(request: Request, payload: dict = Body(...)):
    """Download every frame of one LCO observation request (issue #256).

    The server runs the same request-ID search as "Fetch request" and queues
    the result as one background download and ingest job, so a whole night
    takes a request ID and one click. The browser never posts the frame list,
    so the client payload cap does not apply. A search that hits the archive
    frame limit is refused rather than downloaded as a silent subset.
    """
    try:
        _require_own_archive_token(request)
        req = str(payload.get("request_id") or "").strip()
        if not req.isdigit():
            return JSONResponse(
                {"ok": False, "error": f"Request ID must be numeric, got '{req}'."},
                status_code=400,
            )
        reduction_level = str(payload.get("reduction_level", "91")).strip()
        if reduction_level and not reduction_level.isdigit():
            return JSONResponse(
                {"ok": False, "error": f"Reduction level must be numeric, got '{reduction_level}'."},
                status_code=400,
            )
        # limit=1000 is the archive's max page size, as in the request-ID search.
        filters = {"request_id": req, "reduction_level": reduction_level, "limit": "1000"}
        result = lco.archive_search_all(filters, _request_user(request))
        rows = result.get("results") or []
        if result.get("truncated"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Request {req} reached the archive search limit of {lco._ARCHIVE_MAX_FRAMES} frames; "
                             "choose a reduction level to narrow it.",
                },
                status_code=413,
            )
        if not rows:
            return JSONResponse(
                {"ok": False, "error": f"No frames found in the LCO archive for request {req}."},
                status_code=404,
            )
        annotated, _dataset_count = _annotate_lco_archive_results("", rows, denied=_viewer_denied())
        job = lco.start_archive_download(
            [dict(f) for f in annotated],
            overwrite=bool(payload.get("overwrite")),
            auto_ingest=True,
            user_name=request.state.user,
            server_side=True,
            request_id=req,
        )
        _persist_lco_archive_download_row(_lco_archive_download_row(job))
        return JSONResponse({"ok": True, "request_id": req, **job})
    except lco.LcoError as e:
        return _lco_error_response(e)


@lco_router.post("/archive/download", response_class=JSONResponse)
def api_lco_archive_download(request: Request, payload: dict = Body(...)):
    try:
        _require_own_archive_token(request)
        frames = payload.get("frames")
        if not isinstance(frames, list) or not frames:
            return JSONResponse({"ok": False, "error": "no frames selected"}, status_code=400)
        if lco._ARCHIVE_DOWNLOAD_MAX_FRAMES > 0 and len(frames) > lco._ARCHIVE_DOWNLOAD_MAX_FRAMES:
            return JSONResponse(
                {"ok": False, "error": f"At most {lco._ARCHIVE_DOWNLOAD_MAX_FRAMES} frames are allowed per download"},
                status_code=413,
            )
        payload_bytes = len(json.dumps(frames, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
        if payload_bytes > lco._ARCHIVE_DOWNLOAD_MAX_PAYLOAD_BYTES:
            return JSONResponse(
                {"ok": False, "error": f"Frame payload exceeds {lco._ARCHIVE_DOWNLOAD_MAX_PAYLOAD_BYTES} bytes"},
                status_code=413,
            )
        if payload.get("background"):
            job = lco.start_archive_download(
                frames,
                overwrite=bool(payload.get("overwrite")),
                auto_ingest=True,
                user_name=request.state.user,
            )
            _persist_lco_archive_download_row(_lco_archive_download_row(job))
            return JSONResponse({"ok": True, **job})
        foreground_limit = max(1, int(os.environ.get("MUSCAT_LCO_ARCHIVE_FOREGROUND_MAX_FRAMES", "10")))
        if len(frames) > foreground_limit:
            return JSONResponse(
                {"ok": False, "error": f"Foreground downloads are limited to {foreground_limit} frames; use background mode"},
                status_code=413,
            )
        results = lco.download_frames(frames, overwrite=bool(payload.get("overwrite")))
        return JSONResponse({"ok": True, "results": results})
    except lco.LcoError as e:
        return _lco_error_response(e)


@lco_router.post("/archive/download/{job_id}/cancel", response_class=JSONResponse)
def api_lco_archive_download_cancel(job_id: str):
    try:
        job = lco.cancel_archive_download(job_id)
        _persist_lco_archive_download_row(_lco_archive_download_row(job))
        return JSONResponse({"ok": True, **job})
    except lco.LcoError as e:
        return _lco_error_response(e)


@lco_router.get("/archive/downloads", response_class=JSONResponse)
def api_lco_archive_downloads():
    """Live archive-download jobs of this server process, newest first.

    Light per-job rows (no frame/result lists) for pages that mirror download
    state, e.g. the ExoFOP obslog table on the LCO archive page.
    """
    rows = _visible_jobs([_lco_archive_download_row(job) for job in lco.archive_download_jobs()])
    keys = ("key", "run_id", "state", "inst", "date", "target", "run_name",
            "error_desc", "started_at", "user_name")
    return JSONResponse({"ok": True, "jobs": [{k: r.get(k) for k in keys} for r in rows]})


@lco_router.get("/archive/download/{job_id}", response_class=JSONResponse)
def api_lco_archive_download_status(job_id: str):
    try:
        job = lco.archive_download_status(job_id)
        if job.get("state") in {"done", "error", "cancelled"}:
            _persist_lco_archive_download_row(_lco_archive_download_row(job))
        return JSONResponse({"ok": True, **job})
    except lco.LcoError as e:
        return _lco_error_response(e)


# Helper to fetch fitted transit centers for a run
def _bjd_to_yymmdd(bjd: float) -> str:
    """UTC obsdate (YYMMDD) for a Barycentric Julian Date.

    Used to give a manually entered transit center a display date matching the
    project's obsdate convention (the Date column of the fitted-dataset rows).
    The one-day-scale barycentric-vs-geocentric offset is irrelevant at date
    granularity, so a plain JD->UTC conversion is used. Returns "" if the value
    is not a finite, convertible number.
    """
    try:
        unix = (float(bjd) - 2440587.5) * 86400.0
        return datetime.datetime.fromtimestamp(
            unix, tz=datetime.timezone.utc
        ).strftime("%y%m%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


# Kepler's BKJD zero point. timer wrote ``tc.txt`` as ``t0 + ref_time - 2454833``
# until john-livingston/timer@de8180f ("tc.txt: report transit times in data
# native time system, drop hardcoded kepler offset"), after which the file
# carries the light curve's own time system -- BJD_TDB, since muscat-db never
# sets timer's ``timeoffset``. Both conventions are on disk: every run predating
# the engine update on this host holds BKJD, every run after it holds BJD, so
# tc.txt has to be normalised per run rather than offset unconditionally.
_BKJD_TO_BJD = 2454833.0

# Any BKJD transit center is < 10^5; any BJD one is > 2.4 x 10^6. Used only when
# a run's reference time is unavailable.
_BJD_FLOOR = 2_400_000.0


def _timer_ref_time(rdir: pathlib.Path) -> float | None:
    """The ``ref. time`` timer subtracted from a run's light curves, or None.

    timer logs one line per input dataset; the log is truncated per run, so the
    first line belongs to the run being read. Datasets of one run share a night,
    hence a single line is enough to anchor the time system.
    """
    log_file = rdir / "timer-fit.log"
    if not log_file.is_file():
        return None
    try:
        with open(log_file) as lf:
            for line in lf:
                if "ref. time:" in line:
                    try:
                        return float(line.split("ref. time:")[-1].strip())
                    except ValueError:
                        return None
    except OSError:
        logger.debug("failed to read ref. time from %s", log_file, exc_info=True)
    return None


def _tc_txt_to_bjd(value: float, ref_time: float | None) -> float:
    """Normalise a ``tc.txt`` transit center to BJD, whichever timer wrote it.

    The two candidate readings sit 2454833 days apart while a transit center
    stays near the night it was observed, so picking the candidate nearest
    ``ref_time`` identifies the convention unambiguously -- with a margin no
    plausible fit can close, not a tuned tolerance.
    """
    if ref_time is None:
        return value if value > _BJD_FLOOR else value + _BKJD_TO_BJD
    return min(
        (value, value + _BKJD_TO_BJD),
        key=lambda candidate: abs(candidate - ref_time),
    )


def _get_run_fitted_params(inst: str, date: str, target: str, run_id: str | None) -> dict:
    """Per-planet fitted ephemeris from a run's outputs (the Fitted Parameters
    Summary), not the input ``sys.yaml`` priors.

    Returns ``{planet: {"tc", "unc", "dur", "dur_unc"}}`` with whatever is
    available. The transit center (``tc``, BJD) comes from ``out/tc.txt`` when
    present -- normalised by :func:`_tc_txt_to_bjd`, since the file's time
    system depends on the timer version that wrote it -- otherwise from
    ``out/summary.csv`` (``t0[idx]`` + the run's reference time). The transit
    duration (``dur``, hours) comes from ``summary.csv`` (``dur[idx]``, stored
    in days). ``period`` is deliberately not read here: it is held fixed in the
    fit and never appears in the summary.
    """
    import csv
    import yaml
    fitted: dict[str, dict] = {}
    try:
        rdir = fit.fit_output_dir(inst, date, target, run_id or None)
        out_dir = rdir / "out"

        # Index -> planet letter mapping (summary rows are keyed e.g. "dur[0]").
        planets_fitted = "b"
        fit_yaml = rdir / "fit.yaml"
        if fit_yaml.is_file():
            with open(fit_yaml) as f:
                cfg = yaml.safe_load(f) or {}
                planets_fitted = str(cfg.get("planets", "b"))

        # Anchors both readers below: tc.txt is written in the light curves'
        # own time system, summary.csv relative to this value.
        ref_time = _timer_ref_time(rdir)

        # Transit centers from tc.txt take precedence for t0 when present.
        tc_txt = out_dir / "tc.txt"
        if tc_txt.is_file():
            with open(tc_txt) as f:
                for line in f:
                    parts = line.strip().split()
                    if len(parts) >= 3:
                        pl = parts[0]
                        entry = fitted.setdefault(pl, {})
                        entry["tc"] = _tc_txt_to_bjd(float(parts[1]), ref_time)
                        entry["unc"] = float(parts[2])

        # Fitted Parameters Summary: t0[idx] (if not already from tc.txt) and dur[idx].
        summary_csv = out_dir / "summary.csv"
        if summary_csv.is_file():
            with open(summary_csv) as f:
                reader = csv.reader(f)
                headers = next(reader)
                headers[0] = "parameter"
                for row in reader:
                    if not row:
                        continue
                    rd = dict(zip(headers, row))
                    param = rd.get("parameter", "")
                    if "[" not in param or not param.endswith("]"):
                        continue
                    base, _, idx_str = param[:-1].partition("[")
                    try:
                        idx = int(idx_str)
                    except ValueError:
                        continue
                    if idx >= len(planets_fitted):
                        continue
                    pl = planets_fitted[idx]
                    entry = fitted.setdefault(pl, {})
                    try:
                        if base == "t0" and "tc" not in entry and ref_time is not None:
                            entry["tc"] = float(rd["mean"]) + ref_time
                            entry["unc"] = float(rd["sd"])
                        elif base == "dur":
                            entry["dur"] = float(rd["mean"]) * 24.0  # days -> hours
                            entry["dur_unc"] = float(rd["sd"]) * 24.0
                    except (ValueError, KeyError):
                        pass
    except Exception:
        logger.debug("failed to read fitted transit params for %s/%s/%s/%s", inst, date, target, run_id, exc_info=True)
    return fitted


def _transit_fit_observation_span(rdir: pathlib.Path) -> tuple[float, float] | None:
    """Return the BJD span covered by a transit fit's input light curves."""
    start: float | None = None
    end: float | None = None
    for csv_path in rdir.glob("*.csv"):
        try:
            with open(csv_path, newline="") as f:
                reader = csv.DictReader(f)
                if not reader.fieldnames:
                    continue
                time_key = next(
                    (key for key in ("BJD_TDB", "BJD", "time", "#time") if key in reader.fieldnames),
                    None,
                )
                if time_key is None:
                    continue
                for row in reader:
                    try:
                        value = float(row[time_key])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not math.isfinite(value):
                        continue
                    start = value if start is None else min(start, value)
                    end = value if end is None else max(end, value)
        except OSError:
            logger.debug("failed to read transit-fit input span from %s", csv_path, exc_info=True)
    if start is None or end is None:
        return None
    return start, end


def _classify_transit_coverage(
    rdir: pathlib.Path,
    planets_fitted: str,
    planets_ephem: dict,
    fitted: dict,
) -> str:
    """Classify the observed event as full, ingress-only, or egress-only.

    The run type describes test versus production sampling and is unrelated to
    event coverage. Coverage instead comes from the actual light-curve time
    span relative to the fitted transit contacts. Input ephemerides are used
    only when a fixed parameter is absent from the fitted summary.
    """
    span = _transit_fit_observation_span(rdir)
    if span is None:
        return ""
    start, end = span
    midpoint = (start + end) / 2.0

    for planet in planets_fitted:
        ephem = planets_ephem.get(planet) or {}
        fit_params = fitted.get(planet) or {}
        tc = fit_params.get("tc", ephem.get("t0"))
        duration_hours = fit_params.get("dur", ephem.get("duration"))
        try:
            tc = float(tc)
            duration_hours = float(duration_hours)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(tc) or not math.isfinite(duration_hours) or duration_hours <= 0:
            continue

        # An input catalog T0 can be many epochs away from the observation.
        # Move it onto the observed epoch when a fitted local Tc is unavailable.
        if fit_params.get("tc") is None:
            try:
                period = float(ephem.get("period"))
                if period > 0:
                    tc += round((midpoint - tc) / period) * period
            except (TypeError, ValueError):
                pass

        half_duration_days = duration_hours / 48.0
        ingress = tc - half_duration_days
        egress = tc + half_duration_days
        includes_ingress = start <= ingress <= end
        includes_egress = start <= egress <= end
        if includes_ingress and includes_egress:
            return "full"
        if includes_ingress:
            return "ing"
        if includes_egress:
            return "egr"
    return ""


def _is_full_transit_fit_job(job: dict) -> bool:
    """Return whether an ephemeris dataset came from a production fit run."""
    run_type = str(job.get("run_type") or "").strip().lower()
    if run_type:
        return run_type == "full"
    # Older persisted jobs predate the run_type column. Recover their mode from
    # the immutable run metadata/log rather than silently treating them as test
    # or dropping valid historical production fits.
    try:
        rdir = fit.fit_output_dir(
            job["instrument"],
            job["obsdate"],
            job["target"],
            (job.get("run_id") or "") or None,
        )
        return fit._detect_run_type(rdir) == "full"
    except (KeyError, OSError):
        logger.debug("failed to detect legacy ephemeris run type", exc_info=True)
        return False


@ads_router.get("/config", response_class=JSONResponse)
def api_ads_config(request: Request):
    """Report whether the ADS API token is configured. No secrets."""
    token, source = _ads_token_for_request(request)
    user = _request_user(request)
    return JSONResponse({
        "ok": True,
        "token_configured": bool(token),
        "token_source": source,
        "user_token_configured": source == "user",
        "global_token_configured": bool(_global_ads_token()),
        "user": user,
    })


@target_router.get("/publications", response_class=JSONResponse)
async def api_target_publications(request: Request, q: str):
    import urllib.parse

    q = (q or "").strip()
    if not q:
        return JSONResponse({"ok": False, "error": "Query parameter q is required"}, status_code=400)

    token, _source = _ads_token_for_request(request)
    if not token:
        return JSONResponse({
            "ok": False,
            "error": "ADS API token is not configured. Save your token in Settings.",
            "token_missing": True
        }, status_code=400)

    params = {
        "q": q,
        "fq": "collection:astronomy",
        "fl": "bibcode,title,author,pubdate,pub,citation_count",
        "sort": "date desc",
        "rows": 20
    }
    url = "https://api.adsabs.harvard.edu/v1/search/query?" + urllib.parse.urlencode(params)

    try:
        response = await _async_get(url, headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "MuSCAT-db/0.1.0"
        })
        data = response.json()
        docs = data.get("response", {}).get("docs", [])
        return JSONResponse({"ok": True, "papers": docs})
    except httpx.HTTPStatusError as e:
        try:
            err_msg = e.response.json().get("error", {}).get("message", str(e))
        except Exception:
            err_msg = str(e)
        return JSONResponse({"ok": False, "error": f"ADS API returned error: {err_msg}"}, status_code=e.response.status_code)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Failed to query ADS: {str(e)}"}, status_code=500)


@ephemeris_router.get("/targets", response_class=JSONResponse)
def api_ephemeris_targets():
    with _DB_LOCK:
        fit.sync_jobs()
        all_jobs = get_job_store().all()
        existing_keys = {j["key"] for j in all_jobs if j["type"] == "transit_fit"}
        orphan_fits = fit.orphan_fits(existing_keys)
        all_jobs.extend(orphan_fits)
        all_jobs = _visible_jobs(all_jobs)
        completed = [j for j in all_jobs if j["type"] == "transit_fit" and j["state"] == "done"]
        norm_overrides = _get_norm_name_overrides(_db_path())
        targets = sorted({_normalize_target_name(j["target"], norm_overrides) for j in completed if j.get("target")})
    return JSONResponse({"ok": True, "targets": targets})


def _shared_ephem_sheet_owner() -> str:
    owner = (os.environ.get("MUSCAT_SHARED_EPHEM_SHEET_USER") or "jerome").strip()
    return "" if owner.lower() == "none" else owner


def _on_shared_sheet_team(request) -> bool:
    """Whether the requester may read the team's shared ephemeris sheet:
    a signed-in user on the team (admins always are). Fails closed."""
    viewer = _request_user(request) if request else None
    if not viewer:
        return False
    try:
        from muscat_db import access
        return not access.is_scoped(_db_path(), viewer)
    except Exception:
        logger.exception("team lookup failed for %s; withholding the shared sheet", viewer)
        return False


def _user_ephem_sheet_cfg(request, *, shared: bool = False) -> dict | None:
    """Load the personal or designated shared source, with tab defaults.

    Never accept an arbitrary source owner from a request. The shared sheet
    is the team's planning list, so only team members get it (#354): a scoped
    viewer or an anonymous request gets None, the same answer as having no
    sheet configured, and uses their own sheet from Settings instead.
    """
    if shared and not _on_shared_sheet_team(request):
        return None
    user = _shared_ephem_sheet_owner() if shared else (_request_user(request) if request else None)
    if not user:
        return None
    try:
        cfg = get_user_ephem_sheet(user)
    except UserSettingsError:
        logger.debug("could not read ephemeris sheet config for %s", user, exc_info=True)
        return None
    if not cfg:
        return None
    return {
        "url": cfg["url"],
        "ephem_tab": cfg.get("ephem_tab") or gsheet_ephemeris.DEFAULT_EPHEM_TAB,
        "tc_tab": cfg.get("tc_tab") or gsheet_ephemeris.DEFAULT_TC_TAB,
        "ephem_cols": cfg.get("ephem_cols") or {},
        "tc_cols": cfg.get("tc_cols") or {},
    }


def _sheet_ephemeris(target: str, cfg: dict) -> dict:
    """``{planet: {t0, period, duration, *_unc}}`` from the sheet ephemeris tab."""
    try:
        return gsheet_ephemeris.query_target_ephemeris(
            target, cfg["url"], cfg["ephem_tab"], cfg.get("ephem_cols")
        )
    except gsheet_ephemeris.GsheetError:
        return {}


def _sheet_time_scale_problem(time_system: dict | None) -> str | None:
    """Why the transit-centers tab cannot feed a fit, or None when its times are
    confirmed BJD_TDB.

    ``parse_transit_csv`` only labels the time scale; the upload path then asks
    the user to confirm before import. The sheet path has no such prompt, so an
    unspecified or unsupported scale is refused here with the same reasoning:
    scheduling from transit centers that are secretly BJD_UTC, or whose scale
    nobody stated, moves predicted windows by about a minute today and silently
    more as TDB and UTC drift apart."""
    if not time_system or not time_system.get("confirmed"):
        return (
            "transit-centers tab does not identify its time scale as BJD_TDB; "
            "label the tc column, e.g. 'tc (BJD_TDB)'"
        )
    if not time_system.get("supported"):
        return (
            f"transit-centers tab is in {time_system.get('value')}, which cannot be used "
            "as BJD_TDB without an explicit time-scale conversion"
        )
    return None


def _sheet_fit_ephemeris(target: str, cfg: dict, seed_by_planet: dict) -> dict:
    """Linear-fit ``{planet: {t0, period, *_unc}}`` from the sheet transit-centers
    tab. ``seed_by_planet`` supplies a per-planet ``{t0, period}`` used only to
    assign integer epochs when the tab has no explicit epoch column; the fit
    re-derives t0/period from the transit centers.

    A planet whose rows cannot yield a real fit (unconfirmed or unsupported time
    scale, missing epochs, fewer than two distinct epochs) maps to
    ``{"error": reason}`` with no ``t0``/``period``, so callers can tell the user
    why instead of scheduling from a reference ephemeris or the regression's
    placeholder period dressed up as a fit."""
    try:
        parsed = gsheet_ephemeris.query_target_transit_centers(
            target, cfg["url"], cfg["tc_tab"], cfg.get("tc_cols")
        )
    except gsheet_ephemeris.GsheetError:
        return {}
    by_planet: dict[str, list[dict]] = {}
    for row in parsed.get("rows") or []:
        by_planet.setdefault(row["planet"], []).append(row)
    if not by_planet:
        return {}

    time_scale_problem = _sheet_time_scale_problem(parsed.get("time_system"))
    if time_scale_problem:
        return {planet: {"error": time_scale_problem} for planet in by_planet}

    results: dict = {}
    for planet, points in by_planet.items():
        seed = seed_by_planet.get(planet) or {}
        t0_seed = seed.get("t0")
        p_seed = seed.get("period")
        have_seed = t0_seed is not None and p_seed
        if not have_seed and any(pt.get("source_epoch") is None for pt in points):
            results[planet] = {
                "error": "transit-centers tab has no epoch column and no seed ephemeris "
                         "to assign epochs from"
            }
            continue
        # The reference ephemeris only anchors epoch assignment and the
        # regression's design matrix. Without a seed every epoch is explicit,
        # so the 1.0 d placeholder never influences a successful fit and is
        # never returned.
        t0_ref = float(t0_seed) if have_seed else float(points[0]["tc"])
        p_ref = float(p_seed) if have_seed else 1.0
        epochs, tcs, uncs = [], [], []
        for pt in points:
            epoch = pt.get("source_epoch")
            if epoch is None:
                epoch = ephemeris_math.assign_epoch(pt["tc"], t0_ref, p_ref)
            epochs.append(epoch)
            tcs.append(pt["tc"])
            uncs.append(pt["tc_unc"])
        fit_result = ephemeris_math.fit_linear_ephemeris(
            epochs, tcs, uncs, t0_ref, p_ref, fit_method="unweighted"
        )
        if not fit_result["was_fit"]:
            results[planet] = {
                "error": "linear fit needs at least 2 transit centers at distinct epochs "
                         f"({len(points)} row(s), {len(set(epochs))} distinct epoch(s))"
            }
            continue
        entry: dict = {"t0": fit_result["t0_fit"], "period": fit_result["period_fit"]}
        if fit_result.get("t0_fit_unc"):
            entry["t0_unc"] = fit_result["t0_fit_unc"]
        if fit_result.get("period_fit_unc"):
            entry["period_unc"] = fit_result["period_fit_unc"]
        results[planet] = entry
    return results


def _target_coordinates(target: str) -> dict | None:
    """Pointing coordinates for the schedule page: catalog CSVs first, then
    SIMBAD and ExoFOP.

    The ephemeris catalogs (NASA/TOI) are consulted first via
    ``resolve_target_astrometry``; when the target is in neither, it falls back
    to SIMBAD and then ExoFOP, so a catalog-less target still gets
    coordinates instead of an empty RA/Dec field. Returns ``{"ra", "dec",
    "source", "epoch", "pmra", "pmdec"}`` (source one of nasa/toi/simbad/exofop;
    epoch a Julian year; proper motion mas/yr, None when unknown) or None when
    unresolved. The epoch matters: the catalogs are Gaia DR2 at 2015.5, so a
    high proper-motion star is arcseconds away from its catalog position."""
    return resolve_target_astrometry(target)


def _linear_fit_seed(*candidates: dict | None) -> dict | None:
    """Provenance of the seed the schedule page's linear fit anchors on.

    The page seeds from the reference ephemeris, then NASA, then TOI (the first
    with both t0 and period); this mirrors that order and returns
    ``{"source", "t0", "period", "refs"}`` with ``source`` one of NASA / TOI /
    local CSV and ``refs`` the per-parameter papers ({} when not recorded).
    """
    for entry in candidates:
        if entry and entry.get("t0") is not None and entry.get("period") is not None:
            return {
                "source": entry.get("source") or "catalog",
                "t0": entry["t0"],
                "period": entry["period"],
                "refs": dict(entry.get("refs") or {}),
            }
    return None


@ephemeris_router.get("/target-info", response_class=JSONResponse)
def api_ephemeris_target_info(target: str, request: Request):
    target = (target or "").strip()
    if not target:
        return JSONResponse({"ok": False, "error": "Target is required"}, status_code=400)
    
    with _DB_LOCK:
        fit.sync_jobs()
        all_jobs = get_job_store().all()
        existing_keys = {j["key"] for j in all_jobs if j["type"] == "transit_fit"}
        orphan_fits = fit.orphan_fits(existing_keys)
        all_jobs.extend(orphan_fits)
        all_jobs = _visible_jobs(all_jobs)

        norm_overrides = _get_norm_name_overrides(_db_path())
        norm_t = _normalize_target_name(target, norm_overrides)
        # A job can stay "done" in the DB after its fit outputs are deleted from
        # disk (e.g. a re-run under a new run_id, or manual cleanup). Only surface
        # datasets whose outputs still exist so the ephemeris table never links to
        # a fit that no longer exists.
        completed = [
            j for j in all_jobs
            if j["type"] == "transit_fit"
            and j["state"] == "done"
            and _is_full_transit_fit_job(j)
            and _normalize_target_name(j["target"], norm_overrides) == norm_t
        ]
    
    # 1. Query all planets from catalog
    nasa_ephem = _query_target_planets_nasa(target)
    toi_ephem = _query_target_planets_toi(target)
    ref_ephem = _query_target_planets_catalog(target)
    
    # 2. Get datasets and unique planets in them
    datasets_list = []
    seen_planets = set(ref_ephem.keys())
    
    import yaml
    for j in completed:
        inst = j["instrument"]
        date = j["obsdate"]
        run_id = j.get("run_id") or ""
        
        outputs = fit.get_fit_outputs(inst, date, j["target"], run_id or None)
        if not outputs.get("has_any"):
            continue
        # Keep persisted diagnostics when an artifact has aged out. Older
        # records omit ESS and may have a null count for a clean sampling run.
        stored = fit_params(j).get("fit_health") or {}
        current = outputs.get("health") or {}
        metrics = dict(stored.get("metrics") or {})
        metrics.update({k: v for k, v in (current.get("metrics") or {}).items() if v is not None})
        chains = current.get("chains")
        health = {"metrics": metrics, "chains": stored.get("chains") if chains is None else chains}
        warnings, unknown = fit.midtime_review(health)

        # Discover planets fitted and their periods/t0 in dataset
        planets_fitted = "b"
        planets_ephem = {}
        rdir = fit.fit_output_dir(inst, date, j["target"], run_id or None)
        try:
            sys_yaml = rdir / "sys.yaml"
            if sys_yaml.is_file():
                with open(sys_yaml) as f:
                    sys_cfg = yaml.safe_load(f) or {}
                    planets_data = sys_cfg.get("planets", {})
                    for pl, pl_params in planets_data.items():
                        t0_list = pl_params.get("t0", [2450000.0, 0.0])
                        if isinstance(t0_list, (list, tuple)):
                            t0_mean = t0_list[0] if len(t0_list) > 0 else 2450000.0
                            t0_unc = t0_list[1] if len(t0_list) > 1 else None
                        else:
                            t0_mean = t0_list
                            t0_unc = None

                        period_list = pl_params.get("period", [1.0, 0.0])
                        if isinstance(period_list, (list, tuple)):
                            period_mean = period_list[0] if len(period_list) > 0 else 1.0
                            period_unc = period_list[1] if len(period_list) > 1 else None
                        else:
                            period_mean = period_list
                            period_unc = None

                        duration_list = pl_params.get("dur", [None, None])
                        if isinstance(duration_list, (list, tuple)):
                            duration_days = duration_list[0] if len(duration_list) > 0 else None
                            duration_unc_days = duration_list[1] if len(duration_list) > 1 else None
                        else:
                            duration_days = duration_list
                            duration_unc_days = None

                        # t0 and duration are overridden below from the Fitted
                        # Parameters Summary; period stays from sys.yaml (it is
                        # held fixed in the fit and absent from the summary).
                        planets_ephem[pl] = {
                            "t0": float(t0_mean),
                            "t0_unc": float(t0_unc) if t0_unc is not None else None,
                            "period": float(period_mean),
                            "period_unc": float(period_unc) if period_unc is not None else None,
                            "duration": float(duration_days) * 24.0 if duration_days is not None else None,
                            "duration_unc": float(duration_unc_days) * 24.0 if duration_unc_days is not None else None,
                        }
            fit_yaml = rdir / "fit.yaml"
            if fit_yaml.is_file():
                with open(fit_yaml) as f:
                    cfg = yaml.safe_load(f) or {}
                    planets_fitted = str(cfg.get("planets", "b"))
        except Exception:
            logger.debug("failed to read ephemeris dataset metadata for %s/%s/%s/%s", inst, date, j["target"], run_id, exc_info=True)
        
        for pl in planets_fitted:
            seen_planets.add(pl)
            if pl not in planets_ephem:
                planets_ephem[pl] = {}
            
        # Override t0 and duration with the run's Fitted Parameters Summary.
        fitted = _get_run_fitted_params(inst, date, j["target"], run_id)
        for pl in planets_fitted:
            fp = fitted.get(pl)
            if not fp:
                continue
            if fp.get("tc") is not None:
                planets_ephem[pl]["t0"] = float(fp["tc"])
                if fp.get("unc") is not None:
                    planets_ephem[pl]["t0_unc"] = float(fp["unc"])
            if fp.get("dur") is not None:
                planets_ephem[pl]["duration"] = float(fp["dur"])
                if fp.get("dur_unc") is not None:
                    planets_ephem[pl]["duration_unc"] = float(fp["dur_unc"])
        
        datasets_list.append({
            "instrument": inst,
            "date": date,
            "run_id": run_id,
            "run_name": j.get("run_name") or (run_id if run_id else "legacy"),
            "target": j["target"],
            "planets_fitted": planets_fitted,
            "fit_warnings": warnings,
            "unknown_diagnostics": unknown,
            "detection_snr": metrics.get("Detection SNR"),
            "fitted_tcs": fitted,
            "planets_ephem": planets_ephem,
            "transit_coverage": _classify_transit_coverage(
                rdir, planets_fitted, planets_ephem, fitted
            ),
        })
        
    # Per-user Google Sheet ephemeris sources (optional). The ephemeris tab
    # feeds t0/period/duration directly; the transit-centers tab is linear-fit
    # against the best available seed ephemeris to derive t0/period.
    sheets_visible = not _object_hidden(_db_path(), target, _viewer_denied())
    sheet_cfg = _user_ephem_sheet_cfg(request) if sheets_visible else None
    sheet_ephem: dict = {}
    sheet_fit_ephem: dict = {}
    if sheet_cfg:
        sheet_ephem = _sheet_ephemeris(target, sheet_cfg)
        seed_by_planet: dict = {}
        for pl in set(sheet_ephem) | seen_planets:
            seed = (
                sheet_ephem.get(pl)
                or ref_ephem.get(pl)
                or nasa_ephem.get(pl)
                or toi_ephem.get(pl)
                or {}
            )
            if seed.get("t0") is not None and seed.get("period"):
                seed_by_planet[pl] = seed
        sheet_fit_ephem = _sheet_fit_ephemeris(target, sheet_cfg, seed_by_planet)
        seen_planets.update(sheet_ephem.keys())
        seen_planets.update(sheet_fit_ephem.keys())

    shared_cfg = _user_ephem_sheet_cfg(request, shared=True) if sheets_visible else None
    shared_ephem = _sheet_ephemeris(target, shared_cfg) if shared_cfg else {}
    shared_seeds = {}
    for pl in set(shared_ephem) | seen_planets:
        seed = shared_ephem.get(pl) or ref_ephem.get(pl) or nasa_ephem.get(pl) or toi_ephem.get(pl) or {}
        if seed.get("t0") is not None and seed.get("period"):
            shared_seeds[pl] = seed
    shared_fit = _sheet_fit_ephemeris(target, shared_cfg, shared_seeds) if shared_cfg else {}
    seen_planets.update(shared_ephem)
    seen_planets.update(shared_fit)

    # Ensure all seen planets are initialized in all ephemerides
    for pl in seen_planets:
        ref_ephem.setdefault(pl, {})
        nasa_ephem.setdefault(pl, {})
        toi_ephem.setdefault(pl, {})
        sheet_ephem.setdefault(pl, {})
        sheet_fit_ephem.setdefault(pl, {})

    planets_sorted = sorted(list(seen_planets))
    linear_fit_seed = {
        pl: seed for pl in planets_sorted
        if (seed := _linear_fit_seed(ref_ephem.get(pl), nasa_ephem.get(pl), toi_ephem.get(pl)))
    }

    products = _product_visibility()
    return JSONResponse({
        "ok": True,
        "target": target,
        "planets": planets_sorted,
        "coordinates": _target_coordinates(target),
        "reference_ephemeris": ref_ephem,
        "nasa_ephemeris": nasa_ephem,
        "toi_ephemeris": toi_ephem,
        # The ephemeris the "linear fit" source anchors its epoch assignment on,
        # with its catalog and papers, so the page can say what seeded the fit.
        "linear_fit_seed": linear_fit_seed,
        "shared_sheet_configured": shared_cfg is not None,
        "shared_sheet_owner": _shared_ephem_sheet_owner(),
        "shared_sheet_is_mine": _request_user(request) == _shared_ephem_sheet_owner(),
        "shared_sheet_ephemeris": shared_ephem,
        "shared_sheet_fit_ephemeris": shared_fit,
        "sheet_configured": sheet_cfg is not None,
        "sheet_ephemeris": sheet_ephem,
        "sheet_fit_ephemeris": sheet_fit_ephem,
        "datasets": datasets_list,
        # Completed TTV runs, so the schedule page can offer scheduling from the
        # TTV model rather than a linear ephemeris.
        "ttv_runs": [
            run for run in ttv.list_ttv_runs(target)
            if not _ttv_run_hidden(target, run.get("run_name", ""), products)
            and ttv.get_ttv_outputs(target, run.get("run_name", "")).get("has_model")
        ],
    })


@ephemeris_router.post("/import-csv", response_class=JSONResponse)
def api_ephemeris_import_csv(payload: dict = Body(...)):
    """Parse an uploaded CSV preview without reading arbitrary server paths."""
    text = payload.get("content")
    filename = pathlib.PurePath(str(payload.get("filename") or "transit-times.csv")).name
    try:
        parsed = ephemeris_import.parse_transit_csv(text)
    except ephemeris_import.EphemerisCSVError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "filename": filename, **parsed})


@ephemeris_router.post("/calculate", response_class=JSONResponse)
def api_ephemeris_calculate(payload: dict = Body(...)):
    target_param = payload.get("target")
    if isinstance(target_param, list):
        targets = [str(t).strip() for t in target_param if t]
    elif isinstance(target_param, str):
        targets = [target_param.strip()]
    else:
        targets = []
        
    targets = [t for t in targets if t]
    if not targets:
        return JSONResponse({"ok": False, "error": "Target is required"}, status_code=400)
        
    planets_ephem = payload.get("planets_ephem") or {}
    if not isinstance(planets_ephem, dict):
        return JSONResponse({"ok": False, "error": "A reference ephemeris is required for each planet"}, status_code=400)
    for planet, ephem in planets_ephem.items():
        try:
            valid = ephemeris_math.is_valid_reference(float(ephem["t0"]), float(ephem["period"]))
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            return JSONResponse({"ok": False, "error": f"Planet {planet} needs a valid reference epoch and period; placeholder ephemerides cannot be used"}, status_code=400)
    req_datasets = payload.get("datasets") or []

    # Manually entered transit centers (Reading-2 feature): user-supplied
    # points that are merged into the per-planet series alongside database
    # fits. Grouped by planet letter here; each requires a numeric tc and a
    # positive uncertainty (weighting needs unc > 0), otherwise it is dropped.
    manual_by_planet: dict[str, list[dict]] = {}
    for mp in payload.get("manual_points") or []:
        if not isinstance(mp, dict):
            continue
        planet = str(mp.get("planet") or "").strip()
        if not planet:
            continue
        try:
            tc = float(mp.get("tc"))
            unc = float(mp.get("tc_unc"))
        except (TypeError, ValueError):
            continue
        if not (unc > 0):
            continue
        source_epoch = None
        raw_source_epoch = mp.get("source_epoch")
        if raw_source_epoch is not None and not isinstance(raw_source_epoch, bool):
            try:
                source_epoch_number = float(raw_source_epoch)
                if source_epoch_number.is_integer():
                    source_epoch = int(source_epoch_number)
            except (TypeError, ValueError):
                pass
        manual_by_planet.setdefault(planet, []).append({
            "id": str(mp.get("id") or ""),
            "tc": tc,
            "unc": unc,
            "instrument": str(mp.get("instrument") or "").strip(),
            "target": str(mp.get("target") or "").strip(),
            "date": str(mp.get("date") or "").strip(),
            "note": str(mp.get("note") or "").strip(),
            "source_epoch": source_epoch,
            "source_file": str(mp.get("source_file") or "").strip(),
            "time_system": str(mp.get("time_system") or "").strip(),
            "checked": bool(mp.get("checked", True)),
        })

    # Build checked lookup: (target_normalized, inst, date, run_id) -> checked_bool
    norm_overrides = _get_norm_name_overrides(_db_path())
    checked_lookup = {}
    for d in req_datasets:
        tgt = d.get("target")
        norm_t = _normalize_target_name(tgt, norm_overrides) if tgt else None
        key = (norm_t, d.get("instrument"), d.get("date"), d.get("run_id") or "")
        checked_lookup[key] = bool(d.get("checked"))

    def requested_dataset_state(job: dict) -> bool | None:
        """Return the posted check state, or None when the row was not posted."""
        inst = job["instrument"]
        date = job["obsdate"]
        run_id = job.get("run_id") or ""
        norm_tgt = _normalize_target_name(job["target"], norm_overrides)
        exact_key = (norm_tgt, inst, date, run_id)
        if exact_key in checked_lookup:
            return checked_lookup[exact_key]
        targetless_key = (None, inst, date, run_id)
        if targetless_key in checked_lookup:
            return checked_lookup[targetless_key]
        # Backward compatibility for older clients that posted a target alias
        # which normalizes differently. Presence is still mandatory: an
        # unposted database job must never become an implicit plotted point.
        for (key_target, key_inst, key_date, key_run_id), state in checked_lookup.items():
            if key_inst == inst and key_date == date and key_run_id == run_id:
                return state
        return None
        
    # Get all completed runs for all requested targets
    with _DB_LOCK:
        fit.sync_jobs()
        all_jobs = get_job_store().all()
        existing_keys = {j["key"] for j in all_jobs if j["type"] == "transit_fit"}
        orphan_fits = fit.orphan_fits(existing_keys)
        all_jobs.extend(orphan_fits)
        all_jobs = _visible_jobs(all_jobs)

        completed = []
        seen_keys = set()
        for target in targets:
            norm_t = _normalize_target_name(target, norm_overrides)
            for j in all_jobs:
                if (
                    j["type"] == "transit_fit"
                    and j["state"] == "done"
                    and _is_full_transit_fit_job(j)
                    and _normalize_target_name(j["target"], norm_overrides) == norm_t
                    and requested_dataset_state(j) is not None
                ):
                    if j["key"] not in seen_keys:
                        seen_keys.add(j["key"])
                        completed.append(j)
    
    # Map run parameters
    results = {}
    
    for pl, ephem in planets_ephem.items():
        T0 = float(ephem["t0"])
        P = float(ephem["period"])
        
        # Collect data points for this planet
        points = []
        for j in completed:
            inst = j["instrument"]
            date = j["obsdate"]
            run_id = j.get("run_id") or ""
            
            # Fetch transit centers
            tcs = _get_run_fitted_params(inst, date, j["target"], run_id)
            if pl in tcs and tcs[pl].get("tc") is not None:
                val = tcs[pl]["tc"]
                unc = tcs[pl].get("unc")
                
                is_checked = requested_dataset_state(j)
                if is_checked is None:
                    # Defensive guard: completed is already restricted to
                    # explicitly requested rows above.
                    continue

                epoch = ephemeris_math.assign_epoch(val, T0, P)

                points.append({
                    "instrument": inst,
                    "date": date,
                    "run_id": run_id,
                    "run_name": j.get("run_name") or (run_id if run_id else "legacy"),
                    "target": j["target"],
                    "epoch": epoch,
                    "tc": val,
                    "unc": unc,
                    "checked": is_checked
                })

        # Merge manually entered transit centers for this planet. They share
        # the same epoch grid and participate in the fit (when checked) exactly
        # like database points; a UTC date is derived from the BJD for display.
        manual_target = targets[0] if targets else ""
        for mp in manual_by_planet.get(pl, []):
            points.append({
                # Instrument is free text (e.g. "tess"); blank falls back to
                # "manual" so it still reads clearly and gets the manual marker.
                "instrument": mp["instrument"] or "manual",
                # Target and date are optional overrides: date defaults to the
                # YYMMDD obsdate derived from the BJD, target to the loaded target.
                "date": mp["date"] or _bjd_to_yymmdd(mp["tc"]),
                "run_id": "",
                "run_name": mp["note"],
                "target": mp["target"] or manual_target,
                "epoch": ephemeris_math.assign_epoch(mp["tc"], T0, P),
                "tc": mp["tc"],
                "unc": mp["unc"],
                "checked": mp["checked"],
                "manual": True,
                "manual_id": mp["id"],
                "note": mp["note"],
                "source_epoch": mp["source_epoch"],
                "source_file": mp["source_file"],
                "time_system": mp["time_system"],
            })

        # Perform straight line fit if possible. The weighted/unweighted
        # least-squares math (epoch-centering, variance propagation) lives in
        # ephemeris_math.fit_linear_ephemeris; only checked, positive-uncertainty
        # points may participate in the regression.
        fit_points = [p for p in points if p["checked"] and p["unc"] is not None and p["unc"] > 0]
        fit_method = payload.get("fit_method", "weighted")
        fit_result = ephemeris_math.fit_linear_ephemeris(
            [p["epoch"] for p in fit_points],
            [p["tc"] for p in fit_points],
            [p["unc"] for p in fit_points],
            T0,
            P,
            fit_method=fit_method,
        )
        was_fit = fit_result["was_fit"]
        t0_fit = fit_result["t0_fit"]
        period_fit = fit_result["period_fit"]
        t0_fit_unc = fit_result["t0_fit_unc"]
        period_fit_unc = fit_result["period_fit_unc"]
        t0_centered = fit_result["t0_fit_centered"]
        t0_centered_unc = fit_result["t0_fit_centered_unc"]
        E_center = fit_result["E_center"]

        # Calculate O-C values
        points_data = []
        for p in points:
            t_calc = t0_fit + p["epoch"] * period_fit
            oc_days = p["tc"] - t_calc
            oc_min = oc_days * 1440.0
            oc_err_min = p["unc"] * 1440.0

            point_out = {
                "instrument": p["instrument"],
                "date": p["date"],
                "run_id": p["run_id"],
                "run_name": p["run_name"],
                "target": p["target"],
                "epoch": p["epoch"],
                "bjd": p["tc"],
                "tc_unc": p["unc"],
                "oc_min": round(oc_min, 4),
                "oc_err_min": round(oc_err_min, 4),
                "checked": p["checked"]
            }
            if p.get("manual"):
                # Flag a manual point that sits more than 5 sigma off the fitted
                # linear ephemeris (a likely data-entry error). Warn-only: the
                # point still participates in the fit and downstream TTV CSV.
                point_out["manual"] = True
                point_out["manual_id"] = p.get("manual_id", "")
                point_out["note"] = p.get("note", "")
                point_out["source_epoch"] = p.get("source_epoch")
                point_out["epoch_offset"] = (
                    p["epoch"] - p["source_epoch"]
                    if p.get("source_epoch") is not None else None
                )
                point_out["source_file"] = p.get("source_file", "")
                point_out["time_system"] = p.get("time_system", "")
                point_out["flagged"] = bool(
                    was_fit and ephemeris_math.is_sigma_outlier(oc_days, p["unc"])
                )
            points_data.append(point_out)

        results[pl] = {
            "was_fit": was_fit,
            "fit_method": fit_method if was_fit else "none",
            "t0_ref": T0,
            "period_ref": P,
            "t0_fit": round(t0_fit, 6),
            "t0_fit_unc": round(t0_fit_unc, 6),
            "period_fit": round(period_fit, 8),
            "period_fit_unc": round(period_fit_unc, 8),
            "t0_fit_centered": round(t0_centered, 6) if was_fit else round(T0, 6),
            "t0_fit_centered_unc": round(t0_centered_unc, 6) if was_fit else 0.0,
            "E_center": E_center,
            "n_fit": fit_result["n_fit"],
            "dof": fit_result["dof"],
            "reduced_chi2": fit_result["reduced_chi2"],
            "points": points_data
        }
        
    return JSONResponse({"ok": True, "results": results})


def _live_elapsed(job: dict) -> int:
    """Elapsed seconds for display: live for active jobs, stored otherwise.

    ``sync_jobs`` no longer rewrites a running job's row every poll just to bump
    its elapsed, so derive it from ``started_at`` for active states instead of
    reading the (intentionally stale) stored value.
    """
    if job.get("state") in ("running", "cancelling") and job.get("started_at"):
        return round(time.time() - job["started_at"])
    return round(job.get("elapsed") or 0)


def _lco_obslog_url(instrument: str, obsdate: str) -> str:
    """Dataset obslog URL once an archive date has been ingested."""
    if instrument not in INSTRUMENTS or not re.fullmatch(r"\d{6}", obsdate or ""):
        return ""
    try:
        if _get_summaries(_db_path(), instrument, obsdate):
            return f"/{instrument}/{obsdate}"
    except Exception:
        logger.debug("failed to check obslog for %s/%s", instrument, obsdate, exc_info=True)
    return ""


def _lco_archive_download_row(job: dict) -> dict:
    objects = job.get("objects") or []
    instruments = job.get("instruments") or []
    obsdates = job.get("obsdates") or []
    dest_dirs = job.get("dest_dirs") or []
    frames_done = int(job.get("frames_done") or 0)
    frames_total = int(job.get("frames_total") or 0)
    funpack_done = int(job.get("funpack_done") or 0)
    funpack_total = int(job.get("funpack_total") or 0)
    started_at = float(job.get("started_at") or 0)
    finished_at = job.get("finished_at")
    state = job.get("state") or "pending"
    phase = job.get("phase") or state
    elapsed = round(((finished_at or time.time()) - started_at) if started_at else 0)
    if phase == "funpacking":
        run_name = f"funpack {funpack_done}/{funpack_total}"
    else:
        run_name = f"{frames_done}/{frames_total} frames"
    details = "; ".join(dest_dirs) if dest_dirs else "Destination pending"
    if phase and phase not in {"done", state}:
        details = f"{phase.replace('_', ' ')}: {details}"
    single_dataset = state == "done" and len(instruments) == 1 and len(obsdates) == 1
    obslog_url = _lco_obslog_url(instruments[0], obsdates[0]) if single_dataset else ""
    photometry_url = str(job.get("photometry_url") or "")
    if not photometry_url and obslog_url:
        params = {"inst": instruments[0], "date": obsdates[0]}
        if len(objects) == 1:
            params["target"] = objects[0]
        photometry_url = "/photometry?" + urlencode(params)
    can_run_dataset_action = bool(photometry_url)
    job_id = job.get("job_id") or ""
    return {
        "key": f"lco_archive_download:{job_id}",
        "type": "lco_archive_download",
        "durable": bool(job.get("durable")),
        "inst": ",".join(instruments) if instruments else "lco",
        "date": ",".join(obsdates) if obsdates else "mixed",
        "target": ", ".join(objects) if objects else "LCO archive",
        "state": state,
        "returncode": None if state in ("pending", "running") else (0 if state == "done" else 1),
        "elapsed": elapsed,
        "started_at": started_at,
        "error_desc": job.get("error") or "",
        "run_type": "archive",
        "run_id": job_id,
        "run_name": run_name,
        "user_name": str(job.get("user_name") or ""),
        "details": details,
        "action_inst": instruments[0] if len(instruments) == 1 else "",
        "action_date": obsdates[0] if len(obsdates) == 1 else "",
        "can_run_dataset_action": can_run_dataset_action,
        "obslog_url": obslog_url,
        "photometry_url": photometry_url,
    }


_LCO_PERSIST_SIGNATURES: dict[tuple[str, str], tuple] = {}
_LCO_PERSIST_LOCK = threading.Lock()


def _persist_lco_archive_download_row(row: dict) -> None:
    if row.get("durable"):
        return  # The queue owns both state and progress; never overwrite its payload.
    params = {
        "job_id": row.get("run_id") or "",
        "details": row.get("details") or "",
        "action_inst": row.get("action_inst") or "",
        "action_date": row.get("action_date") or "",
        "can_run_dataset_action": bool(row.get("can_run_dataset_action")),
        "obslog_url": row.get("obslog_url") or "",
        "photometry_url": row.get("photometry_url") or "",
    }
    job_id = str(row.get("run_id") or "")
    signature = (
        row.get("state"), row.get("run_name"), row.get("details"),
        row.get("error_desc"), row.get("photometry_url"),
    )
    signature_key = (str(_db_path()), job_id)
    with _LCO_PERSIST_LOCK:
        if _LCO_PERSIST_SIGNATURES.get(signature_key) == signature:
            return
    try:
        get_job_store().save(
            type_="lco_archive_download",
            inst=row.get("action_inst") or row.get("inst") or "lco",
            date=row.get("action_date") or row.get("date") or "mixed",
            target=row.get("target") or "LCO archive",
            state=row.get("state") or "done",
            returncode=row.get("returncode"),
            elapsed=int(row.get("elapsed") or 0),
            started_at=float(row.get("started_at") or time.time()),
            error_desc=row.get("error_desc") or "",
            run_type="archive",
            params=json.dumps(params, sort_keys=True, separators=(",", ":")),
            run_id=row.get("run_id") or "",
            run_name=row.get("run_name") or "",
            user_name=row.get("user_name") or "",
        )
        with _LCO_PERSIST_LOCK:
            _LCO_PERSIST_SIGNATURES[signature_key] = signature
    except Exception:
        logger.debug("failed to persist LCO archive download job %s", row.get("run_id"), exc_info=True)


def _adapt_persisted_lco_archive_row(job: dict) -> dict:
    row = dict(job)
    try:
        params = json.loads(row.get("params") or "{}")
    except (TypeError, json.JSONDecodeError):
        params = {}
    if params.get("durable"):
        return _lco_archive_download_row(params)
    job_id = str(params.get("job_id") or row.get("run_id") or "").strip()
    if job_id:
        row["key"] = f"lco_archive_download:{job_id}"
    row["details"] = str(params.get("details") or row.get("details") or "")
    row["action_inst"] = str(params.get("action_inst") or row.get("inst") or "")
    row["action_date"] = str(params.get("action_date") or row.get("date") or "")
    row["obslog_url"] = _lco_obslog_url(row["action_inst"], row["action_date"])
    row["photometry_url"] = str(params.get("photometry_url") or "")
    if not row["photometry_url"] and row["obslog_url"]:
        query = {"inst": row["action_inst"], "date": row["action_date"]}
        target = str(row.get("target") or "").strip()
        if target and "," not in target:
            query["target"] = target
        row["photometry_url"] = "/photometry?" + urlencode(query)
    row["can_run_dataset_action"] = bool(row["photometry_url"])
    return row


def _lco_archive_download_rows() -> list[dict]:
    rows = []
    for job in lco.archive_download_jobs():
        row = _lco_archive_download_row(job)
        _persist_lco_archive_download_row(row)
        rows.append(row)
    return rows


def _orphaned_lco_archive_row(row: dict) -> dict:
    """Terminal copy of a persisted in-flight row whose worker thread is gone.

    Archive downloads run on in-process threads, so a server restart (or a
    ``--reload``) abandons them while their persisted row still says
    ``running``; nothing would ever move it on.
    """
    out = dict(row)
    if row.get("state") == "cancelling":
        out["state"] = "cancelled"
        return out
    out["state"] = "error"
    out["error_desc"] = "Interrupted: the server restarted while this download was running"
    return out


def _jobs_with_lco_archive_rows() -> list[dict]:
    live = _lco_archive_download_rows()
    live_keys = {row["key"] for row in live}
    merged: dict[str, dict] = {}
    for job in get_job_store().all():
        if job.get("type") != "lco_archive_download":
            merged[job["key"]] = job
            continue
        row = _adapt_persisted_lco_archive_row(job)
        if (not row.get("durable") and row.get("state") in ("running", "pending", "cancelling")
                and row["key"] not in live_keys):
            row = _orphaned_lco_archive_row(row)
            _persist_lco_archive_download_row(row)
        merged[row["key"]] = row
    for row in live:
        merged[row["key"]] = row
    return list(merged.values())


def _validate_lco_dataset_action(payload: dict) -> tuple[str, str]:
    inst = (payload.get("inst") or "").strip()
    obsdate = (payload.get("date") or payload.get("obsdate") or "").strip()
    if inst not in INSTRUMENTS:
        raise HTTPException(status_code=400, detail="Invalid instrument")
    if not re.fullmatch(r"\d{6}", obsdate):
        raise HTTPException(status_code=400, detail="Invalid obsdate")
    return inst, obsdate


@jobs_router.post("/lco-archive/scan", response_class=JSONResponse)
def jobs_lco_archive_scan(payload: dict = Body(...)):
    inst, obsdate = _validate_lco_dataset_action(payload)
    _require_no_denied_night(inst, obsdate)
    try:
        from muscat_db.scanner import scan_date as _scan_date

        result = _scan_date(inst, obsdate)
        return JSONResponse({
            "ok": True,
            "command": f"muscat-db scan {inst} {obsdate}",
            "result": result,
        })
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@jobs_router.post("/lco-archive/ingest-date", response_class=JSONResponse)
def jobs_lco_archive_ingest_date(payload: dict = Body(...)):
    inst, obsdate = _validate_lco_dataset_action(payload)
    _require_no_denied_night(inst, obsdate)
    try:
        from muscat_db.database import ingest_date as _ingest_date

        count = _ingest_date(str(_db_path()), inst, obsdate)
        return JSONResponse({
            "ok": True,
            "command": f"muscat-db ingest-date {inst} {obsdate}",
            "count": count,
            "obslog_url": f"/{inst}/{obsdate}",
        })
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


# Polls of the same job list that overlap share one computation instead of
# each building it: many open Jobs tabs (or tabs still running an older,
# non-waiting poller) once held every worker thread this way (2026-11-07).
# ttl=0 keeps nothing afterwards, so a poll that starts after a job changes
# always sees the change.
_JOB_ROWS_IN_FLIGHT = TTLCache(ttl=0.0, maxsize=8)


@_JOB_ROWS_IN_FLIGHT
def _shared_job_rows(collect_rows: Callable[[], list[dict]], _scanner: Callable) -> tuple[dict, ...]:
    """Job-store rows plus fits run outside the web UI, before per-viewer
    filtering. The row source and the fit scanner are arguments only so that
    swapping either (tests, the static-site export) gets its own computation
    rather than sharing one built from the other."""
    rows = collect_rows()
    # Fits completed on disk outside the web UI, from the background scan.
    existing_keys = {j["key"] for j in rows if j["type"] == "transit_fit"}
    return (*rows, *fit.orphan_fits(existing_keys))


def _all_job_rows() -> list[dict]:
    """Every job row, as copies the caller may annotate without affecting the
    other requests sharing the same computation."""
    rows = _shared_job_rows(_jobs_with_lco_archive_rows, fit._discover_orphan_fits)
    return [dict(row) for row in rows]


def _job_warnings(row):
    """Warnings for a done job: fit-health warnings for transit and TTV fits,
    the aperture warning for photometry (#502)."""
    kind = row.get("type")
    if row.get("state") != "done":
        return []
    if kind == "photometry":
        stored = row.get("error_desc") or ""
        path = None if stored else phot.log_path(row["inst"], row["date"], row["target"], row.get("run_id") or "")
        return phot._status_warnings("done", stored, path)[0]
    if kind not in ("transit_fit", "ttv_fit"):
        return []
    params = fit_params(row)
    if "fit_health" in params:
        health = params["fit_health"]
    elif kind == "transit_fit":
        health = fit.get_fit_outputs(row["inst"], row["date"], row["target"], row.get("run_id")).get("health")
    else:
        health = ttv.get_ttv_outputs(row["target"], row.get("run_name") or row.get("run_id") or "").get("health")
    return (health or {}).get("warnings", [])


@app.get("/jobs", response_class=HTMLResponse)
def jobs_page():
    all_jobs = _visible_jobs(_all_job_rows())
    all_jobs.sort(key=lambda j: j.get("started_at", 0), reverse=True)

    stored_keys = _stored_job_keys()
    user = _CURRENT_USER.get()
    is_admin = _jobs_user_is_admin(user)
    for j in all_jobs:
        j["elapsed"] = _live_elapsed(j)
        j["warnings"] = _job_warnings(j)
        j["stored"] = j["key"] in stored_keys
        j["can_delete"] = j["stored"] and _may_delete_job(j, user, is_admin)
        j["can_cancel"] = _may_cancel_job_row(j)

    counts = {"running": 0, "done": 0, "error": 0, "cancelled": 0, "pending": 0}
    for j in all_jobs:
        s = j["state"]
        if s == "cancelling":
            s = "running"
        if s in counts:
            counts[s] += 1

    counts["warnings"] = sum(bool(j["warnings"]) for j in all_jobs)
    return _render("jobs.html", jobs=all_jobs, counts=counts, is_admin=is_admin)


@jobs_router.get("/status", response_class=JSONResponse)
def jobs_status(active_only: bool = False, watch: Annotated[list[str] | None, Query()] = None):
    if active_only:
        # Lightweight path for the site-wide loading indicator. Reports only
        # indexed durable rows plus live archive jobs. It deliberately does not
        # reconcile pipelines or load terminal history. Completion updates
        # belong to the full Jobs-page poll.
        rows = [
            _adapt_persisted_lco_archive_row(persisted)
            if persisted.get("type") == "lco_archive_download"
            else persisted
            for persisted in get_job_store().active()
        ]
        rows.extend(
            j for j in (_lco_archive_download_row(job) for job in lco.archive_download_jobs())
            if j["state"] in ("running", "cancelling", "pending")
        )
        # Later rows win, so a live archive job overrides its persisted copy.
        active_by_key = {
            row["key"]: {"key": row["key"], "state": row["state"]}
            for row in _visible_jobs(rows)
        }
        return {"active": list(active_by_key.values())}

    all_jobs = _all_job_rows()

    # Each viewer supplies its live row keys. Repeated polls (and different
    # server workers) can then return the same completion independently, without
    # sending the entire terminal history on every poll. Visibility still wins.
    watched_keys = set(watch or [])
    all_jobs = _visible_jobs(all_jobs)
    finished = {}
    for j in all_jobs:
        is_terminal_lco_archive = (
            j.get("type") == "lco_archive_download"
            and j.get("state") in {"done", "error", "cancelled"}
        )
        if (j["key"] in watched_keys and j.get("state") in _JOB_TERMINAL_STATES) or is_terminal_lco_archive:
            warnings = _job_warnings(j)
            # A done photometry job keeps its warning in error_desc (#502).
            error_desc = "" if warnings and j.get("type") == "photometry" else j.get("error_desc", "") or ""
            finished[j["key"]] = {
                "warnings": warnings,
                # Jobs pages loaded before #502 still read fit_warnings.
                "fit_warnings": warnings if j.get("type") in ("transit_fit", "ttv_fit") else [],
                "key": j["key"],
                "type": j.get("type", ""),
                "inst": j.get("inst", ""),
                "date": j.get("date", ""),
                "target": j.get("target", ""),
                "state": j["state"],
                "elapsed": j["elapsed"],
                "error_desc": error_desc,
                "returncode": j.get("returncode"),
                "started_at": j.get("started_at"),
                "started_at_str": _datetime_from_timestamp(int(j["started_at"])) if j.get("started_at") else "—",
                "user_name": j.get("user_name", ""),
                "run_name": j.get("run_name", ""),
                "details": j.get("details", ""),
                "action_inst": j.get("action_inst", ""),
                "action_date": j.get("action_date", ""),
                "can_run_dataset_action": bool(j.get("can_run_dataset_action")),
                "obslog_url": j.get("obslog_url", ""),
                "photometry_url": j.get("photometry_url", ""),
            }
    running = [
        {
            "key": j["key"],
            "type": j.get("type", ""),
            "inst": j.get("inst", ""),
            "date": j.get("date", ""),
            "target": j.get("target", ""),
            "state": j["state"],
            "elapsed": _live_elapsed(j),
            "started_at": j.get("started_at"),
            "started_at_str": _datetime_from_timestamp(int(j["started_at"])) if j.get("started_at") else "—",
            "user_name": j.get("user_name", ""),
            "run_name": j.get("run_name", ""),
            "details": j.get("details", ""),
            "action_inst": j.get("action_inst", ""),
            "action_date": j.get("action_date", ""),
            "can_run_dataset_action": bool(j.get("can_run_dataset_action")),
            "obslog_url": j.get("obslog_url", ""),
            "photometry_url": j.get("photometry_url", ""),
        }
        for j in all_jobs if j["state"] in ("running", "cancelling", "pending")
    ]
    counts = {"running": 0, "done": 0, "error": 0, "cancelled": 0, "pending": 0}
    for j in all_jobs:
        s = j["state"]
        if s == "cancelling":
            s = "running"
        if s in counts:
            counts[s] += 1
    return {"running": running, "counts": counts, "finished": finished}


@jobs_router.post("/status", response_class=JSONResponse)
def jobs_watched_status(watch: Annotated[list[str], Body(embed=True)]):
    """Poll a page's watched jobs without URL limits for large pending queues."""
    return jobs_status(watch=watch)


@jobs_router.get("/log/{type_}/{inst}/{date}/{target}")
def job_log(type_: str, inst: str, date: str, target: str, run: str = ""):
    if type_ == "photometry":
        path = phot.log_path(inst, date, target, run_id=(run or "").strip())
    elif type_ == "transit_fit":
        path = fit.log_path(inst, date, target, run_id=(run or "").strip())
    else:
        raise HTTPException(400, "unknown job type")
    if path is None or _run_hidden(type_, inst, date, target, (run or "").strip()):
        raise HTTPException(404, "log not found")
    return FileResponse(str(path))


@jobs_router.get("/ttv-log/{target}")
def ttv_job_log(target: str, run: str = ""):
    # `run` is the job's run_id (an already-slugified segment); log_path
    # validates it and resolves the default run when it is empty.
    path = ttv.log_path(target, (run or "").strip())
    if path is None or _ttv_run_hidden(target, run):
        raise HTTPException(404, "log not found")
    return FileResponse(str(path))


_JOB_TERMINAL_STATES = frozenset({"done", "error", "cancelled"})


def _jobs_user_is_admin(user: str | None) -> bool:
    return bool(user) and is_admin_user(_db_path(), user)


_RUN_JOB_TYPES = frozenset({"photometry", "transit_fit", "ttv_fit"})


def _may_cancel_job_row(job: dict) -> bool:
    """Whether the viewer may cancel this live Jobs-page row (issue #272).

    Only photometry, transit-fit and TTV rows are runs owned by someone; other
    rows (LCO downloads) keep their existing behaviour, and a row that is not
    live has nothing to cancel.
    """
    if job.get("type") not in _RUN_JOB_TYPES or job.get("state") not in ("running", "pending"):
        return True
    is_ttv = job["type"] == "ttv_fit"
    return _viewer_may_modify_run(
        job["type"],
        "" if is_ttv else str(job.get("inst") or ""),
        "" if is_ttv else str(job.get("date") or ""),
        str(job.get("target") or ""),
        str(job.get("run_id") or ""),
    )


def _may_delete_job(job: dict, user: str | None, is_admin: bool) -> bool:
    """A finished job may be deleted by its owner or an admin.

    Unauthenticated (local) use is the ``anonymous`` user, which is also what
    jobs started without a user are recorded under.
    """
    if job.get("state") not in _JOB_TERMINAL_STATES:
        return False
    if is_admin:
        return True
    owner = (job.get("user_name") or "anonymous").strip() or "anonymous"
    return owner == ((user or "anonymous").strip() or "anonymous")


def _stored_job_keys() -> set[str]:
    """Keys of rows that live in the job store (as shown on the Jobs page).

    Rows derived from disk, e.g. fits found outside the web UI, have no stored
    record to delete.
    """
    keys: set[str] = set()
    for job in get_job_store().all():
        if job.get("type") == "lco_archive_download":
            keys.add(_adapt_persisted_lco_archive_row(job)["key"])
        else:
            keys.add(job["key"])
    return keys


@jobs_router.post("/delete", response_class=JSONResponse)
def jobs_delete(payload: dict = Body(...)):
    """Delete a finished job's record. Output files are not touched.

    Only terminal jobs, and only by their owner or an admin. A live LCO
    archive download is also dropped from this process's in-memory list so it
    does not reappear.
    """
    key = (payload.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "job key required")
    visible = _visible_jobs(_jobs_with_lco_archive_rows())
    job = next((j for j in visible if j["key"] == key), None)
    if job is None:
        raise HTTPException(404, "job not found")
    if job.get("state") not in _JOB_TERMINAL_STATES:
        raise HTTPException(409, "only finished jobs can be deleted")
    user = _CURRENT_USER.get()
    if not _may_delete_job(job, user, _jobs_user_is_admin(user)):
        raise HTTPException(403, "only the job's owner or an admin may delete it")
    store = get_job_store()
    if job.get("type") == "lco_archive_download":
        try:
            lco.delete_archive_download(str(job.get("run_id") or key.split(":", 1)[-1]))
        except lco.LcoError as e:
            return _lco_error_response(e)
        for persisted in store.all():
            if (
                persisted.get("type") == "lco_archive_download"
                and _adapt_persisted_lco_archive_row(persisted)["key"] == key
            ):
                store.delete(persisted["key"])
    else:
        store.delete(key)
    return JSONResponse({"ok": True, "key": key})


@jobs_router.post("/rerun")
def jobs_rerun(request: Request, payload: dict = Body(...)):
    import json
    key = (payload.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "job key required")
    all_jobs = get_job_store().all()
    job = next((j for j in _visible_jobs(all_jobs) if j["key"] == key), None)
    if job is None:
        raise HTTPException(404, "job not found")
    inst, date, target = job["inst"], job["date"], job["target"]
    params_raw = job.get("params", "")
    try:
        p = json.loads(params_raw) if params_raw else {}
    except (json.JSONDecodeError, TypeError):
        p = {}
    options = dict(p.get("options") or {})
    for field in ("run_name", "site", "telescope", "mode"):
        value = p.get(field) or job.get(field)
        if (
            field == "run_name"
            and value
            and not p.get("run_name")
            and value == job.get("run_id")
            and any(p.get(f) for f in ("site", "telescope", "mode"))
        ):
            # An unnamed run's row reports run_id as its run_name (a display
            # fallback). run_id already carries the site/telescope/mode prefix,
            # so feeding it back as the name re-prefixes it and forks a new
            # run_id (and a second row) on every re-run.
            value = None
        if value and not options.get(field):
            options[field] = value
    # "Save as" in the overwrite popup (#317) re-runs the job under a new name.
    new_name = str(payload.get("run_name") or "").strip()
    if new_name:
        options = {**options, "run_name": new_name}
    user_name = request.state.user
    if job["type"] not in ("photometry", "transit_fit", "ttv_fit"):
        raise HTTPException(400, "unknown job type")
    guard_place = ("", "") if job["type"] == "ttv_fit" else (inst, date)
    guard = _ReplaceGuard(job["type"], *guard_place, target, _confirm_of(payload))
    if job["type"] == "photometry":
        result = phot.start_run(inst, date, target, options=options, test_run=p.get("test_run", True), user_name=user_name,
                                authorize_run=guard, denied=_viewer_denied())
    elif job["type"] == "transit_fit":
        result = fit.start_fit(inst, date, target, options=options, test_run=p.get("test_run", False), selected_csvs=_restrict_csv_selection(inst, date, target, p.get("selected_csvs")), user_name=user_name,
                               authorize_run=guard)
    else:
        from muscat_db.ttv_fit import start_ttv_fit
        result = start_ttv_fit(target, options, user_name, authorize_run=guard)
    return _launch_response(guard.after(result))


def _ref_time_frames(inst: str, date: str, target: str) -> dict[int, list[dict]]:
    """Visible frames of *target* by CCD for the reference-time slider; 404 for
    an unknown instrument/date, a hidden night, or a target without frames."""
    if inst not in INSTRUMENTS or not phot.valid_date(date):
        raise HTTPException(404, "unknown instrument or date")
    _require_visible_night(inst, date, target)
    frames = _get_target_frames(_db_path(), inst, date, target, denied=_viewer_denied())
    if not frames:
        raise HTTPException(404, f"no frames for {target!r}")
    return frames


@photometry_router.get("/ref-time/{inst}/{date}/{target}", response_model=phot_api.RefTimeRange)
def photometry_ref_time_range(inst: str, date: str, target: str):
    """Time range, 10-minute slider steps and per-band cadence for the
    ``--ref_select time`` reference-time slider."""
    info = ref_time_lib.build_range(_ref_time_frames(inst, date, target), target)
    if info is None:
        raise HTTPException(404, f"no timed frames for {target!r}")
    return phot_api.response(phot_api.RefTimeRange, info)


@photometry_router.get("/ref-time/{inst}/{date}/{target}/preview", response_model=phot_api.RefTimePreview)
def photometry_ref_time_preview(inst: str, date: str, target: str, jd: float):
    """Per band, the frame closest in time to full-JD *jd* and a preview image,
    so the slider can show what ``--ref_time`` would select."""
    if not math.isfinite(jd):
        raise HTTPException(422, "jd must be finite")
    frames = _ref_time_frames(inst, date, target)
    calibrated_dir = None
    if inst in ref_time_lib.CALIBRATED_INSTRUMENTS:
        # Same directory run_photometry reads/writes (--calib_dir default).
        calibrated_dir = pathlib.Path(str(phot.results_dir(inst, date)) + "_calibrated")
    return phot_api.response(phot_api.RefTimePreview,
        ref_time_lib.preview(
            frames, target, jd, phot.raw_data_dir(inst, date),
            calibrated_dir=calibrated_dir,
        )
    )


@photometry_router.get("/file/{inst}/{date}/{target}/run/{run_id}/{name}", response_class=FileResponse,
                       responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
def photometry_file_run(request: Request, inst: str, date: str, target: str, run_id: str, name: str, preview_width: int | None = None):
    path = phot.safe_run_artifact_path(inst, date, target, run_id, name)
    if path is None or _run_hidden("photometry", inst, date, target, run_id):
        raise HTTPException(404, "artifact not found")
    return image_delivery.image_response(path, request, preview_width)


def _legacy_artifact_hidden(inst: str, date: str, name: str) -> bool:
    """Legacy (pre-run-dir) products sit directly under the night as
    ``<target>_<inst>_...``; hide those whose target the viewer may not see.
    Night-level files such as calibration masters carry no target."""
    nights = _night_visibility()
    if nights.unknown_night(inst, date):
        return True
    hidden = nights.hidden_objects(inst, date)
    stem = name.casefold()
    return any(stem.startswith(obj + "_") for obj in hidden)


@photometry_router.get("/file/{inst}/{date}/{name}", response_class=FileResponse,
                       responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
def photometry_file(request: Request, inst: str, date: str, name: str, preview_width: int | None = None):
    path = phot.safe_artifact_path(inst, date, name)
    if path is None or _legacy_artifact_hidden(inst, date, name):
        raise HTTPException(404, "artifact not found")
    return image_delivery.image_response(path, request, preview_width)


def _photometry_download_all(inst: str, date: str, target: str, run_id: str | None):
    if inst not in INSTRUMENTS or not phot.valid_date(date):
        raise HTTPException(400, "invalid parameters")
    if run_id and (".." in run_id or "/" in run_id):
        raise HTTPException(400, "invalid run id")

    try:
        rdir = phot.run_output_dir(inst, date, target, run_id or None)
    except ValueError:
        raise HTTPException(400, "invalid target")
    if _run_hidden("photometry", inst, date, target, run_id or ""):
        raise HTTPException(404, "no files to download")

    outputs = phot.list_outputs(inst, date, target, run_id=run_id or None)
    if not outputs.get("has_any") and not outputs.get("masters"):
        raise HTTPException(404, "no files to download")

    files_to_zip = []

    if run_id:
        # Zip all files recursively in rdir
        if rdir.is_dir():
            for p in rdir.rglob("*"):
                if p.is_file():
                    files_to_zip.append((p, str(p.relative_to(rdir))))
    else:
        # Legacy run: extract target-specific files from outputs
        if rdir.is_dir():
            # Gather single-file keys
            for key in ("npz", "log", "ref_header"):
                name = outputs.get(key)
                if name:
                    p = rdir / name
                    if p.is_file():
                        files_to_zip.append((p, name))
            # Gather summary files
            for item in outputs.get("summary_items", []):
                name = item.get("file")
                if name:
                    p = rdir / name
                    if p.is_file():
                        files_to_zip.append((p, name))
            # Gather nearby stars if any
            nearby = outputs.get("summary", {}).get("nearby_stars")
            if nearby and nearby.get("file"):
                p = rdir / nearby["file"]
                if p.is_file():
                    files_to_zip.append((p, nearby["file"]))
            # Gather band files
            for band_data in outputs.get("bands", {}).values():
                for prod in band_data.values():
                    name = prod.get("file")
                    if name:
                        p = rdir / name
                        if p.is_file():
                            files_to_zip.append((p, name))

    # Include masters for both modes if present
    for name in outputs.get("masters", []):
        for base_dir in (phot.results_dir(inst, date), phot.raw_data_dir(inst, date)):
            cal_p = pathlib.Path(str(base_dir) + "_calibrated") / name
            if cal_p.is_file():
                files_to_zip.append((cal_p, f"masters/{name}"))
                break

    if not files_to_zip:
        raise HTTPException(404, "no files to download")

    archive_name = f"{target.replace(' ', '')}_phot_{date}"
    if run_id:
        archive_name += f"_{run_id}"
    archive_name += ".zip"

    return _create_zip_response(files_to_zip, archive_name)


@photometry_router.get("/download-all/{inst}/{date}/{target}/run/{run_id}", response_class=FileResponse,
                       responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}})
def photometry_download_all_run(inst: str, date: str, target: str, run_id: str):
    return _photometry_download_all(inst, date, target, run_id)


@photometry_router.get("/download-all/{inst}/{date}/{target}", response_class=FileResponse,
                       responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}})
def photometry_download_all(inst: str, date: str, target: str):
    return _photometry_download_all(inst, date, target, None)


@photometry_router.get("/runs", response_model=phot_api.RunsResponse)
def photometry_runs(inst: str, date: str, target: str):
    """List visible runs with products, newest first; an empty run_id is legacy."""
    if inst not in INSTRUMENTS or not phot.valid_date(date):
        raise HTTPException(400, "invalid instrument or date")
    runs = []
    if not _night_hidden(inst, date, target):
        discovered, _ = phot.list_photometry_runs(inst, date, target)
        products = _product_visibility()
        runs = [r for r in discovered if not products.hidden("photometry", inst, date, target, r.run_id)]
    return phot_api.response(phot_api.RunsResponse, {"runs": runs})


@photometry_router.get("/outputs", response_model=phot_api.PhotometryOutputs)
def photometry_outputs(inst: str, date: str, target: str, run: str = "",
                       site: str = "", telescope: str = "", mode: str = ""):
    """Discover files for one run; blank run selects legacy products.

    Fetch named-run files with /file/{inst}/{date}/{target}/run/{run_id}/{name}
    and legacy files with /file/{inst}/{date}/{name}. Calibration masters use
    the legacy file route. The /download-all routes return ZIP archives.
    """
    if inst not in INSTRUMENTS or not phot.valid_date(date):
        raise HTTPException(400, "invalid instrument or date")
    run_id = run.strip()
    outputs = phot.empty_outputs()
    if not _night_hidden(inst, date, target) and not _run_hidden("photometry", inst, date, target, run_id):
        outputs = phot.list_outputs(inst, date, target, run_id=run_id or None,
                                    site=site or None, telescope=telescope or None, mode=mode or None)
    return phot_api.response(phot_api.PhotometryOutputs, outputs)


@photometry_router.post("/run", response_model=phot_api.ActionResponse,
                        responses={400: {"model": phot_api.ActionResponse},
                                   429: {"model": phot_api.ActionResponse}})
def photometry_run(request: Request, payload: phot_api.RunRequest):
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    options = payload.get("options") or {}
    test_run = bool(payload.get("test_run", True))
    user_name = request.state.user
    _require_visible_night(inst, date, target)
    # Hard block: never launch a sinistro run that would merge multiple sites
    # or multiple physical telescopes.
    site_err = _site_required_error(_db_path(), inst, date, target, options)
    if site_err:
        return phot_api.response(phot_api.ActionResponse, {"ok": False, "error": site_err}, status_code=400)
    telescope_err = _telescope_required_error(_db_path(), inst, date, target, options)
    if telescope_err:
        return phot_api.response(phot_api.ActionResponse, {"ok": False, "error": telescope_err}, status_code=400)
    guard = _ReplaceGuard("photometry", inst, date, target, _confirm_of(payload))
    result = guard.after(phot.start_run(inst, date, target, options=options, test_run=test_run, user_name=user_name,
                                        authorize_run=guard, denied=_viewer_denied()))
    if result.get("ok"):
        return phot_api.response(phot_api.ActionResponse, result)
    # 429 when a per-user job cap refused the launch (issue #265), 400 otherwise.
    status = 429 if result.get("limit_exceeded") else 400
    return phot_api.response(phot_api.ActionResponse, result, status_code=status)


@photometry_router.post("/command", response_model=phot_api.CommandResponse)
def photometry_command(payload: phot_api.CommandRequest):
    """Preview the exact prose command for the chosen options (live form echo)."""
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    options = payload.get("options") or {}
    test_run = bool(payload.get("test_run", False))
    # Surface the multi-site/multi-telescope block as a command error so the
    # page disables the run buttons and shows why until a choice is made. Both
    # read the obslog, so a hidden target skips them, as a never-observed name
    # (no frames) effectively does. The bands follow the launch (#513).
    hidden = _night_hidden(inst, date, target)
    error = None
    if not hidden:
        options, error = phot.with_observed_bands(inst, date, target, options, _viewer_denied())
    error = error or phot.validate_run_options(phot.normalize_run_options(options), inst=inst)
    if not error and not hidden:
        error = _site_required_error(_db_path(), inst, date, target, options)
    if not error and not hidden:
        error = _telescope_required_error(_db_path(), inst, date, target, options)
    try:
        command = phot.command_str(inst, date, target, options=options, test_run=test_run)
    except ValueError:
        # An option build_command refuses; validate_run_options has already
        # put the reason in ``error``.
        command = ""
    return phot_api.response(phot_api.CommandResponse, {"command": command, "error": error})


@photometry_router.post("/postprocess", response_model=phot_api.PostprocessResponse,
                        responses={400: {"model": phot_api.PostprocessResponse}})
def photometry_postprocess(payload: phot_api.PostprocessRequest):
    """Synchronously sigma-clip a finished run's band lightcurves.

    ``apply=false`` returns a dry-run report plus a base64 outlier preview;
    ``apply=true`` overwrites the band CSVs in place and regenerates the run's
    summary ``*_lightcurves.png`` so transit fit sees exactly one version.
    """
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    run = (payload.get("run") or "").strip()
    if inst not in INSTRUMENTS or not phot.valid_date(date) or not target:
        return phot_api.response(phot_api.PostprocessResponse,
            {"ok": False, "error": "invalid instrument, date or target"},
            status_code=400,
        )
    if not run:
        return phot_api.response(phot_api.PostprocessResponse, {"ok": False, "error": "a run is required"}, status_code=400)
    _require_visible_run("photometry", inst, date, target, run)
    if payload.get("apply", False):  # a dry run only reads the run
        _require_may_modify_run("photometry", inst, date, target, run, action="post-process")
    result = postproc.postprocess(
        inst,
        date,
        target,
        run,
        payload.get("sigma", 5.0),
        payload.get("degree", 2),
        payload.get("iterations", 5),
        apply=bool(payload.get("apply", False)),
        exclude_before_jd=payload.get("exclude_before_jd"),
        exclude_after_jd=payload.get("exclude_after_jd"),
    )
    if not result.get("ok"):
        return phot_api.response(phot_api.PostprocessResponse, result, status_code=400)
    return phot_api.response(phot_api.PostprocessResponse, result)


@photometry_router.post("/postprocess/restore", response_model=phot_api.RestoreResponse,
                        responses={400: {"model": phot_api.RestoreResponse}})
def photometry_postprocess_restore(payload: phot_api.RestoreRequest):
    """Undo the run's post-process clip: put back the band CSVs and summary
    figure saved before the first ``apply``."""
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    run = (payload.get("run") or "").strip()
    if inst not in INSTRUMENTS or not phot.valid_date(date) or not target:
        return phot_api.response(phot_api.RestoreResponse,
            {"ok": False, "error": "invalid instrument, date or target"},
            status_code=400,
        )
    if not run:
        return phot_api.response(phot_api.RestoreResponse, {"ok": False, "error": "a run is required"}, status_code=400)
    _require_visible_run("photometry", inst, date, target, run)
    _require_may_modify_run("photometry", inst, date, target, run, action="restore")
    result = postproc.restore_clip(inst, date, target, run)
    if not result.get("ok"):
        return phot_api.response(phot_api.RestoreResponse, result, status_code=400)
    return phot_api.response(phot_api.RestoreResponse, result)


def _rediff_target(payload: dict, model) -> tuple[tuple | None, JSONResponse | None]:
    """Validate the dataset and run of a re-diff request and check visibility."""
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    run = (payload.get("run") or "").strip()
    if inst not in INSTRUMENTS or not phot.valid_date(date) or not target:
        return None, phot_api.response(model, {"ok": False, "error": "invalid instrument, date or target"}, status_code=400)
    if not run:
        return None, phot_api.response(model, {"ok": False, "error": "a run is required"}, status_code=400)
    _require_visible_run("photometry", inst, date, target, run)
    return (inst, date, target, run), None


def _rediff_reply(model, result: dict) -> JSONResponse:
    return phot_api.response(model, result, status_code=200 if result.get("ok") else 400)


@photometry_router.post("/rediff/info", response_model=phot_api.RediffInfoResponse,
                        responses={400: {"model": phot_api.RediffInfoResponse}})
def photometry_rediff_info(payload: phot_api.RestoreRequest):
    """Selectable comparison stars, default comparisons and weights, and
    aperture radii per band from the run's flux datacube."""
    key, error = _rediff_target(payload.model_dump(exclude_unset=True), phot_api.RediffInfoResponse)
    if error:
        return error
    return _rediff_reply(phot_api.RediffInfoResponse, rediff_mod.info(*key))


@photometry_router.post("/rediff", response_model=phot_api.RediffResponse,
                        responses={400: {"model": phot_api.RediffResponse}})
def photometry_rediff(payload: phot_api.RediffRequest):
    """Re-difference a run against chosen comparison stars and aperture.

    ``apply=false`` compares with the default light curve (metrics and a
    base64 overlay); ``apply=true`` rewrites the selected bands' Flux/Err and
    the summary figure, keeping the pipeline's files for restore.
    """
    payload = payload.model_dump(exclude_unset=True)
    key, error = _rediff_target(payload, phot_api.RediffResponse)
    if error:
        return error
    apply = bool(payload.get("apply", False))
    if apply:  # a comparison only reads the run
        _require_may_modify_run("photometry", *key, action="re-difference")
    return _rediff_reply(phot_api.RediffResponse,
                         rediff_mod.rediff(*key, payload.get("selections"), apply=apply,
                                           offset=payload.get("offset")))


@photometry_router.post("/rediff/restore", response_model=phot_api.RestoreResponse,
                        responses={400: {"model": phot_api.RestoreResponse}})
def photometry_rediff_restore(payload: phot_api.RestoreRequest):
    """Undo the run's re-diff: put back the pipeline's band CSVs and summary figure."""
    key, error = _rediff_target(payload.model_dump(exclude_unset=True), phot_api.RestoreResponse)
    if error:
        return error
    _require_may_modify_run("photometry", *key, action="restore")
    return _rediff_reply(phot_api.RestoreResponse, rediff_mod.restore_rediff(*key))


@photometry_router.get("/status", response_model=phot_api.JobStatus)
def photometry_status(inst: str, date: str, target: str, run: str = ""):
    # Drain the queue so a pending full job is promoted once the slot frees,
    # even when only the photometry page (not the Jobs page) is polling.
    phot.sync_jobs()
    if _run_hidden("photometry", inst, date, target, (run or "").strip()):
        return phot_api.response(phot_api.JobStatus, dict(_NO_JOB_STATUS))
    return phot_api.response(phot_api.JobStatus, phot.job_status(inst, date, target, run_id=(run or "").strip()))


@photometry_router.get("/log-stream", response_class=StreamingResponse,
                       responses={200: {"description": "Server-sent events; each data event contains JobStatus JSON.",
                                        "content": {"text/event-stream": {"schema": {"type": "string"}}}}})
async def photometry_log_stream(request: Request, inst: str, date: str, target: str, run: str = ""):
    """SSE counterpart to ``/status`` -- pushes the same payload on every
    change instead of waiting for the client's next poll (architecture issue
    #51, step 4)."""
    run_id = (run or "").strip()
    hidden = await asyncio.to_thread(_run_hidden, "photometry", inst, date, target, run_id)
    return _sse_response(_sse_job_stream(
        request,
        lambda: dict(_NO_JOB_STATUS) if hidden else phot.job_status(inst, date, target, run_id=run_id),
    ))


@photometry_router.post("/status-batch", response_model=phot_api.BatchResponse,
                        responses={400: {"model": phot_api.ErrorResponse}})
def photometry_status_batch(payload: phot_api.BatchRequest):
    """Poll multiple jobs in a single request. Reduces polling overhead when monitoring many jobs.

    Request body:
    {
      "jobs": [
        {"inst": "muscat2", "date": "260307", "target": "TOI05646.01", "run": "run_name"},
        ...
      ]
    }

    Response:
    {
      "jobs": [
        {
          "inst": "muscat2", "date": "260307", "target": "TOI05646.01", "run": "run_name",
          "state": "running", "log": "...", "elapsed": 123, ...
        },
        ...
      ]
    }
    """
    phot.sync_jobs()
    jobs = payload.jobs or []
    if not isinstance(jobs, list):
        return phot_api.response(phot_api.ErrorResponse, {"error": "jobs must be a list"}, status_code=400)
    if len(jobs) > _MAX_STATUS_BATCH:
        return phot_api.response(phot_api.ErrorResponse,
            {"error": f"jobs must contain at most {_MAX_STATUS_BATCH} entries"},
            status_code=400,
        )

    products = _product_visibility()
    results = []
    for job_spec in jobs:
        if not isinstance(job_spec, dict):
            results.append({"error": "each job must be an object"})
            continue
        raw_fields = tuple(job_spec.get(name) or "" for name in ("inst", "date", "target", "run"))
        if not all(isinstance(value, str) for value in raw_fields):
            results.append({"error": "job fields must be strings"})
            continue
        inst, date, target, run = (value.strip() for value in raw_fields)

        if not all([inst, date, target]):
            results.append({"error": "inst, date, and target are required"})
            continue
        if any(len(value) > _MAX_STATUS_FIELD_LEN for value in (inst, date, target, run)):
            results.append({"error": "job fields are too long"})
            continue

        if products.hidden("photometry", inst, date, target, run):
            status = dict(_NO_JOB_STATUS)
        else:
            status = phot.job_status(inst, date, target, run_id=run)
        results.append({
            "inst": inst,
            "date": date,
            "target": target,
            "run": run,
            **status
        })

    return phot_api.response(phot_api.BatchResponse, {"jobs": results})


@photometry_router.post("/cancel", response_model=phot_api.ActionResponse,
                        responses={400: {"model": phot_api.ActionResponse}})
def photometry_cancel(payload: phot_api.CancelRequest):
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    run_id = (payload.get("run_id") or payload.get("run") or "").strip()
    _require_visible_run("photometry", inst, date, target, run_id)
    owner = _require_may_modify_run("photometry", inst, date, target, run_id, action="cancel")
    result = phot.cancel_run(inst, date, target, run_id=run_id)
    if not result.get("ok"):
        return phot_api.response(phot_api.ActionResponse, result, status_code=400)
    _record_run_change("cancel", "photometry", inst, date, target, run_id, owner)
    return phot_api.response(phot_api.ActionResponse, result)


@photometry_router.post("/delete", response_model=phot_api.ActionResponse,
                        responses={400: {"model": phot_api.ActionResponse}})
def photometry_delete(payload: phot_api.CancelRequest):
    payload = payload.model_dump(exclude_unset=True)
    inst = (payload.get("inst") or "").strip()
    date = (payload.get("date") or "").strip()
    target = (payload.get("target") or "").strip()
    if inst not in INSTRUMENTS:
        return phot_api.response(phot_api.ActionResponse, {"ok": False, "error": "unknown instrument"}, status_code=400)
    if not phot.valid_date(date):
        return phot_api.response(phot_api.ActionResponse, {"ok": False, "error": "invalid date"}, status_code=400)
    if not (target or "").strip():
        return phot_api.response(phot_api.ActionResponse, {"ok": False, "error": "target is required"}, status_code=400)
    run_id = (payload.get("run_id") or payload.get("run") or "").strip()
    _require_visible_run("photometry", inst, date, target, run_id)
    owner = _require_may_modify_run("photometry", inst, date, target, run_id, action="delete")
    result = phot.delete_reduction(inst, date, target, run_id=run_id)
    if result.get("ok"):
        _record_run_change("delete", "photometry", inst, date, target, run_id, owner)
    return phot_api.response(phot_api.ActionResponse, result)


def _require_visible_object(db: str, obj: str, obsdate: str = "", instrument: str = "") -> None:
    """404 a write to an object (or one of its nights) the viewer may not see
    (issue #144). Never-observed names are not affected."""
    if _object_hidden(db, obj, _viewer_denied(), obsdate=obsdate, instrument=instrument):
        raise HTTPException(404, f"target {obj!r} not found")


@target_router.put("/{obj}/note")
def api_set_note(obj: str, payload: dict = Body(...)):
    note = (payload.get("note") or "").strip()
    if len(note) > 2000:
        raise HTTPException(400, "note too long (max 2000 chars)")
    obsdate = (payload.get("obsdate") or "").strip()
    instrument = (payload.get("instrument") or "").strip()
    db = _db_path()
    _require_visible_object(db, obj, obsdate, instrument)
    _set_note(db, obj, note, obsdate=obsdate, instrument=instrument)
    return JSONResponse({"ok": True, "object": obj, "note": note,
                         "obsdate": obsdate, "instrument": instrument})


@target_router.delete("/{obj}/note")
def api_delete_note(obj: str, payload: dict = Body(default=None)):
    obsdate = (payload.get("obsdate") or "") if payload else ""
    instrument = (payload.get("instrument") or "") if payload else ""
    db = _db_path()
    _require_visible_object(db, obj, obsdate, instrument)
    _delete_note(db, obj, obsdate=obsdate, instrument=instrument)
    return JSONResponse({"ok": True, "object": obj})


@target_router.put("/{obj}/identified")
def api_set_identified(obj: str, payload: dict = Body(...)):
    val = payload.get("is_identified")
    if val not in (0, 1):
        raise HTTPException(400, "is_identified must be 0 or 1")
    db = _db_path()
    _require_visible_object(db, obj)
    _set_identified(db, obj, val)
    return JSONResponse({"ok": True, "object": obj, "is_identified": bool(val)})


@target_router.put("/{obj}/norm-name")
def api_set_norm_name(obj: str, payload: dict = Body(...)):
    db = _db_path()
    # Admin only (#228): a rename moves the raw OBJECT into another target's
    # group, which changes who else can see its frames. The check comes first
    # so a non-admin gets the same 403 whether or not the target exists.
    user = _CURRENT_USER.get()
    if not user or not is_admin_user(db, user):
        raise HTTPException(403, "only an admin may rename a target")
    norm_name = (payload.get("norm_name") or "").strip()
    if len(norm_name) > 200:
        raise HTTPException(400, "norm_name too long (max 200 chars)")
    _require_visible_object(db, obj)
    _set_norm_name_override(db, obj, norm_name)
    return JSONResponse({"ok": True, "object": obj, "norm_name": norm_name})


def _all_norm_names(db: str, denied: frozenset[str] = frozenset()) -> set[str]:
    """Every norm_name that actually corresponds to a target in the DB
    (i.e. some raw obslog OBJECT normalizes to it). Used to reject attaching
    a project tag to a norm_name that doesn't exist -- e.g. a typo in the
    Project Detail page's attach box, which is a <datalist> (a suggestion,
    not a hard constraint on what can be submitted). ``denied`` (issue #144)
    leaves out targets the viewer may not see, so they read as nonexistent."""
    norm_overrides = _get_norm_name_overrides(db)
    return {
        _normalize_target_name(t["object"], norm_overrides)
        for t in _visible_targets(db, denied)
    }


def _norm_name_hidden(db: str, norm_name: str, denied: frozenset[str]) -> bool:
    """True when *norm_name* belongs to observed targets but none the viewer
    may see (issue #144) -- the tag endpoints then answer as for an unknown
    name."""
    if not denied:
        return False
    norm_overrides = _get_norm_name_overrides(db)
    restricted_norms = {
        _normalize_target_name(o, norm_overrides)
        for o in _objects_with_restricted_proposal(db, denied)
    }
    return norm_name in restricted_norms and norm_name not in _all_norm_names(db, denied)


@target_router.get("/norm-names", response_class=JSONResponse)
def api_target_norm_names():
    """Full sorted, deduped list of every norm_name in the DB. Backs the
    Project Detail page's attach-target search box: ship the (small) full
    list and filter client-side, matching the homepage's own
    ship-everything/filter-in-JS pattern rather than a bespoke server search."""
    names = sorted(_all_norm_names(_db_path(), _viewer_denied()))
    return JSONResponse({"ok": True, "norm_names": names})


@target_router.get("/{obj}/tags", response_class=JSONResponse)
def api_get_target_tags(obj: str):
    db = _db_path()
    norm_name = _normalize_target_name(obj, _get_norm_name_overrides(db))
    hidden = _norm_name_hidden(db, norm_name, _viewer_denied())
    tags = get_tags_for_targets(db, [norm_name], planned_only=hidden).get(norm_name, [])
    if tags:
        _, hidden_projects = _project_visibility(db, _viewer_denied())
        tags = [tag for tag in tags if tag.translate(_ASCII_LOWER) not in hidden_projects]
    return JSONResponse({"ok": True, "object": obj, "norm_name": norm_name, "tags": tags})


@target_router.put("/{obj}/tags")
def api_add_target_tag(obj: str, payload: dict = Body(...)):
    tag = (payload.get("tag") or "").strip()
    if not tag:
        raise HTTPException(400, "tag is required")
    if payload.get("allow_placeholder") is True and len(obj.strip()) > 100:
        raise HTTPException(400, "planned target name must be at most 100 characters")
    db = _db_path()
    norm_name = _normalize_target_name(obj, _get_norm_name_overrides(db))
    if not norm_name:
        raise HTTPException(400, "target name is required")
    if _project_hidden(db, tag):
        raise HTTPException(404, f"project {tag!r} not found")
    planned = norm_name not in _all_norm_names(db, _viewer_denied())
    if planned and payload.get("allow_placeholder") is not True:
        raise HTTPException(404, f"target {norm_name!r} not found")
    if planned and len(norm_name) > 100:
        raise HTTPException(400, "planned target name must be at most 100 characters")
    if not _add_target_tag(db, norm_name, tag, planned=planned):
        raise HTTPException(404, f"project {tag!r} not found")
    return JSONResponse({"ok": True, "object": obj, "norm_name": norm_name, "tag": tag})


@target_router.delete("/{obj}/tags")
def api_remove_target_tag(obj: str, payload: dict = Body(...)):
    # DELETE-with-body (mirrors api_delete_note above), not a
    # /{obj}/tags/{tag} path segment: a tag name may contain characters that
    # are fine in JSON but awkward as a raw path segment.
    tag = (payload.get("tag") or "").strip()
    db = _db_path()
    norm_name = _normalize_target_name(obj, _get_norm_name_overrides(db))
    # Detaching a planning name must preserve any hidden observed membership.
    hidden = _norm_name_hidden(db, norm_name, _viewer_denied())
    if not _project_hidden(db, tag):
        _remove_target_tag(db, norm_name, tag, planned_only=hidden)
    return JSONResponse({"ok": True, "object": obj, "norm_name": norm_name, "tag": tag})


@tags_router.get("")
def api_list_tags():
    return JSONResponse({"ok": True, "tags": _visible_project_cards(_db_path(), _viewer_denied())})


@tags_router.post("")
def api_create_tag(payload: dict = Body(...)):
    tag = (payload.get("tag") or "").strip()
    description = (payload.get("description") or "").strip()
    if not tag or len(tag) > 100:
        raise HTTPException(400, "tag is required (max 100 chars)")
    if "/" in tag:
        raise HTTPException(400, "tag must not contain '/'")
    if not _create_tag(_db_path(), tag, description):
        raise HTTPException(409, f"project {tag!r} already exists")
    return JSONResponse({"ok": True, "tag": tag})


@tags_router.put("/{tag}")
def api_update_tag_description(tag: str, payload: dict = Body(...)):
    description = payload.get("description") or ""
    if len(description) > 4000:
        raise HTTPException(400, "description too long (max 4000 chars)")
    if _project_hidden(_db_path(), tag) or not _set_tag_description(_db_path(), tag, description):
        raise HTTPException(404, f"project {tag!r} not found")
    return JSONResponse({"ok": True, "tag": tag, "description": description.strip()})


@tags_router.delete("/{tag}")
def api_delete_tag(tag: str):
    if not _project_hidden(_db_path(), tag):
        _delete_tag(_db_path(), tag)
    return JSONResponse({"ok": True, "tag": tag})


@tags_router.put("/{tag}/rename")
def api_rename_tag(tag: str, payload: dict = Body(...)):
    new_tag = (payload.get("new_tag") or "").strip()
    if not new_tag or len(new_tag) > 100:
        raise HTTPException(400, "new_tag is required (max 100 chars)")
    if "/" in new_tag:
        raise HTTPException(400, "new_tag must not contain '/'")
    if _project_hidden(_db_path(), tag):
        raise HTTPException(404, f"project {tag!r} not found")
    result = _rename_tag(_db_path(), tag, new_tag)
    if result is None:
        raise HTTPException(404, f"project {tag!r} not found")
    if result == "conflict":
        raise HTTPException(409, f"project {new_tag!r} already exists")
    return JSONResponse({"ok": True, "tag": result})


@tags_router.get("/{tag}/export.csv")
def api_export_tag_csv(tag: str):
    db = _db_path()
    if _project_hidden(db, tag) or _get_tag_description(db, tag) is None:
        raise HTTPException(404, f"project {tag!r} not found")
    rows = _project_target_rows(db, tag, _viewer_denied())
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["norm_name", "dates", "n_dates", "filters", "n_frames"])
    for r in rows:
        w.writerow(_spreadsheet_cell(value) for value in (
            r["norm_name"], ", ".join(r["dates"]), r["n_dates"],
            ", ".join(c["label"] for c in r["filter_chips"]), r["n_frames"],
        ))
    # Quoted per RFC 6266: an unquoted filename breaks on tag names containing
    # spaces (e.g. "Empty Project.csv") or other non-token characters.
    safe_tag = tag.replace("\\", "\\\\").replace('"', '\\"')
    return Response(
        content=buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{safe_tag}.csv"'},
    )


# ── TTV Fit API ──────────────────────────────────────────────────────────────


@ttv_fit_router.get("/outputs", response_class=JSONResponse)
def ttv_fit_outputs(target: str = "", run_name: str = ""):
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    if _ttv_run_hidden(target, run_name):
        outputs = ttv.empty_ttv_outputs()
    else:
        outputs = ttv.get_ttv_outputs(target.strip(), run_name)
    return JSONResponse({"ok": True, "outputs": outputs})


@ttv_fit_router.get("/runs", response_class=JSONResponse)
def ttv_fit_runs(target: str = ""):
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    products = _product_visibility()
    runs = [
        {**r, "warnings": (ttv.get_ttv_outputs(target.strip(), r["run_name"]).get("health") or {}).get("warnings", []),
         "can_modify": _viewer_may_modify_run("ttv_fit", "", "", target.strip(), r["run_name"])}
        for r in ttv.list_ttv_runs(target.strip())
        if not _ttv_run_hidden(target, r["run_name"], products)
    ]
    return JSONResponse({"ok": True, "runs": runs})


# What the model/ΔBIC endpoints answer for a run with no saved output; a
# hidden target (issue #144) answers the same.
_TTV_NO_MODEL = {"ok": False, "error": "saved run has no complete TTV model output"}


@ttv_fit_router.get("/model", response_class=JSONResponse)
def ttv_fit_model(target: str = "", run_name: str = "", end_date: str = ""):
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    if _ttv_run_hidden(target, run_name):
        # Keep get_ttv_model's own end_date check ahead of the missing-output
        # answer, so a hidden target errors exactly like an absent one.
        try:
            if end_date.strip():
                datetime.date.fromisoformat(end_date.strip())
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "end_date must be YYYY-MM-DD"}, status_code=400
            )
        return JSONResponse(dict(_TTV_NO_MODEL), status_code=400)
    result = ttv.get_ttv_model(target.strip(), run_name, end_date.strip())
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@ttv_fit_router.get("/delta-bic", response_class=JSONResponse)
def ttv_fit_delta_bic(target: str = "", run_name: str = ""):
    """ΔBIC for a run: the stored value when harmonic wrote one, else recomputed.

    Recomputing runs harmonic, so this is a separate call rather than part of
    /outputs, which the page polls.
    """
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    if _ttv_run_hidden(target, run_name):
        return JSONResponse(dict(_TTV_NO_MODEL), status_code=400)
    result = ttv.compute_delta_bic(target.strip(), run_name)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


def _transit_fit_available() -> Callable[[str, str, str, str], bool]:
    """Whether a completed full transit fit exists for (instrument, night,
    target, run); the same jobs ``/api/ephemeris/calculate`` plots from."""
    norm_overrides = _get_norm_name_overrides(_db_path())
    with _DB_LOCK:
        fit.sync_jobs()
        jobs = get_job_store().all()
        existing_keys = {j["key"] for j in jobs if j["type"] == "transit_fit"}
        jobs.extend(fit.orphan_fits(existing_keys))
    keys = {
        (j["instrument"], j["obsdate"], _normalize_target_name(j["target"], norm_overrides), j.get("run_id") or "")
        for j in jobs
        if j["type"] == "transit_fit" and j["state"] == "done" and _is_full_transit_fit_job(j)
    }
    return lambda inst, date, target, run_id: (
        inst, date, _normalize_target_name(target, norm_overrides), run_id or "",
    ) in keys


def _resolve_ttv_options(options: dict) -> tuple[dict | None, str | None]:
    """TTV options with the transit times and recorded inputs set by the server.

    A client names the O-C points it selected (``selection``, with the
    ephemeris ``planets_ephem`` it used to number the epochs) and the server
    reads each time from the stored transit fit, so ``csv_content`` and
    ``inputs`` can never disagree (#221). Both are overwritten if the client
    sent them. Without a selection (an older page, a direct API call) the
    client's ``inputs`` are dropped, so the record is undetermined and
    admin-only rather than trusted.
    """
    cleaned = {k: v for k, v in options.items() if k not in ("selection", "planets_ephem", "inputs")}
    selection = options.get("selection")
    if selection is None:
        return {**cleaned, "inputs": None}, None
    resolved, err = ttv_selection.resolve_selection(
        selection,
        str(options.get("planet_letters") or ""),
        options.get("planets_ephem") or {},
        fitted_params=_get_run_fitted_params,
        is_available=_transit_fit_available(),
        is_hidden=lambda inst, date, target, run_id: _run_hidden("transit_fit", inst, date, target, run_id),
    )
    if err:
        return None, err
    return {**cleaned, "csv_content": resolved.csv_content, "inputs": resolved.inputs}, None


@ttv_fit_router.post("/start", response_model=ttv_api.TtvActionResponse,
                     responses={400: {"model": ttv_api.TtvActionResponse},
                                429: {"model": ttv_api.TtvActionResponse}})
def api_start_ttv_fit(request: Request, payload: ttv_api.TtvStartRequest):
    payload = payload.model_dump(exclude_unset=True)
    target = (payload.get("target") or "").strip()
    options = payload.get("options") or {}
    if not target:
        return phot_api.response(ttv_api.TtvActionResponse, {"ok": False, "error": "target is required"}, status_code=400)
    # A fit starts only on a target the viewer can see something of; the inputs
    # it may use are checked one by one in _resolve_ttv_options.
    _require_visible_object(_db_path(), target)
    options, err = _resolve_ttv_options(options)
    if err:
        return phot_api.response(ttv_api.TtvActionResponse, {"ok": False, "error": err}, status_code=400)
    guard = _ReplaceGuard("ttv_fit", "", "", target, _confirm_of(payload))
    result = guard.after(ttv.start_ttv_fit(target, options, request.state.user, authorize_run=guard))
    status = 429 if result.get("limit_exceeded") else 200
    return phot_api.response(ttv_api.TtvActionResponse, result, status_code=status)


@ttv_fit_router.post("/cancel", response_model=ttv_api.TtvActionResponse,
                     responses={400: {"model": ttv_api.TtvActionResponse}})
def api_cancel_ttv_fit(payload: ttv_api.TtvRunRequest):
    payload = payload.model_dump(exclude_unset=True)
    target = (payload.get("target") or "").strip()
    run_name = (payload.get("run_name") or "").strip()
    if not target:
        return phot_api.response(ttv_api.TtvActionResponse, {"ok": False, "error": "target is required"}, status_code=400)
    _require_visible_ttv_run(target, run_name)
    owner = _require_may_modify_run("ttv_fit", "", "", target, run_name, action="cancel")
    res = ttv.cancel_ttv_fit(target, run_name)
    if res.get("ok"):
        _record_run_change("cancel", "ttv_fit", "", "", target, run_name, owner)
    return phot_api.response(ttv_api.TtvActionResponse, res)


@ttv_fit_router.post("/delete", response_model=ttv_api.TtvActionResponse,
                     responses={400: {"model": ttv_api.TtvActionResponse},
                                500: {"model": ttv_api.TtvActionResponse}})
def api_delete_ttv_fit(payload: ttv_api.TtvRunRequest):
    payload = payload.model_dump(exclude_unset=True)
    target = (payload.get("target") or "").strip()
    run_name = (payload.get("run_name") or "").strip()
    if not target:
        return phot_api.response(ttv_api.TtvActionResponse, {"ok": False, "error": "target is required"}, status_code=400)
    _require_visible_ttv_run(target, run_name)
    owner = _require_may_modify_run("ttv_fit", "", "", target, run_name, action="delete")
    res = ttv.delete_ttv_fit(target, run_name)
    if res.get("ok"):
        _record_run_change("delete", "ttv_fit", "", "", target, run_name, owner)
    return phot_api.response(ttv_api.TtvActionResponse, res, status_code=500 if res.get("delete_failed") else 200)


@ttv_fit_router.get("/status", response_model=ttv_api.TtvJobStatus,
                    responses={400: {"model": ttv_api.TtvActionResponse}})
def ttv_fit_status(target: str = "", run_name: str = ""):
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    if _ttv_run_hidden(target, run_name):
        return phot_api.response(ttv_api.TtvJobStatus, dict(_NO_JOB_STATUS))
    return phot_api.response(ttv_api.TtvJobStatus, ttv.job_status(target.strip(), run_name))


@ttv_fit_router.get("/log-stream")
async def ttv_fit_log_stream(request: Request, target: str = "", run_name: str = ""):
    """SSE counterpart to ``/status`` (architecture issue #51, step 4)."""
    if not target:
        raise HTTPException(status_code=400, detail="target is required")
    target = target.strip()
    hidden = await asyncio.to_thread(_ttv_run_hidden, target, run_name)
    return _sse_response(_sse_job_stream(
        request, lambda: dict(_NO_JOB_STATUS) if hidden else ttv.job_status(target, run_name)
    ))


# Text-like TTV output extensions the browser should render in a new tab
# instead of downloading. FileResponse only adds Content-Disposition when a
# ``filename`` is passed, so we leave that unset and just force a
# browser-renderable media type (the guessed type for e.g. .csv/.yaml would
# otherwise trigger a download).
_INLINE_TEXT_EXTS = {".csv", ".ini", ".log", ".txt", ".yaml", ".yml", ".cfg", ".dat", ".tsv"}


def _inline_output_file(path: pathlib.Path) -> FileResponse:
    """Serve a TTV output file so browsers open it in a new tab rather than
    prompting a download.

    Text-like files are forced to ``text/plain``; gzipped text such as
    ``samples.csv.gz`` is served with ``Content-Encoding: gzip`` so the browser
    transparently decompresses and renders the underlying text inline (the
    GZip middleware passes it through untouched since the header is set here).
    """
    suffixes = [s.lower() for s in path.suffixes]
    headers = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    media_type: str | None = None
    if suffixes and suffixes[-1] == ".gz":
        headers["Content-Encoding"] = "gzip"
        inner = suffixes[-2] if len(suffixes) >= 2 else ""
        media_type = "application/json" if inner == ".json" else "text/plain; charset=utf-8"
    elif suffixes and suffixes[-1] in _INLINE_TEXT_EXTS:
        media_type = "text/plain; charset=utf-8"
    # Other types (.json, .png, images) already render inline under their
    # guessed media type, so leave media_type=None for those.
    return FileResponse(str(path), media_type=media_type, headers=headers)


@ttv_fit_router.get("/output-file", response_class=FileResponse)
def ttv_fit_output_file(target: str = "", run_name: str = "", file: str = ""):
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    filepath = ttv.safe_output_file(target.strip(), run_name, file)
    if filepath is None or _ttv_run_hidden(target, run_name):
        if not file or pathlib.PurePath(file).name != file:
            raise HTTPException(400, "invalid filename")
        raise HTTPException(404, f"file not found: {file}")
    return _inline_output_file(filepath)


@ttv_fit_router.get("/download-all", response_class=FileResponse)
def ttv_fit_download_all(target: str = "", run_name: str = ""):
    if not target:
        return JSONResponse({"ok": False, "error": "target is required"}, status_code=400)
    output_dir = ttv.ttv_output_dir(target.strip(), run_name)
    if not output_dir.is_dir() or _ttv_run_hidden(target, run_name):
        raise HTTPException(404, "output directory not found")
    files = [
        (path, path.name)
        for path in sorted(output_dir.iterdir())
        if path.is_file() and not path.name.startswith(".")
    ]
    return _create_zip_response(
        files,
        f"{target.strip().replace(' ', '')}_ttv_outputs.zip",
    )


@ttv_fit_router.post("/command", response_model=ttv_api.TtvCommandResponse,
                     responses={400: {"model": ttv_api.TtvActionResponse}})
def api_ttv_fit_command(payload: ttv_api.TtvCommandRequest):
    payload = payload.model_dump(exclude_unset=True)
    target = (payload.get("target") or "").strip()
    options = payload.get("options") or {}
    if not target:
        return phot_api.response(ttv_api.TtvActionResponse, {"ok": False, "error": "target is required"}, status_code=400)
    cmd_str = ttv.get_ttv_command(target, options)
    return phot_api.response(ttv_api.TtvCommandResponse, {"ok": True, "command": cmd_str})


app.include_router(photometry_router)
app.include_router(transit_fit_router)
app.include_router(lc_upload_router)
app.include_router(exposure_router)
app.include_router(jobs_router)
app.include_router(target_router)
app.include_router(tags_router)
app.include_router(ephemeris_router)
app.include_router(ttv_fit_router)
app.include_router(fov_router)
app.include_router(lco_router)
app.include_router(admin_router)
app.include_router(settings_router)
app.include_router(ads_router)


# These catch-all single/double dynamic-segment routes must be registered
# last: app.include_router() only appends a router's routes to app.routes at
# the point it is called (here, above), which is after every directly
# `@app.get`-decorated route earlier in this file has already been added.
# Starlette matches routes in app.routes order, so if these were registered
# earlier in the file (as they used to be), they would shadow any later
# router-based route whose full path happens to also be exactly one or two
# segments (e.g. GET /api/tags was being matched here as
# instrument="api", obsdate="tags" instead of reaching tags_router).
# The obslog browser filters by the viewer's denied set (issue #144 PR6). A
# night or CCD with nothing visible renders exactly like one never observed
# (200, empty), not 404: an unknown date is already a 200 here, so a 404 would
# confirm the hidden night exists.
@app.get("/{instrument}", response_class=HTMLResponse)
def instrument_page(instrument: str):
    dates = _get_dates(_db_path(), instrument, denied=_viewer_denied())
    return _render(
        "instrument.html",
        instrument=instrument,
        dates=dates,
        lc_monitor_available=_lc_monitor_available(),
    )


@app.get("/{instrument}/{obsdate}", response_class=HTMLResponse)
def date_page(instrument: str, obsdate: str):
    summaries = _get_summaries(_db_path(), instrument, obsdate, denied=_viewer_denied())
    ccds = sorted(set(s["ccd"] for s in summaries))
    return _render("date.html", instrument=instrument, obsdate=obsdate, summaries=summaries, ccds=ccds)


@app.get("/{instrument}/{obsdate}/ccd{ccd}", response_class=HTMLResponse)
def ccd_page(instrument: str, obsdate: str, ccd: int):
    frames = _get_frames(_db_path(), instrument, obsdate, ccd, denied=_viewer_denied())
    return _render("ccd.html", instrument=instrument, obsdate=obsdate, ccd=ccd, frames=frames)
