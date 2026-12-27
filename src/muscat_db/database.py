from __future__ import annotations

import csv
import fcntl
import base64
import hashlib
import json
import logging
import os
import re
import datetime
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager

from cryptography.fernet import Fernet, InvalidToken

from muscat_db import db_backup, target_keys
from muscat_db.job_limits import JobLimitExceeded, queued_limit_message
from muscat_db.instruments import INSTRUMENTS, OBSLOG_BASE
from muscat_db.cache import clear_all_caches
from muscat_db.grant_sql import compile_grants
from muscat_db.coord import (
    CoordRepr,
    pick_representative,
    sexagesimal_to_deg,
    unpack as _unpack_coord,
)

logger = logging.getLogger(__name__)


def format_elapsed(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    secs = seconds % 60
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours = minutes // 60
    mins = minutes % 60
    if hours < 24:
        return f"{hours}h {mins}m"
    days = hours // 24
    hrs = hours % 24
    return f"{days}d {hrs}h"


# Fitted exposure models written by Calibrate (exposure_model.save_models).
# Part of SCHEMA so fresh databases and existing installations both have it.
EXPOSURE_MODELS_SCHEMA = """
CREATE TABLE IF NOT EXISTS exposure_models (
    instrument  TEXT NOT NULL,
    band        TEXT NOT NULL,
    mode        TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL,
    n_frames    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (instrument, band, mode)
);
"""

# Who overwrote, deleted or cancelled a run (issue #307; muscat_db.run_events).
# Append-only and app-owned, so a delete's row outlives the run it removed.
PRECISION_CALIBRATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS precision_calibration (
    instrument TEXT NOT NULL,
    band TEXT NOT NULL,
    mode TEXT NOT NULL,
    factor REAL NOT NULL,
    samples_json TEXT NOT NULL,
    PRIMARY KEY (instrument, band, mode)
);
"""

RUN_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    action  TEXT NOT NULL,
    level   TEXT NOT NULL,
    inst    TEXT NOT NULL DEFAULT '',
    date    TEXT NOT NULL DEFAULT '',
    target  TEXT NOT NULL DEFAULT '',
    run_id  TEXT NOT NULL DEFAULT '',
    actor   TEXT NOT NULL DEFAULT '',
    owner   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_run_events_run ON run_events(level, target, run_id);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument  TEXT NOT NULL,
    obsdate     TEXT NOT NULL,
    ccd         INTEGER NOT NULL,
    filename    TEXT NOT NULL,
    object      TEXT,
    jd_start    REAL,
    ut_start    TEXT,
    exptime     REAL,
    read_mode   TEXT,
    filter      TEXT,
    ra          TEXT,
    declination TEXT,
    airmass     REAL,
    focus       REAL,
    pa          REAL,
    proposal_id TEXT NOT NULL DEFAULT '',
    request_id  INTEGER
);

CREATE INDEX IF NOT EXISTS idx_frames_inst_date ON frames(instrument, obsdate);
CREATE INDEX IF NOT EXISTS idx_frames_object   ON frames(object);

CREATE TABLE IF NOT EXISTS summaries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument  TEXT NOT NULL,
    obsdate     TEXT NOT NULL,
    ccd         INTEGER NOT NULL,
    object      TEXT,
    exptime     REAL,
    read_mode   TEXT,
    telescope   TEXT,
    frame_start TEXT,
    frame_end   TEXT,
    ut_start    TEXT,
    ut_end      TEXT,
    nframes     INTEGER,
    filter      TEXT,
    ra          TEXT,
    declination TEXT,
    airmass_min REAL,
    airmass_max REAL,
    proposal_id TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_summaries_inst_date ON summaries(instrument, obsdate);

CREATE TABLE IF NOT EXISTS targets (
    object        TEXT PRIMARY KEY,
    n_dates       INTEGER NOT NULL,
    n_frames      INTEGER NOT NULL,
    instruments   TEXT,
    dates         TEXT,
    inst_dates    TEXT,
    filters       TEXT,
    total_exptime REAL,
    ra            TEXT,
    declination   TEXT,
    airmass_min   REAL,
    airmass_max   REAL,
    is_identified INTEGER NOT NULL DEFAULT 1,
    phot_status   TEXT NOT NULL DEFAULT 'none',
    fit_status    TEXT NOT NULL DEFAULT 'none'
);

CREATE TABLE IF NOT EXISTS target_notes (
    object     TEXT NOT NULL,
    obsdate    TEXT NOT NULL DEFAULT '',
    instrument TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (object, obsdate, instrument)
);

CREATE TABLE IF NOT EXISTS target_overrides (
    object        TEXT PRIMARY KEY,
    is_identified INTEGER NOT NULL,
    norm_name     TEXT,
    updated_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS jobs (
    key          TEXT PRIMARY KEY,
    type         TEXT NOT NULL,
    instrument   TEXT NOT NULL,
    obsdate      TEXT NOT NULL,
    target       TEXT NOT NULL,
    state        TEXT NOT NULL,
    returncode   INTEGER,
    elapsed      INTEGER NOT NULL,
    started_at   REAL NOT NULL,
    error_desc   TEXT,
    run_type     TEXT NOT NULL DEFAULT '',
    params       TEXT NOT NULL DEFAULT '',
    run_id       TEXT NOT NULL DEFAULT '',
    run_name     TEXT NOT NULL DEFAULT '',
    user_name    TEXT NOT NULL DEFAULT '',
    owner        TEXT NOT NULL DEFAULT '',
    instance_id  TEXT NOT NULL DEFAULT '',
    heartbeat_at REAL NOT NULL DEFAULT 0,
    attempts     INTEGER NOT NULL DEFAULT 0,
    cancel_requested_at REAL NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_jobs_state_started
ON jobs(state, started_at DESC);

CREATE TABLE IF NOT EXISTS users (
    username      TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL DEFAULT '',
    display_name  TEXT NOT NULL DEFAULT '',
    is_admin      INTEGER NOT NULL DEFAULT 0,
    scoped        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_login    TEXT,
    settings      TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS db_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exposure_coeffs (
    instrument  TEXT NOT NULL,
    band        TEXT NOT NULL,
    focus_mm    REAL NOT NULL,
    coef        REAL NOT NULL,
    fwhm_pix    REAL NOT NULL,
    n_frames    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (instrument, band, focus_mm)
);
""" + EXPOSURE_MODELS_SCHEMA + PRECISION_CALIBRATION_SCHEMA + RUN_EVENTS_SCHEMA + """
CREATE TABLE IF NOT EXISTS exposure_jobs (
    id          TEXT PRIMARY KEY,
    instrument  TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'pending',
    progress    TEXT NOT NULL DEFAULT '',
    started_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_exposure_jobs_active_instrument
ON exposure_jobs(instrument)
WHERE state IN ('pending', 'running', 'cancelling');

-- App-owned closed-loop observation records are intentionally outside the
-- frames/summaries/targets rebuild set and therefore survive daily rescans.
CREATE TABLE IF NOT EXISTS test_observations (
    id                  TEXT PRIMARY KEY,
    target              TEXT NOT NULL,
    instrument          TEXT NOT NULL,
    site                TEXT NOT NULL,
    transit_json        TEXT NOT NULL DEFAULT '{}',
    plan_json           TEXT NOT NULL,
    result_json         TEXT NOT NULL DEFAULT '{}',
    request_ids_json    TEXT NOT NULL DEFAULT '[]',
    payload_hash        TEXT NOT NULL DEFAULT '',
    state               TEXT NOT NULL DEFAULT 'draft',
    analysis_version    TEXT NOT NULL,
    recommendation_json TEXT NOT NULL DEFAULT '{}',
    failure_detail      TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    created_by          TEXT NOT NULL DEFAULT ''
);

-- Every child Request accepted by LCO through the scheduler is monitored until
-- its final BANZAI products have been downloaded, scanned, and ingested.  Keep
-- this app-owned state outside the daily frames/summaries rebuild set.
CREATE TABLE IF NOT EXISTS lco_observation_requests (
    request_id          INTEGER PRIMARY KEY,
    requestgroup_id     INTEGER NOT NULL,
    name                TEXT NOT NULL DEFAULT '',
    proposal            TEXT NOT NULL DEFAULT '',
    target              TEXT NOT NULL DEFAULT '',
    instrument          TEXT NOT NULL DEFAULT '',
    user_name           TEXT NOT NULL DEFAULT '',
    supersedes_request_id INTEGER,
    rescue_reason       TEXT NOT NULL DEFAULT '',
    request_state       TEXT NOT NULL DEFAULT 'PENDING',
    monitor_state       TEXT NOT NULL DEFAULT 'monitoring',
    window_start        TEXT NOT NULL DEFAULT '',
    window_end          TEXT NOT NULL DEFAULT '',
    payload_json        TEXT NOT NULL DEFAULT '{}',
    result_json         TEXT NOT NULL DEFAULT '{}',
    raw_frame_count     INTEGER NOT NULL DEFAULT 0,
    reduced_frame_count INTEGER NOT NULL DEFAULT 0,
    downloaded_count    INTEGER NOT NULL DEFAULT 0,
    download_job_id     TEXT NOT NULL DEFAULT '',
    next_poll_at        REAL NOT NULL DEFAULT 0,
    unchanged_polls     INTEGER NOT NULL DEFAULT 0,
    error_count         INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT NOT NULL DEFAULT '',
    last_polled_at      REAL,
    terminal_seen_at    REAL,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    completed_at        REAL
);

CREATE INDEX IF NOT EXISTS idx_lco_observation_due
    ON lco_observation_requests(monitor_state, next_poll_at);

CREATE TABLE IF NOT EXISTS lco_observation_frames (
    request_id      INTEGER NOT NULL,
    frame_id        TEXT NOT NULL,
    observation_id  TEXT NOT NULL DEFAULT '',
    filename        TEXT NOT NULL,
    instrument      TEXT NOT NULL,
    obsdate         TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'pending',
    error           TEXT NOT NULL DEFAULT '',
    attempts        INTEGER NOT NULL DEFAULT 0,
    metadata_json   TEXT NOT NULL,
    updated_at      REAL NOT NULL,
    PRIMARY KEY (request_id, frame_id),
    FOREIGN KEY (request_id) REFERENCES lco_observation_requests(request_id)
        ON DELETE CASCADE
);

-- A committed reservation precedes any external cancellation/submission.
-- Uncertain outcomes retain their reservation and are never automatically retried.
CREATE TABLE IF NOT EXISTS lco_rescue_attempts (
    original_id INTEGER PRIMARY KEY,
    proposal TEXT NOT NULL,
    reserved_seconds REAL NOT NULL,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    params_json TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    next_retry_at REAL NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS lco_rescue_notices (
    original_id INTEGER NOT NULL,
    event TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY(original_id, event)
);

CREATE TABLE IF NOT EXISTS lco_monitor_leases (
    name        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    expires_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ephemeris_views (
    slug         TEXT PRIMARY KEY,
    state_hash   TEXT NOT NULL,
    state_json   TEXT NOT NULL,
    targets_json TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS exofop_cache (
    tic_id                 TEXT PRIMARY KEY,
    has_confirmed_planets  INTEGER NOT NULL,
    confirmed_planets      TEXT NOT NULL DEFAULT '',
    updated_at             TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Cross-process/cross-server concurrency gate for each pipeline's full-job
-- cap (architecture audit finding: _MAX_FULL_JOBS was an in-memory-only
-- per-process dict, already wrong under --workers N>1). One row per
-- currently-claimed slot; a pipeline holds at most max_slots rows at once,
-- enforced by job_store.DatabaseJobStore.claim_slot's atomic INSERT. `host`
-- (architecture issue #51) backs an orthogonal, opt-in second cap: total
-- slots on one host across ALL pipelines combined, see MUSCAT_WORKER_MAX_SLOTS.
CREATE TABLE IF NOT EXISTS job_concurrency_slots (
    pipeline    TEXT NOT NULL,
    holder_key  TEXT NOT NULL,
    claimed_at  REAL NOT NULL,
    host        TEXT NOT NULL DEFAULT '',
    user_name   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (pipeline, holder_key)
);

-- App-owned team chat. Kept outside the daily frames/summaries/targets rebuild
-- set (see _APP_OWNED_TABLES) so conversation history survives daily rescans.
-- `mentions` is a JSON array of @-mentioned usernames so recipients can be
-- re-highlighted when history is backfilled. Ephemeral (@test) messages are
-- never written here.
CREATE TABLE IF NOT EXISTS chat_messages (
    id          INTEGER PRIMARY KEY,
    user_name   TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'user',
    created_at  REAL NOT NULL,
    edited_at   REAL,
    mentions    TEXT NOT NULL DEFAULT '[]',
    visible_to  TEXT,
    room        TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_created ON chat_messages(created_at);

CREATE TABLE IF NOT EXISTS chat_reactions (
    message_id  INTEGER NOT NULL,
    user_name   TEXT NOT NULL,
    emoji       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    PRIMARY KEY (message_id, user_name, emoji)
);

CREATE TABLE IF NOT EXISTS tag_descriptions (
    tag         TEXT PRIMARY KEY COLLATE NOCASE,
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Keyed on the *normalized* target identity (see _normalize_target_name in
-- catalog.py), not the raw obslog OBJECT string, so every raw-object spelling
-- variant of one physical target shares one set of project tags -- consistent
-- with how /target already aggregates raw-object rows by norm_name.
CREATE TABLE IF NOT EXISTS target_tags (
    norm_name  TEXT NOT NULL,
    tag        TEXT NOT NULL COLLATE NOCASE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (norm_name, tag)
);
CREATE INDEX IF NOT EXISTS idx_target_tags_tag       ON target_tags(tag);
CREATE INDEX IF NOT EXISTS idx_target_tags_norm_name ON target_tags(norm_name);

-- Planning names are supplied by project users independently of observation
-- access. A name can be planned even if all its exposures are restricted.
CREATE TABLE IF NOT EXISTS planned_project_targets (
    norm_name TEXT NOT NULL,
    tag TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (norm_name, tag)
);
CREATE VIEW IF NOT EXISTS project_members AS
    SELECT norm_name, tag FROM target_tags
    UNION SELECT norm_name, tag FROM planned_project_targets;

-- Issue #144, PR1 (schema only -- nothing reads or gates on these yet).
-- A proposal only gates access once an admin opts it in here; everything
-- else (including '' for muscat/muscat2, which carry no PROPID) stays
-- visible to everyone. App-owned: kept outside the daily frames/summaries/
-- targets rebuild set (see _APP_OWNED_TABLES) so restrictions/grants survive
-- a rebuild, the same as target_tags above.
CREATE TABLE IF NOT EXISTS restricted_proposals (
    proposal_id TEXT PRIMARY KEY COLLATE NOCASE,
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_proposal_access (
    username    TEXT NOT NULL,
    proposal_id TEXT NOT NULL COLLATE NOCASE,
    granted_by  TEXT NOT NULL DEFAULT '',
    granted_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (username, proposal_id)
);

-- Issue #228, rollout step 1 (schema only -- nothing gates on these yet; see
-- access_groups.py). Allow-only: a frame is visible to a user iff some grant
-- of some group they belong to matches it. App-owned, like the tables above.
CREATE TABLE IF NOT EXISTS groups (
    name        TEXT PRIMARY KEY COLLATE NOCASE,
    description TEXT NOT NULL DEFAULT '',
    builtin     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS group_members (
    groupname TEXT NOT NULL COLLATE NOCASE,
    username  TEXT NOT NULL,
    added_by  TEXT NOT NULL DEFAULT '',
    added_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (groupname, username)
);

-- A user removed from a group they would otherwise be in (``everyone``, for a
-- scoped viewer).
CREATE TABLE IF NOT EXISTS group_exclusions (
    groupname TEXT NOT NULL COLLATE NOCASE,
    username  TEXT NOT NULL,
    PRIMARY KEY (groupname, username)
);

-- One row = one rule; the fields are ANDed and NULL means "any". '' in
-- proposal_id matches frames with no PROPID. ``target`` is the name as the
-- admin typed it; ``target_key`` is what matches (see target_keys.py).
CREATE TABLE IF NOT EXISTS group_grants (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    groupname   TEXT NOT NULL COLLATE NOCASE,
    proposal_id TEXT COLLATE NOCASE,
    instrument  TEXT COLLATE NOCASE,
    target      TEXT,
    date_from   TEXT,
    date_to     TEXT,
    note        TEXT NOT NULL DEFAULT '',
    granted_by  TEXT NOT NULL DEFAULT '',
    granted_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    target_key  TEXT,
    target_key_version INTEGER,
    CHECK (proposal_id IS NOT NULL OR instrument IS NOT NULL
           OR target IS NOT NULL OR date_from IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_group_grants_group ON group_grants(groupname);

-- The access key of every observed OBJECT spelling (issue #228), written by
-- target_keys.refresh() wherever summaries is written. Derived from summaries,
-- so build_db rebuilds it rather than carrying it over.
CREATE TABLE IF NOT EXISTS object_keys (
    object     TEXT PRIMARY KEY,
    target_key TEXT NOT NULL,
    version    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_object_keys_key ON object_keys(target_key);

-- Revoked grants, moved here from group_grants (issue #228, step 4) so the
-- history of who could see what survives. A separate table rather than a
-- revoked_at column on group_grants: no reader of the live grants can forget
-- to filter one out. ``id`` is the grant's own id, which AUTOINCREMENT never
-- reuses.
CREATE TABLE IF NOT EXISTS group_grants_revoked (
    id          INTEGER PRIMARY KEY,
    groupname   TEXT NOT NULL COLLATE NOCASE,
    proposal_id TEXT COLLATE NOCASE,
    instrument  TEXT COLLATE NOCASE,
    target      TEXT,
    date_from   TEXT,
    date_to     TEXT,
    note        TEXT NOT NULL DEFAULT '',
    granted_by  TEXT NOT NULL DEFAULT '',
    granted_at  TEXT NOT NULL DEFAULT '',
    revoked_by  TEXT NOT NULL DEFAULT '',
    revoked_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    target_key  TEXT,
    target_key_version INTEGER
);
"""

# Published indexes use _next_ prefixes because SQLite cannot rename an index.
# Schema initialization must recognize the equivalent index on the active table,
# rather than rebuilding a duplicate over millions of rows after publication.
_CATALOG_INDEX_TABLES = {
    "idx_frames_inst_date": "frames",
    "idx_frames_object": "frames",
    "idx_frames_proposal": "frames",
    "idx_summaries_inst_date": "summaries",
}


def _catalog_index_needed(conn: sqlite3.Connection, sql: str) -> bool:
    for name, table in _CATALOG_INDEX_TABLES.items():
        if re.search(r"\b" + name + r"\b", sql):
            return not any(
                re.fullmatch(r"(?:_next_)*" + re.escape(name), index)
                for (index,) in conn.execute(
                    "SELECT name FROM main.sqlite_schema WHERE type='index' AND tbl_name=?",
                    (table,),
                )
            )
    return True


# Idempotent schema migrations for columns added after initial deployment.
# Each migration is attempted unconditionally; "duplicate column" errors are
# silently swallowed so the function is safe to call multiple times.
_MIGRATIONS = [
    "ALTER TABLE lco_observation_requests ADD COLUMN supersedes_request_id INTEGER",
    "ALTER TABLE lco_observation_requests ADD COLUMN rescue_reason TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE lco_rescue_attempts ADD COLUMN next_retry_at REAL NOT NULL DEFAULT 0",
    "ALTER TABLE lco_rescue_attempts ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0",
    # 2026-07-12: group simultaneous multi-telescope sinistro nights separately
    "ALTER TABLE summaries ADD COLUMN telescope TEXT",
    # 2026-07-24: user override for normalized target names
    "ALTER TABLE target_overrides ADD COLUMN norm_name TEXT",
    # 2026-07-24: scope chat messages to specific users (e.g. job-finished)
    "ALTER TABLE chat_messages ADD COLUMN visible_to TEXT",
    "ALTER TABLE chat_messages ADD COLUMN room TEXT",
    # 2026-07-25: bound download retries so one unavailable frame cannot block a
    # request from ever completing
    "ALTER TABLE lco_observation_frames ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    # 2026-09-13: issue #144 PR1 -- PROPID capture, no gating yet. The index
    # must come after the ALTER TABLE above (same list, in order) since an
    # existing pre-migration database has no proposal_id column for SCHEMA's
    # own CREATE TABLE IF NOT EXISTS (a no-op there) to index directly.
    "ALTER TABLE frames ADD COLUMN proposal_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE summaries ADD COLUMN proposal_id TEXT NOT NULL DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS idx_frames_proposal ON frames(proposal_id)",
    # 2026-10-13: issue #202 -- a scoped viewer sees only their allowlisted
    # proposals; users without the flag keep the #144 blocklist behaviour.
    "ALTER TABLE users ADD COLUMN scoped INTEGER NOT NULL DEFAULT 0",
    # 2026-10-15: issue #50 -- a Cloudflare Access identity arrives as an email;
    # the stable username (which grants and scopes hang off) is looked up by it.
    "ALTER TABLE users ADD COLUMN email TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(lower(email)) "
    "WHERE email IS NOT NULL",
    # issue #265: per-user job caps. NULL means the site default
    # (job_limits.site_defaults); 0 means unlimited.
    "ALTER TABLE users ADD COLUMN max_running_jobs INTEGER",
    "ALTER TABLE users ADD COLUMN max_queued_jobs INTEGER",
    # PR #280: who created a test observation, for its ownership check. Rows
    # from before it stay ownerless ('' reads as the anonymous local user).
    "ALTER TABLE test_observations ADD COLUMN created_by TEXT NOT NULL DEFAULT ''",
    # issue #228: a target grant matches by its stored key, not by re-normalizing
    # its name on every request (target_keys.py). NULL until the next refresh.
    "ALTER TABLE group_grants ADD COLUMN target_key TEXT",
    "ALTER TABLE group_grants ADD COLUMN target_key_version INTEGER",
    "ALTER TABLE group_grants_revoked ADD COLUMN target_key TEXT",
    "ALTER TABLE group_grants_revoked ADD COLUMN target_key_version INTEGER",
    # issue #521: the LCO request (REQNUM) a frame belongs to, linked from the
    # photometry page. NULL for muscat/muscat2 and until a date is rescanned.
    "ALTER TABLE frames ADD COLUMN request_id INTEGER",
]


def _migrate_target_notes(conn: sqlite3.Connection) -> None:
    """Recreate legacy notes atomically, preserving the caller's transaction.

    A savepoint makes the metadata check, row read, and replacement one read/
    write transaction. If another WAL writer commits after the read, SQLite
    rejects the stale snapshot's write instead of discarding that commit.
    Read failures must propagate, never masquerade as an empty notes table.
    """
    conn.execute("SAVEPOINT migrate_target_notes")
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(target_notes)").fetchall()}
        if "obsdate" in cols:
            conn.execute("RELEASE migrate_target_notes")
            return  # already migrated
        rows = conn.execute("SELECT object, note, updated_at FROM target_notes").fetchall()
        conn.execute("DROP TABLE IF EXISTS target_notes")
        conn.execute("""
            CREATE TABLE target_notes (
                object     TEXT NOT NULL,
                obsdate    TEXT NOT NULL DEFAULT '',
                instrument TEXT NOT NULL DEFAULT '',
                note       TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (object, obsdate, instrument)
            )
        """)
        for obj, note, updated in rows:
            conn.execute(
                "INSERT INTO target_notes(object, obsdate, instrument, note, updated_at) VALUES (?, '', '', ?, ?)",
                (obj, note, updated),
            )
        conn.execute("RELEASE migrate_target_notes")
    except BaseException:
        conn.execute("ROLLBACK TO migrate_target_notes")
        conn.execute("RELEASE migrate_target_notes")
        raise


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply any pending schema migrations idempotently."""
    _migrate_target_notes(conn)
    for sql in _MIGRATIONS:
        if not _catalog_index_needed(conn, sql):
            continue
        try:
            conn.execute(sql)
        except sqlite3.OperationalError as exc:
            # Only "already applied" is expected here. Anything else -- a
            # locked or read-only database, a typo in the SQL -- used to be
            # swallowed too, silently leaving the schema unmigrated.
            if "duplicate column name" not in str(exc):
                raise


def _apply_schema(conn: sqlite3.Connection) -> None:
    """Create all tables (idempotent) then apply any pending column migrations."""
    conn.executescript(";".join(
        sql for sql in SCHEMA.split(";") if _catalog_index_needed(conn, sql)
    ))
    _migrate_schema(conn)


def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def ephemeris_view_slug(state: dict) -> tuple[str, str, str]:
    """Return deterministic slug, hex hash, and canonical JSON for a view state."""
    state_json = _canonical_json(state)
    digest = hashlib.sha256(state_json.encode("utf-8")).digest()
    slug = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:16]
    state_hash = hashlib.sha256(state_json.encode("utf-8")).hexdigest()
    return slug, state_hash, state_json


# The YYMMDD segment of ``obslog-<inst>-<YYMMDD>-ccd<N>.csv``.
_CSV_NAME_DATE_RE = re.compile(r"^obslog-.+-(\d{6})-ccd\d+\.csv$")


def _discover_csv_jobs(instrument: str | None = None, obsdate: str | None = None) -> list[tuple[str, str, str, int]]:
    """Return obslog CSV jobs as ``(inst, obsdate, path, ccd)`` tuples."""
    csv_jobs: list[tuple[str, str, str, int]] = []
    instruments = [instrument] if instrument else list(INSTRUMENTS)
    for inst_name in instruments:
        inst_dir = f"{OBSLOG_BASE}/{inst_name}"
        if not os.path.isdir(inst_dir):
            continue
        date_entries = [obsdate] if obsdate else sorted(os.listdir(inst_dir))
        for entry in date_entries:
            obsdir = f"{inst_dir}/{entry}"
            if not os.path.isdir(obsdir):
                continue
            # Only canonical YYMMDD obslog directories should ever be ingested
            # into the database. Legacy folders like ``csv_old_220914`` or
            # free-text labels like ``Hyades`` must remain on disk for
            # provenance/debugging, but they are not valid observation dates.
            if not _is_obsdate(entry):
                continue
            for fname in sorted(os.listdir(obsdir)):
                if not fname.endswith(".csv") or not fname.startswith("obslog-"):
                    continue
                try:
                    ccd = int(fname.rstrip(".csv").rsplit("-ccd", 1)[1])
                except (IndexError, ValueError):
                    continue
                named = _CSV_NAME_DATE_RE.match(fname)
                if named and named.group(1) != entry:
                    # Filed under the wrong folder (#197): ingesting it under
                    # the folder's date would put every frame in the db twice.
                    # Left on disk for the operator to move; never deleted.
                    logger.warning(
                        "skipping %s: its filename date %s differs from folder %s",
                        f"{obsdir}/{fname}", named.group(1), entry,
                    )
                    continue
                csv_jobs.append((inst_name, entry, f"{obsdir}/{fname}", ccd))
    return csv_jobs


def _read_frame_rows(inst_name: str, obsdate: str, csv_path: str, ccd: int) -> list[tuple]:
    inst_cfg = INSTRUMENTS[inst_name]
    airmass_key = inst_cfg.airmass_key
    focus_key = inst_cfg.focus_label
    pa_key = "PA (deg)" if inst_cfg.has_pa else None

    rows_to_insert = []
    with open(csv_path) as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows_to_insert.append((
                inst_name, obsdate, ccd,
                row.get("FRAME", ""),
                row.get("OBJECT", ""),
                _safe_float(row.get("JD-STRT", "0")),
                row.get("UT-STRT", ""),
                _safe_float(row.get("EXPTIME (s)", "0")),
                row.get("READ_MODE", ""),
                row.get("FILTER", ""),
                row.get("RA", ""),
                row.get("DEC", ""),
                _safe_float(row.get(airmass_key, "0")),
                _safe_float(row.get(focus_key, "0")),
                _safe_float(row.get(pa_key, "0")) if pa_key else None,
                row.get("PROPID", ""),
                _parse_request_id(row.get("REQNUM")),
            ))
    return rows_to_insert


def _ingest_csv_jobs(conn: sqlite3.Connection, csv_jobs: list[tuple[str, str, str, int]], progress=None) -> int:
    ingest_task = None
    if progress is not None:
        ingest_task = progress.add_task(
            "[cyan]Ingesting CSVs[/]", total=len(csv_jobs), filename="",
        )

    count = 0
    for inst_name, obsdate, csv_path, ccd in csv_jobs:
        rows_to_insert = _read_frame_rows(inst_name, obsdate, csv_path, ccd)
        if rows_to_insert:
            conn.executemany(
                """INSERT INTO frames
                   (instrument, obsdate, ccd, filename, object, jd_start, ut_start,
                    exptime, read_mode, filter, ra, declination, airmass, focus, pa,
                    proposal_id, request_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows_to_insert,
            )
            count += len(rows_to_insert)
        if progress is not None:
            progress.update(ingest_task, advance=1, filename=os.path.basename(csv_path))
    return count


def _summary_rows(conn: sqlite3.Connection, *, instrument: str | None = None, obsdate: str | None = None) -> list[tuple]:
    where = []
    params: list[str] = []
    if instrument is not None:
        where.append("instrument = ?")
        params.append(instrument)
    if obsdate is not None:
        where.append("obsdate = ?")
        params.append(obsdate)
    where_sql = f" WHERE {' AND '.join(where)}" if where else ""
    # Telescope is a grouping dimension only for the multi-site instruments
    # (sinistro, sbig, qhy600).  Extract its physical telescope/camera prefix
    # from an LCO filename (e.g. ``lsc1m005`` from
    # ``lsc1m005-fa15-20250806-0058-e91``).  A malformed multi-site filename
    # is kept as its own group rather than silently combining different
    # physical telescopes.  MuSCAT filenames must use one shared empty key:
    # using the whole filename here makes every frame a separate "summary" row.
    raw = conn.execute(
        f"""WITH keyed AS (
               SELECT *,
                      CASE
                          WHEN instrument IN ('sinistro', 'sbig', 'qhy600') AND INSTR(filename, '-') > 0
                          THEN SUBSTR(filename, 1, INSTR(filename, '-') - 1)
                          WHEN instrument IN ('sinistro', 'sbig', 'qhy600') THEN filename
                          ELSE ''
                      END AS telescope
               FROM frames
               {where_sql}
           ),
           ranked AS (
               SELECT *,
                      ROW_NUMBER() OVER (
                          PARTITION BY instrument, obsdate, ccd, object,
                                       ROUND(exptime, 1), read_mode, telescope
                          ORDER BY jd_start ASC
                      ) as rn_asc,
                      ROW_NUMBER() OVER (
                          PARTITION BY instrument, obsdate, ccd, object,
                                       ROUND(exptime, 1), read_mode, telescope
                          ORDER BY jd_start DESC
                      ) as rn_desc
               FROM keyed
           )
           SELECT
               f1.instrument, f1.obsdate, f1.ccd, f1.object, ROUND(f1.exptime, 1) AS exptime, f1.read_mode,
               f1.telescope,
               f1.filename AS frame_start,
               f2.filename AS frame_end,
               f1.ut_start AS ut_start,
               f2.ut_start AS ut_end,
               stats.nframes,
               stats.filter,
               stats.coord,
               stats.airmass_min,
               stats.airmass_max,
               stats.proposal_id,
               stats.proposal_id_ndistinct
           FROM ranked f1
           JOIN ranked f2 ON
               f1.instrument = f2.instrument AND
               f1.obsdate    = f2.obsdate    AND
               f1.ccd        = f2.ccd        AND
               f1.object     = f2.object     AND
               ROUND(f1.exptime, 1) = ROUND(f2.exptime, 1) AND
               f1.read_mode  = f2.read_mode  AND
               f1.telescope  = f2.telescope  AND
               f1.rn_asc = 1 AND f2.rn_desc = 1
           JOIN (
               SELECT instrument, obsdate, ccd, object,
                      ROUND(exptime, 1) AS exptime_grp, read_mode,
                      telescope,
                      COUNT(*) AS nframes,
                      MAX(filter) AS filter,
                      coord_repr(ra, declination) AS coord,
                      MIN(NULLIF(airmass, 0)) AS airmass_min,
                      MAX(NULLIF(airmass, 0)) AS airmass_max,
                      -- An LCO "request" (one scheduled visit) belongs to
                      -- exactly one proposal, so this should be uniform per
                      -- group in practice; MAX() picks a representative
                      -- value but proposal_id_ndistinct below is what the
                      -- caller checks to decide whether to log a warning
                      -- rather than silently coalescing a real disagreement
                      -- (issue #144).
                      MAX(NULLIF(proposal_id, '')) AS proposal_id,
                      COUNT(DISTINCT NULLIF(proposal_id, '')) AS proposal_id_ndistinct
               FROM keyed
               GROUP BY instrument, obsdate, ccd, object,
                        ROUND(exptime, 1), read_mode, telescope
           ) stats ON
               f1.instrument = stats.instrument AND
               f1.obsdate    = stats.obsdate    AND
               f1.ccd        = stats.ccd        AND
               f1.object     = stats.object     AND
               ROUND(f1.exptime, 1) = stats.exptime_grp AND
               f1.read_mode  = stats.read_mode  AND
               f1.telescope  = stats.telescope""",
        params,
    ).fetchall()
    # columns: instrument, obsdate, ccd, object, exptime, read_mode,
    #          telescope, frame_start, frame_end, ut_start, ut_end,
    #          nframes, filter, coord, airmass_min, airmass_max,
    #          proposal_id, proposal_id_ndistinct  (18 cols)
    result = []
    for r in raw:
        proposal_id, ndistinct = r[16] or "", r[17]
        if ndistinct > 1:
            logger.warning(
                "mixed-proposal night: %s %s ccd%s object=%r has %d distinct "
                "proposal_id values in one summary group; using %r",
                r[0], r[1], r[2], r[3], ndistinct, proposal_id,
            )
        result.append((*r[:13], *_unpack_coord(r[13]), r[14], r[15], proposal_id))
    return result


def _insert_summary_rows(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    if not rows:
        return
    conn.executemany(
        """INSERT INTO summaries
           (instrument, obsdate, ccd, object, exptime, read_mode,
            telescope, frame_start, frame_end, ut_start, ut_end, nframes,
            filter, ra, declination, airmass_min, airmass_max, proposal_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )


def _target_rows(
    conn: sqlite3.Connection,
    objects: set[str] | None = None,
    exclude_proposals: frozenset[str] = frozenset(),
) -> list[tuple]:
    """Per-object rollup rows in ``targets`` insert order.

    ``exclude_proposals`` (upper-cased, issue #144) drops summaries under
    those proposals before aggregating, giving a viewer-specific rollup.
    """
    where = [
        "object IS NOT NULL",
        "TRIM(object) <> ''",
        f"LOWER(TRIM(object)) NOT IN ({_TARGET_EXACT_CLAUSE})",
        "LOWER(TRIM(object)) NOT LIKE '%flat%'",
        "LOWER(TRIM(object)) NOT LIKE 'dark%'",
        "LOWER(TRIM(object)) NOT LIKE 'bias%'",
        "LOWER(TRIM(object)) NOT LIKE 'muscat commission%'",
        "LOWER(TRIM(object)) NOT LIKE '%test%'",
        "LOWER(TRIM(object)) NOT LIKE '%pinhole%'",
        "LOWER(TRIM(object)) NOT LIKE '%pointing%'",
        "LOWER(TRIM(object)) NOT LIKE '%dust_spot%'",
        "LOWER(TRIM(object)) NOT LIKE '%dust spot%'",
        "LOWER(TRIM(object)) NOT LIKE '%domeflat%'",
        "LOWER(TRIM(object)) NOT LIKE '%dome flat%'",
        "TRIM(object) NOT GLOB '*:*:*'",
        "TRIM(object) NOT GLOB '[0-9]*.[0-9]*'",
        "TRIM(object) NOT GLOB '[Pp][0-9]'",
        "TRIM(object) NOT GLOB '[Pp][0-9][0-9]'",
        "TRIM(object) NOT GLOB '[Pp][0-9][0-9][0-9]'",
        "TRIM(object) NOT GLOB '[Pp][0-9][0-9][0-9][0-9]'",
    ]
    params: list[str] = []
    if objects:
        where.append(f"object IN ({', '.join('?' for _ in objects)})")
        params.extend(sorted(objects))
    if exclude_proposals:
        clause, clause_params = sql_not_denied(exclude_proposals)
        where.append(clause)
        params.extend(clause_params)
    cur = conn.execute(
        f"""SELECT
              object,
              COUNT(DISTINCT obsdate)            AS n_dates,
              SUM(nframes)                       AS n_frames,
              GROUP_CONCAT(DISTINCT instrument)  AS instruments,
              GROUP_CONCAT(DISTINCT obsdate)     AS dates,
              GROUP_CONCAT(DISTINCT instrument || ':' || obsdate) AS inst_dates,
              GROUP_CONCAT(DISTINCT filter)      AS filters,
              SUM(COALESCE(exptime * nframes, 0)) AS total_exptime,
              coord_repr(ra, declination)        AS coord,
              MIN(NULLIF(airmass_min, 0))        AS airmass_min,
              MAX(NULLIF(airmass_max, 0))        AS airmass_max,
              CASE WHEN object GLOB '*[A-Za-z]*' THEN 1 ELSE 0 END
                                                 AS is_identified
           FROM summaries
           WHERE {' AND '.join(where)}
           GROUP BY object""",
        params,
    )

    result = []
    for r in cur.fetchall():
        base_row = (*r[:8], *_unpack_coord(r[8]), r[9], r[10], r[11])
        phot_status, fit_status = _aggregate_target_status(r[0], r[5])
        result.append((*base_row, phot_status, fit_status))

    return result


def _aggregate_target_status(obj: str, inst_dates_str: str) -> tuple[str, str]:
    """Aggregate (phot_status, fit_status) across all of a target's observation
    dates.

    A target is observed on many (instrument, date) pairs; its status is the
    strongest reduction found on *any* of them — ``"full"`` if any date has a
    full photometry reduction / fit output, else ``"test"`` (phot only), else
    ``"none"``. This is the single source of truth shared by the daily build
    (:func:`_target_rows`) and the per-job live refresh
    (:func:`refresh_target_status`), so both agree on what a status means.
    """
    from muscat_db import photometry as phot
    from muscat_db import transit_fit as fit_mod

    date_to_inst = {d: i for d, i in _parse_inst_dates(inst_dates_str).items() if _is_obsdate(d)}

    phot_status = "none"
    fit_status = "none"
    for d, inst in date_to_inst.items():
        status = phot.get_photometry_status(inst, d, obj)
        if status == "full":
            phot_status = "full"
        elif status == "test" and phot_status != "full":
            phot_status = "test"

        if fit_mod.has_fit_outputs(inst, d, obj):
            fit_status = "full"

    return phot_status, fit_status


def _replace_target_rows(conn: sqlite3.Connection, objects: set[str]) -> None:
    if not objects:
        return
    conn.executemany("DELETE FROM targets WHERE object = ?", [(obj,) for obj in sorted(objects)])
    rows = _target_rows(conn, objects)
    if rows:
        conn.executemany(
            """INSERT INTO targets
               (object, n_dates, n_frames, instruments, dates, inst_dates,
                filters, total_exptime, ra, declination, airmass_min, airmass_max,
                is_identified, phot_status, fit_status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )


def _remove_sqlite_tmp(path: str) -> None:
    """Remove a SQLite file and its WAL/SHM/journal sidecars, ignoring absent
    ones. A WAL-mode build writes ``<path>-wal`` / ``<path>-shm`` next to the
    main file, so removing only the main file (the previous cleanup) leaked a
    multi-GB WAL on every failed build and could leave a stale sidecar that
    corrupts the next build.
    """
    db_backup.remove_with_sidecars(path)


def _set_temp_store_dir(conn: sqlite3.Connection, db_file: str) -> None:
    """Direct SQLite's on-disk scratch files (sort / GROUP BY spills) to the
    database's own directory instead of the default ``/tmp``.

    The build spills the large ``summaries`` GROUP BY to a temp file; on a host
    whose root volume (holding ``/tmp``) is small or full, that aborts the build
    with "database or disk is full" even though the DB's own volume has ample
    space. The bundled SQLite ignores the ``SQLITE_TMPDIR`` env var, so use the
    per-connection ``temp_store_directory`` pragma (deprecated but honored),
    pointing scratch at *db_file*'s directory. Single quotes are escaped for the
    inlined literal because PRAGMA does not accept bound parameters.
    """
    tmp_dir = os.path.dirname(os.path.abspath(db_file)) or "."
    conn.execute("PRAGMA temp_store_directory = '%s'" % tmp_dir.replace("'", "''"))


# Application tables counted by the pre-rebuild integrity gate. Publication
# leaves them in place: copying a snapshot of them over the live file would
# discard commits made after the snapshot (#325). This list is not a publish
# allowlist; tables added by other application features are preserved too.
_APP_OWNED_TABLES = (
    "jobs",
    "users",
    "ephemeris_views",
    "target_notes",
    "target_overrides",
    "exposure_coeffs",
    "exposure_models",
    "precision_calibration",
    "test_observations",
    "lco_observation_requests",
    "lco_observation_frames",
    "lco_rescue_attempts",
    "lco_rescue_notices",
    "chat_messages",
    "chat_reactions",
    "target_tags",
    "planned_project_targets",
    "tag_descriptions",
    "restricted_proposals",
    "user_proposal_access",
    "groups",
    "group_members",
    "group_exclusions",
    "group_grants",
    "group_grants_revoked",
    "run_events",
)


# Only these derived tables are replaced. Application state, leases, job
# reservations and their AUTOINCREMENT counters stay in the live database.
_REBUILT_TABLES = ("frames", "summaries", "targets", "db_meta")
_PUBLISH_BUSY_TIMEOUT_S = 120.0


_PUBLISH_BATCH_ROWS = 10_000


@contextmanager
def _catalog_build_lock(db_path: str):
    # Serialize rebuilds, including stale shadow cleanup, and CSV ingests, which
    # write the frames a rebuild replaces. Application-state writers (leases,
    # jobs) never acquire this lock. The kernel releases it after a killed rebuild.
    with open(db_path + ".build.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _retire_catalog_table(conn: sqlite3.Connection, table: str) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
                        (table,)).fetchone():
        return
    # DROP of a populated table (and its indexes) can also monopolize the
    # writer lock. Free its rows/index entries in bounded transactions first.
    while True:
        rows = conn.execute(
            f'SELECT rowid FROM "{table}" ORDER BY rowid LIMIT ?', (_PUBLISH_BATCH_ROWS,)
        ).fetchall()
        if not rows:
            break
        conn.execute(f'DELETE FROM "{table}" WHERE rowid <= ?', (rows[-1][0],))
        conn.commit()
        time.sleep(0.005)
    conn.execute(f'DROP TABLE "{table}"')
    conn.commit()


def _copy_catalog_table(conn: sqlite3.Connection, table: str) -> None:
    shadow = "_catalog_new_" + table
    ddl = conn.execute(
        "SELECT sql FROM rebuilt.sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone()[0]
    ddl = re.sub(r'CREATE TABLE\s+(?:IF NOT EXISTS\s+)?(?:"[^"]+"|\w+)',
                 f'CREATE TABLE main."{shadow}"', ddl, count=1, flags=re.IGNORECASE)
    conn.execute(ddl)
    # Build empty indexes first: each batch maintains them incrementally, so
    # there is no full-catalog CREATE INDEX holding the live writer lock.
    for name, sql in conn.execute(
        "SELECT name, sql FROM rebuilt.sqlite_schema "
        "WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,)
    ).fetchall():
        # Legacy databases can contain both the canonical and _next_ index
        # on the active table. Keep both intact until the old table retires.
        index = name
        while conn.execute(
            "SELECT 1 FROM main.sqlite_schema WHERE name=? COLLATE NOCASE", (index,)
        ).fetchone():
            index = "_next_" + index
        sql = re.sub(r'CREATE INDEX\s+(?:IF NOT EXISTS\s+)?(?:"[^"]+"|\w+)\s+ON\s+(?:"[^"]+"|\w+)',
                     f'CREATE INDEX "{index}" ON "{shadow}"', sql, count=1, flags=re.IGNORECASE)
        conn.execute(sql)
    conn.commit()
    last = None
    while True:
        condition = "" if last is None else "WHERE rowid > ?"
        args = () if last is None else (last,)
        rows = conn.execute(
            f'SELECT rowid FROM rebuilt."{table}" {condition} ORDER BY rowid LIMIT ?',
            (*args, _PUBLISH_BATCH_ROWS),
        ).fetchall()
        if not rows:
            break
        upper = rows[-1][0]
        condition = "rowid <= ?" if last is None else "rowid > ? AND rowid <= ?"
        conn.execute(f'INSERT INTO main."{shadow}" SELECT * FROM rebuilt."{table}" WHERE {condition}',
                     (upper,) if last is None else (last, upper))
        conn.commit()
        last = upper
        time.sleep(0.005)


def _publish_catalog(src_path: str, db_path: str) -> None:
    """Copy/index shadows in batches, then atomically switch derived tables.

    Application tables are never copied. Commits during staging, copying, and
    cleanup survive; only the final name switch and target-key refresh require
    a single writer transaction. A killed copy leaves the old catalog active;
    the next builder removes abandoned shadows before retrying.
    """
    with get_conn(db_path, timeout=_PUBLISH_BUSY_TIMEOUT_S) as conn:
        _apply_schema(conn)
        conn.commit()
        _set_temp_store_dir(conn, db_path)
        for table in _REBUILT_TABLES:
            _retire_catalog_table(conn, "_catalog_old_" + table)
            _retire_catalog_table(conn, "_catalog_new_" + table)
        conn.execute("ATTACH DATABASE ? AS rebuilt", (os.path.abspath(src_path),))
        for table in _REBUILT_TABLES:
            _copy_catalog_table(conn, table)
        conn.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        try:
            for table in _REBUILT_TABLES:
                conn.execute(f'ALTER TABLE "{table}" RENAME TO "_catalog_old_{table}"')
                conn.execute(f'ALTER TABLE "_catalog_new_{table}" RENAME TO "{table}"')
            target_keys.refresh(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        logger.info("build_db: catalog published (write transaction %.2f s)", time.monotonic() - started)
        conn.execute("DETACH DATABASE rebuilt")
        for table in _REBUILT_TABLES:
            _retire_catalog_table(conn, "_catalog_old_" + table)
        conn.execute("PRAGMA busy_timeout=2000;")
        if conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()[0]:
            logger.info("build_db: post-publication checkpoint deferred (readers active)")


def build_db(db_path: str, progress=None) -> int:
    """Rebuild from CSVs, serializing builders without locking app writers."""
    with _catalog_build_lock(db_path):
        return _build_db(db_path, progress)


def _build_db(db_path: str, progress=None) -> int:
    """Rebuild the SQLite database from obslog CSVs.

    If ``progress`` is a ``rich.progress.Progress`` instance, three tasks are
    reported: CSV ingestion, summary aggregation, and targets aggregation.

    Builds and validates a temporary catalog, copies/indexes shadow tables in
    bounded transactions, then switches the derived tables atomically.
    Application writes proceed between batches; WAL readers retain their
    existing snapshot. Leaked-page compaction is deferred to maintenance.
    """
    tmp_path = db_path + ".tmp"

    # A previously crashed build can leave <tmp>-wal / <tmp>-shm next to the
    # (already-removed) main tmp file. If SQLite replays that stale WAL against
    # the fresh tmp DB the build aborts with a malformed-image error, so clear
    # any leftover sidecars before opening the new connection.
    _remove_sqlite_tmp(tmp_path)

    # Snapshot the live database before touching anything, and refuse to
    # rebuild over one that fails integrity_check: publishing a new catalog
    # could destroy the last good copy's context
    # (issue #182, finding 1). The snapshot is the disaster-recovery point for
    # a rebuild that goes wrong after this point.
    leaked_pages = False
    if os.path.exists(db_path):
        snapshot = db_backup.snapshot(db_path, app_tables=_APP_OWNED_TABLES)
        leaked_pages = db_backup.has_leaked_pages(snapshot)
        db_backup.prune(db_path)

    # Phase 1: discover all CSVs (cheap walk so we can size the progress bar).
    csv_jobs = _discover_csv_jobs()

    try:
        conn = sqlite3.connect(tmp_path)
        # Robust coordinate picker (filters malformed strings, keeps RA/Dec
        # paired, takes the median) — replaces the old MAX() string aggregation.
        conn.create_aggregate("coord_repr", 2, CoordRepr)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=OFF;")
        # Apply the same foreign-key policy as live database connections.
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA cache_size=100000;")
        # Keep GROUP BY / sort spills on the DB's own (roomy) volume, not /tmp.
        _set_temp_store_dir(conn, tmp_path)
        conn.executescript("DROP TABLE IF EXISTS frames; DROP TABLE IF EXISTS summaries; DROP TABLE IF EXISTS targets;")
        _apply_schema(conn)
        conn.execute("DROP INDEX IF EXISTS idx_frames_inst_date;")
        conn.execute("DROP INDEX IF EXISTS idx_frames_object;")
        conn.execute("DROP INDEX IF EXISTS idx_frames_proposal;")
        conn.execute("DROP INDEX IF EXISTS idx_summaries_inst_date;")

        # Phase 2: ingest frames.
        if progress is not None:
            progress.add_task(
                "[cyan]Ingesting CSVs[/]", total=len(csv_jobs), filename="",
            )

        count = _ingest_csv_jobs(conn, csv_jobs, progress=progress)
        conn.commit()

        # Phase 3: build summaries.
        summary_task = None
        if progress is not None:
            summary_task = progress.add_task(
                "[cyan]Building summaries[/]", total=None, filename="",
            )
        rows = _summary_rows(conn)
        if progress is not None:
            progress.update(summary_task, total=len(rows))
        _insert_summary_rows(conn, rows)
        if progress is not None:
            progress.update(summary_task, completed=len(rows))
        conn.commit()

        # Phase 4: build targets (single aggregation query).
        targets_task = None
        if progress is not None:
            targets_task = progress.add_task(
                "[cyan]Building targets[/]", total=1, filename="",
            )
        _populate_targets(conn)
        if progress is not None:
            progress.update(targets_task, advance=1)

        # Create indexes at the very end to speed up insertions
        conn.execute("CREATE INDEX IF NOT EXISTS idx_frames_inst_date ON frames(instrument, obsdate);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_frames_object ON frames(object);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_frames_proposal ON frames(proposal_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_summaries_inst_date ON summaries(instrument, obsdate);")

        conn.execute(
            "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('last_build_at', ?)",
            (datetime.datetime.now().isoformat(),)
        )

        conn.commit()

        conn.close()

        # Never copy in a rebuilt image that is itself malformed.
        if not db_backup.integrity_ok(tmp_path):
            raise db_backup.IntegrityError(
                f"rebuilt database {tmp_path} failed PRAGMA integrity_check; "
                f"{db_path} left untouched"
            )

        if leaked_pages:
            # VACUUM holds an unbounded writer lock over the entire database.
            # Keep the verified snapshot and defer compaction to maintenance.
            logger.warning("build_db: leaked pages retained; schedule VACUUM during maintenance")
        _publish_catalog(tmp_path, db_path)
    finally:
        _remove_sqlite_tmp(tmp_path)

    clear_all_caches()
    return count


_TARGET_EXCLUDE_EXACT = (
    "muscat", "muscat_fast", "test", "tic", "dark", "bias",
    "movie", "misc", "misc.", "focus_adjust", "fov",
)
_TARGET_EXACT_CLAUSE = ", ".join(f"'{s}'" for s in _TARGET_EXCLUDE_EXACT)


def _populate_targets(conn: sqlite3.Connection) -> None:
    """Aggregate per-target summary into the targets table."""
    rows = _target_rows(conn)
    if rows:
        conn.executemany(
            """INSERT INTO targets
               (object, n_dates, n_frames, instruments, dates, inst_dates,
                filters, total_exptime, ra, declination, airmass_min, airmass_max,
                is_identified, phot_status, fit_status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )


def _require_catalog_write_access() -> None:
    """Enforce architecture issue #51's catalog/control-plane split
    (MUSCATDB-LITE.md §12: "catalog stays SQLite, local to ut2, read-only to
    workers") as an actual runtime constraint rather than doc prose a caller
    has to already know. A standalone `muscatdb worker` process
    (job_store.current_owner() == "worker") must never ingest: in the
    eventual multi-host topology a worker runs on a remote compute host
    (ut3-ut7), where the catalog SQLite file either doesn't exist locally or,
    if MUSCAT_DB_PATH were pointed at a shared mount to make it exist, would
    be exactly the SQLite-over-NFS write this project's whole control-plane
    split exists to avoid (see job_store.py's PostgresJobStore docstring).

    A lazy import, not a module-level one: job_store.py already imports this
    module (`from muscat_db import database`) to reuse save_job/
    get_persisted_jobs, so a module-level import here would be circular.

    The default owner ("web", job_store._OWNER's default) is never blocked,
    so every existing call site -- the web process itself, any directly
    invoked `muscat-db ingest-date`/backfill CLI command, the LCO archive
    monitor (only ever constructed inside web.py's lifespan, never a worker
    process) -- is unaffected. Today nothing wires a `muscatdb worker`
    process to call ingest_date at all, so this cannot yet fire in
    production; it exists so that guarantee holds by construction if a
    future pipeline ever adds such a call, instead of only by nobody having
    wired it up yet.

    This gates on *role* (job_store.current_owner()), not *host*: it cannot
    tell "a worker on a remote compute host" from "a worker co-located on
    ut2 itself" (architecture issue #51 step 1's already-shipped, safe
    single-host topology -- process identity/host lives in the separate
    _INSTANCE_ID, not _OWNER). So this deliberately also blocks a
    same-host worker from ingesting, even though that specific case has
    local catalog write access same as the web process does. That is the
    intended, simpler policy -- ingestion stays reachable through exactly
    one role rather than being conditionally allowed depending on current
    topology -- not an oversight. If a legitimate need for worker-triggered
    ingestion ever comes up, loosen this by checking host/location instead
    of (or in addition to) role, rather than just deleting the guard.
    """
    from muscat_db import job_store

    if job_store.current_owner() == "worker":
        raise RuntimeError(
            "ingest_date() cannot run under a standalone `muscatdb worker` process: "
            "the catalog SQLite database is local to the web/catalog host only "
            "(architecture issue #51, MUSCATDB-LITE.md §12) -- run ingestion "
            "from the web process or a directly invoked CLI command instead."
        )


def ingest_date(db_path: str, instrument: str, obsdate: str, progress=None) -> int:
    """Ingest one instrument/date from obslog CSVs into an existing database.

    Holds the catalog build lock while writing: a rebuild publishes a staged
    copy of the frames, so rows written while it runs would be replaced at the
    switch. An ingest that arrives during a rebuild waits for it to finish.
    """
    _require_catalog_write_access()
    csv_jobs = _discover_csv_jobs(instrument, obsdate)
    if not csv_jobs:
        raise FileNotFoundError(f"No obslog CSVs found for {instrument} {obsdate}")

    with _catalog_build_lock(db_path):
        conn = connect(db_path)
        try:
            conn.create_aggregate("coord_repr", 2, CoordRepr)
            conn.execute("PRAGMA cache_size=100000;")
            # Keep GROUP BY / sort spills on the DB's own (roomy) volume, not /tmp.
            _set_temp_store_dir(conn, db_path)
            _apply_schema(conn)

            old_objects = {
                row[0] for row in conn.execute(
                    "SELECT DISTINCT object FROM summaries WHERE instrument = ? AND obsdate = ?",
                    (instrument, obsdate),
                ).fetchall()
                if row[0] is not None
            }

            conn.execute("DELETE FROM frames WHERE instrument = ? AND obsdate = ?", (instrument, obsdate))
            conn.execute("DELETE FROM summaries WHERE instrument = ? AND obsdate = ?", (instrument, obsdate))

            count = _ingest_csv_jobs(conn, csv_jobs, progress=progress)
            summary_rows = _summary_rows(conn, instrument=instrument, obsdate=obsdate)

            summary_task = None
            if progress is not None:
                summary_task = progress.add_task(
                    "[cyan]Building summaries[/]", total=len(summary_rows), filename=f"{instrument} {obsdate}",
                )
            _insert_summary_rows(conn, summary_rows)
            if progress is not None:
                progress.update(summary_task, completed=len(summary_rows))

            new_objects = {
                row[0] for row in conn.execute(
                    "SELECT DISTINCT object FROM summaries WHERE instrument = ? AND obsdate = ?",
                    (instrument, obsdate),
                ).fetchall()
                if row[0] is not None
            }
            _replace_target_rows(conn, old_objects | new_objects)
            target_keys.refresh(conn)

            now = datetime.datetime.now().isoformat()
            conn.execute(
                "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('last_build_at', ?)",
                (now,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('last_ingest_at', ?)",
                (now,),
            )
            conn.commit()
        finally:
            conn.close()

    clear_all_caches()
    return count


def _safe_float(v: str) -> float | None:
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def _parse_request_id(v: str | None) -> int | None:
    """A header REQNUM as a positive int; None for blank, ``UNSPECIFIED`` or junk."""
    try:
        n = int((v or "").strip())
    except ValueError:
        return None
    return n if n > 0 else None


def get_instruments(
    db_path: str, *, denied: frozenset[str] = frozenset()
) -> list[dict]:
    """Instruments with at least one summary row outside a *denied* proposal,
    so an instrument whose data is all hidden reads as having none."""
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            f"SELECT DISTINCT instrument FROM summaries WHERE {visible} ORDER BY instrument",
            visible_params,
        )
        return [{"name": r[0]} for r in cur.fetchall()]


def get_instruments_summary(
    db_path: str, min_frames: int = 1000, *, denied: frozenset[str] = frozenset()
) -> list[dict]:
    """Return count of dates, frames, and targets for all instruments.

    Filters science targets to only count those with at least min_frames frames.
    Summaries under a *denied* proposal are left out before aggregating, as in
    :func:`get_dates`, so the totals match what the viewer can browse to.
    """
    with get_conn(db_path) as conn:
        return _instruments_summary(conn, min_frames, denied)


def _instruments_summary(
    conn: sqlite3.Connection, min_frames: int, denied: frozenset[str] = frozenset()
) -> list[dict]:
    visible, visible_params = sql_not_denied(denied)
    # Get total dates and frames per instrument
    base_stats = conn.execute(
        f"""SELECT instrument, COUNT(DISTINCT obsdate), SUM(nframes)
           FROM summaries
           WHERE {visible}
           GROUP BY instrument""",
        visible_params,
    ).fetchall()
    stats_map = {r[0]: (r[1] or 0, r[2] or 0) for r in base_stats}
    
    # Get science targets with at least min_frames frames
    target_stats = conn.execute(
        f"""SELECT instrument, COUNT(DISTINCT object)
            FROM (
                SELECT instrument, object, SUM(nframes) AS target_frames
                FROM summaries
                WHERE object IS NOT NULL
                  AND TRIM(object) <> ''
                  AND LOWER(TRIM(object)) NOT IN ({_TARGET_EXACT_CLAUSE})
                  AND LOWER(TRIM(object)) NOT LIKE '%flat%'
                  AND LOWER(TRIM(object)) NOT LIKE 'dark%'
                  AND LOWER(TRIM(object)) NOT LIKE 'bias%'
                  AND LOWER(TRIM(object)) NOT LIKE '%test%'
                  AND TRIM(object) NOT GLOB '*:*:*'
                  AND {visible}
                GROUP BY instrument, object
                HAVING target_frames >= ?
            )
            GROUP BY instrument""",
        (*visible_params, min_frames)
    ).fetchall()
    target_map = {r[0]: r[1] for r in target_stats}

    # Ensure all instruments from INSTRUMENTS or base_stats are returned
    names = sorted(list(set(INSTRUMENTS) | set(stats_map.keys())))
    return [
        {
            "name": name,
            "n_dates": stats_map.get(name, (0, 0))[0],
            "n_frames": stats_map.get(name, (0, 0))[1],
            "n_targets": target_map.get(name, 0)
        }
        for name in names
    ]


def get_dates(
    db_path: str, instrument: str, *, denied: frozenset[str] = frozenset()
) -> list[dict]:
    """Return one row per obsdate. Only YYMMDD-formatted dates are returned;
    legacy/test directories like ``200722_2`` or ``csv_old_220914`` are skipped.

    Summaries under a *denied* proposal (issue #144) are left out before
    aggregating, so a night with nothing visible drops out and a mixed night
    counts only its visible CCDs and frames.
    """
    # Read from the pre-aggregated `summaries` table rather than `frames`: it is
    # ~1000x smaller per instrument and SUM(nframes) reproduces COUNT(*) over
    # frames exactly, turning a multi-second scan into a sub-second query.
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            f"""SELECT obsdate, COUNT(DISTINCT ccd), SUM(nframes)
               FROM summaries
               WHERE instrument = ?
                 AND length(obsdate) = 6
                 AND obsdate GLOB '[0-9][0-9][0-9][0-9][0-9][0-9]'
                 AND {visible}
               GROUP BY obsdate ORDER BY obsdate DESC""",
            (instrument, *visible_params),
        )
        return [{"obsdate": r[0], "nccd": r[1], "nframes": r[2]} for r in cur.fetchall()]


def clear_stale_date(db_path: str, instrument: str, obsdate: str) -> None:
    """Remove all frames/summaries rows for a date with no obslog CSVs left.

    ``ingest_date`` refuses to run against zero CSVs (a real signal for its
    other callers, e.g. a typo'd CLI date), but ``normalize-obsdates`` can
    legitimately drain a directory to nothing when every frame in it belonged
    to a different night. Without this, the pre-move rows for that date would
    survive forever, pointing at files that no longer live there.
    """
    conn = connect(db_path)
    try:
        # _replace_target_rows -> _target_rows calls the coord_repr aggregate.
        conn.create_aggregate("coord_repr", 2, CoordRepr)
        old_objects = {
            row[0] for row in conn.execute(
                "SELECT DISTINCT object FROM summaries WHERE instrument = ? AND obsdate = ?",
                (instrument, obsdate),
            ).fetchall()
            if row[0] is not None
        }
        conn.execute("DELETE FROM frames WHERE instrument = ? AND obsdate = ?", (instrument, obsdate))
        conn.execute("DELETE FROM summaries WHERE instrument = ? AND obsdate = ?", (instrument, obsdate))
        if old_objects:
            _replace_target_rows(conn, old_objects)
        conn.commit()
    finally:
        conn.close()
    clear_all_caches()


class ScopedDenied(frozenset):
    """The denied set of a *scoped* viewer (issue #202).

    Its members are every proposal id currently in the database that the
    viewer may not see, plus ``''`` (frames without a PROPID), so code that
    tests membership keeps working. ``allowed`` is the viewer's allowlist, and
    SQL built from it is ``IN (allowed)`` instead of ``NOT IN (denied)``: a
    proposal first ingested after this set was computed is hidden by default
    rather than visible by default.

    ``rules`` are extra allow-grants (issue #228) that admit rows outside the
    proposal allowlist, e.g. one target of an otherwise hidden proposal. Each
    needs ``matches(instrument, obsdate, obj, proposal_id)`` and ``sql()``
    (the :class:`muscat_db.access_groups.Grant` interface).
    """

    allowed: frozenset[str]
    rules: tuple

    def __new__(cls, denied, allowed, rules=()):
        obj = super().__new__(cls, denied)
        obj.allowed = frozenset(allowed)
        obj.rules = tuple(rules)
        return obj


def _sql_scoped_allowed(denied: ScopedDenied, column: str) -> tuple[str, list]:
    """Allow-clause for a scoped viewer: allowlisted proposals OR any extra rule."""
    parts: list[str] = []
    params: list = []
    if denied.allowed:
        placeholders = ",".join("?" for _ in denied.allowed)
        parts.append(f"COALESCE({column}, '') COLLATE NOCASE IN ({placeholders})")
        params.extend(sorted(denied.allowed))
    if denied.rules:
        # Rules address summaries/frames columns; only the plain or aliased
        # proposal column can be mapped back to a table alias.
        if column == "proposal_id":
            alias = ""
        elif column.endswith(".proposal_id"):
            alias = column[: -len(".proposal_id")]
        else:
            raise ValueError(f"cannot apply target grants to column {column!r}")
        # One clause per grant shape, not per grant (issue #228): an OR term per
        # grant hits SQLite's expression-depth limit at ~1,000 grants.
        clause, rule_params = compile_grants(denied.rules, alias)
        if clause != "0":
            parts.append(clause)
            params.extend(rule_params)
    if not parts:
        return "0", []
    return ("(" + " OR ".join(parts) + ")" if len(parts) > 1 else parts[0]), params


def sql_not_denied(denied: frozenset[str], column: str = "proposal_id") -> tuple[str, list[str]]:
    """``(clause, params)`` keeping only rows outside *denied* (issue #144).

    *denied* is upper-cased (see ``access.denied_proposal_ids_for``) and the
    match is case-insensitive, because ``summaries``/``frames`` keep the header
    spelling. Returns ``("1", [])`` for an empty set so callers can always
    splice the clause in. A :class:`ScopedDenied` keeps only rows whose
    proposal is on the allowlist, so blank and unseen proposals are dropped
    (issue #202). *column* is a trusted identifier, never user input.
    """
    if not denied:
        return "1", []
    if isinstance(denied, ScopedDenied):
        return _sql_scoped_allowed(denied, column)
    placeholders = ",".join("?" for _ in denied)
    return (
        f"COALESCE({column}, '') COLLATE NOCASE NOT IN ({placeholders})",
        sorted(denied),
    )


def get_summaries(
    db_path: str, instrument: str, obsdate: str, *, denied: frozenset[str] = frozenset()
) -> list[dict]:
    """Summary rows for one night, without those under a *denied* proposal."""
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path, row_factory=sqlite3.Row) as conn:
        cur = conn.execute(
            f"""SELECT ccd, object, exptime, read_mode,
                      telescope, frame_start, frame_end, ut_start, ut_end, nframes,
                      proposal_id
               FROM summaries
               WHERE instrument = ? AND obsdate = ? AND {visible}
               ORDER BY ccd, object, telescope, ut_start""",
            (instrument, obsdate, *visible_params),
        )
        return [dict(r) for r in cur.fetchall()]


def objects_with_restricted_proposal(
    db_path: str, restricted: set[str] | frozenset[str]
) -> set[str]:
    """Target/object names with at least one ``summaries`` row the *restricted*
    set hides (issue #144).

    Returns the empty set without touching the database when nothing is
    restricted.
    """
    if not restricted:
        return set()
    # A scoped viewer's "restricted" objects are those with a summary outside
    # the allowlist, so reuse the visible clause negated.
    visible, params = sql_not_denied(restricted)  # type: ignore[arg-type]
    with get_conn(db_path) as conn:
        cur = conn.execute(
            f"SELECT DISTINCT object FROM summaries WHERE NOT COALESCE(({visible}), 0)", params
        )
        return {r[0] for r in cur.fetchall() if r[0]}


def get_objects(
    db_path: str, instrument: str, obsdate: str, *, denied: frozenset[str] = frozenset()
) -> list[str]:
    """Distinct real-target object names observed on one instrument/date.

    Reuses the same calibration/junk exclusions as the materialized targets
    table so the photometry picker only offers genuine science targets.
    Objects seen only under a *denied* proposal (issue #144) are left out.
    """
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """SELECT DISTINCT object FROM summaries
               WHERE instrument = ? AND obsdate = ? AND {visible}
                 AND object IS NOT NULL AND TRIM(object) <> ''
                 AND LOWER(TRIM(object)) NOT IN ({exact})
                 AND LOWER(TRIM(object)) NOT LIKE '%flat%'
                 AND LOWER(TRIM(object)) NOT LIKE 'dark%'
                 AND LOWER(TRIM(object)) NOT LIKE 'bias%'
                 AND LOWER(TRIM(object)) NOT LIKE '%test%'
                 AND TRIM(object) NOT GLOB '*:*:*'
               ORDER BY object COLLATE NOCASE""".format(
                exact=", ".join(f"'{s}'" for s in _TARGET_EXCLUDE_EXACT),
                visible=visible,
            ),
            (instrument, obsdate, *visible_params),
        )
        return [r[0] for r in cur.fetchall()]


_YYMMDD = re.compile(r"\d{6}")


def _is_obsdate(token: str) -> bool:
    """True only for canonical 6-digit YYMMDD obsdates.

    Excludes legacy/junk date tokens such as ``240129.org``, ``240722_1``,
    ``250512_bkup`` or free-text labels like ``Hyades`` that appear in the raw
    OBJECT-derived obsdate list. Matches the filter used by ``get_dates``.
    """
    return bool(_YYMMDD.fullmatch(token.strip()))


def get_targets(db_path: str) -> list[dict]:
    """Return the per-target summary materialized at build_db time."""
    with get_conn(db_path) as conn:
        return _targets_from_conn(conn)


def _targets_from_conn(conn: sqlite3.Connection) -> list[dict]:
    cur = conn.execute(
        """SELECT t.object, t.n_dates, t.n_frames, t.instruments, t.dates, t.filters,
                  t.total_exptime, t.ra, t.declination, t.airmass_min, t.airmass_max,
                  t.is_identified, COALESCE(n.note, ''), COALESCE(t.inst_dates, ''),
                  COALESCE(t.phot_status, 'none'), COALESCE(t.fit_status, 'none')
           FROM targets t
           LEFT JOIN target_notes n ON n.object = t.object AND n.obsdate = '' AND n.instrument = ''
           ORDER BY t.object COLLATE NOCASE"""
    )
    return [
        _target_dict(
            obj=r[0], n_frames=r[2], instruments=r[3], dates=r[4], filters=r[5],
            total_exptime=r[6], ra=r[7], declination=r[8], airmass_min=r[9],
            airmass_max=r[10], is_identified=r[11], note=r[12], inst_dates=r[13],
            phot=r[14], fit=r[15],
        )
        for r in cur.fetchall()
    ]


def _target_dict(
    *, obj, n_frames, instruments, dates, filters, total_exptime, ra, declination,
    airmass_min, airmass_max, is_identified, note, inst_dates, phot, fit,
) -> dict:
    """One ``get_targets`` row from rollup columns (comma-joined strings as
    stored in ``targets``)."""
    date_list = sorted(d for d in set((dates or "").split(",")) if _is_obsdate(d)) if dates else []
    filter_list = sorted(f for f in set((filters or "").split(",")) if f) if filters else []
    total_s = total_exptime or 0.0
    return {
        "object": obj,
        "n_dates": len(date_list),
        "n_frames": n_frames,
        "instruments": sorted(set((instruments or "").split(","))) if instruments else [],
        "dates": date_list,
        "filters": filter_list,
        "total_exptime_hr": round(total_s / 3600.0, 2),
        "ra": ra or "",
        "declination": declination or "",
        "airmass_min": airmass_min,
        "airmass_max": airmass_max,
        "is_identified": bool(is_identified),
        "note": note or "",
        "date_to_inst": {
            d: i for d, i in _parse_inst_dates(inst_dates or "").items() if _is_obsdate(d)
        },
        "filter_chips": _normalize_filters(filter_list),
        "phot": phot,
        "fit": fit,
    }


def visible_targets(
    db_path: str, base_rows: list[dict], denied: frozenset[str]
) -> list[dict]:
    """Re-derive ``get_targets``-shaped rows for a viewer denied the
    (upper-cased) proposals in *denied* (issue #144).

    Only objects with at least one summary under a denied proposal are
    touched: each is re-aggregated from its visible summaries alone, or
    dropped when none are visible. Every other row of *base_rows* passes
    through unchanged, and an empty *denied* returns *base_rows* as-is, so
    unrestricted viewers keep the precomputed fast path. Fields outside the
    rollup (``note``) are carried over from the base row.
    """
    if not denied:
        return base_rows
    affected = objects_with_restricted_proposal(db_path, denied)
    if not affected:
        return base_rows
    to_recompute = affected & {r["object"] for r in base_rows}
    recomputed: dict[str, tuple] = {}
    if to_recompute:
        with get_conn(db_path) as conn:
            conn.create_aggregate("coord_repr", 2, CoordRepr)
            recomputed = {
                r[0]: r
                for r in _target_rows(conn, objects=to_recompute, exclude_proposals=denied)
            }
    result = []
    for row in base_rows:
        obj = row["object"]
        if obj not in affected:
            result.append(row)
            continue
        r = recomputed.get(obj)
        if r is None:
            continue
        # _target_rows order: object, n_dates, n_frames, instruments, dates,
        # inst_dates, filters, total_exptime, ra, declination, airmass_min,
        # airmass_max, is_identified, phot_status, fit_status.
        fresh = _target_dict(
            obj=obj, n_frames=r[2], instruments=r[3], dates=r[4], filters=r[6],
            total_exptime=r[7], ra=r[8], declination=r[9], airmass_min=r[10],
            airmass_max=r[11], is_identified=r[12], note=row["note"],
            inst_dates=r[5], phot=r[13], fit=r[14],
        )
        # Keep any caller-applied fields the rollup does not produce.
        result.append({**row, **fresh})
    return result


def visible_target_rollup(
    db_path: str, obj: str, denied: frozenset[str]
) -> dict | None:
    """``n_dates``, ``n_frames``, ``ra`` and ``declination`` of *obj* as seen
    by a viewer denied the (upper-cased) proposals in *denied* (issue #144).

    Reads the precomputed ``targets`` row unless *obj* has a summary under a
    denied proposal; that row spans every proposal, so the rollup is then
    re-aggregated from the visible summaries alone. ``None`` when nothing of
    *obj* is visible.
    """
    if denied and obj in objects_with_restricted_proposal(db_path, denied):
        with get_conn(db_path) as conn:
            conn.create_aggregate("coord_repr", 2, CoordRepr)
            rows = _target_rows(conn, objects={obj}, exclude_proposals=denied)
        if not rows:
            return None
        # _target_rows order: see visible_targets.
        r = rows[0]
        return {"n_dates": r[1], "n_frames": r[2], "ra": r[8], "declination": r[9]}
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT n_dates, n_frames, ra, declination FROM targets WHERE object = ?",
            (obj,),
        ).fetchone()
    if row is None:
        return None
    return {"n_dates": row[0], "n_frames": row[1], "ra": row[2], "declination": row[3]}


_FILTER_COLOR_ALIAS = {
    "g":  "g",  "gp": "g",
    "r":  "r",  "rp": "r",  "R": "r",
    "i":  "i",  "ip": "i",  "I": "i",
    "z":  "z",  "zp": "z",  "zs": "z",  "z_s": "z",
}


def _normalize_filters(filters: list[str]) -> list[dict]:
    """Map raw filter names to display chips with band-color + narrow flag.

    g/gp -> 'g' (blue), r/rp/R -> 'r' (green), i/ip/I -> 'i' (yellow),
    z/zs/z_s/zp -> 'z' (red). Any *_narrow suffix renders as a darker chip
    of the same color and keeps the suffix in the label. 'Na_D' (sodium
    doublet) is also flagged narrow, matching the narrowband detection used
    elsewhere (see is_narrowband in web.py), even though it has no _narrow
    suffix. Anything else falls through to the neutral 'other' colour with
    the original label. Deduplicates so a target with both 'g' and 'gp'
    shows a single 'g' chip.
    """
    chips: list[dict] = []
    seen: set[tuple[str, str, bool]] = set()
    for f in filters or []:
        if not f:
            continue
        has_narrow_suffix = f.endswith("_narrow")
        base = f[:-7] if has_narrow_suffix else f
        narrow = has_narrow_suffix or base.lower() == "na_d"
        color = _FILTER_COLOR_ALIAS.get(base) or _FILTER_COLOR_ALIAS.get(base.lower(), "other")
        label = (color if color != "other" else base) + ("_narrow" if has_narrow_suffix else "")
        key = (label, color, narrow)
        if key in seen:
            continue
        seen.add(key)
        chips.append({"label": label, "color": color, "narrow": narrow})
    return chips


def _parse_inst_dates(s: str) -> dict[str, str]:
    """Parse 'inst1:date1,inst2:date2,...' into {date: inst}.

    When the same date appears for multiple instruments, the lexicographically
    first instrument wins (deterministic, matches sorted iteration order).
    """
    out: dict[str, str] = {}
    if not s:
        return out
    for pair in s.split(","):
        if ":" not in pair:
            continue
        inst, date = pair.split(":", 1)
        if date not in out or inst < out[date]:
            out[date] = inst
    return out


def set_note(db_path: str, obj: str, note: str,
             obsdate: str = "", instrument: str = "") -> None:
    """Upsert a per-target or per-dataset note. Empty `note` deletes the row."""
    note = (note or "").strip()
    obsdate = (obsdate or "").strip()
    instrument = (instrument or "").strip()
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        if not note:
            conn.execute(
                "DELETE FROM target_notes WHERE object = ? AND obsdate = ? AND instrument = ?",
                (obj, obsdate, instrument),
            )
        else:
            conn.execute(
                """INSERT INTO target_notes(object, obsdate, instrument, note, updated_at)
                   VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(object, obsdate, instrument) DO UPDATE
                     SET note = excluded.note, updated_at = CURRENT_TIMESTAMP""",
                (obj, obsdate, instrument, note),
            )
        conn.commit()
    clear_all_caches()


def delete_note(db_path: str, obj: str,
                obsdate: str = "", instrument: str = "") -> None:
    obsdate = (obsdate or "").strip()
    instrument = (instrument or "").strip()
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        conn.execute(
            "DELETE FROM target_notes WHERE object = ? AND obsdate = ? AND instrument = ?",
            (obj, obsdate, instrument),
        )
        conn.commit()
    clear_all_caches()


def set_identified(db_path: str, obj: str, is_identified: int) -> None:
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        conn.execute(
            """INSERT INTO target_overrides(object, is_identified, updated_at)
               VALUES (?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(object) DO UPDATE
                 SET is_identified = excluded.is_identified, updated_at = CURRENT_TIMESTAMP""",
            (obj, is_identified),
        )
        conn.commit()
    clear_all_caches()


def get_identified_overrides(db_path: str) -> dict[str, bool]:
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        cur = conn.execute("SELECT object, is_identified FROM target_overrides")
        return {row[0]: bool(row[1]) for row in cur.fetchall()}


def set_norm_name_override(db_path: str, obj: str, norm_name: str) -> None:
    """Set a user override for the normalized target name. Empty/None clears."""
    norm_name = (norm_name or "").strip() or None
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        if norm_name is None:
            conn.execute(
                """UPDATE target_overrides SET norm_name = NULL, updated_at = CURRENT_TIMESTAMP
                   WHERE object = ?""",
                (obj,),
            )
        else:
            conn.execute(
                """INSERT INTO target_overrides(object, is_identified, norm_name, updated_at)
                   VALUES (?, 1, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(object) DO UPDATE
                     SET norm_name = excluded.norm_name, updated_at = CURRENT_TIMESTAMP""",
                (obj, norm_name),
            )
        conn.commit()
    clear_all_caches()


def get_norm_name_overrides(db_path: str) -> dict[str, str]:
    """{raw object -> norm_name override}, keyed on the raw ``targets.object``
    spelling the override was set on (e.g. from the targets page).

    Also aliased under the whitespace-stripped form of that same object, since
    transit-fit/photometry job directories strip spaces from the raw object
    string for their filesystem-safe target segment (see
    ``jobs.target_dir_name``) -- so ``job["target"]`` never carries the spaces
    the override was keyed on. Without this alias, ``_normalize_target_name``
    silently misses the override for any job whose target has internal spaces
    (e.g. "TIC 110795273.01 (TOI 7504.01)" -> job target
    "TIC110795273.01(TOI7504.01)"), and the ephemeris/TTV pages then show no
    fit results for that target.
    """
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        cur = conn.execute(
            "SELECT object, norm_name FROM target_overrides WHERE norm_name IS NOT NULL"
        )
        rows = cur.fetchall()
    overrides: dict[str, str] = {}
    for obj, norm in rows:
        overrides[obj] = norm
        overrides.setdefault(obj.replace(" ", ""), norm)
    return overrides


def create_tag(db_path: str, tag: str, description: str = "") -> bool:
    """Create a new project. Returns False if `tag` already exists
    (case-insensitively, per tag_descriptions.tag's COLLATE NOCASE)."""
    tag = (tag or "").strip()
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        try:
            conn.execute(
                "INSERT INTO tag_descriptions(tag, description, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP)",
                (tag, (description or "").strip()),
            )
        except sqlite3.IntegrityError:
            return False
        conn.commit()
    clear_all_caches()
    return True


def delete_tag(db_path: str, tag: str) -> None:
    """Delete a project entirely: its description row and every target_tags
    row referencing it. There is no FK between the two tables, so the cascade
    is done explicitly, in one connection/transaction. Idempotent on a tag
    that doesn't exist."""
    tag = (tag or "").strip()
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        conn.execute("DELETE FROM tag_descriptions WHERE tag = ?", (tag,))
        conn.execute("DELETE FROM target_tags WHERE tag = ?", (tag,))
        conn.execute("DELETE FROM planned_project_targets WHERE tag = ?", (tag,))
        conn.commit()
    clear_all_caches()


def rename_tag(db_path: str, tag: str, new_tag: str) -> str | None:
    """Rename a project, moving its description row and every target_tags
    row over to the new name (both cascades done explicitly, same as
    delete_tag, since there is no FK between the two tables).

    Returns None if `tag` doesn't exist, "conflict" if `new_tag` already
    names a different existing project, else the (stripped) new name.
    """
    tag = (tag or "").strip()
    new_tag = (new_tag or "").strip()
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        if not conn.execute("SELECT 1 FROM tag_descriptions WHERE tag = ?", (tag,)).fetchone():
            return None
        if new_tag.casefold() != tag.casefold() and conn.execute(
            "SELECT 1 FROM tag_descriptions WHERE tag = ?", (new_tag,)
        ).fetchone():
            return "conflict"
        conn.execute("UPDATE tag_descriptions SET tag = ? WHERE tag = ?", (new_tag, tag))
        conn.execute("UPDATE target_tags SET tag = ? WHERE tag = ?", (new_tag, tag))
        conn.execute("UPDATE planned_project_targets SET tag = ? WHERE tag = ?", (new_tag, tag))
        conn.commit()
    clear_all_caches()
    return new_tag


def get_tag_description(db_path: str, tag: str) -> str | None:
    """None if the tag does not exist at all; '' if it exists with a blank
    description. Callers use the None/'' distinction to 404/empty-state vs.
    render an existing project with nothing written yet."""
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        row = conn.execute(
            "SELECT description FROM tag_descriptions WHERE tag = ?", ((tag or "").strip(),)
        ).fetchone()
    return None if row is None else (row[0] or "")


def set_tag_description(db_path: str, tag: str, description: str) -> bool:
    """Returns False if the tag doesn't exist (caller should treat as 404)."""
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        cur = conn.execute(
            "UPDATE tag_descriptions SET description = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE tag = ?",
            ((description or "").strip(), (tag or "").strip()),
        )
        conn.commit()
        updated = cur.rowcount > 0
    clear_all_caches()
    return updated


def list_project_tags(db_path: str) -> list[dict]:
    """One row per known project: {"tag", "description", "target_count"}.
    A tag "exists" if it has a tag_descriptions row (even with zero targets,
    e.g. freshly created) OR appears in target_tags. Two simple queries +
    Python-side fan-out/union, mirroring the _reactions_by_message batching
    template rather than an outer join (avoids depending on SQLite's
    FULL OUTER JOIN, which needs 3.39+)."""
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        desc_rows = conn.execute("SELECT tag, description FROM tag_descriptions").fetchall()
        count_rows = conn.execute(
            "SELECT tag, COUNT(DISTINCT norm_name) FROM project_members GROUP BY tag"
        ).fetchall()
    descriptions = {r[0]: r[1] or "" for r in desc_rows}
    counts = {r[0]: r[1] for r in count_rows}
    all_tags = sorted(set(descriptions) | set(counts), key=str.casefold)
    return [
        {"tag": t, "description": descriptions.get(t, ""), "target_count": counts.get(t, 0)}
        for t in all_tags
    ]


def add_target_tag(db_path: str, norm_name: str, tag: str, *, planned: bool = False) -> bool:
    """Attach `tag` to `norm_name`. Returns False if `tag` is not an existing
    project (projects must be created via create_tag first); True on success,
    idempotently (re-tagging an already-tagged target is not an error)."""
    norm_name = (norm_name or "").strip()
    tag = (tag or "").strip()
    if not norm_name or not tag:
        return False
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        if not conn.execute("SELECT 1 FROM tag_descriptions WHERE tag = ?", (tag,)).fetchone():
            return False
        table = "planned_project_targets" if planned else "target_tags"
        conn.execute(
            f"INSERT OR IGNORE INTO {table}(norm_name, tag) VALUES (?, ?)",
            (norm_name, tag),
        )
        conn.commit()
    clear_all_caches()
    return True


def remove_target_tag(db_path: str, norm_name: str, tag: str, *, planned_only: bool = False) -> None:
    """Detach `tag` from `norm_name`. Idempotent if it wasn't attached."""
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        params = ((norm_name or "").strip(), (tag or "").strip())
        conn.execute("DELETE FROM planned_project_targets WHERE norm_name = ? AND tag = ?", params)
        if not planned_only:
            conn.execute("DELETE FROM target_tags WHERE norm_name = ? AND tag = ?", params)
        conn.commit()
    clear_all_caches()


def project_memberships(db_path: str) -> list[tuple[str, str, int]]:
    """Project key (SQLite NOCASE), target name and planning flag for each membership."""
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        return conn.execute(
            "SELECT lower(tag), norm_name, 0 FROM target_tags UNION ALL "
            "SELECT lower(tag), norm_name, 1 FROM planned_project_targets"
        ).fetchall()


def get_targets_for_tag(db_path: str, tag: str, *, planned_only: bool = False) -> list[str]:
    """Sorted list of norm_names currently attached to `tag`."""
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        table = "planned_project_targets" if planned_only else "project_members"
        cur = conn.execute(
            f"SELECT norm_name FROM {table} WHERE tag = ? ORDER BY norm_name",
            ((tag or "").strip(),),
        )
        return [r[0] for r in cur.fetchall()]


def get_tags_for_targets(db_path: str, norm_names: list[str], *, planned_only: bool = False) -> dict[str, list[str]]:
    """Batched {norm_name: [tag, ...]} for every norm_name that has >=1 tag.
    Mirrors _reactions_by_message's one-query/fan-out-in-Python template so a
    caller iterating many targets (e.g. the homepage) issues one query, not
    one per row."""
    names = [n for n in dict.fromkeys(norm_names) if n]
    if not names:
        return {}
    placeholders = ",".join("?" for _ in names)
    with get_conn(db_path) as conn:
        _apply_schema(conn)
        table = "planned_project_targets" if planned_only else "project_members"
        cur = conn.execute(
            f"SELECT norm_name, tag FROM {table} WHERE norm_name IN ({placeholders}) "
            "ORDER BY tag COLLATE NOCASE",
            names,
        )
        out: dict[str, list[str]] = {}
        for norm_name, tag in cur.fetchall():
            out.setdefault(norm_name, []).append(tag)
    return out


def get_frames(
    db_path: str, instrument: str, obsdate: str, ccd: int,
    *, denied: frozenset[str] = frozenset(),
) -> list[dict]:
    """Frames on one night/CCD, without those under a *denied* proposal."""
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            f"""SELECT * FROM frames
               WHERE instrument = ? AND obsdate = ? AND ccd = ? AND {visible}
               ORDER BY jd_start, filename""",
            (instrument, obsdate, ccd, *visible_params),
        )
        columns = [d[0] for d in cur.description]
        return [dict(zip(columns, r)) for r in cur.fetchall()]


def get_target_frames(
    db_path: str, instrument: str, obsdate: str, object_name: str,
    *, denied: frozenset[str] = frozenset(),
) -> dict[int, list[dict]]:
    """One target's frames on a night grouped by CCD (ordered by start time),
    without those under a *denied* proposal."""
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            f"""SELECT * FROM frames
               WHERE instrument = ? AND obsdate = ? AND object = ? AND {visible}
               ORDER BY ccd, jd_start, filename""",
            (instrument, obsdate, object_name, *visible_params),
        )
        columns = [d[0] for d in cur.description]
        by_ccd: dict[int, list[dict]] = {}
        for row in cur.fetchall():
            frame = dict(zip(columns, row))
            by_ccd.setdefault(frame["ccd"], []).append(frame)
        return by_ccd


def get_lco_request_ids(
    db_path: str, instrument: str, obsdate: str, object_name: str,
    *, denied: frozenset[str] = frozenset(),
) -> list[int]:
    """Distinct LCO request IDs of one target's frames on a night, in the
    order their first frame was taken, without those under a *denied* proposal."""
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            f"""SELECT request_id FROM frames
               WHERE instrument = ? AND obsdate = ? AND object = ?
                 AND request_id IS NOT NULL AND {visible}
               GROUP BY request_id
               ORDER BY MIN(jd_start), request_id""",
            (instrument, obsdate, object_name, *visible_params),
        )
        return [r[0] for r in cur.fetchall()]


def get_observed_pointing(
    db_path: str, instrument: str, obsdate: str, object_name: str,
    *, denied: frozenset[str] = frozenset(),
) -> dict | None:
    """Actual telescope pointing (RA/Dec/PA) for one previously observed night.

    Built from the ``frames`` obslog rather than the catalog-matched target
    coordinate, so it reflects wherever the telescope was actually pointed
    that night -- for overlaying on the FOV planner's sky view alongside a
    freshly proposed pointing.

    Multi-CCD instruments point every CCD at the same field via dichroics, so
    only the lowest-numbered CCD present that night is used (any one is
    representative). RA/Dec are the median-by-declination pair from
    :func:`muscat_db.coord.pick_representative`, robust to the occasional
    corrupt header value; PA is the median of that CCD's non-null ``pa``
    values, or ``None`` when the instrument doesn't record it (currently
    muscat3, muscat4, sinistro, sbig, qhy600 all leave it null).

    Returns ``None`` if no frame matches, or if no frame on the chosen CCD has
    a well-formed RA/Dec pair. Frames under a *denied* proposal (issue #144)
    do not match.
    """
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            f"""SELECT ccd, ra, declination, pa, read_mode
               FROM frames
               WHERE instrument = ? AND obsdate = ? AND object = ? AND {visible}
               ORDER BY ccd""",
            (instrument, obsdate, object_name, *visible_params),
        )
        rows = cur.fetchall()
    if not rows:
        return None

    lowest_ccd = rows[0][0]
    pairs: list[tuple[str | None, str | None]] = []
    pa_values: list[float] = []
    read_modes: list[str] = []
    for ccd, ra, dec, pa, read_mode in rows:
        if ccd != lowest_ccd:
            continue
        pairs.append((ra, dec))
        if pa is not None:
            pa_values.append(pa)
        if read_mode:
            read_modes.append(read_mode)

    deg = sexagesimal_to_deg(*pick_representative(pairs))
    if deg is None:
        return None

    pa_values.sort()
    pa_deg = pa_values[len(pa_values) // 2] if pa_values else None
    read_mode = Counter(read_modes).most_common(1)[0][0] if read_modes else None

    return {
        "instrument": instrument,
        "obsdate": obsdate,
        "object": object_name,
        "ccd": lowest_ccd,
        "ra_deg": deg[0],
        "dec_deg": deg[1],
        "pa_deg": pa_deg,
        "read_mode": read_mode,
        "n_frames": len(pairs),
    }


def get_frame_objects(db_path: str, *, denied: frozenset[str] = frozenset()) -> list[str]:
    """Distinct non-empty OBJECT values present in the frames obslog, counting
    only frames outside the *denied* proposals."""
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "SELECT DISTINCT object FROM frames "
            f"WHERE object IS NOT NULL AND TRIM(object) != '' AND {visible}",
            visible_params,
        )
        return [r[0] for r in cur.fetchall()]


def get_exposure_log_for_objects(
    db_path: str, objects: list[str], *, denied: frozenset[str] = frozenset()
) -> list[dict]:
    """Distinct past exposure configurations for the given OBJECT values.

    Groups the frames obslog by (instrument, filter, read_mode, focus, exptime)
    so each row is one recurring setup with its frame count and the obsdate
    range it was used, newest first. Feeds the schedule page's "Show ObsLog"
    lookup so a recurring observation can reuse a prior exposure time.
    Frames under a *denied* proposal (issue #144) are not counted.
    """
    objects = [o for o in objects if o]
    if not objects:
        return []
    placeholders = ",".join("?" for _ in objects)
    visible, visible_params = sql_not_denied(denied)
    with get_conn(db_path, row_factory=sqlite3.Row) as conn:
        cur = conn.execute(
            f"""SELECT instrument,
                       COALESCE(filter, '')    AS filter,
                       COALESCE(read_mode, '') AS read_mode,
                       ROUND(focus * 2) / 2    AS focus,
                       ROUND(exptime)          AS exptime,
                       COUNT(*)                AS nframes,
                       MAX(obsdate)            AS last_date,
                       MIN(obsdate)            AS first_date
                  FROM frames
                 WHERE object IN ({placeholders}) AND exptime IS NOT NULL AND {visible}
              GROUP BY instrument, COALESCE(filter, ''), COALESCE(read_mode, ''),
                       ROUND(focus * 2) / 2, ROUND(exptime)
              ORDER BY last_date DESC, instrument, filter""",
            [*objects, *visible_params],
        )
        return [dict(r) for r in cur.fetchall()]


def db_path() -> str:
    import pathlib
    return str(pathlib.Path(os.environ.get("MUSCAT_DB_PATH", "muscat.db")).resolve())


# Connection policy for the live database (issue #182, finding 5). Every
# connection to it is opened by connect() below, so the rules live in one place:
#
# * busy timeout -- sqlite3's ``timeout`` argument *is* sqlite3_busy_timeout, so
#   writers wait that long for the lock before "database is locked". 30 s by
#   default; callers on a request path may pass less.
# * journal_mode=WAL -- readers never block the writer or each other. The mode
#   is persistent in the file; asserting it per connection is a no-op once set
#   and makes a freshly created file WAL from its first connection.
# * synchronous=NORMAL -- in WAL mode a crash or power loss can at worst roll
#   back the most recent commits; it cannot corrupt the file. That guarantee
#   needs WAL (NORMAL under a rollback journal *can* corrupt), which is why
#   the two are set together here. The one deliberate exception is
#   build_db's throwaway .tmp image, built with synchronous=OFF because a
#   crash discards it anyway.
# * foreign_keys=ON (#184). The only declared key is lco_observation_frames ->
#   lco_observation_requests ON DELETE CASCADE. Production had no orphans when
#   this was enabled, nothing deletes or INSERT OR REPLACEs a request (the
#   monitor upserts with ON CONFLICT DO UPDATE), and build_db leaves these
#   application tables in place. Keep it that way:
#   with enforcement on, INSERT OR REPLACE on a parent row deletes its
#   children. It is a per-connection setting, so build_db's .tmp connection
#   sets it too.
_SYNCHRONOUS = "NORMAL"


# Catalog access guard (#298). A worker on a shared (Postgres) control plane
# runs on another host and would reach muscat.db over NFS, where SQLite's
# POSIX byte-range locks and WAL shared memory are unsupported: a client that
# loses its NFS state while holding one of those locks blocks every writer on
# ut2 until the server drops that client. worker.run() forbids the catalog for
# its lifetime, so any code path that would open it from a worker fails loudly
# instead of silently taking NFS locks. None means access is allowed. The flag
# is process-wide on purpose: only a standalone worker process sets it, and the
# web process, whose threads all need the catalog, never does.
_CATALOG_FORBIDDEN: str | None = None


class CatalogUnavailableError(RuntimeError):
    """Raised when a process that must not touch the catalog tries to open it."""


def forbid_catalog(reason: str) -> None:
    """Make every later :func:`connect` in this process raise, citing *reason*."""
    global _CATALOG_FORBIDDEN
    _CATALOG_FORBIDDEN = reason


def allow_catalog() -> None:
    """Lift :func:`forbid_catalog`."""
    global _CATALOG_FORBIDDEN
    _CATALOG_FORBIDDEN = None


def catalog_allowed() -> bool:
    """Whether this process may open the catalog (see :func:`forbid_catalog`)."""
    return _CATALOG_FORBIDDEN is None


def connect(
    path: str | None = None, *, timeout: float = 30.0, readonly: bool = False
) -> sqlite3.Connection:
    """Open a connection to the live database with the policy above applied.

    Prefer :func:`get_conn`, which also guarantees the connection is closed;
    this is for the few callers that manage the connection's lifetime
    themselves.

    *readonly* opens the file with ``mode=ro`` and sets no pragmas, so the
    connection can neither write nor switch the journal mode. Raises
    :class:`CatalogUnavailableError` when this process has forbidden the
    catalog.
    """
    if _CATALOG_FORBIDDEN is not None:
        raise CatalogUnavailableError(f"the SQLite catalog is not available here: {_CATALOG_FORBIDDEN}")
    if path is None:
        path = db_path()
    if readonly:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout)
    conn = sqlite3.connect(path, timeout=timeout)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(f"PRAGMA synchronous={_SYNCHRONOUS};")
        conn.execute("PRAGMA foreign_keys=ON;")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def get_conn(
    path: str | None = None,
    *,
    timeout: float = 30.0,
    row_factory=None,
    readonly: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Single entry point for SQLite connections.

    Guarantees the connection is closed even if the body raises — the previous
    open-coded ``connect(...) ... close()`` helpers leaked the handle on any
    exception between the two — and applies the connection policy of
    :func:`connect` (busy timeout, WAL, synchronous). Schema-ensure and
    migration calls stay at the call site because they vary per table.
    *readonly* is passed to :func:`connect`.
    """
    conn = connect(path, timeout=timeout, readonly=readonly)
    try:
        if row_factory is not None:
            conn.row_factory = row_factory
        yield conn
    finally:
        conn.close()


class UserSettingsError(RuntimeError):
    """Raised when per-user settings cannot be read or written safely."""


def _settings_fernet() -> Fernet:
    secret = os.environ.get("MUSCAT_DB_SECRET", "").strip()
    if not secret:
        raise UserSettingsError("MUSCAT_DB_SECRET is required to encrypt per-user tokens")
    key = base64.urlsafe_b64encode(
        hashlib.sha256(("muscat-db-user-settings:" + secret).encode("utf-8")).digest()
    )
    return Fernet(key)


def _encrypt_token(token: str) -> str:
    return _settings_fernet().encrypt(token.encode("utf-8")).decode("ascii")


def _decrypt_token(ciphertext: str) -> str:
    try:
        return _settings_fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise UserSettingsError("stored token cannot be decrypted with MUSCAT_DB_SECRET") from exc


def _ensure_users_schema(conn: sqlite3.Connection) -> None:
    _apply_schema(conn)


def _clean_username(username: str | None) -> str:
    username = (username or "").strip()
    if not username:
        raise UserSettingsError("username is required")
    return username


def ensure_user(username: str | None, *, display_name: str | None = None) -> None:
    username = _clean_username(username)
    display_name = (display_name or username).strip() or username
    with get_conn() as conn:
        # Existing accounts only need a read, even while another writer is active.
        has_users = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if has_users and conn.execute(
            "SELECT 1 FROM users WHERE username = ?", (username,)
        ).fetchone():
            return
        _ensure_users_schema(conn)
        conn.execute(
            "INSERT OR IGNORE INTO users (username, display_name) VALUES (?, ?)",
            (username, display_name),
        )
        conn.commit()


def get_user_settings(username: str | None) -> dict:
    username = _clean_username(username)
    with get_conn(row_factory=sqlite3.Row) as conn:
        _ensure_users_schema(conn)
        row = conn.execute("SELECT settings FROM users WHERE username = ?", (username,)).fetchone()
    if row is None:
        return {}
    try:
        settings = json.loads(row["settings"] or "{}")
    except (TypeError, json.JSONDecodeError):
        settings = {}
    return settings if isinstance(settings, dict) else {}


def update_user_settings(username: str | None, updates: dict, *, remove: list[str] | None = None) -> dict:
    username = _clean_username(username)
    ensure_user(username)
    settings = get_user_settings(username)
    for key in remove or []:
        settings.pop(key, None)
    settings.update(updates)
    payload = json.dumps(settings, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    with get_conn() as conn:
        _ensure_users_schema(conn)
        conn.execute(
            "UPDATE users SET settings = ? WHERE username = ?",
            (payload, username),
        )
        conn.commit()
    return settings


def set_user_lco_token(username: str | None, token: str | None) -> None:
    token = (token or "").strip()
    if not token:
        update_user_settings(username, {}, remove=["lco_token_enc"])
        return
    update_user_settings(username, {"lco_token_enc": _encrypt_token(token)})


def get_user_lco_token(username: str | None) -> str | None:
    if not (username or "").strip():
        return None
    settings = get_user_settings(username)
    ciphertext = settings.get("lco_token_enc")
    if not ciphertext:
        return None
    return _decrypt_token(str(ciphertext))


def user_lco_token_configured(username: str | None) -> bool:
    try:
        return get_user_lco_token(username) is not None
    except UserSettingsError:
        return False


def set_user_ads_token(username: str | None, token: str | None) -> None:
    token = (token or "").strip()
    if not token:
        update_user_settings(username, {}, remove=["ads_token_enc"])
        return
    update_user_settings(username, {"ads_token_enc": _encrypt_token(token)})


def get_user_ads_token(username: str | None) -> str | None:
    if not (username or "").strip():
        return None
    settings = get_user_settings(username)
    ciphertext = settings.get("ads_token_enc")
    if not ciphertext:
        return None
    return _decrypt_token(str(ciphertext))


def user_ads_token_configured(username: str | None) -> bool:
    try:
        return get_user_ads_token(username) is not None
    except UserSettingsError:
        return False


_EPHEM_SHEET_KEYS = (
    "ephem_sheet_url_enc",
    "ephem_sheet_ephem_tab",
    "ephem_sheet_tc_tab",
    "ephem_sheet_ephem_cols",
    "ephem_sheet_tc_cols",
)


def _clean_col_map(cols: dict | None) -> dict:
    """Normalize a {field: header} column mapping to non-empty string pairs."""
    if not isinstance(cols, dict):
        return {}
    cleaned: dict[str, str] = {}
    for key, value in cols.items():
        key_s = str(key).strip()
        value_s = str(value or "").strip()
        if key_s and value_s:
            cleaned[key_s] = value_s
    return cleaned


def set_user_ephem_sheet(
    username: str | None,
    url: str | None,
    ephem_tab: str | None = None,
    tc_tab: str | None = None,
    ephem_cols: dict | None = None,
    tc_cols: dict | None = None,
) -> None:
    """Store a per-user ephemeris Google Sheet (URL encrypted, tabs/columns plain).

    A blank ``url`` clears the sheet configuration entirely. Blank tab names and
    empty column maps are removed so the resolver falls back to its own defaults
    (alias auto-detection for columns).
    """
    url = (url or "").strip()
    if not url:
        update_user_settings(username, {}, remove=list(_EPHEM_SHEET_KEYS))
        return
    updates: dict = {"ephem_sheet_url_enc": _encrypt_token(url)}
    removes: list[str] = []
    for key, tab in (
        ("ephem_sheet_ephem_tab", ephem_tab),
        ("ephem_sheet_tc_tab", tc_tab),
    ):
        tab = (tab or "").strip()
        if tab:
            updates[key] = tab
        else:
            removes.append(key)
    for key, cols in (
        ("ephem_sheet_ephem_cols", ephem_cols),
        ("ephem_sheet_tc_cols", tc_cols),
    ):
        cleaned = _clean_col_map(cols)
        if cleaned:
            updates[key] = cleaned
        else:
            removes.append(key)
    update_user_settings(username, updates, remove=removes or None)


def get_user_ephem_sheet(username: str | None) -> dict | None:
    """Return the sheet config or None when not configured.

    Keys: ``url``, ``ephem_tab``, ``tc_tab`` (tab names as stored, possibly
    empty; callers apply defaults) and ``ephem_cols``/``tc_cols`` column maps
    (possibly empty dicts). Raises :class:`UserSettingsError` if the URL cannot
    be decrypted.
    """
    if not (username or "").strip():
        return None
    settings = get_user_settings(username)
    ciphertext = settings.get("ephem_sheet_url_enc")
    if not ciphertext:
        return None
    ephem_cols = settings.get("ephem_sheet_ephem_cols")
    tc_cols = settings.get("ephem_sheet_tc_cols")
    return {
        "url": _decrypt_token(str(ciphertext)),
        "ephem_tab": str(settings.get("ephem_sheet_ephem_tab") or "").strip(),
        "tc_tab": str(settings.get("ephem_sheet_tc_tab") or "").strip(),
        "ephem_cols": ephem_cols if isinstance(ephem_cols, dict) else {},
        "tc_cols": tc_cols if isinstance(tc_cols, dict) else {},
    }


def user_ephem_sheet_configured(username: str | None) -> bool:
    try:
        return get_user_ephem_sheet(username) is not None
    except UserSettingsError:
        return False


def set_user_eso_credentials(
    username: str | None,
    eso_username: str | None,
    eso_password: str | None,
) -> None:
    """Store ESO archive username and password (each encrypted separately)."""
    eso_username = (eso_username or "").strip()
    eso_password = (eso_password or "").strip()
    updates: dict = {}
    removes: list[str] = []
    if eso_username:
        updates["eso_username_enc"] = _encrypt_token(eso_username)
    else:
        removes.append("eso_username_enc")
    if eso_password:
        updates["eso_password_enc"] = _encrypt_token(eso_password)
    else:
        removes.append("eso_password_enc")
    update_user_settings(username, updates, remove=removes if removes else None)


def get_user_eso_credentials(username: str | None) -> tuple[str | None, str | None]:
    """Return (eso_username, eso_password) or (None, None) if not configured."""
    if not (username or "").strip():
        return None, None
    settings = get_user_settings(username)
    eso_u_enc = settings.get("eso_username_enc")
    eso_p_enc = settings.get("eso_password_enc")
    eso_u = _decrypt_token(str(eso_u_enc)) if eso_u_enc else None
    eso_p = _decrypt_token(str(eso_p_enc)) if eso_p_enc else None
    return eso_u, eso_p


def user_eso_credentials_configured(username: str | None) -> bool:
    """Return True if both ESO username and password are stored for this user."""
    try:
        eso_u, eso_p = get_user_eso_credentials(username)
        return eso_u is not None and eso_p is not None
    except UserSettingsError:
        return False


# Columns added to `jobs` after its initial release, in landing order. A
# module constant (not an inline literal) so tests/test_job_store.py can hold
# it to the same coverage/parity checks as job_store._PG_JOBS_COLUMN_MIGRATIONS
# instead of comparing the two by eye. Keep in sync with SCHEMA and with
# job_store._PG_SCHEMA / _PG_JOBS_COLUMN_MIGRATIONS whenever a new column
# lands on `jobs` -- see tests/test_job_store.py's TestJobsColumnMigrations.
_JOBS_COLUMN_MIGRATIONS: list[tuple[str, str]] = [
    ("run_type", "TEXT NOT NULL DEFAULT ''"),
    ("params", "TEXT NOT NULL DEFAULT ''"),
    ("run_id", "TEXT NOT NULL DEFAULT ''"),
    ("run_name", "TEXT NOT NULL DEFAULT ''"),
    ("user_name", "TEXT NOT NULL DEFAULT ''"),
    ("owner", "TEXT NOT NULL DEFAULT ''"),
    ("instance_id", "TEXT NOT NULL DEFAULT ''"),
    ("heartbeat_at", "REAL NOT NULL DEFAULT 0"),
    ("attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("cancel_requested_at", "REAL NOT NULL DEFAULT 0"),
]


def _ensure_jobs_schema(conn: sqlite3.Connection) -> None:
    _apply_schema(conn)
    # Migrations for databases created before these columns existed.
    for col, col_type in _JOBS_COLUMN_MIGRATIONS:
        try:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass


# Columns added to `job_concurrency_slots` after its initial release. Same
# role as _JOBS_COLUMN_MIGRATIONS above, for the same reason -- see
# tests/test_job_store.py's TestJobConcurrencySlotsColumnMigrations. Keep in
# sync with SCHEMA and with job_store._PG_SCHEMA / _PG_JOB_CONCURRENCY_SLOTS_COLUMN_MIGRATIONS.
_JOB_CONCURRENCY_SLOTS_COLUMN_MIGRATIONS: list[tuple[str, str]] = [
    ("host", "TEXT NOT NULL DEFAULT ''"),
    # issue #265: who holds the slot, so a per-user running cap can count them.
    ("user_name", "TEXT NOT NULL DEFAULT ''"),
]


def _ensure_job_concurrency_slots_schema(conn: sqlite3.Connection) -> None:
    # Deliberately not _apply_schema(conn): job_store.py's callers have always
    # ensured this table with a bare `executescript(SCHEMA)`, never the general
    # _migrate_schema()/_MIGRATIONS pass that _apply_schema also runs (that
    # pass belongs to _ensure_jobs_schema's `jobs`-table-specific caller in
    # save_job/get_persisted_jobs). Keep this table's schema-ensure scoped to
    # exactly what it touches, unchanged from before this migration existed.
    conn.executescript(SCHEMA)
    for col, col_type in _JOB_CONCURRENCY_SLOTS_COLUMN_MIGRATIONS:
        try:
            conn.execute(f"ALTER TABLE job_concurrency_slots ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass


def _backfill_job_run_names(conn: sqlite3.Connection) -> bool:
    rows = conn.execute(
        "SELECT key, params, run_id, run_name FROM jobs WHERE COALESCE(run_name, '') = ''"
    ).fetchall()
    updates: list[tuple[str, str]] = []
    for key, params_raw, run_id, _run_name in rows:
        parsed_name = ""
        if params_raw:
            try:
                payload = json.loads(params_raw)
            except (TypeError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict):
                parsed_name = str(payload.get("run_name") or "").strip()
                if not parsed_name:
                    options = payload.get("options")
                    if isinstance(options, dict):
                        parsed_name = str(options.get("run_name") or "").strip()
        if not parsed_name and run_id:
            parsed_name = str(run_id).strip()
        if parsed_name:
            updates.append((parsed_name, key))
    if not updates:
        return False
    conn.executemany("UPDATE jobs SET run_name = ? WHERE key = ?", updates)
    return True


# The jobs schema-ensure (executescript + ALTER probes) and the run_name backfill
# (a full-table scan) are one-time migrations, but they sat in the hot path of
# every save_job / get_persisted_jobs call -- i.e. on every 2s status poll. Run
# them once per (process, db path) instead. build_db always rewrites the full
# SCHEMA when it swaps the file in, so a DB seen after the first call can never be
# older than the current schema, making the skip safe.
_migrated_paths: set[str] = set()
_migrate_lock = threading.Lock()


def _ensure_jobs_migrated(conn: sqlite3.Connection, path: str) -> None:
    if path in _migrated_paths:
        return
    with _migrate_lock:
        if path in _migrated_paths:
            return
        _ensure_jobs_schema(conn)
        if _backfill_job_run_names(conn):
            conn.commit()
        _migrated_paths.add(path)


def job_row_key(type_: str, inst: str, date: str, target: str, run_id: str = "") -> str:
    """The ``jobs`` primary key: run-scoped, so distinct runs of one target are
    separate rows; an empty *run_id* reproduces the legacy key."""
    key = f"{type_}:{inst}/{date}/{target.replace(' ', '')}"
    return f"{key}/{run_id}" if run_id else key


def upsert_job_row(conn, *, type_, inst, date, target, state, returncode, elapsed, started_at,
                   error_desc="", run_type="", params="", run_id="", run_name="",
                   user_name="", owner="", instance_id="", attempts=0) -> None:
    """Upsert one ``jobs`` row on *conn*, without committing, so a caller can
    make it part of a larger transaction (see ``claim_slot``'s running_row)."""
    key = job_row_key(type_, inst, date, target, run_id)
    conn.execute(
        """INSERT INTO jobs(key, type, instrument, obsdate, target, state, returncode, elapsed, started_at, error_desc, run_type, params, run_id, run_name, user_name, owner, instance_id, heartbeat_at, attempts)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET
             state        = excluded.state,
             returncode   = excluded.returncode,
             elapsed      = excluded.elapsed,
             started_at   = excluded.started_at,
             error_desc   = excluded.error_desc,
             run_type     = CASE WHEN excluded.run_type != '' THEN excluded.run_type ELSE run_type END,
             params       = CASE WHEN excluded.params != '' THEN excluded.params ELSE params END,
             run_id       = excluded.run_id,
             run_name     = CASE WHEN excluded.run_name != '' THEN excluded.run_name ELSE run_name END,
             user_name    = CASE WHEN excluded.user_name != '' THEN excluded.user_name ELSE user_name END,
             owner        = CASE WHEN excluded.owner != '' THEN excluded.owner ELSE owner END,
             instance_id  = CASE WHEN excluded.instance_id != '' THEN excluded.instance_id ELSE instance_id END,
             heartbeat_at = excluded.heartbeat_at,
             attempts     = excluded.attempts""",
        # attempts is unconditionally overwritten (like state/returncode/
        # elapsed), never preserved-on-omit like params/run_name/owner: a
        # caller that omits it means "this is not a reconcile-retry
        # bookkeeping write" and the counter should read 0, exactly the
        # reset a fresh launch needs. Only the two call sites that read a
        # row's current attempts back (jobs.py's reconcile-retry decision,
        # and the pending-drain relaunch that carries it forward) ever
        # pass a nonzero value.
        (key, type_, inst, date, target, state, returncode, elapsed, started_at, error_desc, run_type, params, run_id, run_name, user_name, owner, instance_id, time.time(), attempts)
    )


def save_job(
    type_: str,
    inst: str,
    date: str,
    target: str,
    state: str,
    returncode: int | None,
    elapsed: int,
    started_at: float,
    error_desc: str = "",
    run_type: str = "",
    params: str = "",
    run_id: str = "",
    run_name: str = "",
    user_name: str | None = None,
    owner: str = "",
    instance_id: str = "",
    attempts: int = 0,
    max_pending: int | None = None,
) -> None:
    # *max_pending* (issue #265) caps how many other ``pending`` rows this
    # job's user may own: the count and the insert share one write transaction
    # (BEGIN IMMEDIATE takes SQLite's writer lock first), so two racing
    # enqueues can never both pass the check. Raises JobLimitExceeded.
    # The "user" is the nginx-authenticated account (X-Forwarded-User), set at
    # job creation from request.state.user. State-transition callers (sync_jobs,
    # watchdog, cancel, queue-drain) legitimately omit it, so default to "" and
    # let the ON CONFLICT clause below preserve the existing user_name instead
    # of clobbering it with the OS account (getpass.getuser()), which is never
    # who launched the job through the web UI.
    if user_name is None:
        user_name = ""
    path = db_path()
    # Run-scoped key so distinct runs of the same target are separate job rows;
    # an empty run_id reproduces the legacy key.
    key = f"{type_}:{inst}/{date}/{target.replace(' ', '')}"
    if run_id:
        key = f"{key}/{run_id}"
    # heartbeat_at is stamped on every write (not just running-state ones): it
    # means "last time some process touched this row", which any save() call
    # trivially satisfies. Only the launch-time save (which also passes
    # instance_id) and the dedicated lightweight heartbeat() UPDATE (see
    # job_store.py) matter for orphan-reconciliation's staleness check --
    # stamping it here too is harmless and means a launch needs no separate
    # follow-up heartbeat() call to establish its first fresh timestamp.
    with get_conn(path) as conn:
        _ensure_jobs_migrated(conn, path)
        if max_pending is not None:
            conn.execute("BEGIN IMMEDIATE")
            queued = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE state = 'pending' AND user_name = ? AND key != ?",
                (user_name, key),
            ).fetchone()[0]
            if queued >= max_pending:
                conn.rollback()
                raise JobLimitExceeded(queued_limit_message(user_name, max_pending))
        upsert_job_row(
            conn, type_=type_, inst=inst, date=date, target=target, state=state,
            returncode=returncode, elapsed=elapsed, started_at=started_at,
            error_desc=error_desc, run_type=run_type, params=params, run_id=run_id,
            run_name=run_name, user_name=user_name, owner=owner,
            instance_id=instance_id, attempts=attempts,
        )
        conn.commit()
    clear_all_caches()


def get_persisted_jobs() -> list[dict]:
    path = db_path()
    with get_conn(path) as conn:
        _ensure_jobs_migrated(conn, path)
        cur = conn.execute("SELECT * FROM jobs ORDER BY started_at DESC")
        columns = [d[0] for d in cur.description]
        result = []
        for r in cur.fetchall():
            d = dict(zip(columns, r))
            d["inst"] = d["instrument"]
            d["date"] = d["obsdate"]
            if not str(d.get("run_name") or "").strip():
                d["run_name"] = str(d.get("run_id") or "").strip()
            result.append(d)
        return result


def get_persisted_job(key: str) -> dict | None:
    """Return the row for *key*, or ``None``, via the primary-key index.

    ``key`` is the table's primary key, so at most one row matches. Unlike
    scanning :func:`get_persisted_jobs`, the work does not grow with history.
    """
    path = db_path()
    with get_conn(path) as conn:
        _ensure_jobs_migrated(conn, path)
        cur = conn.execute("SELECT * FROM jobs WHERE key = ?", (key,))
        columns = [d[0] for d in cur.description]
        row = cur.fetchone()
        if row is None:
            return None
        item = dict(zip(columns, row))
        item["inst"] = item["instrument"]
        item["date"] = item["obsdate"]
        if not str(item.get("run_name") or "").strip():
            item["run_name"] = str(item.get("run_id") or "").strip()
        return item


def get_active_persisted_jobs() -> list[dict]:
    """Return only live job rows using the active-state index.

    This is the read path used by the site-wide progress poller; unlike
    :func:`get_persisted_jobs`, its work does not grow with job history.
    """
    path = db_path()
    with get_conn(path) as conn:
        _ensure_jobs_migrated(conn, path)
        cur = conn.execute(
            """SELECT * FROM jobs
               WHERE state IN ('running', 'cancelling', 'pending')
               ORDER BY started_at DESC"""
        )
        columns = [d[0] for d in cur.description]
        result = []
        for row in cur.fetchall():
            item = dict(zip(columns, row))
            item["inst"] = item["instrument"]
            item["date"] = item["obsdate"]
            if not str(item.get("run_name") or "").strip():
                item["run_name"] = str(item.get("run_id") or "").strip()
            result.append(item)
        return result


def get_pending_persisted_jobs(type_: str) -> list[dict]:
    """Return pending rows of *type_*, oldest-first (FIFO drain order).

    Every pending-drain pass calls this, so it filters in SQL on the
    active-state index rather than reading the whole job history.
    """
    path = db_path()
    with get_conn(path) as conn:
        _ensure_jobs_migrated(conn, path)
        cur = conn.execute(
            """SELECT * FROM jobs
               WHERE state = 'pending' AND type = ?
               ORDER BY started_at, key""",
            (type_,),
        )
        columns = [d[0] for d in cur.description]
        result = []
        for row in cur.fetchall():
            item = dict(zip(columns, row))
            item["inst"] = item["instrument"]
            item["date"] = item["obsdate"]
            if not str(item.get("run_name") or "").strip():
                item["run_name"] = str(item.get("run_id") or "").strip()
            result.append(item)
        return result


def save_ephemeris_view(state: dict) -> dict:
    """Persist a deterministic ephemeris page view and return its slug."""
    path = db_path()
    slug, state_hash, state_json = ephemeris_view_slug(state)
    targets = state.get("targets") if isinstance(state, dict) else []
    if not isinstance(targets, list):
        targets = []
    targets_json = _canonical_json([str(t) for t in targets])

    with get_conn(path) as conn:
        _apply_schema(conn)
        conn.execute(
            """INSERT INTO ephemeris_views
               (slug, state_hash, state_json, targets_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
               ON CONFLICT(slug) DO UPDATE SET
                 updated_at = CURRENT_TIMESTAMP""",
            (slug, state_hash, state_json, targets_json),
        )
        conn.commit()
    return {"slug": slug, "state_hash": state_hash}


def get_ephemeris_view(slug: str) -> dict | None:
    path = db_path()
    with get_conn(path, row_factory=sqlite3.Row) as conn:
        _apply_schema(conn)
        row = conn.execute(
            "SELECT slug, state_hash, state_json, targets_json, created_at, updated_at FROM ephemeris_views WHERE slug = ?",
            (slug,),
        ).fetchone()
    if row is None:
        return None
    state = json.loads(row["state_json"])
    return {
        "slug": row["slug"],
        "state_hash": row["state_hash"],
        "state": state,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_last_build_date(db_path: str) -> str:
    """Get the date when muscat-db build was run, or the date when the database file was generated."""
    try:
        with get_conn(db_path) as conn:
            row = conn.execute(
                "SELECT value FROM db_meta WHERE key = 'last_build_at'"
            ).fetchone()
        if row:
            return row[0][:10]
    except sqlite3.Error:
        pass

    try:
        mtime = os.stat(db_path).st_mtime
        return datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
    except OSError:
        return datetime.date.today().strftime("%Y-%m-%d")


def refresh_target_status(obj: str) -> None:
    """Recompute and persist a single target's phot_status/fit_status immediately.

    Called by photometry.py / transit_fit.py after a job reaches a terminal state
    so the Targets page reflects new outputs without waiting for the daily
    ``build_db`` cron. Aggregates across *all* of the target's observation dates
    (via :func:`_aggregate_target_status`), so a reduction finishing on one date
    never clobbers a "full" status earned on another.

    Best-effort: a failed refresh (e.g. read-only DB, unknown target) is logged
    but never propagated, so it cannot break the surrounding job sync.

    A process that has forbidden the catalog (a worker on a shared control
    plane, #298) skips the refresh; the web process does it for that worker's
    jobs (``target_refresh``), and the nightly ``build_db`` is the backstop.

    The output scan runs between two short connections, with nothing open on
    the catalog: it walks every observation date's output directories, so
    holding a read snapshot across it would pin the WAL for as long as the
    filesystem takes to answer.
    """
    if not catalog_allowed():
        return
    try:
        with get_conn(readonly=True) as conn:
            row = conn.execute(
                "SELECT COALESCE(inst_dates, '') FROM targets WHERE object = ?",
                (obj,),
            ).fetchone()
        if row is None:
            # No target row yet (e.g. unidentified object, or built after the
            # last daily run). Nothing to update until the next build_db.
            return
        phot_status, fit_status = _aggregate_target_status(obj, row[0])
        with get_conn() as conn:
            conn.execute(
                "UPDATE targets SET phot_status = ?, fit_status = ? WHERE object = ?",
                (phot_status, fit_status, obj),
            )
            conn.commit()
        clear_all_caches()
    except sqlite3.Error:
        logger.debug("failed to refresh target status for %s", obj, exc_info=True)


# ---------------------------------------------------------------------------
# Team chat persistence
#
# Chat rows are app-owned (see _APP_OWNED_TABLES) so they survive the daily
# frames/summaries rebuild. Message rendering/escaping happens client-side
# (DOM text nodes), so text is stored verbatim. Ephemeral @test messages are
# never persisted and never reach these functions.
# ---------------------------------------------------------------------------

# Backfill window (days) for the initial history load. Kept configurable so a
# busy room can be tuned without a code change.
CHAT_BACKFILL_DAYS = int(os.environ.get("MUSCAT_CHAT_BACKFILL_DAYS", "7"))

_chat_migrated_paths: set[str] = set()


def _ensure_chat_schema(conn: sqlite3.Connection, path: str) -> None:
    """Create the chat tables once per (process, db path). ``_apply_schema``
    runs every ``CREATE TABLE IF NOT EXISTS`` in SCHEMA, which includes the chat
    tables, so this doubles as the migration for pre-existing databases."""
    if path in _chat_migrated_paths:
        return
    with _migrate_lock:
        if path in _chat_migrated_paths:
            return
        _apply_schema(conn)
        _chat_migrated_paths.add(path)


def _reactions_by_message(conn: sqlite3.Connection, message_ids: list[int]) -> dict[int, list[dict]]:
    """Return ``{message_id: [{emoji, count, users:[...]}, ...]}`` for the given ids."""
    if not message_ids:
        return {}
    placeholders = ",".join("?" for _ in message_ids)
    rows = conn.execute(
        f"SELECT message_id, emoji, user_name FROM chat_reactions "
        f"WHERE message_id IN ({placeholders}) ORDER BY created_at",
        tuple(message_ids),
    ).fetchall()
    grouped: dict[int, dict[str, list[str]]] = {}
    for mid, emoji, user in rows:
        grouped.setdefault(mid, {}).setdefault(emoji, []).append(user)
    result: dict[int, list[dict]] = {}
    for mid, emojis in grouped.items():
        result[mid] = [
            {"emoji": e, "count": len(users), "users": users}
            for e, users in emojis.items()
        ]
    return result


def _chat_row_to_dict(row: sqlite3.Row, reactions: dict[int, list[dict]]) -> dict:
    try:
        mentions = json.loads(row["mentions"] or "[]")
    except (TypeError, json.JSONDecodeError):
        mentions = []
    return {
        "id": row["id"],
        "user": row["user_name"],
        "text": row["text"],
        "kind": row["kind"],
        "ts": row["created_at"],
        "edited": row["edited_at"] is not None,
        "edited_at": row["edited_at"],
        "mentions": mentions if isinstance(mentions, list) else [],
        "reactions": reactions.get(row["id"], []),
        "visible_to": row["visible_to"] if "visible_to" in row.keys() else None,
        "room": row["room"],
    }


def save_chat_message(
    user_name: str,
    text: str,
    mentions: list[str] | None = None,
    kind: str = "user",
    created_at: float | None = None,
    visible_to: str | None = None,
    room: str | None = None,
) -> dict:
    """Persist a chat message and return its stored representation (incl. id)."""
    path = db_path()
    ts = time.time() if created_at is None else created_at
    mentions_json = json.dumps(sorted(set(mentions or [])), ensure_ascii=True)
    with get_conn(path, row_factory=sqlite3.Row) as conn:
        _ensure_chat_schema(conn, path)
        cur = conn.execute(
            "INSERT INTO chat_messages(user_name, text, kind, created_at, mentions, visible_to, room) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_name, text, kind, ts, mentions_json, visible_to, room),
        )
        conn.commit()
        msg_id = cur.lastrowid
    return {
        "id": msg_id,
        "user": user_name,
        "text": text,
        "kind": kind,
        "ts": ts,
        "edited": False,
        "edited_at": None,
        "mentions": sorted(set(mentions or [])),
        "reactions": [],
        "visible_to": visible_to,
        "room": room,
    }


def get_recent_chat_messages(
    days: int | None = None,
    limit: int = 500,
    user: str | None = None,
    addressed_only: bool = False,
    since: float | None = None,
    until: float | None = None,
    rooms: list[str] | None = None,
) -> list[dict]:
    """Return persisted messages from the last ``days`` (oldest first), with
    reactions attached. ``limit`` caps the payload for a very busy window.
    When ``user`` is given, messages with a ``visible_to`` restriction are
    filtered to only those addressed to that user (plus all public messages).
    ``addressed_only`` (a scoped viewer, issue #202) drops the public ones
    too. ``rooms`` adds authorized group rooms; other group histories are never
    returned implicitly. Explicit ``since`` and
    ``until`` bounds let reconnects describe exactly which window was read."""
    path = db_path()
    window_days = CHAT_BACKFILL_DAYS if days is None else days
    until = time.time() if until is None else until
    since = until - window_days * 86400 if since is None else since
    with get_conn(path, row_factory=sqlite3.Row) as conn:
        _ensure_chat_schema(conn, path)
        # Callers supply authorized group rooms; public history remains the
        # default for legacy callers and is excluded for scoped viewers.
        shared = [] if addressed_only else ["room IS NULL"]
        params = [since, until]
        if rooms:
            shared.append(f"room IN ({','.join('?' for _ in rooms)})")
            params.extend(rooms)
        visibility = "(visible_to IS NULL AND (" + " OR ".join(shared or ["0"]) + "))"
        if user:
            visibility += " OR visible_to = ?"
            params.append(user)
        params.append(limit)
        rows = conn.execute(
            "SELECT * FROM chat_messages WHERE created_at >= ? AND created_at <= ? "
            f"AND ({visibility}) ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        rows = list(reversed(rows))
        reactions = _reactions_by_message(conn, [r["id"] for r in rows])
        return [_chat_row_to_dict(r, reactions) for r in rows]


# Message kinds an author may edit or delete: ordinary messages and /me lines.
# System (job-finished) messages have no human author.
_AUTHOR_EDITABLE_KINDS = ("user", "action")


def get_chat_message(msg_id: int) -> dict | None:
    """Return one persisted message (with reactions), or ``None``."""
    path = db_path()
    with get_conn(path, row_factory=sqlite3.Row) as conn:
        _ensure_chat_schema(conn, path)
        row = conn.execute("SELECT * FROM chat_messages WHERE id = ?", (msg_id,)).fetchone()
        if row is None:
            return None
        return _chat_row_to_dict(row, _reactions_by_message(conn, [msg_id]))


def edit_chat_message(
    msg_id: int, user_name: str, new_text: str, mentions: list[str] | None = None
) -> dict | None:
    """Edit a message in place. Author-only: returns the updated message, or
    ``None`` if the message does not exist or ``user_name`` is not its author.
    ``mentions`` (when given) replaces the stored mention list, so an @name
    added or removed by the edit is reflected in highlighting."""
    path = db_path()
    edited_at = time.time()
    with get_conn(path, row_factory=sqlite3.Row) as conn:
        _ensure_chat_schema(conn, path)
        sets, params = ["text = ?", "edited_at = ?"], [new_text, edited_at]
        if mentions is not None:
            sets.append("mentions = ?")
            params.append(json.dumps(sorted(set(mentions)), ensure_ascii=True))
        cur = conn.execute(
            f"UPDATE chat_messages SET {', '.join(sets)} "
            "WHERE id = ? AND user_name = ? AND kind IN (?, ?)",
            (*params, msg_id, user_name, *_AUTHOR_EDITABLE_KINDS),
        )
        conn.commit()
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM chat_messages WHERE id = ?", (msg_id,)).fetchone()
        reactions = _reactions_by_message(conn, [msg_id])
        return _chat_row_to_dict(row, reactions) if row else None


def delete_chat_message(msg_id: int, user_name: str) -> bool:
    """Hard-delete a message and its reactions. Author-only: returns True on
    success, False if the message is missing or not owned by ``user_name``."""
    path = db_path()
    with get_conn(path) as conn:
        _ensure_chat_schema(conn, path)
        cur = conn.execute(
            "DELETE FROM chat_messages WHERE id = ? AND user_name = ? AND kind IN (?, ?)",
            (msg_id, user_name, *_AUTHOR_EDITABLE_KINDS),
        )
        if cur.rowcount:
            conn.execute("DELETE FROM chat_reactions WHERE message_id = ?", (msg_id,))
        conn.commit()
        return cur.rowcount > 0


def toggle_chat_reaction(msg_id: int, user_name: str, emoji: str) -> dict | None:
    """Toggle a user's emoji reaction on a message. Returns the message id with
    its refreshed reaction summary, or ``None`` if the message no longer exists."""
    path = db_path()
    with get_conn(path, row_factory=sqlite3.Row) as conn:
        _ensure_chat_schema(conn, path)
        exists = conn.execute("SELECT 1 FROM chat_messages WHERE id = ?", (msg_id,)).fetchone()
        if not exists:
            return None
        present = conn.execute(
            "SELECT 1 FROM chat_reactions WHERE message_id = ? AND user_name = ? AND emoji = ?",
            (msg_id, user_name, emoji),
        ).fetchone()
        if present:
            conn.execute(
                "DELETE FROM chat_reactions WHERE message_id = ? AND user_name = ? AND emoji = ?",
                (msg_id, user_name, emoji),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO chat_reactions(message_id, user_name, emoji, created_at) "
                "VALUES (?, ?, ?, ?)",
                (msg_id, user_name, emoji, time.time()),
            )
        conn.commit()
        reactions = _reactions_by_message(conn, [msg_id])
        return {"id": msg_id, "reactions": reactions.get(msg_id, [])}


# Auth accounts that are test/demo/system identities rather than real
# teammates. They are kept out of the chat @-mention autocomplete and out of
# mention resolution (so they never appear as suggestions and never get nudged).
# Override with MUSCAT_CHAT_EXCLUDE_USERS (comma-separated, case-insensitive);
# an empty value disables the filter entirely. A user who has actually posted a
# chat message is always kept, even if listed here.
_DEFAULT_EXCLUDED_CHAT_USERS = frozenset(
    {"testuser", "trusted-user", "diagnostic", "observer", "alice", "john"}
)


def _excluded_chat_users() -> set[str]:
    raw = os.environ.get("MUSCAT_CHAT_EXCLUDE_USERS")
    if raw is None:
        return set(_DEFAULT_EXCLUDED_CHAT_USERS)
    return {n.strip().lower() for n in raw.split(",") if n.strip()}


def get_known_chat_usernames(limit: int = 200) -> list[str]:
    """Usernames for @-mention autocomplete: everyone who has authenticated
    (users table) plus any historical chat authors, de-duplicated and sorted.

    Test/demo/system accounts (see ``_excluded_chat_users``) are dropped unless
    they have actually posted a chat message."""
    path = db_path()
    excluded = _excluded_chat_users()
    with get_conn(path) as conn:
        _ensure_chat_schema(conn, path)
        # Real chat authors are always kept, so exclusion never hides someone
        # who has demonstrably participated.
        chatted: set[str] = set()
        for (u,) in conn.execute(
            "SELECT DISTINCT user_name FROM chat_messages WHERE kind = 'user'"
        ):
            if u and u.strip():
                chatted.add(u.strip())
        names = set(chatted)
        try:
            for (u,) in conn.execute("SELECT username FROM users"):
                if u and u.strip() and (
                    u.strip().lower() not in excluded or u.strip() in chatted
                ):
                    names.add(u.strip())
        except sqlite3.OperationalError:
            pass
    return sorted(names, key=str.lower)[:limit]
