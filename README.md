# muscatdb

<!--
#[![Documentation](https://readthedocs.org/projects/quicklook/badge/?version=latest)](https://quicklook.readthedocs.io/en/latest/)
#[![PyPI](https://img.shields.io/pypi/v/muscat-db)](https://pypi.org/project/muscatdb/)
#[![Python](https://img.shields.io/pypi/pyversions/muscat-db)](https://pypi.org/project/muscatdb/)
-->
[![CI](https://github.com/muscat-team/muscatdb/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/muscat-team/muscatdb/actions/workflows/ci.yml)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/muscat-team/muscatdb)

`muscat-db` is a web-based, closed-loop exoplanet observing and analysis workflow
that integrates a central database with semi-automated, reproducible photometry,
transit, ephemeris, and TTV analyses, enabling efficient LCO scheduling with
optional FOV and exposure-time optimization and integration with external TOI
and NExScI catalogs. Supported workflow pages expose a unique, shareable view state,
allowing configurations, selections, and results to be reviewed transparently,
reproduced consistently, and communicated easily among collaborators.

On `/projects`, drag a card by its upper-right grip to save its position in this browser.
Open a project and enter a target name to include it before observations arrive.
Planned names such as TOI4406 become linked targets when matching observations are visible.

## Pipeline engines

muscat-db orchestrates three external packages. Development uses editable
`ext_tools/` checkouts in dedicated conda environments. Production uses exact
commits installed in separate environments, selected by `deploy/engines.toml`
and `deploy/workers.toml`. muscat-db stores their inputs, launches them as
background jobs, and renders their outputs; the science lives in the packages.

The photometry pin is prose2 3.12.0, installed in `prose-prod-3.12.0`.
Since 3.10.0, prose2 sizes apertures and sky annuli from each band's PSF and
keeps them from losing light when the focus changes during a night. It reads
Gaia DR4, fixes each source's centroid method across the night, caps outliers
before weighting comparison stars and never uses a comparison star that is at
zero flux on most exposures. It also keeps aligned frames that a spurious
detection used to discard, finishes reductions when SIMBAD is unavailable, and
subtracts unmatched darks correctly without a master bias. Photometry retains
per-frame saturation screening, exposure-midpoint timestamps, and
comparison-star selection controls in the **Precision** section. A band whose
target cannot be located, either as a detected source or at a trusted
on-detector position, fails and produces a numbered reference chart for
selecting the target with `--tID`. See
[target identification](docs/science.md#target-identification) before relying
on a target that was not detected.
Existing reductions and transit fits keep their original results; rerun them
under a new run name to obtain the corrections while preserving the comparison.
NPZ formats and existing command options remain compatible. Light-curve CSVs
no longer include `GJD_UTC` or `PeakRadius(pix)`; neither column was ever
passed to timer. The new `--workers`, `--chunksize`, and `--plots` options
retain prose2's defaults in the web interface. See
[the engine deployment procedure](notes/DEPLOYMENT.md) for coordinated
web/worker activation and rollback.

| Stage | Engine | Sampler | Outputs |
|---|---|---|---|
| Photometry | [`prose2`](https://github.com/jpdeleon/prose2) | — | Lightcurve CSVs, diagnostics |
| Transit fitting | [`timer`](https://github.com/john-livingston/timer) | PyMC (NUTS) | Posteriors, corner/trace/fit plots |
| TTV fitting | [`harmonic`](https://github.com/john-livingston/harmonic) | emcee | Posteriors, corner/trace/fit plots |

For runs with **Save per-star flux cube** enabled, open **Compare comparison stars & apertures** on the photometry page. **Test setting** reports scatter for the pipeline weights, the same stars and aperture with equal weights, and your selection with equal weights. You can test the defaults directly. **Apply setting** adopts a changed selection, and **Restore default** recovers the pipeline files. Three four-band staging runs produced compressed cubes of 4.87–7.46 MB. Size varies with the number of exposures, stars, and apertures.

When scheduling from a saved harmonic fit, `fit_config.json`'s `t_offset`
converts between the fit's time system and absolute BJD, including when extending
the predictions to the requested end date. Successful model, ΔBIC, and ranking
results are cached for five minutes; failed evaluations can be retried immediately.
Invalid ranking uncertainties leave the transit windows available with a ranking
error instead of failing the scheduling request.

On the ephemeris page, reloading the same tab preserves timing selections made
while a view save is pending. Opening a shared view link restores the snapshot
identified by that link.

The schedule page can also take mid-transit times from outside muscat-db: choose
**Uploaded mid-times** as the ephemeris source and paste or load a list (full
BJD_TDB or ISO UTC per line, optionally `tc_err` in days, separated by commas or whitespace). Each time is
scheduled as given and gets the same per-site rating as a generated window; the
**Show** filter selects full, partial, split or unobservable transits. A list
with any malformed line, or more than 1000 times, is refused with the line
numbers at fault.

`MUSCAT_MAX_FULL_JOBS` controls the concurrent full-run cap per pipeline (default
`1`; `0` disables full runs). Empty or malformed values use `1`, with a warning
for non-empty malformed values. Negative integers retain the disabled (`0`)
behavior.

LCO archive downloads use the PostgreSQL worker queue when
`MUSCAT_CONTROL_PLANE=postgres` and `MUSCAT_LCO_FLEET_DOWNLOADS=1`. Run the `lco_archive_download` worker pipeline
and configure the same absolute `MUSCAT_LCO_DIR` and
`MUSCAT_LCO_DOWNLOAD_SPOOL` paths on the web host and workers. The fleet admits
two datasets at once, with four frame transfers each and one dataset per host;
these slots are independent of the science pipeline limits. Progress survives
web restarts and remains visible on Jobs; a worker that is stopped or restarted
hands its download back for another worker to resume at once. Run the archive
role on hosts with fast access to the data root's NFS server (ut3, ut4 and ut7;
see the canary in `notes/DEPLOYMENT.md`). Downloads and unpacking run on workers;
catalog scanning/registration stays on the control plane. SQLite installations
retain the local downloader. All archive clients also require the `cluster`
extra and `MUSCAT_LCO_RATE_DSN` pointing to one shared limiter database across
web, monitor, workers, dev and prod. Missing coordination blocks archive HTTP
requests. The shared policy allows one API start/second and 4,000 requests per
rolling 24 hours; S3 downloads have separate pacing and shared cooldowns. See the
[archive worker deployment notes](notes/DEPLOYMENT.md#lco-archive-worker-queue-389)
for credentials, leases, resume behavior, and rollout checks.

## Requirements

- Python ≥ 3.12
- FITS files below the common data root (`MUSCAT_DATA_DIR`, default `/data`) in
  `MuSCAT`, `MuSCAT2`, `MuSCAT3`, `MuSCAT4`, `Sinistro`, `SBIGSTL6303`, and
  `QHY600CMOS` subdirectories
- A writable obslog directory (`MUSCAT_OBSLOG_DIR`, default
  `$HOME/muscat/obslog`)

## Instruments

| Instrument | CCDs | FITS prefix | Data dir |
|---|---|---|---|
| muscat  | 3 | `MSCT`   | `/data/MuSCAT`   |
| muscat2 | 4 | `MCT2`   | `/data/MuSCAT2`  |
| muscat3 | 4 | `ogg2m001-` | `/data/MuSCAT3` |
| muscat4 | 4 | `coj2m002-` | `/data/MuSCAT4` |
| sinistro | 1 | `*` (any LCO 1m site) | `/data/Sinistro`  |
| sbig | 1 | `*` (any LCO 0.4m site) | `/data/SBIGSTL6303` |
| qhy600 | 1 | `*` (any LCO 0.4m site) | `/data/QHY600CMOS` |

Sinistro/sbig/qhy600 scan the reduced `*e91.fits` frames produced by LCO BANZAI, regardless of site prefix (`elp1m008-`, `coj1m003-`, `cpt1m013-`, `ogg0m406-`, `coj0m416-`, …). sbig (SBIG STL-6303, `INSTRUME` prefix `kb`) is archival-only -- LCO's live instrument API has no schedulable instrument_type for it. qhy600 (QHY600 CMOS on DeltaRho 350, `INSTRUME` prefix `sq`) is the current live 0.4m camera and is schedulable; both prefixes and the full header convention (WCS, `GAIN=1`, `CONFMODE`) are confirmed against real archived frames.

For measured and predicted scatter scaled to ten minutes assuming white noise, see the [MuSCAT3 precision calibration guide](docs/precision-calibration.md).

The exposure calculator uses these instrument references when scaling its
MuSCAT3 calibration. Full well is in electrons, gain in electrons/ADU, pixel
scale in arcsec/pixel, and aperture in metres.

| Instrument | Full well | Gain | Pixel scale | Aperture |
|---|---:|---:|---:|---:|
| muscat | 55,000 | 1.0 | 0.358 | 1.88 |
| muscat2 | 62,000 | 1.0 | 0.44 | 1.52 |
| muscat3 | 99,000 | 1.8 | 0.267 | 2.0 |
| muscat4 | 99,000 | 1.8 | 0.267 | 2.0 |
| sinistro | 100,000 | 1.5 | 0.39 | 1.0 |
| sbig | 102,400 | 1.0 | 0.58 | 0.4 |
| qhy600 | 47,400 | 1.0 | 0.74 | 0.35 |

## Installation and usage

Choose either workflow below. Commands elsewhere in this README use the
installed `muscat-db` executable; when using `uv`, prefix those commands with
`uv run`.

<details>
<summary><strong>uv (recommended for repository development)</strong></summary>

Install the locked project environment from the repository root:

```bash
uv sync
```

Run the CLI or start the web interface inside that environment:

```bash
uv run muscat-db --help
uv run muscat-db serve
```

</details>

<details>
<summary><strong>pip</strong></summary>

Create and activate a virtual environment, then install the project in editable
mode:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Run the installed CLI or start the web interface:

```bash
muscat-db --help
muscat-db serve
```

</details>

## Configuration

Runtime configuration is read from environment variables. Core paths and safe
operational settings have in-code defaults, while optional integrations (for
example live LCO access, ADS search, and nova astrometry) require credentials.
The central registry in `src/muscat_db/config.py` drives the startup status
report, and `.env.example` documents the common deployment settings.

On import muscat-db auto-loads a `.env` file (via `python-dotenv`,
`find_dotenv` searching upward from the working directory). A `.env` is
**optional**. When absent, `load_dotenv` is a no-op and the defaults apply.
Copy the template only when you want to override a default or pin a value:

```bash
cp .env.example .env   # then edit
```

`MUSCAT_DATA_DIR` is the common raw-data root, not one instrument's directory.
Each instrument resolves below it using its canonical case-sensitive directory
name, for example `$MUSCAT_DATA_DIR/MuSCAT3/<yymmdd>/`.

### HARPS/LAMOST catalog files

The `/toi` and `/nexsci` pages' "has HARPS RV" / "has LAMOST RV" filters
coordinate-match against two catalogs:

- `data/HARPS_RVBank_targets.csv` (or `data/HARPS_RVBank_ver02.csv[.zip]` as a
  fallback) — override the path with `MUSCAT_HARPS_TARGETS_CSV` /
  `MUSCAT_HARPS_RVBANK_CSV` / `MUSCAT_HARPS_RVBANK_ZIP`.
- `data/LAMA_stars.csv` — override with `MUSCAT_LAMOST_STARS_CSV`.

Neither is fetched by `scripts/download_catalogs.sh`, both are gitignored, and
there is no online fallback for this coordinate-match path (unlike the target
page's live HARPS lookup) — without them, `_harps_coord_membership`/
`_lamost_coord_membership` in `catalog.py` silently return zero matches (no
error), so the header counts read 0 and the filter chips return nothing. A
deploy checkout brought up via `git reset --hard` never carries gitignored
files, so it starts out missing these two.

Point the three env vars above at a checkout that already has the files
(e.g. the dev checkout) instead of copying them into every deploy checkout —
same reasoning as `MUSCAT_DB_PATH` pointing production at a shared DB in
[Configuration](#configuration). A copy works too, but silently drifts stale
with no re-sync mechanism, which is how this got missed in the first place.

## Cron (daily)

The production database is rebuilt once a day from a crontab entry on the
deployment host (not checked in, since it's host-specific — the account,
`MUSCATDB_ROOT`, and `MUSCAT_OBSLOG_DIR` all vary by host):

```
MUSCAT_OBSLOG_DIR=/ut2/muscat/obslog
MUSCATDB_ROOT=/path/to/muscat-db
30 17 * * * cd $MUSCATDB_ROOT && bash deploy/nightly.sh run
30 21 * * * cd $MUSCATDB_ROOT && bash deploy/nightly.sh check
```

`deploy/nightly.sh run` is the old `download_catalogs && scan-yesterday &&
build-db` chain, with the same per-step logs under `logs/`. The first failing
step stops the chain and posts its name, exit code and the last 15 log lines to
Slack, so a refused build (the integrity gate, #182) is no longer silent
(#237). The catalog download is the exception: it retries each catalog
(DNS failures included), keeps the previous file when a download fails or is
not a CSV, and exits non-zero naming the catalogs it kept, which `run` posts as
a warning before carrying on with the scan and build. `check` runs `muscat-db build-status --max-age-hours 36` and alerts if
the database was not rebuilt, which also catches a cron entry that never fired.
Both use the webhook file `/etc/muscat-db/slack-webhook-url` that
`deploy/pull-deploy.sh` uses (override with `SLACK_WEBHOOK_FILE`); without it
the failure is still written to stderr. `muscat-db build-status` can also be
run by hand: it prints the age of the last build and exits 1 when stale.

`MUSCAT_OBSLOG_DIR` is exported inline rather than left to `.env` because cron
runs with a minimal environment; pin it in `.env` too for manual/GUI runs (see
[Configuration](#configuration)).

`scan-yesterday` scans the previous day, then looks back at the dates 2 to 7
days ago, because the nightly can run while a night is still being transferred
and some deliveries arrive days late (#500). Each of those dates is scanned
once, and again whenever its raw directory's ctime changes (the transfer
preserves mtimes, so those do not show an arrival). What was last seen is kept
in `$MUSCAT_OBSLOG_DIR/.recent-scan-state.json`, and only after a scan that
wrote every CSV, so a failed scan is retried the next night. A date is held,
not rescanned, on the same two conditions as in the weekly sweep below. Before replacing any CSV, the nightly rescan also
checks that its parsed rows include every existing frame ID for each CCD. Like
any rescan, this overwrites the date's obslog CSVs, so a manual edit to a CSV
from the last 7 days does not survive. The following `build-db` picks up the
new rows.

A scan that fails for one instrument is logged at WARNING with its traceback
in `scan.log`, and `scan-yesterday` names it in its output. It is also
recorded in `$MUSCAT_OBSLOG_DIR/.scan-failures.jsonl`, one entry per
instrument and date, until a later scan of that date writes cleanly. The same
happens for a CCD whose CSV could not be written, which would otherwise look
complete to `scan-missing`. `muscat-db scan-failures` lists the open entries.
`scan-yesterday` still exits 0 on such a failure, so the other instruments'
`build-db` goes ahead.

## Cron (weekly): backfill sweep and ingestion audit

The nightly looks back only 7 days, so a date that fails for longer or arrives
later than that is not revisited by it. Two weekly jobs close that gap (#196).
Run them at low priority, well clear of the 17:30 nightly:

```
0 3 * * 0 cd $MUSCATDB_ROOT && nice -n 19 ionice -c3 uv run muscat-db sweep --build-db >> $MUSCATDB_ROOT/logs/sweep.log 2>&1
0 6 * * 0 cd $MUSCATDB_ROOT && nice -n 19 ionice -c3 uv run muscat-db audit >> $MUSCATDB_ROOT/logs/audit.log 2>&1
```

`sweep` rescans every date `scan-missing <inst> all` would pick up, for every
instrument, then retries the open scan failures. With `--build-db` it rebuilds
the database afterwards, but only if it rewrote any obslog CSVs. It stays out
of the way of photometry: it does not start while any photometry/fit job is
active, uses 8 workers by default (`--workers`), and a second sweep never runs
alongside the first. It holds a date, rather than rescanning it, when:

- the date has a known cause in `audit` (the #197 and #198 dates), or
- any CCD has fewer raw files than its existing CSV has rows, so a rescan
  would replace good rows with fewer or none.

It also skips incomplete dates whose raw directory has not changed since the
sweep last rescanned them (recorded in
`$MUSCAT_OBSLOG_DIR/.sweep-state.json`). Some dates hold FITS files whose
headers cannot be read, which keeps them "incomplete" however often they are
rescanned; without this, every weekly run would redo them for nothing.

`audit` compares, per instrument, date and CCD, the raw files `scan_date`
would match with the rows in `frames`, and reports every difference as
`missing` (an ingestion gap), `extra` (a rescan would lose rows) or `gone`
(rows for a date whose raw directory no longer exists). It only reads. Dates
younger than 3 days are skipped (`--min-age-days`), since their delivery may
still be arriving. The full report goes to `audit.log`. Slack (the same
`/etc/muscat-db/slack-webhook-url` as `deploy/pull-deploy.sh`, or
`$SLACK_WEBHOOK_FILE`) gets only what is new or changed since the previous
run, recorded in `$MUSCAT_OBSLOG_DIR/.audit-last.json`, plus any new open
scan failures. Dates with a known cause are tagged with their issue and never
alert; drop them from `audit._KNOWN_ISSUES` when the issue is fixed. Use
`--no-notify` for a manual run that should neither post nor move that
baseline.

`build-db` snapshots the existing database before rebuilding it (SQLite backup
API, safe while the server is running) to `$MUSCAT_DB_BACKUP_DIR` (default
`~/.local/share/muscat-db/backups`) as `muscat.db.nightly-<stamp>.sqlite`, keeping
the newest `$MUSCAT_DB_BACKUP_KEEP` (default 2). It aborts, leaving the live
file untouched, if either that snapshot or the freshly built database fails
`PRAGMA integrity_check`; a failed snapshot is kept with an `.INTEGRITY-FAILED`
suffix. `integrity_check` output that is only `Page N: never used` unreferenced
pages: the build goes on, but a Slack alert is raised because the pages can also
hide lost rows. Such a snapshot is marked, the newest clean snapshot is never
pruned, and a leaked copy with fewer rows in an app-owned table than that clean
one is refused as damage. The integrity checks
add roughly 3-4 minutes to the nightly run on an idle disk; see
[Database integrity failure](notes/DEPLOYMENT.md#database-integrity-failure) when
it refuses or runs for hours. PostgreSQL dumps and dedupe audit logs share this
directory. See [Control-plane backup](notes/DEPLOYMENT.md#control-plane-backup)
for migration and restore instructions.

The rebuild ingests and validates a separate catalog, then publishes `frames`,
`summaries`, `targets`, and `db_meta` in one SQLite transaction. Application
state (including notes, users, access grants, jobs, leases, and reservations)
remains in the live database, so commits made during the rebuild survive.
Target keys are refreshed against the current grants in that same transaction.
WAL readers retain a consistent snapshot; writers wait during publication and
may time out if it exceeds their busy timeout (normally 30 seconds). The log
reports the publication transaction duration. A failed publication rolls back
the catalog changes. Accepted leaked pages are reclaimed with a live `VACUUM`
before publication, which also takes the write lock; healthy databases are not
vacuumed automatically.

### LCO proposal sync

`muscat-db lco-sync <PROPID>...` syncs a proposal's BANZAI final products
(RLEVEL 91, `OBSTYPE=EXPOSE`, engineering frames such as auto-focus dropped)
from the LCO archive into the download root (`MUSCAT_LCO_DIR`, else
`MUSCAT_DATA_DIR`). It catches observations the UI's request monitor never
saw, e.g. ones scheduled directly on the LCO portal. To run it in the same
nightly job, put it ahead of `build-db` and join it with `;` so an archive
outage cannot block the rebuild:

```
30 17 * * * cd $MUSCATDB_ROOT && uv run muscat-db lco-sync KEY2026B-001 --user <name> --no-ingest >> $MUSCATDB_ROOT/logs/lco-sync.log 2>&1; bash deploy/nightly.sh run
```

Cron does not inherit the web service's environment. `lco-sync` reads
`MUSCAT_LCO_RATE_DSN` from the checkout's `.env` (found from the `cd` above), so
put it there as well; without it the archive request fails at once with 503.

- **Whole nights.** The unit of work is a dataset: one instrument night (the
  `<Instrument>/<DAY-OBS>` directory). A night is selected when any of its
  frames has a DATE_OBS in the window, and it is then synced whole, even when
  `--start` or `--end` cuts through it. The archive is queried two days beyond
  each edge, one day at a time, so a cut night comes back complete. Because
  the window is DATE_OBS in UTC, a night can be labelled with the day before
  `--start`.
- **One night at a time.** Each night's missing frames are downloaded and
  funpacked, and the night is rescanned (and ingested) before the next night
  starts. An interrupted run therefore leaves at most one partial night.
- **Resuming.** Nothing is recorded between runs. Each run compares every
  night's archive listing with the unpacked files on disk, prints
  `N frames, M missing` per night, and fetches only the missing frames. A
  `.fz` whose funpack never finished is unpacked. `.part` files over an hour
  old, left by a killed run, are removed. A night whose obslog is older than
  its newest frame is rescanned. Ctrl-C stops after the in-flight downloads,
  each of which is written atomically. After any interruption, re-run the
  same command.
- **Window.** `--days 7` (default) re-checks a week on every run. Nights that
  are already complete cost only metadata queries, and the overlap is what
  picks up reductions BANZAI publishes days late. Use `--start/--end` (ISO
  UTC) for a one-off backfill.
- **Token.** `--user <name>` uses that muscat-db user's LCO token saved in
  Settings. Without it the command falls back to `$LCO_API_TOKEN`. The token
  must belong to a member of the proposal, since unreleased frames are
  proprietary.
- **Volume.** A busy 0.4m key project can produce thousands of QHY600 frames a
  night (about 67 MB each once the `.fz` and the unpacked `.fits` are both on
  disk). Run `--dry-run` first to see the per-night counts. `--max-nights N`
  downloads at most N incomplete nights per run, oldest first. The rest are
  reported as deferred and picked up by later runs.
- **Ingest.** `--no-ingest` stops after writing the obslog CSVs and leaves
  ingestion to the `build-db` that follows. Without that flag, each night is
  also ingested as soon as it is scanned.
- **Safety.** A lock file (`.lco-sync.lock` in the download root) makes an
  overlapping run exit instead of racing the first one. The lock is released
  when the process dies, so a killed run never blocks the next. The exit
  status is non-zero if any frame, scan, or proposal failed.

## Documentation

The published docs site is https://muscat-team.github.io/muscatdb/ (updates when
`main` is released). The UI tour is https://muscat-team.github.io/muscatdb/home/.

On a running instance, the operator Guide is `/guide`. FastAPI Swagger is `/docs`.

To preview the tour locally after building docs:

```bash
uv run mkdocs build --site-dir site
uv run muscat-db build-static-site --out site/home --db mock_muscat.db --no-figures
```

Use a real `muscat.db` on the host instead of the mock database when you want
real figures. Rebuild the snapshot after MkDocs; `mkdocs build` deletes `site/`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, the pre-PR checklist,
and the branch/PR workflow.

## Known limitation: the UTC-midnight dataset split

`obsdate` is **not** the observing night — it is the UTC calendar date, inherited
from the directory the frames sit in. A single continuous night whose frames
straddle 00:00 UTC is therefore recorded as two datasets, and appears as two rows
on the target page.

Verified example (`TIC 460950389.01 / TOI 6715.01`, Cerro Tololo, UTC−4):

```
240417  sinistro  i  1.26–1.26    1 frame    UT 23:59:57
240418  sinistro  i  1.22–1.37  174 frames   UT 00:01:28 – 04:19:28
```

Local time 19:59 → 00:19: one continuous ~4.3 h run, cut by a UTC boundary that
has nothing to do with the night.

### Where the date comes from

The LCO archive already stamps DAY-OBS into every filename, and it is correct:
all 175 frames above are named `lsc1m004-fa03-20240417-NNNN-e91`, sequence
0092→0267 contiguous. `lco.py` `frame_destination()` ignores that token and
derives the directory from `DATE_OBS` (the actual UTC timestamp) instead, so the
post-midnight frames land in `240418`. `scanner.py` `_find_fits_files()` then
globs `<data_dir>/<obsdate>/`, and the directory name becomes the DB grouping key
verbatim.

**The correct directory for any LCO frame is therefore readable from its own
filename** — no timezone or longitude arithmetic is required to detect or repair
a split.

### Which instruments are affected

LCO-fed instruments only: sinistro, muscat3, muscat4. **muscat and muscat2 are
not affected.** MuSCAT2's telescope naming is already observing-night based —
1,079 of its 1,247 date directories contain post-midnight UT frames (e.g. dir
`200113` runs through UT 00:59:45), so its nights are never cut.

Beware of surveying this with `MIN`/`MAX` on `ut_start`: it is a time-of-day
**string**, so `MAX(ut_start)` returns the largest clock reading (23:5x) rather
than the chronologically last frame. That flags every pair of consecutive nights
that each span midnight and produces large false-positive counts. Compare
`jd_start` instead, or compare each file's DAY-OBS token to its directory:

```sql
-- authoritative: a file whose parent directory disagrees with its own DAY-OBS
SELECT instrument, obsdate, substr(filename, 15, 8) AS dayobs, COUNT(*)
FROM frames WHERE instrument IN ('sinistro','muscat3','muscat4')
GROUP BY instrument, obsdate, dayobs;
-- a directory yielding >1 distinct dayobs is a split
```

As of the 2026-07 survey, that query gives three distinct populations:

| Population | Count | Meaning |
|---|---:|---|
| Mixed dirs, adjacent day | 16 dirs | genuine midnight splits (12 sinistro, 3 muscat3, 1 muscat4) |
| Mixed dirs, non-adjacent | 4 dirs | stray/misfiled data, unrelated to midnight (e.g. `sinistro/220309` holds 181 frames dated `221209`) |
| Pure but offset | 59 dirs, 42,674 files | whole directory labelled with the UTC date rather than DAY-OBS; internally consistent, **not** split |

Only the first population causes the two-row symptom. See
[Repairing a split](#repairing-a-split-disk-consolidation) below.

### The night convention already exists elsewhere

Two other parts of the stack already use an observation-night date, which is why
this reads as an internal inconsistency rather than a missing feature:

- `lco.py` `_lco_observing_date()` does site-timezone conversion plus
  roll-back-before-local-noon — but it only feeds scheduler dataset matching,
  never the download destination.
- The photometry pipeline embeds an obs-night date in output filenames.
  `photometry.py` `discovered_targets()` and `list_outputs()` both document that
  this "may differ from the directory name (obs-night vs UT date)" and build
  regexes accepting any 6-digit date token to paper over the mismatch.

### Two constraints shaped the fix

**1. Use the filename's DAY-OBS token, not local-evening date.**
`_lco_observing_date()` is the obvious function to reach for and is the wrong
one: it returns the local *evening* date, which for western sites differs from
the current directory name for the **whole** night, not just the post-midnight
part. Adopting it would relabel every elp (26,333 frames) and ogg (115) sinistro
dataset — plus all of muscat3 — by one day.

The correct convention is the **UTC date at the start of the observing night**,
which is exactly what LCO already writes into each filename. Reading the token
merges the split nights, leaves every currently-unsplit label byte-identical, and
requires no site table.

**2. A DB-layer night key alone does not make the merged night reducible.**
`photometry.py` passes a single `--data_dir` to `run_photometry`, and prose
derives both the instrument and the obslog path from that directory's name. A
night spanning two `obsdate` directories cannot be reduced in one run by
regrouping in SQL alone — that fixes the browsing view while leaving photometry
unable to act on it. A fix has to either consolidate the frames on disk or teach
the pipeline to accept multiple input directories; the tool below takes the
disk-consolidation path.

### Repairing a split (disk consolidation)

`build-db` rebuilds `frames`, `summaries`, and `targets` entirely from the
obslog CSV tree and publishes them atomically. App-owned tables (notes,
overrides, jobs, saved ephemeris views) are preserved; the observation-derived
ones are not. **An edit made directly to an observation-derived table is erased
by the next nightly cron run.**

Publication copies rows and maintains indexes in batches of 10,000, allowing
application writes between commits. A short final transaction switches all
catalog tables and refreshes target keys together; readers see either catalog,
never a partial replacement. Retired tables are cleared in batches. Interrupted
copies are cleaned up by the next rebuild, and concurrent builders serialize
through a `.build.lock` file. Budget disk space for the snapshot, staging file,
old and new catalog tables, and WAL; old readers may retain WAL pages.

Online rebuilds do not run `VACUUM`: it holds SQLite's writer lock for the whole
database. If the integrity gate accepts only leaked-page warnings, the rebuild
retains them and logs `schedule VACUUM during maintenance`. Keep the clean backup
and follow the [integrity recovery procedure](notes/DEPLOYMENT.md#database-integrity-failure)
in a maintenance window to compact the database. Application writer timeouts
remain 30 seconds.


The source-of-truth chain, top to bottom:

```
raw FITS      $MUSCAT_DATA_DIR/<InstDir>/<yymmdd>/*.fits        <- consolidate HERE
   |  scan_date()  -> obslog-<inst>-<yymmdd>-ccd<N>.csv, opened mode "w"
obslog CSV    $MUSCAT_OBSLOG_DIR/<inst>/<yymmdd>/
   |  _discover_csv_jobs() -> build-db
muscat.db     frames / summaries / targets    (fully derived - never edit)
```

Rule: *a file belongs in the directory matching the 8-digit DAY-OBS token in its
own filename.* This is implemented by `muscat_db/obsdate_normalize.py` and driven
by:

```bash
muscat-db normalize-obsdates             # dry run over every LCO-fed instrument
muscat-db normalize-obsdates sinistro    # dry run, one instrument
muscat-db normalize-obsdates --apply     # perform it, then rescan + re-ingest
muscat-db normalize-obsdates --apply --no-rescan
```

It is a **dry run unless `--apply` is passed**, and it reports rather than moves
anything it cannot decide safely. Each run performs the moves, deletes the obslog
CSVs they invalidate, removes directories left empty, then rescans and re-ingests
every affected date. `lco.py` `frame_destination()` now derives the download
directory from the same filename token, so new downloads do not re-create splits.

Clearing the invalidated CSVs is the step that silently undoes everything if
skipped. `scan_date` writes CSVs only for CCDs that produced rows, and only
removes a stale one on its own in two narrower cases: a multi-CCD instrument
whose sibling CCD proves the date directory is genuinely readable this same
call (#108), or a single-CCD instrument (sinistro/sbig/qhy600) whose CSV has
gone unconfirmed for longer than `MUSCAT_SCAN_STALE_CSV_GRACE_S` (72h default,
#115) — and only when scanning the canonical `MUSCAT_DATA_DIR` root. Move
every frame of a CCD out of a directory and its old CSV can survive well past
that (indefinitely, if nothing ever rescans that exact date again),
`_discover_csv_jobs` still finds it, and `build-db` re-ingests the pre-move
split — the frames moved but the database looks untouched. `normalize-obsdates
--apply`'s own unconditional clearing (below) is the reliable, immediate path;
don't rely on either passive mechanism above to catch a consolidation.

The normalizer only considers files the instrument's own scanner would ingest,
reusing `scanner._find_fits_files` rather than re-deriving the glob. This matters:
the raw tree contains cross-filed data — `/data/MuSCAT3/231007` holds 1,900
`coj2m002-` (MuSCAT4) frames that no instrument scans — and relocating those would
churn files without changing anything the database sees, while still leaving them
in the wrong instrument tree.

What can erase a consolidation:

| Eraser | Mechanism | Prevention |
|---|---|---|
| `build-db` | drops and rebuilds from CSVs | consolidate in the FITS tree, never in `muscat.db` |
| stale obslog CSV | usually survives a rescan (removed only by #108's same-call multi-CCD proof, or a single-CCD instrument's 72h grace window, #115); still ingested until then | delete it, or rename its dir to a non-YYMMDD name |
| `scan-missing` / `scan-all` | regenerates any raw dir whose name is not an existing obslog dir | keep raw and obslog dir names consistent; remove emptied raw dirs |
| `scan-yesterday` (cron) | scans yesterday and checks nights 2–7 days ago for new or changed raw directories (ctime) | consolidate in the raw FITS tree so a rescan preserves the move. Older nights are outside the nightly window. |
| LCO re-download | `frame_destination()` uses `DATE_OBS` | fix it, or every consolidation is temporary |

Escape hatch: `_discover_csv_jobs` skips directories failing `_is_obsdate()`, so
renaming `240418` to `240418_presplit` keeps it on disk for provenance while
excluding it from `build-db`. This is an existing intentional pattern — the code
comment names `csv_old_220914` and `Hyades` as precedents.

Because the rule is filename-driven the repair is idempotent, so it can be
re-asserted rather than performed once. Running `normalize-obsdates --apply`
before `scan-yesterday` in cron corrects any split reintroduced by a re-download
or a manual copy on the next pass.

### What the normalizer refuses to do

Three classes are reported and left alone, because each needs a decision the tool
cannot make:

| Reason | Meaning | Why it is not automated |
|---|---|---|
| `offset` | every frame in the directory carries the same DAY-OBS, and no directory of that name exists | moving them is a bare directory rename, changing a dataset label that photometry output paths, `target_notes` primary keys `(object, obsdate, instrument)` and job records already reference |
| `stray` | a frame whose DAY-OBS is more than a day from its directory | misfiled data, not a midnight artifact — e.g. `sinistro/220309` holds frames dated `221209`, nine months off |
| `conflict` | the destination already holds a file of that name | the same frame exists in both directories; deleting a copy is a data-removal decision, so the tool never does it implicitly |

Conflicts are **duplicate copies of the same frame**, not competing reductions.
They are not a `.fits` / `.fits.fz` pairing either: the scanner glob is
`*e91.fits`, so a conflict only fires when the identical unpacked basename exists
in both directories.

A 450-pair sample (150 per instrument) found every pair carrying the same
`DATASUM`, `PIPEVER`, `DATE-OBS`, `DAY-OBS`, `OBJECT`, `EXPTIME` and `ORIGNAME` —
the pixel data is byte-identical. The files nonetheless differ under `md5sum`
because the FITS `CHECKSUM` card is recomputed on write; in the sampled pairs the
difference was confined to that single card, or the files were byte-identical
outright. Comparing file size or `md5sum` is therefore misleading here — compare
`DATASUM`:

```bash
python -c "
from astropy.io import fits
a,b='<dir-A>/<frame>.fits','<dir-B>/<frame>.fits'
print(fits.getheader(a).get('DATASUM'), fits.getheader(b).get('DATASUM'))"
```

Because the copies are redundant, the resolution is to delete the one in the
wrong directory and keep the one already under its DAY-OBS. That is left manual:
the normalizer relocates frames but never deletes science data.

A directory holding more than one DAY-OBS is always repaired: two nights sharing
one directory is unambiguously wrong, so the minority moves even when the
destination has to be created. A directory whose frames all agree with each other
is only repaired when that night already has a home elsewhere.

As of the 2026-07 dry run: **10,328 frames** would move (sinistro 7,427 across 17
directory pairs, muscat3 2,861 across 3, muscat4 40 across 1), with 28 `offset`,
6 `stray` and 7,083 `conflict` reports left for review.

### Collaborator chat and ephemeris sheets

The chat room selector separates the public team conversation from explicit
access-group rooms. A room such as `group:unc` is visible only to that group's
explicit members, with group exclusions respected. Admins also need membership;
unscoped team access does not grant access to group conversations.
Scoped viewers never receive public messages,
history, mentions, typing, or presence. Private job notices and `@bot` remain
private. Hidden `user:*` groups do not create chat rooms.

On `/lco/schedule`, **Shared Google Sheet (jerome)** uses Jerome's saved
sheet configuration. **My Google Sheet (private)** uses only the signed-in
user's configuration from Settings. Each also offers a transit-center linear
fit. The shared owner sees their personal option labeled **shared with
everyone**, not private. Sources remain distinct when both are configured. Unconfigured sheet sources
remain visible but disabled, with a link to Settings beside the dropdown.

`MUSCAT_SHARED_EPHEM_SHEET_USER` selects the shared owner (default `jerome`);
set it to `none` to disable the shared source. Changing or clearing
the owner's sheet changes the shared source for everyone. The app exposes
per-target ephemerides, not the sheet URL or editing credentials, and checks
target visibility before reading a sheet. Never-observed targets remain
queryable under the existing target-access policy. Sharing a sheet therefore
makes its ephemerides available beyond the owner's group; do not put data
that must remain owner-only in that shared source. Other users' sheet
configurations remain private within the app. Google permissions are separate:
the importer requires a published or link-readable sheet.

### External light curves (uploads)

Collaborators' light curves from pipelines muscat-db does not run can be fitted
too. Open **Upload an External Light Curve** on `/transit-fit`, name the target,
night (yymmdd), facility and band, and pick the file. Every column gets a role
chosen by hand (time, flux, error, covariate or ignore), so a file's column
names are never interpreted. Covariates may come from a second file, joined on
one key column per file (often the time column in both).

Saving writes a normalized CSV (`BJD_TDB`, `Flux`, `Err`, then the covariates
under their original names) and a `_product.json` record (input kind `upload`,
with each file's name and SHA-256, the mapping, facility and band) to
`$MUSCAT_PROSE_DIR/external/<yymmdd>/_runs/<target>/upload-<sha8>/`. The
transit fit lists it under the pseudo-instrument **external** and passes the
mapped covariates to timer under their own names.

The Transit Fit light-curve picker shows the comparison star IDs, aperture radius
and weighting for each CSV with a matching flux datacube. Open **Photometry used
by this fit** in the results to see the selection saved when each CSV was copied.
Applying or restoring photometry later does not change that record. Older fits
and inputs without selection metadata show **Selection not recorded**.

For prose2 light curves the transit fit hands timer a fixed set of covariates,
whatever else the CSV holds: `Bkg`, `Peak` (ADU or e-), `Airmass`, `Dx(pix)`,
`Dy(pix)` and `FWHM(pix)`. Other columns, such as `GJD_UTC` and
`PeakRadius(pix)`, are left out, because timer turns every column it reads into
a detrending vector. The **Covariates** checkboxes under Detrending Options
narrow this set for one fit (all six are ticked by default; the API option is
`covariates`, a comma-separated list such as `Bkg,Airmass,FWHM`). A name outside
the six is refused before launch. For both prose2 and uploaded light curves, a
covariate is also left out when it is empty, constant, or a linear copy of one
already kept, since timer's standardization turns it into NaN or a singular
design matrix. The run's `meta.yaml` records the requested set (`covariates`),
the columns each light curve was fitted with (`covariates_fitted`), and any
dropped column with its reason (`covariates_dropped`). Drops are also listed at
the top of the run log shown on the page.

An upload is refused, with nothing written, when:

* the time column is not full BJD_TDB (JD_UTC needs the observatory's location
  to convert, and offset times such as BTJD cannot be told apart);
* the first timestamp is more than 1.5 days from the named night;
* the second file does not join exactly: a key repeated in either file, or a
  row of either file with no match in the other;
* a covariate has no numeric value in any row (timer's `bin_df` would drop
  every row). A covariate missing in only some rows is kept with a warning;
* the same file (same checksum) was uploaded before. The message names the
  existing product when you may see it, and does not otherwise;
* you may not see the target. An upload is filed under a target and visible to
  its uploader and to anyone who may see that target (the same target grants
  as for observed data), so only such a viewer can upload under it. A target
  never observed by MuSCAT is available to team members and scoped viewers with
  a target-only grant for that name. Other scoped viewers cannot upload or see
  it. A grant limited by proposal, instrument or date does not grant access to
  an unobserved target. Generated filenames must fit in 255 UTF-8 bytes,
  including the temporary writing suffix.

A mistaken upload (wrong mapping, band, night or target) is removed with the
**Delete** button under *Upload an External Light Curve* on the same night and
target, by its uploader, a member of a group they share, or an admin; the same
file can then be uploaded again. Existing fits retain their pinned input record
when an upload is deleted, so deletion does not change those fits' visibility.
Saved column-mapping presets for recurring formats are not implemented yet.


### Target LCO archive inventory

Open **LCO archive** on a target page to find reduced science observations
covering its coordinates, including nights never reported to ExoFOP. The panel
starts searching automatically when opened; wait for the progress message to finish.
Leave both optional dates blank to search all nights. Each row groups a night, instrument and LCO request,
with filters, exposure times, proposal, frame count and proprietary status.
The **Object** column lists distinct FITS `OBJECT` values reported by the archive
for that group, preserving header names rather than substituting the searched
target name. Missing values display as **—**.
Exposure times are rounded to the nearest second and deduplicated for display
(for example, 69.937–70.081 seconds appears as 70); raw metadata is unchanged.
Local presence uses the individual frame filenames in the database; a partial
request remains downloadable. **Download** queues the existing whole-request
download and ingest workflow. Follow progress in **Jobs**, then search again
or reopen the panel to see the **🔭** photometry link.

Archive metadata is cached for one hour per coordinates, user, token and date
range; local presence and proposal access are checked on each load. A viewer
with restricted proposals needs their own LCO token in Settings. The inventory
can only show frames visible to that token and permitted by local access rules.
A proprietary label means the archive's public-release date is still in the
future; it does not prevent an authorized download.

Searches follow [LCO cursor pagination](https://developers.lco.global/#pagination)
in sequential pages of 1,000 frames, stopping after 50 pages or 50,000 frames.
A search that reaches this budget is labeled incomplete; narrow the dates to
retrieve the remaining nights. Incomplete inventories are not cached. Progress
streams while the search runs. An error
on any page leaves the search incomplete and uncached; use Search to retry.
Optional UT date filters (inclusive end date) narrow the search, and persist per
target in the browser. ExoFOP-reported nights are included: a report does not
account for every request, filter or telescope observed that night. ExoFOP indicators match instrument,
site and night within one day, not individual request IDs. “No matching report”
means a successful ExoFOP lookup found no matching report; an unavailable lookup
shows **Unknown**. The ExoFOP obslog panel reports lookup errors and can retry
when closed and reopened.

ExoFOP row progress and cancellation follow only the exact job launched from
that row, retained across reloads in the same browser tab. Other downloads are
available on **Jobs**; rows never infer job ownership from instrument and night.
Saving or deleting a dataset note immediately updates the Notes filter and the
metadata used for sorting.


### Complete searches on the LCO archive page

On `/lco/archive`, **All matching frames** is the default search scope. Object
searches follow cursor pages, including nights beyond the former 10,000-frame
limit, with a server ceiling of 50 pages or 50,000 frames. Budget-limited results
are labeled incomplete; narrow the target, proposal or dates before retrying.
Choose **Quick preview** to deliberately cap retrieval (up to 10,000 frames);
truncated previews are labeled incomplete. A limit saved by an older version does
not enable preview mode: the new scope must be selected explicitly.

Results render 200 frames per display page. Selections survive Previous/Next,
and **Download selected** includes selected frames from every display page. Group
checkboxes select only the displayed frames. Search settings persist in the
browser; large result sets remain in memory only for the current visit and must
be searched again after returning. Small results still restore as before. Whole
request downloads retain their existing safety limits.

### LCO scheduling strategies and automatic recovery

The schedule page previews each independent request and the sum of its window
lengths before **Create drafts → Check settings → Submit**. **Overlapping**
keeps the full length and shifts successive requests by the selected number of
minutes. **Chunked** divides each selected window (or relay leg) into equal
pieces and adds the specified padding around every piece. The pieces are
disjoint before padding; padded requests can overlap and spend additional time.
Each request still goes through observability clipping and the LCO dry-run.

**Auto-resubmit dropped observations** is off by default. Enable it for newly
drafted requests and set a minimum fraction of the original window and/or a
minimum number of minutes. Every positive threshold must be met; both zero
means off. Recovery requires one REPEAT_EXPOSE configuration in a single-request
group, the submitter's saved personal token, `MUSCAT_LCO_ALLOW_SUBMIT=1`, and an
administrator-configured proposal budget, for example:

```bash
MUSCAT_LCO_RESCUE_BUDGET_MINUTES='{"LCO2026B-001":120}'
```

The budget is cumulative across users and restarts, measured conservatively in
replacement-window minutes. Reserved and uncertain attempts consume it too;
raising it is an explicit configuration change. The monitor table shows
per-proposal automatic submission counts and reservations, replacement links,
and reasons a request was not replaced. Each original can produce at most one
replacement; replacements do not themselves opt into recovery.

The monitor reads request-scoped observation history and defers while LCO has a
pending or running observation. Canceled observations do not trigger recovery;
NOT_ATTEMPTED observations qualify only after their recorded end. A pending
original is preserved if its full duration plus setup fits any remaining
observable window. Recovery requires a pinned site so this check covers the
original's allowed location, and opting in without a pinned site or with
`configuration_repeats` other than 1 is rejected when the request is built,
dry-run, or submitted. Each remaining original window is checked for
observability on its own: a window confirmed to have no observable time is
skipped, but any calculation error stops recovery. The replacement uses the
largest observable piece of any remaining window. It excludes known exposure time, retains the
original target and constraints, checks IPP, and never extends the original
window or observing duration.

The replacement is submitted, durably recorded, and registered for monitoring
before the original is canceled. If the original is now scheduled or running,
both are preserved and the submitter receives a private duplicate-risk notice.
Cancellation failures are retried at most once per five minutes. Completed or
canceled originals are never canceled again. Before submission, completed or
canceled requests/groups are never replaced, including portal cancellations.

The [LCO API reference](https://developers.lco.global/#data-format-definition)
does not expose another proposal's conflicting observation through telescope
states. Recovery therefore reacts to dropped observations, not an inferred
conflict span. Verified conflict spans can be handled by the pure window
calculator, but the monitor does not invent them. The upstream
[request observation endpoint](https://github.com/observatorycontrolsystem/observation-portal/blob/main/observation_portal/requestgroups/viewsets.py)
and [state transitions](https://github.com/observatorycontrolsystem/observation-portal/blob/main/observation_portal/common/state_changes.py)
show that failed observations can already be rescheduled by LCO while their
request remains pending. Checks immediately before replacement reduce that race;
this remains best-effort scheduling, not a guarantee of telescope time.

A durable reservation and unique replacement name precede submission. Confirmed
validation/auth rejection releases the budget but retains the one-attempt record.
A timeout, server error, or crash never causes a second submission. Recovery
searches the submitter's proposal for that exact name and verifies the full
submitted payload before registering a discovered replacement. Missing,
ambiguous, or incomplete search results retain the reservation for manual
reconciliation. Reconciliation searches start five minutes after the attempt and
then back off exponentially to once a day, when the submitter is asked to
resolve the attempt manually; the budget stays reserved throughout. Legacy attempts without a unique name also require manual
reconciliation. Accepted replacements remain charged even if cleanup fails.

Private in-app notices report uncertain outcomes, rejection, registration or
cleanup failures, and successful recovery. Notices are durably deduplicated.
Pending reconciliation is swept even when the original's monitoring has ended,
and its tracking cannot be deleted until reconciliation completes.

Restart the web service after deployment to load the new HTML/JavaScript;
Python `--reload` does not watch templates.
