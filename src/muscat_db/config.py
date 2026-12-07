"""Single source of truth for environment configuration.

Every environment variable the muscat-db + prose2 pipeline consults is listed in
``ENV_VARS`` below, so there is one place to look when wiring up a new machine.
The actual ``.env`` loading happens in ``muscat_db/__init__.py`` (early, before
submodules read ``os.environ``); this module documents the variables and reports
their status. See ``.env.example`` at the repo root for an annotated template.

Note: the env *getters* with their defaults live next to the code that uses them
(``photometry.py``, ``database.py``, ``transit_fit.py``, ``ttv_fit.py``). This
registry mirrors those names/defaults for documentation and the startup status
report; it does not replace them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EnvVar:
    name: str
    default: str | None
    purpose: str
    secret: bool = False


# Canonical registry of every variable the pipeline reads. ``default=None`` means
# the code has no fallback (the feature is unavailable / errors when it is needed).
ENV_VARS: tuple[EnvVar, ...] = (
    EnvVar("MUSCAT_DB_PATH", "muscat.db", "SQLite database path"),
    EnvVar(
        "MUSCAT_DB_SECRET",
        None,
        "Server secret used to encrypt per-user settings such as LCO API tokens. "
        "Keep stable across restarts; changing it makes stored tokens unreadable.",
        secret=True,
    ),
    EnvVar(
        "MUSCAT_DATA_DIR",
        "/data",
        "Common raw FITS root containing MuSCAT, MuSCAT2, MuSCAT3, MuSCAT4, Sinistro, SBIGSTL6303, and QHY600CMOS",
    ),
    EnvVar(
        "MUSCAT_OBSLOG_DIR",
        str(Path.home() / "muscat" / "obslog"),
        "Obslog CSV base shared by muscat-db and prose2",
    ),
    EnvVar(
        "MUSCAT2_HTML_DIR",
        "/ut2/muscat/html",
        "Externally-synced MuSCAT2 live-observation dashboard (obslog, quicklook, airmass plot)",
    ),
    EnvVar(
        "MUSCAT_PROSE_DIR",
        str(Path.home() / "ql" / "prose"),
        "Pipeline output base directory",
    ),
    EnvVar("MUSCAT_PROSE_PROJECT", "<repo>/../ext_tools/prose2", "prose2 repository path"),
    EnvVar("MUSCAT_PROSE_PYTHON", None, "Explicit prose interpreter (highest priority)"),
    EnvVar("MUSCAT_PROSE_CONDA_ENV", "prose", "Conda env supplying prose dependencies"),
    EnvVar("MUSCAT_PROSE_FROZEN_CONFIG", "0", "Use the versioned production telescope snapshot"),
    EnvVar(
        "MUSCAT_TIMER_DIR",
        str(Path.home() / "ql" / "timer"),
        "timer package output directory",
    ),
    EnvVar(
        "MUSCAT_TIMER_PROJECT",
        "<repo>/../ext_tools/timer",
        "timer repository path (transit-fit source; read by the @bot chat assistant for grounding)",
    ),
    EnvVar("MUSCAT_TIMER_CONDA_ENV", "timer", "Conda env supplying timer's dependencies"),
    EnvVar(
        "MUSCAT_TTV_DIR",
        str(Path.home() / "ql" / "harmonic"),
        "harmonic package output directory (TTV fits, keyed on target)",
    ),
    EnvVar(
        "MUSCAT_HARMONIC_PROJECT",
        "<repo>/../ext_tools/harmonic",
        "harmonic repository path (TTV-fit source; read by the @bot chat assistant for grounding)",
    ),
    EnvVar("MUSCAT_HARMONIC_CONDA_ENV", "harmonic", "Conda env supplying harmonic's dependencies"),
    EnvVar(
        "MUSCAT_QUICKLOOK_URL",
        "http://127.0.0.1:5000",
        "Loopback backend for the TESS QuickLook companion application",
    ),
    EnvVar(
        "MUSCAT_BOYLE_CATALOG",
        "<repo>/data/Boyle2026/final_catalog.feather",
        "Optional Boyle2026 stellar-rotation catalog used by the TOI browser",
    ),
    EnvVar(
        "MUSCAT_TMPDIR",
        str(Path.home() / "temp"),
        "Temp dir handed to spawned jobs (must be on a non-full filesystem)",
    ),
    EnvVar(
        "MUSCAT_DB_BACKUP_DIR",
        str(Path.home() / ".local/share/muscat-db/backups"),
        "Directory for SQLite snapshots, PostgreSQL dumps and dedupe audit logs",
    ),
    EnvVar(
        "MUSCAT_DB_BACKUP_KEEP",
        "2",
        "Number of build-db nightly snapshots to retain (older ones are pruned)",
    ),
    EnvVar(
        "SLACK_WEBHOOK_FILE",
        "/etc/muscat-db/slack-webhook-url",
        "File holding the Slack webhook URL for `audit` alerts (same file as deploy/pull-deploy.sh)",
    ),
    EnvVar("MUSCAT_PHOT_STALL_LIMIT_S", "1500", "Photometry job stall timeout (seconds)"),
    EnvVar("MUSCAT_PHOT_MAX_RUNTIME_S", "10800", "Photometry job max runtime (seconds)"),
    EnvVar("MUSCAT_PHOT_FINALIZE_GRACE_S", "8", "Log-quiescence grace window (seconds)"),
    EnvVar(
        "MUSCAT_POSTPROCESS_TIMEOUT_S",
        "120",
        "Synchronous post-process subprocess timeout (seconds)",
    ),
    EnvVar(
        "MUSCAT_SCAN_STALE_CSV_GRACE_S",
        "259200",
        "Single-CCD instrument (sinistro, sbig, qhy600) obslog CSV staleness grace "
        "window before scan_date removes a CSV with no current matches (seconds)",
    ),
    EnvVar("MUSCAT_JOB_RECONCILE_INTERVAL_S", "2", "Server-side job reconciliation cadence (seconds)"),
    EnvVar(
        "MUSCAT_ORPHAN_FIT_SCAN_S", "30",
        "How often the server rescans the transit-fit tree for fits run outside "
        "the web UI (seconds, minimum 5); such a fit takes up to this long to "
        "appear on the Jobs page",
    ),
    EnvVar(
        "MUSCAT_SLOW_REQUEST_S", "2",
        "Requests slower than this (seconds) are logged, and ones still waiting "
        "for an answer after it are reported while stuck",
    ),
    EnvVar(
        "MUSCAT_STACK_DUMP_PATH", "",
        "File that `kill -USR1 <server pid>` appends every thread's stack to "
        "(empty: the server's stderr)",
    ),
    EnvVar(
        "MUSCAT_JOB_HEARTBEAT_STALE_S", "30",
        "Staleness window before a running job with no in-memory tracker in this "
        "process, but a fresh heartbeat from another instance, is left alone "
        "(architecture issue #51 step 3)",
    ),
    EnvVar(
        "MUSCAT_SSE_POLL_INTERVAL_S", "1.0",
        "Server-side job_status() poll cadence (seconds) behind each pipeline's "
        "/log-stream SSE endpoint (architecture issue #51 step 4)",
    ),
    EnvVar(
        "MUSCAT_JOB_MAX_RECONCILE_ATTEMPTS", "5",
        "Reclaim attempts for an orphaned running job with no evidence of "
        "completion and no live underlying process before it is abandoned "
        "(architecture issue #51 step 3)",
    ),
    EnvVar("MUSCAT_EXPOSURE_CALIBRATION_WORKERS", "2", "Global exposure-calibration workers"),
    EnvVar("MUSCAT_EXPOSURE_CALIBRATION_STALE_S", "21600", "Abandoned calibration claim timeout (seconds)"),
    EnvVar("MUSCAT_CATALOG_GLOBAL_WORKERS", "8", "Process-wide outbound catalog concurrency"),
    EnvVar("MUSCAT_CATALOG_BATCH_MAX_ACTIVE", "4", "Concurrent catalog batch requests"),
    EnvVar("MUSCAT_CATALOG_BATCH_MAX_ITEMS", "200", "Stars allowed per catalog batch"),
    EnvVar("MUSCAT_CATALOG_BATCH_MAX_BYTES", "262144", "Serialized bytes allowed per catalog batch"),
    EnvVar(
        "MUSCAT_SHARED_EPHEM_SHEET_USER", "jerome",
        "Account whose saved ephemeris sheet is shared with all viewers; "
        "set to 'none' to disable the shared source",
    ),
    EnvVar(
        "MUSCAT_EPHEMERIS_SHEET_TTL_S",
        "300",
        "Cache lifetime (seconds) for a per-user ephemeris Google Sheet tab fetch "
        "on the LCO schedule page",
    ),
    EnvVar("MUSCAT_ZIP_BUILD_WORKERS", "1", "Concurrent output ZIP builders"),
    EnvVar("MUSCAT_ZIP_MAX_FILES", "10000", "Files allowed per output ZIP"),
    EnvVar("MUSCAT_ZIP_MAX_INPUT_BYTES", str(2 << 30), "Uncompressed input bytes allowed per output ZIP"),
    EnvVar("MUSCAT_ZIP_FREE_RESERVE_BYTES", str(5 << 30), "Free bytes preserved on the ZIP temp filesystem"),
    EnvVar("MUSCAT_ZIP_CACHE_TTL_S", "900", "Output ZIP manifest-cache lifetime (seconds)"),
    EnvVar(
        "ASTROMETRY_NET_API_KEY",
        None,
        "nova.astrometry.net WCS solving for muscat/muscat2 calibration "
        "(--wcs_method astrometry.net; not needed with --wcs_method twirl, "
        "or for BANZAI muscat3/muscat4/sinistro/sbig/qhy600)",
        secret=True,
    ),
    EnvVar(
        "LCO_API_TOKEN",
        None,
        "LCO Observation Portal API token (live scheduling / IPP dry-run on the /lco page). "
        "Server-side only; never sent to the browser.",
        secret=True,
    ),
    EnvVar(
        "MUSCAT_LCO_DIR",
        None,
        "Root directory for LCO archive downloads (<root>/<instrument>/<date>/). "
        "Falls back to MUSCAT_DATA_DIR's per-instrument layout when unset.",
    ),
    EnvVar("MUSCAT_LCO_FLEET_DOWNLOADS", "0",
           "1 sends new archive downloads to the PostgreSQL worker queue. Set after the spool and worker units are ready."),
    EnvVar("MUSCAT_LCO_ARCHIVE_TRANSFER_DEADLINE_S", "120",
           "Shortest total transfer allowance per fleet frame; large responses get longer at 256 KiB/s."),
    EnvVar("MUSCAT_LCO_DOWNLOAD_SPOOL", None,
           "Absolute shared credential spool for PostgreSQL archive downloads (service owner, mode 700)."),
    EnvVar("MUSCAT_LCO_RATE_DSN", None,
           "Shared PostgreSQL archive request limiter, identical for web/monitor/workers/cron and dev/prod; required for archive HTTP requests (missing or unreachable fails at once with 503).",
           secret=True),
    EnvVar("MUSCAT_LCO_ARCHIVE_DOWNLOAD_WORKERS", "1", "Concurrent local LCO download jobs (SQLite only)"),
    EnvVar("MUSCAT_LCO_ARCHIVE_DOWNLOAD_FRAME_WORKERS", "8", "Frame workers per local download (SQLite only)"),
    EnvVar("MUSCAT_LCO_ARCHIVE_FUNPACK_WORKERS", "2", "Concurrent LCO funpack subprocesses"),
    EnvVar("MUSCAT_LCO_ARCHIVE_MAX_FRAMES", "0", "Frames allowed per LCO archive download (0 means no limit)"),
    EnvVar("MUSCAT_LCO_ARCHIVE_MAX_PAYLOAD_BYTES", "16777216", "Serialized bytes allowed per LCO archive request"),
    EnvVar("MUSCAT_LCO_ARCHIVE_FOREGROUND_MAX_FRAMES", "10", "Frames allowed in a foreground LCO download"),
    EnvVar("MUSCAT_LCO_ARCHIVE_MAX_ACTIVE_PER_USER", "2", "Active LCO archive jobs allowed per user"),
    EnvVar("MUSCAT_LCO_ARCHIVE_DOWNLOAD_MAX_JOBS", "200", "Tracked LCO archive queue/history entries"),
    EnvVar("MUSCAT_LCO_ARCHIVE_FRAME_RETRIES", "3", "Attempts per frame on transient download errors (clamped to 1–3)"),
    EnvVar(
        "MUSCAT_LCO_ALLOW_SUBMIT",
        "0",
        "Server-side safety gate for live LCO observation submission. While '0' "
        "(default), /api/lco/submit refuses even with a valid dry-run + confirm; "
        "set to '1' only when intentionally going live.",
    ),
    EnvVar("MUSCAT_LCO_RESCUE_BUDGET_MINUTES", "{}", "JSON proposal-to-minutes cumulative automatic-replacement budgets; empty disables recovery"),
    EnvVar("MUSCAT_LCO_MONITOR_ENABLED", "1", "Run the restart-safe submitted-request monitor"),
    EnvVar("MUSCAT_LCO_MONITOR_POLL_S", "300", "Initial LCO request/archive polling interval (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_FAST_AFTER_WINDOW_S", "7200", "Keep the initial cadence this long after a request window (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_MAX_POLL_S", "3600", "Maximum unchanged-result polling interval (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_ERROR_MAX_POLL_S", "3600", "Maximum API-error retry interval (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_LOOP_S", "15", "Local due-request monitor loop interval (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_BATCH_SIZE", "2", "Maximum due requests advanced per local monitor loop"),
    EnvVar("MUSCAT_LCO_MONITOR_DOWNLOAD_CHECK_S", "10", "Active archive-download status interval (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_NO_DATA_GRACE_S", "86400", "Terminal-request archive-lag grace period (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_LEASE_S", "90", "Cross-worker observation-monitor lease duration (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_SCAN_WORKERS", "1", "FITS header workers used by automatic LCO scans"),
    EnvVar(
        "ADS_API_TOKEN",
        None,
        "NASA ADS API Token (used to query published papers about the target)",
        secret=True,
    ),
    EnvVar(
        "ESO_USERNAME",
        None,
        "ESO archive username — global server-side fallback for ESO TAP queries. "
        "Per-user credentials (saved in Settings) take precedence. "
        "Anonymous queries are used when neither is set.",
        secret=False,
    ),
    EnvVar(
        "ESO_PASSWORD",
        None,
        "ESO archive password — global server-side fallback for ESO TAP queries. "
        "Keep paired with ESO_USERNAME.",
        secret=True,
    ),
    EnvVar(
        "MUSCAT_CHAT_AGENT_NAME",
        "bot",
        "The @name that invokes the codebase assistant in team chat (e.g. @bot).",
    ),
    EnvVar(
        "MUSCAT_OLLAMA_URL",
        "http://muscat-ut4.c.u-tokyo.ac.jp:11434",
        "Base URL of the ollama server backing the chat assistant (its /api/chat "
        "endpoint), reachable over HTTP from this host. ollama on muscat-ut4 binds "
        "127.0.0.1; scripts/ollama_tunnel.sh forwards it, so set this to the local "
        "tunnel end (http://127.0.0.1:11434).",
    ),
    EnvVar(
        "MUSCAT_OLLAMA_MODEL",
        "gemma4:latest",
        "Ollama model tag the chat assistant runs.",
    ),
    EnvVar("MUSCAT_OLLAMA_TIMEOUT_S", "120", "Per-request generation timeout for the chat assistant (seconds)"),
    EnvVar("MUSCAT_OLLAMA_MAX_CONCURRENT", "2", "Active + queued chat-assistant requests before callers get a 'busy' note"),
    EnvVar("MUSCAT_OLLAMA_NUM_CTX", "8192", "Context window (tokens) requested from ollama; caps prompt+history+reply"),
    EnvVar("MUSCAT_AGENT_HISTORY_TTL_S", "900", "Idle-gap auto-clear: drop @bot history older than this (seconds; 0 disables)"),

    # --- authentication / reverse proxy -------------------------------------
    EnvVar("MUSCAT_REQUIRE_AUTH", "0", "Set to 1 to reject any request or chat connection that bypassed nginx auth"),
    EnvVar("MUSCAT_STATIC_SITE", "0", "Set to 1 by the static-site build so templates omit live-only features (chat)"),
    EnvVar("MUSCAT_PROXY_SECRET", "", "Shared secret nginx presents so X-Forwarded-User can be trusted", secret=True),
    EnvVar("MUSCAT_PROXY_SECRET_FILE", "/etc/muscat-db/proxy-secret", "File holding the proxy secret when not passed by env"),
    EnvVar("MUSCAT_CF_TEAM_DOMAIN", "", "Cloudflare Access team domain (e.g. myteam.cloudflareaccess.com) for JWT validation on the Access listener (#50)"),
    EnvVar("MUSCAT_CF_AUD", "", "Cloudflare Access application AUD tag the JWT must carry (#50)"),
    EnvVar("MUSCAT_HTPASSWD_FILE", "", "htpasswd file managed by the CLI user commands"),
    EnvVar("MUSCAT_NGINX_GROUP", "www-data", "Group given read access to the htpasswd file"),

    # --- job concurrency and finalizing grace windows ------------------------
    EnvVar(
        "MUSCAT_CONTROL_PLANE",
        "sqlite",
        "Job-store backend selector: 'sqlite' (DatabaseJobStore, default) or "
        "'postgres' (PostgresJobStore, needs the muscatdb[cluster] extra and "
        "MUSCAT_POSTGRES_DSN); see job_store.py",
    ),
    EnvVar(
        "MUSCAT_POSTGRES_DSN",
        None,
        "PostgreSQL connection string for PostgresJobStore; required when "
        "MUSCAT_CONTROL_PLANE=postgres, unused otherwise",
        secret=True,
    ),
    EnvVar(
        "MUSCAT_JOB_NOTIFY",
        "0",
        "Set to 1 for instant job dispatch: enqueue signals waiting "
        "reconciliation loops (Postgres NOTIFY, cross-host; an in-process "
        "wakeup on SQLite, same-process only) so an idle loop picks a job "
        "up in milliseconds instead of waiting out "
        "MUSCAT_JOB_RECONCILE_INTERVAL_S, which stays as the fallback poll. "
        "Unset (default) is today's exact polling behaviour -- no LISTEN "
        "connection is opened and no NOTIFY is ever issued.",
    ),
    EnvVar("MUSCAT_MAX_FULL_JOBS", "1", "Concurrent full runs allowed per pipeline across all processes sharing the database; 0 disables full runs (use on a staging instance so it cannot compete with production); empty or malformed values use 1"),
    EnvVar("MUSCAT_STAGING_SOURCE_PROSE_DIR", None, "Read-only production photometry products for staging imports."),
    EnvVar("MUSCAT_STAGING_SOURCE_TIMER_DIR", None, "Read-only production transit fits for staging imports."),
    EnvVar("MUSCAT_STAGING_SOURCE_TTV_DIR", None, "Read-only production timing results for staging imports."),
    EnvVar("MUSCAT_STAGING_SOURCE_DB", None, "Read-only production catalog for persistent staging. Requires a production grant mirror refreshed within one hour."),
    EnvVar("MUSCAT_STAGING_COMMIT", None, "Deployed staging revision set by pull-deploy. Labels the GUI and enforces the site running limit as a ceiling for account overrides."),
    EnvVar("MUSCAT_MAX_TEST_JOBS", "4", "Concurrent test runs allowed per pipeline (full runs use durable slots)"),
    EnvVar("MUSCAT_USER_MAX_RUNNING", "1", "Full jobs one user may run at once, across photometry, transit fit and TTV fit; a launch over it is queued. 0 means unlimited. Per-user override: `muscat-db access limit`"),
    EnvVar("MUSCAT_USER_MAX_QUEUED", "5", "Queued jobs one user may have; a launch over it is refused (HTTP 429). 0 means unlimited. Per-user override: `muscat-db access limit`"),
    EnvVar(
        "MUSCAT_WORKER_MAX_SLOTS",
        None,
        "Per-host cap on concurrent full runs across ALL pipelines combined on "
        "this host (one shared budget, not per-pipeline); unset (default) means "
        "no host-level cap -- only the cluster-wide MUSCAT_MAX_FULL_JOBS cap "
        "applies. Set on a host whose hardware can't handle as many concurrent "
        "heavy jobs as the cluster cap alone would let it attempt. Note: slots "
        "already claimed before this was set are not attributed to any host, "
        "so the cap is not exact until those pre-existing jobs finish and "
        "release their slots.",
    ),
    EnvVar(
        "MUSCAT_JOB_MAX_THREADS",
        None,
        "Caps OMP_NUM_THREADS/MKL_NUM_THREADS/OPENBLAS_NUM_THREADS for every "
        "spawned pipeline subprocess (architecture issue #51 'Core Pinning'), "
        "so BLAS libraries inside prose2/timer/harmonic don't each assume "
        "they own every core once more than one heavy job runs on this host "
        "at once. Unset (default) applies no override.",
    ),
    EnvVar("MUSCAT_PHOT_FINALIZE_GRACE_TERMINAL_S", "2", "Photometry finalizing grace once a terminal log marker is seen (seconds)"),
    EnvVar("MUSCAT_FIT_FINALIZE_GRACE_S", "8", "Transit-fit finalizing grace after parent exit (seconds)"),
    EnvVar("MUSCAT_FIT_FINALIZE_GRACE_TERMINAL_S", "2", "Transit-fit finalizing grace once a terminal log marker is seen (seconds)"),
    EnvVar("MUSCAT_TTV_FINALIZE_GRACE_S", "8", "TTV-fit finalizing grace after parent exit (seconds)"),
    EnvVar("MUSCAT_TTV_FINALIZE_GRACE_TERMINAL_S", "2", "TTV-fit finalizing grace once a terminal log marker is seen (seconds)"),
    EnvVar("CONDA_EXE", None, "conda executable used to locate the prose/timer environments"),

    # --- LCO archive download / monitor -------------------------------------
    EnvVar("MUSCAT_LCO_DOWNLOAD_TIMEOUT_S", "120", "Per-frame archive download timeout (seconds)"),
    EnvVar("MUSCAT_LCO_FUNPACK_TIMEOUT_S", "300", "funpack timeout per downloaded frame (seconds)"),
    EnvVar("MUSCAT_LCO_ARCHIVE_DOWNLOAD_JOB_TTL_S", "86400", "How long finished archive-download jobs stay queryable (seconds)"),
    EnvVar("MUSCAT_LCO_MONITOR_MAX_FRAME_ATTEMPTS", "5", "Download attempts per frame before it is abandoned so the request can finish"),
    EnvVar("MUSCAT_ARCHIVE_TIMEOUT_S", "15.0", "Default outbound HTTP timeout for external catalog/archive calls (seconds)"),

    # --- caches --------------------------------------------------------------
    EnvVar("MUSCAT_CATALOG_CACHE_MAX", "512", "Max entries in the in-process catalog lookup cache"),
    EnvVar("MUSCAT_GAIA_CACHE_MAX", "512", "Max entries in the in-process Gaia cone-search cache"),
    EnvVar("MUSCAT_GAIA_CACHE_DIR", "~/.cache/muscat-db/gaia", "Directory for the persistent Gaia cone-search cache (.npz per field)"),
    EnvVar("MUSCAT_INDEX_CACHE_MAX", "64", "Max entries in the index-page render cache"),

    # --- chat ----------------------------------------------------------------
    EnvVar("MUSCAT_CHAT_BACKFILL_DAYS", "7", "How much chat history a new connection receives (days)"),
    EnvVar("MUSCAT_CHAT_EXCLUDE_USERS", None, "Comma-separated users hidden from chat presence/history"),

    # --- external catalogs (ADS, HARPS, LAMOST, TOI) -------------------------
    EnvVar("ADS_TOKEN", None, "NASA ADS API token for literature lookups", secret=True),
    EnvVar("ADS_DEV_KEY", None, "Fallback NASA ADS key when ADS_TOKEN is unset", secret=True),
    EnvVar("MUSCAT_HARPS_RVBANK_CSV", "data/HARPS_RVBank_ver02.csv", "Local HARPS RVBank CSV"),
    EnvVar("MUSCAT_HARPS_RVBANK_ZIP", "data/HARPS_RVBank_ver02.csv.zip", "Zipped HARPS RVBank fallback"),
    EnvVar("MUSCAT_HARPS_RVBANK_URL", "https://raw.githubusercontent.com/3fon3fonov/HARPS_RVBank/master/HARPS_RVBank_ver02.csv", "Source URL when the local HARPS RVBank copy is absent"),
    EnvVar("MUSCAT_HARPS_TARGETS_CSV", "data/HARPS_RVBank_targets.csv", "Local HARPS target list"),
    EnvVar("MUSCAT_HARPS_MATCH_ARCSEC", "5.0", "HARPS cross-match radius (arcsec)"),
    EnvVar("MUSCAT_HARPS_ONLINE_TIMEOUT_S", "60", "Timeout for fetching the HARPS RVBank (seconds)"),
    EnvVar("MUSCAT_HARPS_TARGET_TABLE_MAX_ROWS", "2000", "Row cap when parsing the HARPS target table"),
    EnvVar("MUSCAT_LAMOST_STARS_CSV", "data/LAMA_stars.csv", "Local LAMOST stellar-parameter CSV"),
    EnvVar("MUSCAT_LAMOST_SPEC_CSV", "data/LAMA_spec.csv", "Local LAMOST spectra CSV"),
    EnvVar("MUSCAT_LAMOST_MATCH_ARCSEC", "2.0", "LAMOST cross-match radius (arcsec)"),
    EnvVar("MUSCAT_LAMOST_BUCKET_DEG", "0.02", "Spatial bucket size for the LAMOST index (degrees)"),
    EnvVar("MUSCAT_TOI_CONFIRMED_PERIOD_REL_TOL", "0.01", "Relative period tolerance when matching a TOI to a confirmed planet"),
    EnvVar("MUSCAT_TOI_CONFIRMED_PERIOD_ABS_TOL_D", "0.001", "Absolute period tolerance for the same match (days)"),
)


def status_of(var: EnvVar) -> str:
    """Return 'set', 'default', or 'unset' for a single variable."""
    raw = os.environ.get(var.name)
    if raw not in (None, ""):
        return "set"
    return "default" if var.default is not None else "unset"


def resolved_value(var: EnvVar) -> str | None:
    """The value actually in effect: the env override, else the in-code default."""
    raw = os.environ.get(var.name)
    return raw if raw not in (None, "") else var.default


def config_status() -> list[tuple[str, str, str | None]]:
    """Return ``(name, status, display_value)`` for each known variable, registry
    order. ``display_value`` is redacted to None for secrets so a wrong path
    default (e.g. an unpinned $HOME-derived shared-input dir) is still visible
    in the startup log without ever printing a credential."""
    return [
        (v.name, status_of(v), None if v.secret else resolved_value(v)) for v in ENV_VARS
    ]


def missing_required_secret() -> EnvVar | None:
    """The astrometry key is only *conditionally* required (muscat/muscat2 + astrometry.net),
    so this never hard-fails the app. prose2 enforces it at calibration time and
    points the user at ``--wcs_method twirl``. Returned here only for a warning."""
    for v in ENV_VARS:
        if v.name == "ASTROMETRY_NET_API_KEY" and status_of(v) == "unset":
            return v
    return None
