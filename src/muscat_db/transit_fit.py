"""Helpers for the Transit Fit page: manage config generation (fit.yaml, sys.yaml),
run the transit-fit pipeline, poll logs, and return outputs/plots.
"""
from __future__ import annotations

from collections.abc import Callable
import csv
import datetime
import json
import logging
import math
import os
import pathlib
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import IO
import yaml

from muscat_db import jobs, database, rediff
from muscat_db._optimize_helper import DONE_MARKER as _OPTIMIZE_DONE_MARKER
from muscat_db.job_store import (
    abandon_claimed_launch,
    begin_claimed_launch,
    current_instance_id,
    current_owner,
    finish_claimed_launch,
    get_job_store,
    is_launching,
    mark_claimed_launch,
)
from muscat_db.job_limits import JobLimitExceeded, claim_caps, claim_caps_for_row, enqueue_caps, full_job_cap, limit_refusal, params_with_running_cap
from muscat_db import __meta__, __muscatdb_version__, __version__
from muscat_db.instruments import EXTERNAL_INSTRUMENT, INSTRUMENTS
from muscat_db.photometry import (
    output_base, valid_date, _conda_env_python, _tail, _to_float, _get_error_desc,
    SINISTRO_SITES, MULTISITE_INSTRUMENTS, MULTISITE_SITES,
    MULTISITE_MODES, _TELESCOPE_PREFIX, timer_conda_env,
)
from muscat_db.cache import register_cache
from muscat_db.engine_identity import require_selected_env, version_probe

_REPO_ROOT = pathlib.Path(__file__).parent.parent.parent.resolve()
logger = logging.getLogger(__name__)

_TIMER_VERSION: str | None = None
_TIMER_VERSION_LOCK = threading.Lock()


def _timer_version() -> str:
    """Return the installed timer package version, cached after first lookup."""
    global _TIMER_VERSION
    if _TIMER_VERSION is not None:
        return _TIMER_VERSION
    with _TIMER_VERSION_LOCK:
        if _TIMER_VERSION is not None:
            return _TIMER_VERSION
        timer_py = _conda_env_python(timer_conda_env())
        if timer_py is None:
            _TIMER_VERSION = "unknown"
        else:
            try:
                result = subprocess.run(
                    [timer_py, "-c", version_probe(("timer",))],
                    capture_output=True, text=True, timeout=10,
                )
                _TIMER_VERSION = result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "unknown"
            except Exception:
                _TIMER_VERSION = "unknown"
    return _TIMER_VERSION


def _write_log_banner(
    logf: IO,
    cmd: list[str],
    options: dict | None = None,
    narrowband_aliases: list[tuple[str, str]] | None = None,
    covariate_drops: dict[str, dict[str, str]] | None = None,
    transit_center_priors: dict | None = None,
) -> None:
    """Write a versioned startup header then the command line and parsed args to *logf*.

    This is the very first content written to every timer-fit.log so that
    each run is clearly stamped with the muscat-db version and wall-clock time.

    ``narrowband_aliases``, when non-empty, is the list returned by
    :func:`_write_fit_inputs` -- pairs of (narrow-band filter, broadband it
    borrows limb darkening from). Surfaced here so the caveat is visible on
    the transit-fit page's live log for every narrow-band run, not just
    buried in fit.yaml.

    ``covariate_drops`` maps each light curve to the covariates
    :func:`_copy_lightcurve_for_timer` left out of the fit and why (see
    :func:`covariate_drops`), so the fitted model is stated on the live log.
    """
    separator = "=" * 60
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    logf.write(f"{separator}\n")
    logf.write(f"muscat-db v{__version__}  |  timer-fit v{_timer_version()}  |  {now_utc}\n")
    logf.write("command: transit-fit\n")
    logf.write(f"{separator}\n\n")
    logf.write(f"$ {shlex.join(cmd)}\n\n")

    if options is not None:
        logf.write("--- options ---\n")
        for k, v in sorted(options.items()):
            if (k == "stellar_ref" or k.startswith("pl_ref")) and isinstance(v, str) and v:
                val = re.sub(
                    r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                    lambda m: f"{re.sub(r'<[^>]+>', '', m.group(2))} ({m.group(1)})",
                    v
                )
                val = re.sub(r'<[^>]+>', '', val)
                logf.write(f"  {k}: {val!r}\n")
            else:
                logf.write(f"  {k}: {v!r}\n")
        logf.write("\n")

    defaulted = defaulted_prior_widths(options) if options else []
    if defaulted:
        logf.write("--- priors with no uncertainty entered (default width used) ---\n")
        for planet, param, width in defaulted:
            logf.write(f"  {planet}: {param} width {width:g} (default)\n")
        logf.write("\n")

    if transit_center_priors:
        logf.write("--- transit-center priors (BJD) ---\n")
        for planet, prior in transit_center_priors.items():
            if prior["fixed"]:
                logf.write(f"  {planet}: fixed at {prior['center_bjd']:.6f}\n")
            else:
                logf.write(f"  {planet}: Uniform [{prior['lower_bjd']:.6f}, "
                           f"{prior['upper_bjd']:.6f}], center {prior['center_bjd']:.6f}, "
                           f"full width {prior['full_width_days']:.6f} d\n")
                # Runs recorded before the width could follow the ephemeris
                # have none of the keys below.
                sigma = prior.get("sigma_days")
                if sigma:
                    how = (f"set as {prior['n_sigma']:g} sigma" if prior.get("mode") == "sigma"
                           else "set directly")
                    logf.write(f"    width {how}; propagated 1 sigma {sigma:.6f} d "
                               f"at epoch {prior['epoch_number']}; the prior reaches "
                               f"{prior['half_width_sigma']:.3g} sigma either side\n")
                if prior.get("narrow"):
                    logf.write(f"    WARNING: the prior reaches less than {TC_WARN_NSIGMA:g} sigma "
                               "either side of the predicted center, so the transit may "
                               "fall outside it\n")
        logf.write("\n")

    if narrowband_aliases:
        logf.write("--- narrow-band limb darkening ---\n")
        logf.write(
            "NOTE: Claret's limb-darkening tables have no narrow-band entries, so "
            "each narrow-band filter below is fit using its co-located broadband's "
            "limb-darkening coefficients:\n"
        )
        for narrow, broad in narrowband_aliases:
            logf.write(f"  {narrow} -> using '{broad}' broadband limb darkening\n")
        logf.write("\n")

    if covariate_drops:
        logf.write("--- covariates dropped ---\n")
        logf.write(
            "NOTE: these requested covariates are not in the fit, because timer "
            "cannot use an empty, constant or duplicate column:\n"
        )
        for lc, drops in covariate_drops.items():
            for col, reason in drops.items():
                logf.write(f"  {lc}: {col} ({reason})\n")
        logf.write("\n")


def fit_output_dir(inst: str, date: str, target: str, run_id: str | None = None) -> pathlib.Path:
    """Return a transit-fit output directory confined below the timer root.

    Spaces are removed from the target directory component. ``ValueError`` is
    raised for an empty target or one containing ``..``, ``/``, or ``\\``.

    When ``run_id`` is given, the fit is isolated in a per-run subdirectory
    ``{target}/{run_id}/`` so distinct runs (different site/mode/run-name) never
    overwrite each other. ``run_id=None`` reproduces the legacy ``{target}/``
    path so pre-existing fits keep resolving.
    """
    base = pathlib.Path(
        os.environ.get("MUSCAT_TIMER_DIR", str(pathlib.Path.home() / "ql" / "timer"))
    ).expanduser().resolve(strict=False)
    parts = [base, inst, date, _target_dir_name(target)]
    if run_id:
        parts.append(_run_dir_name(run_id))
    path = pathlib.Path(*[str(p) for p in parts]).resolve(strict=False)
    try:
        path.relative_to(base)
    except ValueError as exc:
        raise ValueError("invalid target") from exc
    return path


# Run-id / path-segment helpers and the run-id join live in muscat_db.jobs so
# photometry and transit-fit share one implementation (audit C1). Re-exported
# here under their historical names for callers and tests.
_target_dir_name = jobs.target_dir_name
_run_dir_name = jobs.run_dir_name
slugify_run_name = jobs.slugify_run_name
build_run_id = jobs.build_run_id


def log_path(inst: str, date: str, target: str, run_id: str = "") -> pathlib.Path | None:
    try:
        rdir = fit_output_dir(inst, date, target, run_id or None)
    except ValueError:
        return None
    p = rdir / "timer-fit.log"
    return p if p.is_file() else None


# The in-memory job record and the finalizing state machine are shared with
# photometry via muscat_db.jobs (audit C1). ``TransitFitJob`` keeps its name.
TransitFitJob = jobs.PipelineJob

_FIT_JOBS: dict[str, TransitFitJob] = {}
_FIT_LOCK = threading.Lock()
# See photometry._MAX_FULL_JOBS: 0 disables full runs so a secondary instance
# never competes with production for the shared host.
_MAX_FULL_JOBS = full_job_cap()
# See photometry._MAX_TEST_JOBS: test runs take no durable slot, so they need a
# ceiling of their own to stay bounded.
_MAX_TEST_JOBS = max(1, int(os.environ.get("MUSCAT_MAX_TEST_JOBS", "4")))

# Finalizing grace-window settings (env-tunable), mirroring photometry so the
# transit-fit live log keeps streaming the worker output timer emits after the
# tracked parent exits, instead of freezing at parent-exit (audit C1). timer has
# no partial-failure concept, so a zero exit is always ``done``.
_FINALIZE_GRACE_S = int(os.environ.get("MUSCAT_FIT_FINALIZE_GRACE_S", 8))
_FINALIZE_GRACE_TERMINAL_S = int(os.environ.get("MUSCAT_FIT_FINALIZE_GRACE_TERMINAL_S", 2))
# Result lines logged once a fit has completed (timer-fit for full runs, the
# optimize-only helper for test runs); remaining writes are teardown.
_TERMINAL_LOG_MARKERS = ("Timer-fit completed successfully", _OPTIMIZE_DONE_MARKER)


def _finalize_config() -> jobs.FinalizeConfig:
    """Build the finalizing config from the current module-level settings (per
    call, so the env-tunable values stay overridable at runtime)."""
    return jobs.FinalizeConfig(
        grace_s=_FINALIZE_GRACE_S,
        grace_terminal_s=_FINALIZE_GRACE_TERMINAL_S,
        terminal_markers=_TERMINAL_LOG_MARKERS,
        partial_failure_marker=None,
    )


def _count_running_full() -> int:
    """Number of currently-running full (non-test) transit fit jobs."""
    return jobs.count_running_full(_FIT_JOBS)


def _count_running_test() -> int:
    """Number of currently-running test transit fit jobs."""
    return jobs.count_running_test(_FIT_JOBS)


def fit_job_key(inst: str, date: str, target: str, run_id: str = "") -> str:
    """Return a job key using the validated target directory name.

    When ``run_id`` is set the key is run-scoped so distinct runs of the same
    target are independent jobs; an empty ``run_id`` reproduces the legacy key.
    """
    base = f"{inst}/{date}/{_target_dir_name(target)}"
    return f"{base}/{run_id}" if run_id else base


def csv_site_mode(name: str, inst: str = "sinistro") -> tuple[str | None, str | None, str | None]:
    """``(site, telescope, canonical_mode)`` parsed from a multi-site
    instrument's (sinistro/sbig/qhy600) lightcurve CSV name.

    Mirrors prose ``build_stem``: the LCO site is an ``_<site>_`` token, the
    physical telescope is an ``_tel<NN>_`` token right after it (a TELESCOP
    header value compacted, e.g. ``'1m0-05'`` -> ``'tel05'``, ``'0m4-06'`` ->
    ``'tel06'``), and the readout mode is the trailing ``_full`` token
    (``full_frame``; absence means the instrument's default mode).
    ``site``/``telescope`` are ``None`` when their token is absent.
    """
    stem = name[:-4] if name.lower().endswith(".csv") else name
    inst_modes = MULTISITE_MODES.get(inst)
    mode = inst_modes[0] if inst_modes else "central_2k_2x2"
    if stem.endswith("_full"):
        mode = "full_frame"
        stem = stem[:-5]
    tokens = stem.lower().split("_")
    inst_sites = MULTISITE_SITES.get(inst, SINISTRO_SITES)
    site = next((t for t in tokens if t in inst_sites), None)
    tel_prefix = _TELESCOPE_PREFIX.get(inst, "1m0")
    telescope = next(
        (f"{tel_prefix}-{t[3:]}" for t in tokens if t.startswith("tel") and t[3:].isdigit()),
        None,
    )
    return site, telescope, mode


def selected_site_mode(inst: str, csv_names: list[str]) -> tuple[str, str, str]:
    """Derive ``(site_token, telescope_token, mode_token)`` for a run from its
    selected CSVs.

    Single shared value -> that value; more than one -> ``mixed`` (mixing is
    allowed); none / not a multi-site instrument -> ``""``. Used to compose
    the run id.
    """
    if inst not in MULTISITE_INSTRUMENTS or not csv_names:
        return "", "", ""
    parsed = [csv_site_mode(n, inst) for n in csv_names]
    sites = {s for s, _tel, _m in parsed if s}
    telescopes = {tel for _s, tel, _m in parsed if tel}
    modes = {m for _s, _tel, m in parsed if m}
    site = next(iter(sites)) if len(sites) == 1 else ("mixed" if sites else "")
    telescope = next(iter(telescopes)) if len(telescopes) == 1 else ("mixed" if telescopes else "")
    mode = next(iter(modes)) if len(modes) == 1 else ("mixed" if modes else "")
    return site, telescope, mode


def validate_no_duplicate_datasets(
    inst: str,
    date: str,
    csvs: list[pathlib.Path],
    fixed_params: set[str] | None = None,
) -> str | None:
    """Ensure no selected lightcurves represent the same physical dataset (site, telescope, mode, band).

    ``fixed_params``, when given, is also checked against narrow-band data:
    see the narrow-band/u_star block below. Callers that only care about
    duplicate detection (most existing tests) can omit it.
    """
    seen_keys = set()
    mapped_bands = []
    for c in csvs:
        parts = c.name.split(f"_{inst}_")
        raw_band = parts[1].split(f"_{date}")[0] if len(parts) > 1 else "gp"
        mapped_band = _normalize_band(raw_band)
        mapped_bands.append(mapped_band)
        site, telescope, mode = csv_site_mode(c.name, inst)
        key = (site or "", telescope or "", mode or "", mapped_band)
        if key in seen_keys:
            if inst in MULTISITE_INSTRUMENTS:
                site_str = f" (site: {site})" if site else ""
                telescope_str = f" (telescope: {telescope})" if telescope else ""
                mode_str = f" (mode: {mode})" if mode else ""
                return f"Multiple lightcurves selected for the same dataset: band '{mapped_band}'{site_str}{telescope_str}{mode_str}. Please select only one run."
            else:
                return f"Multiple lightcurves selected for the same band '{mapped_band}'. Please select only one run."
        seen_keys.add(key)

    # A narrow-band filter borrows its Claret limb-darkening coefficients from
    # its co-located broadband (see _CLARET_BAND_ALIAS / _claret_band). If that
    # broadband is *also* selected in this run, _write_fit_inputs' collision
    # guard leaves the narrow band unmapped rather than silently merging two
    # physically distinct filters under one shared prior -- which reproduces
    # the original "band must be one of: ..." crash this function exists to
    # prevent, except now buried in timer-fit.log with no explanation. Reject
    # the combination here instead, at submit time, with a message that names
    # the real problem.
    present_broadbands = {b for b in mapped_bands if b in ("g", "r", "i", "z")}
    for narrow in mapped_bands:
        broad = _claret_band(narrow)
        if broad != narrow and broad in present_broadbands:
            return (
                f"Cannot fit '{narrow}' and '{broad}' in the same run: narrow-band limb "
                f"darkening is borrowed from the broadband, so both would share one prior. "
                f"Select one."
            )

    # A broadband Claret coefficient held exactly fixed is a defensible
    # approximation: one ground-based transit rarely constrains limb darkening
    # on its own, so theory beats what the data can say. That argument breaks
    # for narrow-band data, because the theory value is for a different
    # filter -- the borrowed coefficient is not measured for this band at all.
    # With 'u_star' fixed, timer holds it at that borrowed value as exact
    # truth rather than letting it vary, and limb darkening correlates with
    # transit depth, so the error silently propagates into Rp/R*. Refuse at
    # submit instead of letting it through quietly: silently unchecking the
    # box would override what the user explicitly asked for. (A uniform prior
    # over u_star, seeded from the borrowed Claret value, would be a better
    # long-term fix than either extreme -- timer's get_priors already supports
    # u_star_prior='uniform' -- but muscat-db does not expose that control yet;
    # that is future work, not this guard's job.) Per john-livingston's review
    # on #138 (https://github.com/muscat-team/muscatdb/pull/138#pullrequestreview-5096974803).
    if fixed_params is not None and "u_star" in fixed_params:
        narrow_bands = sorted({b for b in mapped_bands if _claret_band(b) != b})
        if narrow_bands:
            return (
                f"Cannot fix 'u_star' with narrow-band data selected ({', '.join(narrow_bands)}): "
                "Claret has no narrow-band limb-darkening entries, so the fit would hold a "
                "coefficient borrowed from a different (broadband) filter as exact truth instead "
                "of letting it vary, biasing the fitted planet radius. Uncheck 'Fix u_star' "
                "before submitting."
            )
    return None


# Test runs stop after MAP optimization (no MCMC): this helper drives timer's
# API inside the timer conda env and writes the MAP plots.
_OPTIMIZE_HELPER = pathlib.Path(__file__).parent / "_optimize_helper.py"


def _fit_command(rdir: pathlib.Path, run_type: str) -> list[str]:
    """Return the command that runs a fit of *run_type* in *rdir*.

    A full run is the ``timer-fit`` CLI (optimize, then MCMC). A test run is the
    optimize-only helper: a quick visual check of the entered parameters using
    the MAP solution, without sampling.
    """
    if run_type != "test":
        return [*_timer_prefix(), "-v", str(rdir)]
    env = timer_conda_env()
    conda_py = _conda_env_python(env)
    if conda_py:
        return [conda_py, "-u", str(_OPTIMIZE_HELPER), str(rdir)]
    if shutil.which("conda"):
        return ["conda", "run", "-n", env, "--no-capture-output",
                "python", "-u", str(_OPTIMIZE_HELPER), str(rdir)]
    return ["python", "-u", str(_OPTIMIZE_HELPER), str(rdir)]


def _timer_prefix() -> list[str]:
    """Resolve how to invoke the timer-fit tool, using the timer conda env."""
    env = timer_conda_env()
    conda_py = _conda_env_python(env)
    require_selected_env("timer", conda_py)
    if conda_py:
        timer_fit_path = pathlib.Path(conda_py).parent / "timer-fit"
        if timer_fit_path.is_file():
            return [str(timer_fit_path)]
        return [conda_py, "-m", "timer.fit"]

    if shutil.which("conda"):
        return ["conda", "run", "-n", env, "--no-capture-output", "timer-fit"]

    if shutil.which("timer-fit"):
        return ["timer-fit"]
    return ["timer-fit"]


# Instruments a transit fit can read light curves from: every LCO instrument,
# plus uploads from other facilities (issue #382, :mod:`muscat_db.lc_upload`).
FIT_INSTRUMENTS: tuple[str, ...] = (*INSTRUMENTS, EXTERNAL_INSTRUMENT)


def get_csv_lightcurves(inst: str, date: str, target: str) -> list[pathlib.Path]:
    """Find the CSV lightcurves outputted by the Photometry page for a target.

    Photometry now stores named runs under ``_runs/<target>/<run_id>/`` while
    older reductions wrote CSVs directly in ``<inst>/<date>/``. Transit-fit
    accepts both layouts so one-band Sinistro reductions remain selectable.
    """
    rdir = output_base() / inst / date
    if not rdir.is_dir():
        return []

    target_clean = target.replace(" ", "").replace("-", "").lower()
    inst_token = f"_{inst.lower()}_"

    def matches_lightcurve(f: pathlib.Path) -> bool:
        if f.name.startswith("_") or "summary" in f.name or "nearby_stars" in f.name:
            return False
        fname = f.name.lower()
        if inst_token not in fname:
            return False
        t_part = fname.split(inst_token, 1)[0]
        return t_part.replace("-", "") == target_clean

    search_dirs = [rdir]
    try:
        runs_root = rdir / "_runs" / _target_dir_name(target)
    except ValueError:
        runs_root = None
    if runs_root is not None and runs_root.is_dir():
        search_dirs.extend(d for d in sorted(runs_root.iterdir()) if d.is_dir())

    csvs = []
    seen: set[pathlib.Path] = set()
    for search_dir in search_dirs:
        for f in search_dir.glob("*.csv"):
            if not matches_lightcurve(f):
                continue
            resolved = f.resolve(strict=False)
            if resolved in seen:
                continue
            seen.add(resolved)
            csvs.append(f)
    return sorted(csvs, key=lambda p: (p.name, str(p.parent)))


def imported_fit_curves(inst, date, target, run):
    """Resolve only curves recorded in this staging snapshot."""
    if not os.environ.get("MUSCAT_STAGING_SOURCE_DB") or not re.fullmatch(r"production-[0-9a-f]{20}", run or ""):
        return []
    directory = fit_output_dir(inst, date, target, run)
    try:
        files = json.loads((directory / "production-import.json").read_text())["files"]
    except (OSError, ValueError, KeyError):
        return []
    return [directory / name for name in files if pathlib.Path(name).name == name
            and name.lower().endswith(".csv") and (directory / name).is_file()
            and not (directory / name).is_symlink()]


def fit_curve_candidates(inst, date, target, selected):
    curves = get_csv_lightcurves(inst, date, target)
    if selected and os.environ.get("MUSCAT_STAGING_SOURCE_DB"):
        for run in {pathlib.Path(p).parent.name for p in selected if isinstance(p, str)}:
            curves = [*curves, *imported_fit_curves(inst, date, target, run)]
    return curves


def get_target_parameters(target_name: str) -> dict:
    """Retrieve default stellar and planetary parameters from the catalog."""
    params = {
        "teff": 5778.0, "teff_unc": 100.0,
        "logg": 4.4, "logg_unc": 0.1,
        "feh": 0.0, "feh_unc": 0.1,
        "planets": "b",
        "period": 1.0, "period_unc": 0.001,
        "t0": 2450000.0, "t0_unc": 0.01,
        "dur": 0.1, "dur_unc": 0.01,
        "ror": 0.05, "ror_unc": 0.005,
        "b": 0.0, "b_unc": 0.1,
    }

    csv_path = _REPO_ROOT / "data" / "muscatdb_targets_old.csv"
    if not csv_path.exists():
        return params

    norm_target = target_name.replace("-", "").replace(" ", "").replace("_", "").upper()
    try:
        with open(csv_path, errors="replace") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                name_val = (row.get("name") or "").strip()
                norm_name = name_val.replace("-", "").replace(" ", "").replace("_", "").upper()
                if norm_target in norm_name or norm_name in norm_target:
                    # Parse stellar details
                    if row.get("Teff_GAIA_sg2"):
                        try: params["teff"] = float(row["Teff_GAIA_sg2"])
                        except ValueError: pass
                    # Parse planet period
                    if row.get("period"):
                        try: params["period"] = float(row["period"])
                        except ValueError: pass
                    elif row.get("period_sg1"):
                        try: params["period"] = float(row["period_sg1"])
                        except ValueError: pass
                    if row.get("period_error"):
                        try: params["period_unc"] = float(row["period_error"])
                        except ValueError: pass
                    elif row.get("period_error_sg1"):
                        try: params["period_unc"] = float(row["period_error_sg1"])
                        except ValueError: pass
                    # Parse planet t0
                    if row.get("t0"):
                        try: params["t0"] = float(row["t0"])
                        except ValueError: pass
                    elif row.get("t0_sg1"):
                        try: params["t0"] = float(row["t0_sg1"])
                        except ValueError: pass
                    if row.get("t0_error"):
                        try: params["t0_unc"] = float(row["t0_error"])
                        except ValueError: pass
                    elif row.get("t0_error_sg1"):
                        try: params["t0_unc"] = float(row["t0_error_sg1"])
                        except ValueError: pass
                    # Parse planet duration
                    if row.get("duration"):
                        try: params["dur"] = float(row["duration"])
                        except ValueError: pass
                    elif row.get("duration_sg1"):
                        try: params["dur"] = float(row["duration_sg1"])
                        except ValueError: pass
                    if row.get("duration_error_sg1"):
                        try: params["dur_unc"] = float(row["duration_error_sg1"])
                        except ValueError: pass
                    # Parse planet ror
                    if row.get("Rp_sg1"):
                        try: params["ror"] = float(row["Rp_sg1"])
                        except ValueError: pass
                    # Parse planet b
                    if row.get("Rs_a"):
                        try: params["b"] = float(row["Rs_a"])
                        except ValueError: pass
                    break
    except Exception:
        logger.debug("failed to read default target parameters for %s", target_name, exc_info=True)

    return params


# Parameters the user may hold fixed during the fit (the "Fixed Parameters"
# checkboxes in the fitting configuration form).
_FIXABLE_PARAMS = {"t0", "period", "dur", "u_star", "b", "ror"}
# muscat-db's own default when the form sends no "fixed" list at all (fresh
# page load, or a client that omits the key). Matches the checkboxes that
# ship pre-checked in transit_fit.html.
_DEFAULT_FIXED_PARAMS: tuple[str, ...] = ("period", "u_star")


# Prior width written to sys.yaml when a Gaussian prior is entered as a mean
# with no uncertainty, per planet parameter, in the parameter's own units
# (days for period and duration). t0 is not here: timer samples it from the
# Uniform transit-center prior (tc_pred, tc_pred_unc), whatever sys.yaml says.
PRIOR_WIDTH_DEFAULTS = {"period": 0.001, "dur": 0.01, "ror": 0.005, "b": 0.1}
# The t0 uncertainty written to sys.yaml when none is entered. timer does not
# use it for the sampled t0, so it is not reported as a prior width.
SYS_T0_UNC_DEFAULT = 0.01


def defaulted_prior_widths(options: dict | None) -> list[tuple[str, str, float]]:
    """``(planet, parameter, width)`` for each sampled Gaussian prior that has a
    mean but no uncertainty, so the fit uses :data:`PRIOR_WIDTH_DEFAULTS`.

    Fixed parameters have no prior width, and a Uniform prior carries its own
    bounds, so neither is listed. Used to say so in the log banner (#458).
    """
    o = options or {}
    planets = [p.strip() for p in (o.get("planets") or "b").split(",") if p.strip()] or ["b"]
    first = planets[0]
    fixed = set(_resolved_fixed_params(o))
    out = []
    for p in planets:
        for param, width in PRIOR_WIDTH_DEFAULTS.items():
            if param in fixed:
                continue
            if param in _PRIOR_PARAMS and _prior_choice(o, param, p, first) == "uniform":
                continue
            if _planet_value(o, param, p, first) is None:
                continue
            raw_unc = o.get(f"{param}_unc_{p}") or (o.get(f"{param}_unc") if p == first else None)
            if str(raw_unc or "").strip() == "":
                out.append((p, param, width))
    return out


def _resolved_fixed_params(options: dict) -> list:
    """The 'fixed' parameter list timer will actually fit with.

    ``options.get("fixed")`` is ``None`` when the form sends no "fixed" key at
    all (falls back to :data:`_DEFAULT_FIXED_PARAMS`); an explicit empty list
    means the user unchecked every box and must be preserved as "nothing
    fixed", not treated as "no opinion" -- see
    test_explicit_empty_fixed_list_is_preserved.
    """
    fixed = options.get("fixed")
    return list(_DEFAULT_FIXED_PARAMS) if fixed is None else fixed


# A single planet designation token, e.g. "b" or "c".
_PLANET_TOKEN_RE = re.compile(r"^[A-Za-z]$")

# Numeric fields in "Fitting Configurations & Parameters": (key, label, rule).
#   "pos"    -> must be a finite number > 0
#   "nonneg" -> must be a finite number >= 0
#   "num"    -> any finite number
# An empty value is allowed for every field; it keeps the pipeline default.
_FIT_NUMERIC_FIELDS: list[tuple[str, str, str]] = [
    ("trim_beg",     "Trim begin (days)",    "nonneg"),
    ("trim_end",     "Trim end (days)",      "nonneg"),
    ("teff",        "Teff (K)",             "pos"),
    ("teff_unc",    "Teff uncertainty",     "pos"),
    ("logg",        "log g",                "num"),
    ("logg_unc",    "log g uncertainty",    "pos"),
    ("feh",         "[Fe/H]",               "num"),
    ("feh_unc",     "[Fe/H] uncertainty",   "pos"),
    ("period",      "Period (days)",        "pos"),
    ("period_unc",  "Period uncertainty",   "pos"),
    ("t0",          "Epoch t0 (BJD)",       "pos"),
    ("t0_unc",      "t0 uncertainty",       "pos"),
    ("dur",         "Duration (days)",      "pos"),
    ("dur_unc",     "Duration uncertainty", "pos"),
    ("ror",         "Rp/R*",                "pos"),
    ("ror_unc",     "Rp/R* uncertainty",    "pos"),
    ("b",           "Impact parameter b",   "nonneg"),
    ("b_unc",       "b uncertainty",        "pos"),
]

# Per-planet fitting parameters whose prior shape is user-selectable.
# timer applies a Gaussian prior (value ± uncertainty from sys.yaml) by default;
# listing a parameter in fit.yaml's ``uniform`` block instead switches it to a
# Uniform prior over [value - unc, value + unc]. timer fits t0 with a Uniform
# prior unconditionally, so t0 is intentionally not selectable here.
_PRIOR_PARAMS = ("period", "dur", "ror", "b")
_PRIOR_CHOICES = {"gaussian", "uniform"}
# Fallback [low, high] bounds for a Uniform parameter whose fields are left
# blank. b and ror use their physical limits (matching the GUI auto-fill);
# period and dur have no universal range, so fall back to a tight window around
# the sys.yaml defaults. Normally the GUI fills these on selecting Uniform.
_UNIFORM_DEFAULT_BOUNDS: dict[str, tuple[float, float]] = {
    "period": (0.999, 1.001),
    "dur":    (0.09, 0.11),
    "ror":    (0.0, 0.5),
    "b":      (0.0, 1.0),
}


def _prior_choice(options: dict, param: str, planet: str, first_planet: str) -> str:
    """Return the prior shape ('gaussian'|'uniform') for *param* of *planet*.

    Falls back to the unsuffixed key for the first planet (matching how the
    numeric fields broadcast), then to 'gaussian'.
    """
    raw = options.get(f"{param}_prior_{planet}")
    if raw is None and planet == first_planet:
        raw = options.get(f"{param}_prior")
    return str(raw or "gaussian").strip().lower()


def _planet_value(options: dict, key: str, planet: str, first_planet: str):
    """Return a planet's numeric field as float, or ``None`` when blank/invalid.

    Mirrors the first-planet broadcast: the unsuffixed key (e.g. ``ror``) backs
    the suffixed one (``ror_b``) only for the first planet.
    """
    raw = options.get(f"{key}_{planet}")
    if raw is None and planet == first_planet:
        raw = options.get(key)
    return _to_float(raw)


def _uniform_bounds(options: dict, param: str, planet: str, first_planet: str) -> list[float]:
    lo_default, hi_default = _UNIFORM_DEFAULT_BOUNDS[param]
    lo = _planet_value(options, param, planet, first_planet)
    hi = _planet_value(options, f"{param}_unc", planet, first_planet)
    return [lo if lo is not None else lo_default, hi if hi is not None else hi_default]


# The flare model's per-flare parameters, in the order the page shows them.
_FLARE_PARAMS = ("tpeak", "fwhm", "ampl")


def _parse_flare_rows(raw, param: str) -> tuple[list[tuple[float, float]] | None, str | None]:
    """Parse one flare field, ``value,unc`` pairs joined by ``;``, into rows.

    Returns ``(rows, None)`` or ``(None, error)``. The error names the row, so a
    typo in a table of several flares points at the right line instead of
    silently changing the number of flares.
    """
    pairs = [p.strip() for p in str(raw or "").split(";")]
    while pairs and pairs[-1] == "":
        pairs.pop()
    rows: list[tuple[float, float]] = []
    for i, pair in enumerate(pairs, start=1):
        parts = [x.strip() for x in pair.split(",")]
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None, f"flare {param} row {i} must be two numbers (value,unc or low,high)"
        a, b = _to_float(parts[0]), _to_float(parts[1])
        if a is None or b is None or not math.isfinite(a) or not math.isfinite(b):
            return None, f"flare {param} row {i} must be two numbers (value,unc or low,high)"
        rows.append((a, b))
    return rows, None


def _validate_flares(o: dict, time_range: tuple[float, float] | None) -> str | None:
    """Check the flare rows: complete, numeric, consistent counts, and ``tpeak``
    inside the light curves when *time_range* is known.

    timer sizes the model from ``tpeak`` and accepts ``fwhm``/``ampl`` either
    one per flare or as a single value shared by every flare, so the count rule
    here is the same one. A Uniform ``tpeak`` row holds ``low,high`` bounds and
    only has to overlap the data; a Gaussian mean has to lie inside it.
    """
    if o.get("include_flare") != "true":
        return None
    rows_by_param: dict[str, list[tuple[float, float]]] = {}
    priors: dict[str, str] = {}
    for param in _FLARE_PARAMS:
        prior = str(o.get(f"flare_{param}_prior") or ("uniform" if param == "ampl" else "gaussian")).strip().lower()
        if prior not in _PRIOR_CHOICES:
            return f"flare {param} prior must be gaussian or uniform"
        priors[param] = prior
        rows, err = _parse_flare_rows(o.get(f"flare_{param}"), param)
        if err:
            return err
        if not rows:
            return f"flare {param} is required when Use Flare is on (one value,unc pair per flare)"
        for i, (a, b) in enumerate(rows, start=1):
            if prior == "uniform":
                if not a < b:
                    return f"flare {param} uniform bounds (row {i}) must have low < high"
            elif b <= 0:
                return f"flare {param} uncertainty (row {i}) must be greater than 0"
            if param == "fwhm" and (b if prior == "uniform" else a) <= 0:
                return f"flare fwhm (row {i}) must be greater than 0"
        rows_by_param[param] = rows

    n_flares = len(rows_by_param["tpeak"])
    for param in ("fwhm", "ampl"):
        n = len(rows_by_param[param])
        if n not in (1, n_flares):
            return (
                f"flare {param} has {n} rows but tpeak has {n_flares}: give one {param} "
                "per flare, or a single value shared by every flare"
            )

    if time_range is not None:
        lo, hi = time_range
        for i, (a, b) in enumerate(rows_by_param["tpeak"], start=1):
            inside = (a < hi and b > lo) if priors["tpeak"] == "uniform" else (lo <= a <= hi)
            if not inside:
                return (
                    f"flare tpeak (row {i}) lies outside the selected light curves "
                    f"({lo:.5f} to {hi:.5f} BJD_TDB)"
                )
    return None


def _validate_bump_times(o: dict, time_range: tuple[float, float] | None) -> str | None:
    if o.get("include_bump") != "true":
        return None
    raw = str(o.get("bump_tcenter") or "").strip()
    if not raw:
        return None  # The writer seeds the center from the light-curve range.
    prior = str(o.get("bump_tcenter_prior") or "gaussian").lower()
    if prior not in _PRIOR_CHOICES:
        return "bump tcenter prior must be gaussian or uniform"
    for row in raw.split(";"):
        try:
            a, b = [float(v) for v in row.split(",")]
        except (ValueError, TypeError):
            return "bump tcenter requires value,unc or low,high pairs"
        if not all(math.isfinite(v) for v in (a, b)):
            return "bump tcenter must be finite"
        if (prior == "uniform" and a >= b) or (prior == "gaussian" and b <= 0):
            return "bump tcenter needs increasing bounds or positive uncertainty"
        if time_range:
            lo, hi = time_range
            inside = a < hi and b > lo if prior == "uniform" else lo <= a <= hi
            if not inside:
                return f"bump tcenter lies outside the selected light curves ({lo:.6f} to {hi:.6f} BJD_TDB)"
    return None


def lightcurve_time_range(csvs) -> tuple[float, float] | None:
    """Return the earliest and latest ``BJD_TDB`` across the light-curve CSVs.

    ``None`` when no file has readable ``BJD_TDB`` values. Callers that need
    an automatic transit-center prediction then require an explicit center.
    """
    lo = hi = None
    for path in csvs:
        try:
            with open(path, newline="") as fh:
                reader = csv.reader(fh)
                header = next(reader, None)
                if not header or "BJD_TDB" not in header:
                    continue
                col = header.index("BJD_TDB")
                for row in reader:
                    if len(row) <= col:
                        continue
                    t = _to_float(row[col])
                    if t is None or not math.isfinite(t):
                        continue
                    lo = t if lo is None or t < lo else lo
                    hi = t if hi is None or t > hi else hi
        except (OSError, csv.Error):
            continue
    return None if lo is None else (lo, hi)


def validate_flare_times(options: dict | None, csvs) -> str | None:
    """Check flare and bump timing against the selected light curves.

    Runs once the launch knows which CSVs are in the fit. Without a usable
    ``BJD_TDB`` range, skip range checks but require an explicit bump center
    when bumps are enabled, since its default cannot be inferred.
    """
    o = options or {}
    if o.get("include_flare") != "true" and o.get("include_bump") != "true":
        return None
    time_range = lightcurve_time_range(csvs)
    if time_range is None:
        if o.get("include_bump") == "true" and not str(o.get("bump_tcenter") or "").strip():
            return "bump tcenter is required when the light curves have no BJD_TDB range"
        return None
    return _validate_flares(o, time_range) or _validate_bump_times(o, time_range)


DEFAULT_TC_UNC = 0.04
# Default reach of the transit-center prior either side of the predicted
# center, in units of the propagated ephemeris uncertainty, and the reach
# below which a launch warns.
DEFAULT_TC_NSIGMA = 3.0
TC_WARN_NSIGMA = 3.0
_TC_WIDTH_MODES = ("sigma", "direct")


def propagated_center_sigma(t0_unc: float | None, period_unc: float | None,
                            epoch_number: int) -> float | None:
    """Return the 1 sigma uncertainty of a transit *epoch_number* periods from t0.

    A linear ephemeris predicts ``t0 + N * P``, so its uncertainty is
    ``sqrt(sigma_t0**2 + (N * sigma_P)**2)``. Returns ``None`` unless both
    uncertainties are finite and above zero: with either missing the result
    would understate the uncertainty and look more trustworthy than it is.
    """
    for unc in (t0_unc, period_unc):
        if unc is None or not math.isfinite(unc) or unc <= 0:
            return None
    return math.hypot(t0_unc, epoch_number * period_unc)


def _planet_text(options: dict, key: str, planet: str, first_planet: str) -> str:
    """Return a planet's text field, with the same first-planet broadcast as
    :func:`_planet_value`."""
    raw = options.get(f"{key}_{planet}")
    if raw is None and planet == first_planet:
        raw = options.get(key)
    # Only a missing value is blank. A JSON 0 or False is an explicit value
    # and must reach the caller's validation instead of becoming the default.
    return "" if raw is None else str(raw).strip()


def predict_transit_centers(options: dict | None, csvs) -> tuple[dict[str, dict], str | None]:
    """Return each planet's Uniform transit-center prior, or a user-facing error.

    Center: an explicit ``tc_pred`` wins. Otherwise the center is the transit
    of the reference epoch plus an integer number of periods nearest the middle
    of the selected light curves. A planet with neither is an error rather than
    a silent fallback to the raw epoch or the data mean.

    Width: ``tc_pred_mode`` is ``sigma`` or ``direct``. In sigma mode the prior
    reaches ``tc_pred_nsigma`` (default 3) times the propagated ephemeris
    uncertainty either side of the center. In direct mode ``tc_pred_unc`` is
    the full width in days. With no mode, an explicit ``tc_pred_unc`` means
    direct, so callers that predate the mode keep the width they send;
    otherwise the mode is sigma when the uncertainty can be propagated and
    direct with ``DEFAULT_TC_UNC`` when it cannot.

    The propagated uncertainty describes the ephemeris used to predict the
    transit, so it uses the t0 and period uncertainties whether or not the fit
    samples the period. A period entered as Uniform bounds carries no
    uncertainty, so sigma mode is unavailable for that planet.
    """
    o = options or {}
    planets = [p.strip() for p in (o.get("planets") or "b").split(",") if p.strip()] or ["b"]
    first = planets[0]
    fixed = "t0" in (o.get("fixed") or [])
    time_range = None
    priors: dict[str, dict] = {}
    for p in planets:
        epoch = _planet_value(o, "t0", p, first)
        period_is_uniform = _prior_choice(o, "period", p, first) == "uniform"
        if period_is_uniform:
            period = sum(_uniform_bounds(o, "period", p, first)) / 2
        else:
            period = _planet_value(o, "period", p, first)
        center = _planet_value(o, "tc_pred", p, first)
        if center is None:
            if time_range is None:
                time_range = lightcurve_time_range(csvs)
            if epoch is None or period is None or not period > 0 or time_range is None:
                return {}, (
                    f"planet {p} needs a transit-center prior: enter one, or give an epoch t0 "
                    "and period with light curves that have a BJD_TDB column"
                )
            middle = sum(time_range) / 2
            center = epoch + math.floor((middle - epoch) / period + 0.5) * period

        sigma = epoch_number = None
        if epoch is not None and period is not None and period > 0:
            epoch_number = math.floor((center - epoch) / period + 0.5)
            if not period_is_uniform:
                sigma = propagated_center_sigma(
                    _planet_value(o, "t0_unc", p, first),
                    _planet_value(o, "period_unc", p, first), epoch_number)

        mode = _planet_text(o, "tc_pred_mode", p, first).lower()
        if mode and mode not in _TC_WIDTH_MODES:
            return {}, f"tc_pred_mode (planet {p}) must be sigma or direct"
        raw_width = _planet_text(o, "tc_pred_unc", p, first)
        if not mode:
            mode = "sigma" if not raw_width and sigma is not None else "direct"

        n_sigma = None
        if mode == "sigma":
            if sigma is None:
                return {}, (
                    f"planet {p}: a transit-center prior width in sigma needs an uncertainty on "
                    "both the epoch t0 and the period (entered as mean,uncertainty). Enter them, "
                    "or set the full width in days instead"
                )
            raw_n = _planet_text(o, "tc_pred_nsigma", p, first)
            n_sigma = _to_float(raw_n) if raw_n else DEFAULT_TC_NSIGMA
            if n_sigma is None or not math.isfinite(n_sigma) or n_sigma <= 0:
                return {}, f"number of sigma for the transit-center prior (planet {p}) must be greater than 0"
            width = 2 * n_sigma * sigma
        else:
            # The full width is checked only here, where it is used: a value
            # left over in a sigma-mode request must not block the launch.
            width = _to_float(raw_width) if raw_width else DEFAULT_TC_UNC
            if width is None or not math.isfinite(width) or width <= 0:
                return {}, (
                    f"full width of the transit-center prior (planet {p}) must be a "
                    "number of days greater than 0"
                )

        half_width_sigma = width / 2 / sigma if sigma is not None else None
        # The relative tolerance keeps exactly 3 sigma from warning after the
        # multiply and divide above.
        narrow = (not fixed and half_width_sigma is not None
                  and half_width_sigma < TC_WARN_NSIGMA * (1 - 1e-9))
        priors[p] = {"center_bjd": center, "full_width_days": width,
                     "lower_bjd": center - width / 2, "upper_bjd": center + width / 2,
                     "fixed": fixed, "mode": mode, "n_sigma": n_sigma,
                     "sigma_days": sigma, "epoch_number": epoch_number,
                     "half_width_sigma": half_width_sigma, "narrow": narrow}
    return priors, None


def validate_fit_options(options: dict | None, time_range: tuple[float, float] | None = None) -> str | None:
    """Return a user-facing error string for invalid fitting options, else ``None``.

    Validates every field in the "Fitting Configurations & Parameters" form so
    bad input is rejected with a clear message instead of crashing the pipeline
    or writing a malformed sys.yaml. An empty field keeps the pipeline default.
    *time_range* is the light curves' ``(earliest, latest)`` BJD_TDB when known;
    it enables the timing checks shared with :func:`validate_flare_times`.
    """
    o = options or {}
    if o.get("secondary_eclipse") == "true":
        return "Secondary eclipse is not supported by timer"
    if str(o.get("fit_basis") or "duration").strip().lower() != "duration":
        return "fit_basis must be duration"
    if o.get("chunk_offset") == "true":
        threshold = _to_float(o.get("chunk_thresh", 0.02))
        if threshold is None or not math.isfinite(threshold) or threshold <= 0:
            return "Chunk threshold must be greater than 0 days"

    # Planets: comma-separated single letters (defaults to "b" when blank).
    tokens = [p.strip() for p in (o.get("planets") or "b").split(",") if p.strip()]
    if not tokens:
        return "planets is required (e.g. b or b,c)"
    if any(not _PLANET_TOKEN_RE.match(t) for t in tokens):
        return "planets must be single letters separated by commas (e.g. b or b,c)"
    if len(tokens) != len(set(tokens)):
        return "planet designations must be unique"

    # tc_pred is optional; validate only when provided.
    if str(o.get("tc_pred", "")).strip() and _to_float(o.get("tc_pred")) is None:
        return "tc_pred must be a number (BJD), or empty for auto"

    planet_keys = {"period", "period_unc", "t0", "t0_unc", "dur", "dur_unc", "ror", "ror_unc", "b", "b_unc"}

    # Validate stellar parameters (non-planet-specific)
    for key, label, rule in _FIT_NUMERIC_FIELDS:
        if key in planet_keys:
            continue
        if str(o.get(key, "")).strip() == "":
            continue  # blank -> pipeline default
        val = _to_float(o.get(key))
        if val is None or not math.isfinite(val):
            return f"{label} must be a number"
        if rule == "pos" and val <= 0:
            return f"{label} must be greater than 0"
        if rule == "nonneg" and val < 0:
            return f"{label} must be 0 or greater"

    # Validate planetary parameters for each planet. Parameters switched to a
    # Uniform prior carry [low, high] bounds (not value ± unc) in these fields,
    # so they are validated separately in the prior-shapes block below.
    for p in tokens:
        for key, label, rule in _FIT_NUMERIC_FIELDS:
            if key not in planet_keys:
                continue
            base = key[:-4] if key.endswith("_unc") else key
            if base in _PRIOR_PARAMS and _prior_choice(o, base, p, tokens[0]) == "uniform":
                continue

            pval = o.get(f"{key}_{p}")
            if pval is None and p == tokens[0]:
                pval = o.get(key)

            if pval is None or str(pval).strip() == "":
                continue

            val = _to_float(pval)
            if val is None or not math.isfinite(val):
                return f"{label} (planet {p}) must be a number"
            if rule == "pos" and val <= 0:
                return f"{label} (planet {p}) must be greater than 0"
            if rule == "nonneg" and val < 0:
                return f"{label} (planet {p}) must be 0 or greater"

    # Rp/R* is a radius ratio; reject obviously unphysical values (Gaussian mean
    # only; Uniform bounds are range-checked in the prior-shapes block).
    for p in tokens:
        if _prior_choice(o, "ror", p, tokens[0]) == "uniform":
            continue
        ror_val = o.get(f"ror_{p}")
        if ror_val is None and p == tokens[0]:
            ror_val = o.get("ror")
        if ror_val is not None:
            ror = _to_float(ror_val)
            if ror is not None and ror >= 1:
                return f"Rp/R* (planet {p}) must be less than 1"

    # Fixed parameters must be drawn from the known set.
    fixed = o.get("fixed")
    if fixed is not None:
        if not isinstance(fixed, (list, tuple)):
            return "fixed parameters must be a list"
        unknown = [str(f) for f in fixed if str(f) not in _FIXABLE_PARAMS]
        if unknown:
            allowed = ", ".join(sorted(_FIXABLE_PARAMS))
            return f"unknown fixed parameter(s): {', '.join(unknown)} (allowed: {allowed})"

    # Prior shapes. timer applies one prior shape per parameter across all
    # planets, so a parameter cannot mix Gaussian and Uniform between planets,
    # and a Uniform parameter cannot also be held fixed.
    fixed_set = {str(f) for f in (fixed or [])}
    for param in _PRIOR_PARAMS:
        choices = []
        for p in tokens:
            choice = _prior_choice(o, param, p, tokens[0])
            if choice not in _PRIOR_CHOICES:
                return f"{param} prior (planet {p}) must be gaussian or uniform"
            choices.append(choice)
        if "uniform" not in choices:
            continue
        if len(set(choices)) > 1:
            return (
                f"{param} prior must be the same for every planet "
                "(timer applies one prior shape per parameter): set all "
                "planets to gaussian or all to uniform"
            )
        if param in fixed_set:
            return f"{param} cannot be both fixed and use a uniform prior"

        # A Uniform parameter's two keys hold explicit [low, high] bounds.
        for p in tokens:
            for key, name in ((param, "low"), (f"{param}_unc", "high")):
                raw = o.get(f"{key}_{p}")
                if raw is None and p == tokens[0]:
                    raw = o.get(key)
                if raw is not None and str(raw).strip():
                    value = _to_float(raw)
                    if value is None or not math.isfinite(value):
                        return f"{param} uniform {name} bound (planet {p}) must be a number"

            lo, hi = _uniform_bounds(o, param, p, tokens[0])
            if not lo < hi:
                return f"{param} uniform bounds (planet {p}) must have low < high"
            if param in {"period", "dur"} and (lo <= 0 or hi <= 0):
                return f"{param} uniform bounds (planet {p}) must be greater than 0"
            if param == "ror" and (lo < 0 or hi > 1):
                return f"{param} uniform bounds (planet {p}) must stay within [0, 1]"
            if param == "b" and lo < 0:
                return f"{param} uniform lower bound (planet {p}) must be 0 or greater"

    if o.get("use_gp") == "true":
        for param, value_default, unc_default in (
            ("log_amp", -3.0, 2.0),
            ("log_scale", -1.0, 2.0),
        ):
            prior = str(o.get(f"gp_{param}_prior") or "gaussian").strip().lower()
            if prior not in _PRIOR_CHOICES:
                return f"GP {param} prior must be gaussian or uniform"

            values = []
            for suffix, default in (("", value_default), ("_unc", unc_default)):
                key = f"gp_{param}{suffix}"
                raw = o.get(key)
                if raw is None or str(raw).strip() == "":
                    values.append(default)
                    continue
                value = _to_float(raw)
                if value is None or not math.isfinite(value):
                    return f"GP {param}{suffix} must be a number"
                values.append(value)

            first, second = values
            if prior == "uniform" and not first < second:
                return f"GP {param} uniform bounds must have low < high"
            if prior == "gaussian" and second <= 0:
                return f"GP {param} uncertainty must be greater than 0"

    for model in ("bump", "flare"):
        if o.get(f"include_{model}") != "true":
            continue
        prior = str(o.get(f"{model}_ampl_prior") or "uniform").strip().lower()
        if prior != "uniform":
            return f"{model} ampl prior must be uniform with nonnegative bounds"
        raw = o.get(f"{model}_ampl", "")
        if not isinstance(raw, str):
            return f"{model} ampl requires low,high bounds as text"
        raw = raw.strip() or "0,10"
        for row, pair in enumerate(raw.split(";"), start=1):
            try:
                low, high = map(float, pair.split(","))
            except ValueError:
                return f"{model} ampl (row {row}) requires low,high bounds"
            if not (math.isfinite(low) and math.isfinite(high) and 0 <= low < high):
                return f"{model} ampl bounds (row {row}) must be finite with 0 <= low < high"

    err = _validate_flares(o, time_range) or _validate_bump_times(o, time_range)
    if err:
        return err

    return _validate_covariates(o)


class _SysDumper(yaml.SafeDumper):
    """Dump sys.yaml with leaf ``[value, unc]`` pairs in flow style (mappings
    stay block) and floats free of representation noise."""


def _represent_clean_float(dumper: yaml.Dumper, value: float):
    """Render a float cleanly: strip representation noise (0.0005600000000000001
    -> ``0.00056``), emit whole numbers as ints (``5475``), and keep the result
    parseable as a YAML float (no ``!!float`` tags)."""
    if value != value or value in (float("inf"), float("-inf")):
        return dumper.represent_scalar("tag:yaml.org,2002:float", repr(value))
    # Whole numbers (except 0.0) render as plain ints, e.g. teff [5475, 127].
    if value != 0 and value == int(value) and abs(value) < 1e15:
        return dumper.represent_int(int(value))

    # Shortest decimal that round-trips within float-precision tolerance.
    text = repr(value)
    for precision in range(4, 17):
        candidate = f"{value:.{precision}g}"
        if abs(float(candidate) - value) <= abs(value or 1) * 1e-12:
            text = candidate
            break
    # PyYAML tags a float "!!float" unless its text reads as a float: the
    # mantissa needs a decimal point even in exponent form (3e-05 -> 3.0e-05).
    if "e" in text or "E" in text:
        mantissa, _, exponent = text.replace("E", "e").partition("e")
        if "." not in mantissa:
            mantissa += ".0"
        text = f"{mantissa}e{exponent}"
    elif "." not in text:
        text += ".0"
    return dumper.represent_scalar("tag:yaml.org,2002:float", text)


_SysDumper.add_representer(float, _represent_clean_float)


def _normalize_band(raw: str) -> str:
    """Map a raw filter token from a light-curve filename to a band name that
    timer/limbdark understands, preserving narrow-band identity.

    Broadband Sloan filters  -> 'g' / 'r' / 'i' / 'z'
    Narrow-band Sloan filters -> 'g_narrow' / 'r_narrow' / 'i_narrow' / 'z_narrow'
    Sodium D narrow-band      -> 'Na_D'

    The previous substring matching (``'r' in 'i_narrow'``) collapsed every
    narrow band onto a broadband char, so timer saw only the unique broadbands
    and dropped the narrow bands from chromatic plots.
    """
    low = raw.strip().lower()
    # Strip site code prefix if present (e.g. cpt_, lsc_ for any multi-site
    # instrument's LCO site codes -- sinistro/sbig/qhy600's site sets overlap,
    # so the union covers all of them) so the actual filter name is extracted
    # and normalized correctly.
    all_multisite_codes = {s for sites in MULTISITE_SITES.values() for s in sites}
    for site in all_multisite_codes:
        if low.startswith(f"{site}_"):
            low = low[len(site) + 1:]
            break
    # Strip a physical-telescope prefix if present (e.g. tel05_ from a TELESCOP
    # header value compacted by prose's build_stem), which can follow the site
    # token above.
    m = re.match(r"tel[0-9]+_", low)
    if m:
        low = low[m.end():]
    # Sodium D: real tokens start with "na" (Na_D, NaD, Na). Narrow Sloan tokens
    # start with their filter letter (e.g. "i_narrow"), so this is unambiguous.
    if low.startswith("na"):
        return "Na_D"
    is_narrow = "narrow" in low or low.endswith("_nb")
    base = low[0] if low[:1] in "griz" else "g"
    return f"{base}_narrow" if is_narrow else base



def _band_sort_key(band: str) -> tuple:
    """Sort key for band display order.

    Broadband:  g → r → i → z
    Narrowband: g_narrow → Na_D → i_narrow → z_narrow
    """
    order = {
        "g": (0, 0), "r": (0, 1), "i": (0, 2), "z": (0, 3),
        "g_narrow": (1, 0), "Na_D": (1, 1), "i_narrow": (1, 2), "z_narrow": (1, 3),
    }
    return order.get(band, (9, 9))


# timer's claret_band() only Sloan-asterisks an *exact* 'g'/'r'/'i'/'z' match
# (timer/util.py SLOAN_BANDS) before calling limbdark.claret(); it has no
# notion of muscat's '_narrow' suffix convention, and limbdark's Claret+2011
# tables have no narrow-band entries at all. Treating each narrow filter's
# limb darkening as equal to its co-located broadband is muscat-db's own
# approximation, so it is applied here rather than widening timer/limbdark.
# This mirrors timer's own worked example for MuSCAT4 narrowband data
# (examples/hip67522b/fit.yaml, docs/examples.md): g_narrow/i_narrow/z_narrow
# are fit as band: g/i/z, and Na_D as band: r. Na_D (589.3nm) has no letter
# counterpart of its own: it falls inside SDSS r' (~552-691nm, effective
# 622nm) and is ~33nm from r vs ~114nm from g, matching timer's example.
_CLARET_BAND_ALIAS: dict[str, str] = {
    "g_narrow": "g", "r_narrow": "r", "i_narrow": "i", "z_narrow": "z",
    "Na_D": "r",
}


def _claret_band(band: str) -> str:
    """Map a display band (possibly narrow-band) to the band timer/limbdark
    should use for limb-darkening lookup. See :data:`_CLARET_BAND_ALIAS`."""
    return _CLARET_BAND_ALIAS.get(band, band)


# timer's ``read_afphot`` maps these three to time/flux/error and treats *every*
# remaining column as a detrending covariate (``timer/io.py`` ``read_generic``).
_TIMER_RESERVED_COLUMNS: tuple[str, ...] = ("BJD_TDB", "Flux", "Err")

# The columns that are genuinely useful as detrending vectors. This is an
# allow-list rather than a drop-list on purpose: because timer promotes any
# unrecognised column to a covariate, a new prose2 output column would otherwise
# silently join the design matrix. The one this excludes today is ``GJD_UTC``,
# a second time axis that is very nearly collinear with the ``trend`` block
# (``np.vander`` of centred time), which leaves the fit degenerate along that
# direction. ``PeakRadius(pix)`` (prose2 PR #54) is excluded too: it is constant
# for a pixel-aperture reduction and a fixed multiple of FWHM otherwise.
# prose2 names Bkg/Peak by the frame's unit: ADU for MuSCAT/MuSCAT2, electrons
# for BANZAI-reduced MuSCAT3/4, Sinistro and QHY600.
#
# The transit-fit form chooses among these by name (the ``covariates`` option).
# It can only narrow this set: a name outside it is rejected before launch, so
# no prose2 column, present or future, reaches timer unless it is listed here.
_TIMER_COVARIATE_CHOICES: dict[str, tuple[str, ...]] = {
    "Bkg": ("Bkg(ADU)", "Bkg(e-)"),
    "Peak": ("Peak(ADU)", "Peak(e-)"),
    "Airmass": ("Airmass",),
    "Dx": ("Dx(pix)",),
    "Dy": ("Dy(pix)",),
    "FWHM": ("FWHM(pix)",),
}
_TIMER_COVARIATE_COLUMNS: tuple[str, ...] = tuple(
    col for cols in _TIMER_COVARIATE_CHOICES.values() for col in cols
)


def _covariate_tokens(options: dict) -> list[str] | None:
    raw = options.get("covariates")
    if raw is None:
        return None
    return [t.strip() for t in str(raw).split(",") if t.strip()]


def selected_covariates(options: dict) -> tuple[str, ...]:
    """The covariate choices a fit asked for, in canonical order.

    An omitted option means every choice, so fits launched before the option
    existed (and API callers that do not send it) keep the full set. Unknown
    names are left to :func:`validate_fit_options`, which rejects them.
    """
    tokens = _covariate_tokens(options)
    if tokens is None:
        return tuple(_TIMER_COVARIATE_CHOICES)
    return tuple(name for name in _TIMER_COVARIATE_CHOICES if name in tokens)


def _validate_covariates(options: dict) -> str | None:
    unknown = [t for t in _covariate_tokens(options) or [] if t not in _TIMER_COVARIATE_CHOICES]
    if unknown:
        return (
            f"covariates must be chosen from {', '.join(_TIMER_COVARIATE_CHOICES)}; "
            f"got {', '.join(unknown)}"
        )
    return None

_MISSING_CELL = {"", "nan", "-nan", "none", "null", "na"}

# timer standardizes each covariate by its std. A column whose spread is within
# rounding of zero becomes 0/0 = NaN or a copy of the mean term, and one that is
# a linear copy of another (|r| = 1) makes the design matrix singular.
_CONSTANT_RTOL = 1e-9
_DUPLICATE_ABS_R = 1.0 - 1e-9


def _column_floats(body: list[list[str]], idx: int) -> list[float | None]:
    """One CSV column as floats, ``None`` where the cell is missing,
    unparsable or not finite."""
    out: list[float | None] = []
    for r in body:
        cell = r[idx].strip() if idx < len(r) else ""
        try:
            v = float(cell) if cell.lower() not in _MISSING_CELL else None
        except ValueError:
            v = None
        out.append(v if v is not None and math.isfinite(v) else None)
    return out


def _is_constant(values: list[float | None]) -> bool:
    finite = [v for v in values if v is not None]
    if len(finite) < 2:
        return False
    lo, hi = min(finite), max(finite)
    return hi - lo <= _CONSTANT_RTOL * max(abs(lo), abs(hi))


def _is_linear_copy(a: list[float | None], b: list[float | None]) -> bool:
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pairs) < 3:
        return False
    xs, ys = zip(*pairs)
    try:
        return abs(statistics.correlation(xs, ys)) >= _DUPLICATE_ABS_R
    except statistics.StatisticsError:
        return False


def _copy_lightcurve_for_timer(
    src: pathlib.Path,
    dst: pathlib.Path,
    extra_covariates: tuple[str, ...] = (),
    allowed: tuple[str, ...] = _TIMER_COVARIATE_COLUMNS,
) -> tuple[list[str], dict[str, str]] | None:
    """Copy one light-curve CSV, keeping only the columns timer should model.

    *allowed* is the set of prose2 covariate columns to keep, by default all of
    :data:`_TIMER_COVARIATE_COLUMNS`; a fit narrows it with the form's
    ``covariates`` option. *extra_covariates* are kept as well: an uploaded
    light curve's covariates (issue #382) carry the uploader's column names,
    chosen deliberately.
    Anything outside the reserved and covariate lists is dropped, as is any
    covariate that is empty for every row: timer's ``bin_df`` ends with
    ``dropna()``, so a single all-NaN column would otherwise delete every binned
    row and yield an empty fit. A covariate that is constant, or a linear copy
    of one already kept, is dropped as well (see :data:`_CONSTANT_RTOL`).

    Returns the covariate columns kept and ``{column: reason}`` for those
    dropped, so the fit record can state the model timer actually fitted.

    Falls back to a verbatim copy when the header cannot be read or does not
    look like an afphot light curve, so an unexpected format fails inside timer
    with its own error rather than here. Nothing is returned then, since the
    columns timer will use are not known.
    """
    try:
        with open(src, newline="") as fh:
            rows = list(csv.reader(fh))
    except (OSError, csv.Error):
        shutil.copy2(src, dst)
        return None

    if not rows or not all(c in rows[0] for c in _TIMER_RESERVED_COLUMNS):
        shutil.copy2(src, dst)
        return None

    header, body = rows[0], rows[1:]
    keep = []
    kept_values: list[list[float | None]] = []
    dropped: dict[str, str] = {}
    for idx, name in enumerate(header):
        if name in _TIMER_RESERVED_COLUMNS:
            keep.append(idx)
            continue
        if name not in allowed and name not in extra_covariates:
            continue
        values = _column_floats(body, idx)
        if all(v is None for v in values):
            reason = "empty"
        elif _is_constant(values):
            reason = "constant"
        elif any(_is_linear_copy(values, k) for k in kept_values):
            reason = "a linear copy of another covariate"
        else:
            keep.append(idx)
            kept_values.append(values)
            continue
        dropped[name] = reason
        logger.info("timer input %s: dropping covariate %s (%s)", src.name, name, reason)

    with open(dst, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([header[i] for i in keep])
        for r in body:
            writer.writerow([r[i] if i < len(r) else "" for i in keep])
    kept = [header[i] for i in keep if header[i] not in _TIMER_RESERVED_COLUMNS]
    return kept, dropped


class _FitInputChanged(ValueError):
    def __init__(self, path: pathlib.Path):
        super().__init__(f"{path.name} changed while preparing fit inputs. Retry the fit.")


def _input_stamp(path: pathlib.Path) -> tuple[int, int, int]:
    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise _FitInputChanged(path) from exc
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns


def _write_fit_inputs(
    rdir: pathlib.Path,
    inst: str,
    date: str,
    target: str,
    csvs: list[pathlib.Path],
    options: dict,
    site: str = "",
    mode: str = "",
    run_name: str = "",
    run_id: str = "",
    run_type: str = "",
    telescope: str = "",
) -> list[tuple[str, str]]:
    """Copy light-curve CSVs into ``rdir`` and write fit.yaml / sys.yaml.

    Returns the narrow-band -> broadband limb-darkening aliases actually
    applied (see :data:`_CLARET_BAND_ALIAS`), e.g. ``[("g_narrow", "g"),
    ("Na_D", "r")]``, so callers that log the run (:func:`start_fit`) can
    surface the approximation to the user. Empty when no narrow-band data was
    selected, or when the collision guard left it unmapped.

    Shared by :func:`start_fit` (real run directory) and :func:`compute_logp`
    (throwaway temp directory) so both build identical timer inputs from the
    form options. ``site``/``telescope``/``mode``/``run_name``/``run_id`` are
    recorded in meta.yaml so run discovery never has to parse the directory
    name.
    """
    stamps = {path: _input_stamp(path) for path in csvs}
    with tempfile.TemporaryDirectory(dir=rdir) as tmp:
        stage = pathlib.Path(tmp)
        aliases = _prepare_fit_inputs(stage, inst, date, target, csvs, options,
                                      site, mode, run_name, run_id, run_type, telescope)
        for path, stamp in stamps.items():
            if _input_stamp(path) != stamp:
                raise _FitInputChanged(path)
        _publish_fit_inputs(stage, rdir)
    return aliases


def _publish_fit_inputs(stage: pathlib.Path, rdir: pathlib.Path) -> None:
    """Replace prepared files together, restoring earlier replacements on a filesystem error."""
    files = list(stage.iterdir())
    previous = stage / ".previous"
    previous.mkdir()
    published = []
    try:
        for source in files:
            dest = rdir / source.name
            if dest.exists():
                os.link(dest, previous / dest.name)
            source.replace(dest)
            published.append(dest)
    except OSError:
        for dest in reversed(published):
            old = previous / dest.name
            if old.exists():
                old.replace(dest)
            else:
                dest.unlink()
        raise


def _prepare_fit_inputs(rdir, inst, date, target, csvs, options, site, mode, run_name, run_id, run_type, telescope):
    from muscat_db.lc_upload import upload_covariates

    covariates = selected_covariates(options)
    allowed = tuple(col for name in covariates for col in _TIMER_COVARIATE_CHOICES[name])
    covariates_fitted: dict[str, list[str]] = {}
    covariates_dropped: dict[str, dict[str, str]] = {}
    input_selections = {}
    for c in csvs:
        selection = rediff.input_selection(c, inst)
        try:
            copied = _copy_lightcurve_for_timer(c, rdir / c.name, upload_covariates(c), allowed)
        except FileNotFoundError as exc:
            if not c.exists():
                raise _FitInputChanged(c) from exc
            raise
        input_selections[c.name] = selection
        if copied is not None:
            covariates_fitted[c.name], drops = copied
            if drops:
                covariates_dropped[c.name] = drops

    # fit.yaml
    trend_val = 1 if options.get("trend", "true") == "true" else 0

    # Option parsers: the form sends every value as a string (or omits it).
    def _bool_opt(key: str, default: bool = False) -> bool:
        v = options.get(key)
        return default if v is None else v == "true"

    def _int_opt(key: str, default: int) -> int:
        try: return int(float(options.get(key) or default))
        except (TypeError, ValueError): return default

    def _float_opt(key: str, default: float) -> float:
        try: return float(options.get(key) or default)
        except (TypeError, ValueError): return default

    def _trim_opt(key: str):
        v = options.get(key)
        if v is None or str(v).strip() == "": return None
        try: return float(v)
        except (TypeError, ValueError): return None

    # Per-dataset detrending options (applied uniformly to every light curve).
    detrend = {
        "spline": _bool_opt("spline"),
        "spline_knots": _int_opt("spline_knots", 5),
        "add_bias": _bool_opt("add_bias"),
        "quadratic": _bool_opt("quadratic"),
        "clip": _bool_opt("clip"),
        "clip_nsig": _float_opt("clip_nsig", 7),
        "chunk_offset": _bool_opt("chunk_offset"),
        "chunk_thresh": _float_opt("chunk_thresh", 0.02),
        "trim_beg": _trim_opt("trim_beg"),
        "trim_end": _trim_opt("trim_end"),
    }

    # Sort CSVs by canonical band order so chromatic plots always appear
    # g→r→i→z (broadband) or g_narrow→Na_D→i_narrow→z_narrow (narrowband).
    def _csv_band(c: pathlib.Path) -> str:
        parts = c.name.split(f"_{inst}_")
        raw_band = parts[1].split(f"_{date}")[0] if len(parts) > 1 else "gp"
        return _normalize_band(raw_band)

    def _csv_band_key(c: pathlib.Path) -> tuple:
        return _band_sort_key(_csv_band(c))

    # timer uses this key as the light-curve's legend label, so it has to read
    # well in a finished figure; parsing it out of the filename produced things
    # like "g_c234578_r36.csv". The band alone is unique for every instrument
    # except sinistro, where validate_no_duplicate_datasets allows the same band
    # from a different site/telescope/mode. When a band repeats, every dataset
    # sharing it takes the distinguishing token, so the legend never mixes a
    # bare "g" with a "g_lsc" and leaves the first one ambiguous.
    ordered = sorted(csvs, key=_csv_band_key)
    repeated = {b for b in (_csv_band(c) for c in ordered)
                if sum(_csv_band(o) == b for o in ordered) > 1}

    # validate_no_duplicate_datasets allows a genuine broadband file (e.g. "g")
    # to be selected alongside its narrow-band counterpart ("g_narrow") in the
    # same run, since they are different mapped_band keys. _claret_band would
    # collapse both onto the same "g" value sent to timer, silently merging two
    # physically distinct filters under one shared limb-darkening prior and one
    # shared chromatic ror_g parameter. Only alias a narrow band when its target
    # broadband letter is not itself present as a real dataset in this run.
    present_broadbands = {b for b in (_csv_band(c) for c in ordered) if b in ("g", "r", "i", "z")}

    # Collected in canonical band order (``ordered`` already sorts that way)
    # and returned to the caller so it can tell the user their narrow-band
    # data borrowed limb darkening from a broadband filter.
    narrowband_aliases: list[tuple[str, str]] = []

    fit_data: dict = {"data": {}}
    for c in ordered:
        fname = c.name
        mapped_band = _csv_band(c)

        key = mapped_band
        if mapped_band in repeated:
            site_, telescope_, mode_ = csv_site_mode(fname)
            token = next((t for t in (telescope_, site_, mode_) if t), "")
            if token:
                key = f"{mapped_band}_{token}"
        while key in fit_data["data"]:
            key = f"{key}_{len(fit_data['data'])}"

        claret_band = _claret_band(mapped_band)
        if claret_band in present_broadbands and claret_band != mapped_band:
            claret_band = mapped_band
        elif claret_band != mapped_band and (mapped_band, claret_band) not in narrowband_aliases:
            narrowband_aliases.append((mapped_band, claret_band))

        fit_data["data"][key] = {
            "file": fname,
            "band": claret_band,
            "trend": trend_val,
            "binsize": 0.00139,
            "format": "afphot",
            **detrend,
        }

    planets_str = (options.get("planets") or "b").strip()
    planet_list = [p.strip() for p in planets_str.split(",") if p.strip()] or ["b"]
    fit_data["planets"] = "".join(planet_list)

    # Per-planet predicted transit centers. timer fits a per-planet t0
    # (shape = nplanets) seeded by tc_pred: a scalar broadcasts to all planets,
    # a list gives each planet its own center. Write a scalar for single-planet
    # fits (back-compatible) and a list when there are multiple planets.
    # Launches refuse a planet without a computable center (see
    # predict_transit_centers); this writer leaves tc_pred out in that case.
    transit_center_priors, _ = predict_transit_centers(options, csvs)
    centers = [prior["center_bjd"] for prior in transit_center_priors.values()]
    widths = [prior["full_width_days"] for prior in transit_center_priors.values()] or [DEFAULT_TC_UNC]
    if centers:
        fit_data["tc_pred"] = centers[0] if len(centers) == 1 else centers
    fit_data["tc_pred_unc"] = widths[0] if len(widths) == 1 else widths

    fit_data["chromatic"] = options.get("chromatic") != "false"
    # Run mode maps to timer's ``clobber``: "new" (start fresh) -> clobber=true,
    # "continue" (resume sampling) -> clobber=false. For backwards compatibility,
    # also check legacy "overwrite" option.
    run_mode = options.get("run_mode")
    if not run_mode:
        # Legacy support: map old "overwrite" option to clobber behavior
        if options.get("overwrite") == "true":
            run_mode = "new"
        elif options.get("overwrite") == "false":
            run_mode = "continue"
        else:
            run_mode = "new"
    fit_data["clobber"] = run_mode == "new"

    # Sampler options (timer defaults: tune/draws 2000, chains/cores 2). Full
    # runs default to 4 chains on 4 cores so all chains sample in parallel
    # (a lone core-24 server has ample headroom, and only one full fit runs
    # at a time — see _MAX_FULL_JOBS) for a more reliable r_hat convergence
    # check. A test run is optimize-only (see _fit_command) and never samples;
    # it still writes small values (tune=20, draws=20, chains=1, cores=2) so
    # its fit.yaml can never be mistaken for a full sampler configuration.
    if run_type == "test":
        fit_data["tune"] = 20
        fit_data["draws"] = 20
        fit_data["chains"] = 1
        fit_data["cores"] = 2
    else:
        fit_data["tune"] = _int_opt("tune", 2000)
        fit_data["draws"] = _int_opt("draws", 2000)
        fit_data["chains"] = _int_opt("chains", 4)
        fit_data["cores"] = _int_opt("cores", 4)

    # Model options (timer defaults: include_mean and use_custom_optimizer on).
    fit_data["include_mean"] = _bool_opt("include_mean", default=True)
    fit_data["use_custom_optimizer"] = _bool_opt("use_custom_optimizer", default=True)
    fit_data["fit_basis"] = str(options.get("fit_basis") or "duration").strip().lower()

    # Gaussian-process noise model. Only emit the ``gp`` block when enabled:
    # timer reads gp['log_amp'] etc. directly, so use_gp=true with no block
    # would KeyError. Hyperparameters are log10-space (Matern-3/2 kernel).
    fit_data["use_gp"] = _bool_opt("use_gp", default=False)
    if fit_data["use_gp"]:
        def _gp_values(param: str, value_default: float, unc_default: float) -> tuple[float, float]:
            value = _float_opt(f"gp_{param}", value_default)
            unc = _float_opt(f"gp_{param}_unc", unc_default)
            prior = str(options.get(f"gp_{param}_prior") or "gaussian").strip().lower()
            if prior == "uniform":
                return (value + unc) / 2, unc - value
            return value, unc

        log_amp, log_amp_unc = _gp_values("log_amp", 0.0, 2.0)
        log_scale, log_scale_unc = _gp_values("log_scale", -1.0, 2.0)
        gp_block: dict = {
            "log_amp": log_amp,
            "log_amp_unc": log_amp_unc,
            "log_amp_prior": str(options.get("gp_log_amp_prior") or "gaussian").strip().lower(),
            "log_scale": log_scale,
            "log_scale_unc": log_scale_unc,
            "log_scale_prior": str(options.get("gp_log_scale_prior") or "gaussian").strip().lower(),
        }
        per_dataset = [
            p for p, key in (("log_amp", "gp_per_dataset_log_amp"),
                             ("log_scale", "gp_per_dataset_log_scale"))
            if _bool_opt(key)
        ]
        if per_dataset:
            gp_block["per_dataset"] = per_dataset
        fit_data["gp"] = gp_block

    fit_data["include_bump"] = _bool_opt("include_bump", default=False)
    fit_data["chromatic_bump"] = _bool_opt("chromatic_bump", default=False)
    if fit_data["include_bump"]:
        def _bump_values(param: str, val_default: float, unc_default: float) -> tuple[float | list[float], float | list[float], str]:
            raw_val = options.get(f"bump_{param}", "")
            prior = str(options.get(f"bump_{param}_prior") or ("uniform" if param == "ampl" else "gaussian")).strip().lower()
            if param == "ampl" and not str(raw_val).strip():
                raw_val = "0,10"

            s = str(raw_val).strip()
            if not s:
                if prior == "uniform":
                    low, high = val_default - 3 * unc_default, val_default + 3 * unc_default
                    return (low + high) / 2.0, high - low, prior
                return val_default, unc_default, prior

            pairs = [p.strip() for p in s.split(";") if p.strip()]
            vals_val = []
            vals_unc = []
            for p in pairs:
                parts = [x.strip() for x in p.split(",") if x.strip()]
                if len(parts) >= 2:
                    try:
                        v, u = float(parts[0]), float(parts[1])
                        if prior == "uniform":
                            vals_val.append((v + u) / 2.0)
                            vals_unc.append(u - v)
                        else:
                            vals_val.append(v)
                            vals_unc.append(u)
                    except ValueError:
                        pass

            if not vals_val:
                if prior == "uniform":
                    low, high = val_default - 3 * unc_default, val_default + 3 * unc_default
                    return (low + high) / 2.0, high - low, prior
                return val_default, unc_default, prior

            if len(vals_val) == 1:
                return vals_val[0], vals_unc[0], prior
            return vals_val, vals_unc, prior

        span = lightcurve_time_range(csvs)
        center = sum(span) / 2 if span else 0.0
        tcenter, tcenter_unc, tcenter_prior = _bump_values("tcenter", center, 0.1)
        width, width_unc, width_prior = _bump_values("width", 0.02, 0.01)
        ampl, ampl_unc, ampl_prior = _bump_values("ampl", 10.0, 10.0)

        fit_data["bump"] = {
            "tcenter": tcenter,
            "tcenter_unc": tcenter_unc,
            "tcenter_prior": tcenter_prior,
            "width": width,
            "width_unc": width_unc,
            "width_prior": width_prior,
            "ampl": ampl,
            "ampl_unc": ampl_unc,
            "ampl_prior": ampl_prior,
        }

    fit_data["include_flare"] = _bool_opt("include_flare", default=False)
    fit_data["chromatic_flare"] = _bool_opt("chromatic_flare", default=False)
    if fit_data["include_flare"]:
        def _flare_values(param: str, val_default: float, unc_default: float) -> tuple[float | list[float], float | list[float], str]:
            raw_val = options.get(f"flare_{param}", "")
            prior = str(options.get(f"flare_{param}_prior") or ("uniform" if param == "ampl" else "gaussian")).strip().lower()
            if param == "ampl" and not str(raw_val).strip():
                raw_val = "0,10"

            s = str(raw_val).strip()
            if not s:
                if prior == "uniform":
                    low, high = val_default - 3 * unc_default, val_default + 3 * unc_default
                    return (low + high) / 2.0, high - low, prior
                return val_default, unc_default, prior

            pairs = [p.strip() for p in s.split(";") if p.strip()]
            vals_val = []
            vals_unc = []
            for p in pairs:
                parts = [x.strip() for x in p.split(",") if x.strip()]
                if len(parts) >= 2:
                    try:
                        v, u = float(parts[0]), float(parts[1])
                        if prior == "uniform":
                            vals_val.append((v + u) / 2.0)
                            vals_unc.append(u - v)
                        else:
                            vals_val.append(v)
                            vals_unc.append(u)
                    except ValueError:
                        pass

            if not vals_val:
                if prior == "uniform":
                    low, high = val_default - 3 * unc_default, val_default + 3 * unc_default
                    return (low + high) / 2.0, high - low, prior
                return val_default, unc_default, prior

            if len(vals_val) == 1:
                return vals_val[0], vals_unc[0], prior
            return vals_val, vals_unc, prior

        tpeak, tpeak_unc, tpeak_prior = _flare_values("tpeak", 0.0, 0.1)
        fwhm, fwhm_unc, fwhm_prior = _flare_values("fwhm", 0.02, 0.01)
        ampl, ampl_unc, ampl_prior = _flare_values("ampl", 10.0, 10.0)

        fit_data["flare"] = {
            "tpeak": tpeak,
            "tpeak_unc": tpeak_unc,
            "tpeak_prior": tpeak_prior,
            "fwhm": fwhm,
            "fwhm_unc": fwhm_unc,
            "fwhm_prior": fwhm_prior,
            "ampl": ampl,
            "ampl_unc": ampl_unc,
            "ampl_prior": ampl_prior,
        }

    fit_data["fixed"] = _resolved_fixed_params(options)

    # Prior shapes. The GUI sends each parameter as two keys (``ror`` /
    # ``ror_unc``); for Gaussian they are [value, unc] (written to sys.yaml), for
    # Uniform they are [low, high] bounds listed here so timer builds a uniform
    # prior. A uniform prior over a held-fixed parameter is contradictory, so
    # fixed wins.
    first_planet = planet_list[0]

    fixed_params = set(fit_data["fixed"])
    uniform_block: dict = {}
    for param in _PRIOR_PARAMS:
        if param in fixed_params:
            continue
        if _prior_choice(options, param, first_planet, first_planet) != "uniform":
            continue
        bounds = [_uniform_bounds(options, param, p, first_planet) for p in planet_list]
        # Single planet -> flat [low, high]; multiple -> per-planet [[low, high], ...].
        uniform_block[param] = bounds[0] if len(planet_list) == 1 else bounds
    if uniform_block:
        fit_data["uniform"] = uniform_block

    with open(rdir / "fit.yaml", "w") as f:
        # sort_keys=False preserves the canonical band order built above
        # (g_narrow before Na_D, etc.); safe_dump's default re-alphabetizes
        # keys, which would float capital "Na_D" ahead of lowercase "g_narrow".
        yaml.safe_dump(fit_data, f, default_flow_style=False, sort_keys=False)

    # sys.yaml
    sys_data: dict = {
        "star": {
            "teff": [float(options.get("teff") or 5778.0), float(options.get("teff_unc") or 100.0)],
            "logg": [float(options.get("logg") or 4.4), float(options.get("logg_unc") or 0.1)],
            "feh": [float(options.get("feh") or 0.0), float(options.get("feh_unc") or 0.1)],
        },
        "planets": {},
    }
    for p in [p.strip() for p in planets_str.split(",") if p.strip()]:
        def get_val(key, default):
            # An unsuffixed key belongs to the first planet only, as in
            # _planet_value. The form repeats the first planet's values
            # unsuffixed, so broadcasting them would give a later planet the
            # first planet's width instead of the advertised default.
            value = options.get(f"{key}_{p}")
            if not value and p == first_planet:
                value = options.get(key)
            return value or default

        def planet_pair(param, val_default, unc_default):
            # Uniform: derive a central [value, unc] from the [low, high] bounds
            # so sys.yaml still seeds a sensible (in-bounds) initial value; timer
            # reads the actual prior range from fit.yaml's uniform block.
            if _prior_choice(options, param, p, first_planet) == "uniform":
                lo, hi = _uniform_bounds(options, param, p, first_planet)
                return [(lo + hi) / 2, (hi - lo) / 2]
            return [float(get_val(param, val_default)), float(get_val(f"{param}_unc", unc_default))]

        sys_data["planets"][p] = {
            "period": planet_pair("period", 1.0, PRIOR_WIDTH_DEFAULTS["period"]),
            "t0": [float(get_val("t0", 2450000.0)), float(get_val("t0_unc", SYS_T0_UNC_DEFAULT))],
            "dur": planet_pair("dur", 0.1, PRIOR_WIDTH_DEFAULTS["dur"]),
            "ror": planet_pair("ror", 0.05, PRIOR_WIDTH_DEFAULTS["ror"]),
            "b": planet_pair("b", 0.0, PRIOR_WIDTH_DEFAULTS["b"]),
        }

    with open(rdir / "sys.yaml", "w") as f:
        yaml.dump(
            sys_data, f, Dumper=_SysDumper,
            default_flow_style=None, sort_keys=False,
        )

    # meta.yaml
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    meta_data = {
        "__muscatdb_version__": __muscatdb_version__,
        "__meta__": __meta__,
        "timer_version": _timer_version(),
        "created_at": now_utc,
        "instrument": inst,
        "date": date,
        "target": target,
        "site": site or "",
        "telescope": telescope or "",
        "mode": mode or "",
        "run_name": run_name or "",
        "run_id": run_id or "",
        "run_type": run_type or "",
        "transit_center_priors": transit_center_priors,
        "covariates": list(covariates),
        "input_selections": input_selections,
        "covariates_fitted": covariates_fitted,
        "covariates_dropped": covariates_dropped,
    }
    with open(rdir / "meta.yaml", "w") as f:
        yaml.safe_dump(meta_data, f, default_flow_style=False, sort_keys=False)

    return narrowband_aliases


def covariate_drops(rdir: pathlib.Path) -> dict[str, dict[str, str]]:
    """The covariates :func:`_write_fit_inputs` dropped, per light curve, as
    recorded in ``rdir/meta.yaml``; empty if none or no record."""
    try:
        meta = yaml.safe_load((rdir / "meta.yaml").read_text()) or {}
    except (OSError, yaml.YAMLError):
        logger.warning("could not read covariate drops from %s/meta.yaml", rdir, exc_info=True)
        return {}
    return meta.get("covariates_dropped") or {}


def recorded_transit_center_priors(rdir: pathlib.Path) -> dict:
    """The transit-center priors :func:`_write_fit_inputs` recorded in
    ``rdir/meta.yaml``; empty if no record."""
    try:
        meta = yaml.safe_load((rdir / "meta.yaml").read_text()) or {}
    except (OSError, yaml.YAMLError):
        logger.warning("could not read transit-center priors from %s/meta.yaml", rdir, exc_info=True)
        return {}
    return meta.get("transit_center_priors") or {}


# Path to the standalone helper run inside the `timer` conda env.
_LOGP_HELPER = pathlib.Path(__file__).parent / "_logp_helper.py"
# Building + compiling the PyMC model can take ~1 minute; allow generous margin.
_LOGP_TIMEOUT = 300


def compute_logp(inst: str, date: str, target: str, options: dict, selected_csvs: list[str] | None = None) -> dict:
    """Compute the transit model's log-probability for the given form options.

    Builds the timer model from the entered parameters and evaluates
    ``model.logp()`` at the prior point, in a throwaway directory so existing
    run products are untouched. Returns ``{"ok": True, "logp": <str>,
    "text": "logP= <value>"}`` or ``{"ok": False, "error": ...}``.
    """
    if inst not in FIT_INSTRUMENTS:
        return {"ok": False, "error": f"unknown instrument {inst!r}"}
    if not valid_date(date):
        return {"ok": False, "error": "date must be 6-digit yymmdd"}
    if not (target or "").strip():
        return {"ok": False, "error": "target is required"}
    try:
        fit_output_dir(inst, date, target)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    err = validate_fit_options(options)
    if err:
        return {"ok": False, "error": err}

    csvs = fit_curve_candidates(inst, date, target, selected_csvs)
    if not csvs:
        return {"ok": False, "error": "No photometry CSV lightcurves found for this target."}
    if selected_csvs is not None:
        selected = set(str(p) for p in selected_csvs)
        csvs = [c for c in csvs if str(c) in selected]
        if not csvs:
            return {"ok": False, "error": "No lightcurves selected for logP computation."}

    err = validate_no_duplicate_datasets(inst, date, csvs, fixed_params=set(_resolved_fixed_params(options)))
    if err:
        return {"ok": False, "error": err}

    err = validate_flare_times(options, csvs)
    if err:
        return {"ok": False, "error": err}

    _, err = predict_transit_centers(options, csvs)
    if err:
        return {"ok": False, "error": err}

    timer_py = _conda_env_python(timer_conda_env())
    if not timer_py:
        return {"ok": False, "error": "timer conda environment not found"}
    if not _LOGP_HELPER.is_file():
        return {"ok": False, "error": "logP helper script is missing"}

    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="muscat_logp_"))
    try:
        _write_fit_inputs(tmpdir, inst, date, target, csvs, options)
        try:
            proc = subprocess.run(
                [timer_py, str(_LOGP_HELPER), str(tmpdir)],
                capture_output=True, text=True, timeout=_LOGP_TIMEOUT,
                env={**os.environ, **jobs.core_pinning_env()},
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"logP computation timed out after {_LOGP_TIMEOUT}s"}

        # The helper prints a single "logP= ..." (or "logP error: ...") line
        # amid timer's own stdout noise; pick it out.
        line = next(
            (ln.strip() for ln in (proc.stdout or "").splitlines()
             if ln.strip().startswith("logP")),
            None,
        )
        if line is None:
            combined = ((proc.stdout or "") + (proc.stderr or "")).strip()
            return {"ok": False, "error": "logP computation produced no result", "detail": combined[-800:]}
        if line.startswith("logP error:"):
            return {"ok": False, "error": line[len("logP error:"):].strip() or "logP computation failed"}

        value = line.split("=", 1)[1].strip() if "=" in line else line
        return {"ok": True, "logp": value, "text": line}
    except _FitInputChanged as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _fit_reduction_exists(
    inst: str,
    date: str,
    target: str,
    run_id: str,
) -> bool:
    """Check if a transit fit output directory already exists for the given run_id."""
    try:
        rdir = fit_output_dir(inst, date, target, run_id)
    except ValueError:
        return False
    return rdir.is_dir()


def _write_fit_product(
    rdir: pathlib.Path,
    inst: str,
    date: str,
    target: str,
    csvs: list[pathlib.Path],
    options: dict,
    test_run: bool,
    user_name: str | None,
) -> None:
    """Record a transit fit's input light curves, settings, versions and
    author (#208). Each input names the photometry run its CSV came from."""
    from muscat_db import product_record

    try:
        runs_root = output_base() / inst / date / "_runs" / _target_dir_name(target)
    except ValueError:
        runs_root = None
    from muscat_db.product_visibility import pin_product_inputs

    # Pinned, so the fit stays tied to the photometry it consumed even if a
    # run of that name is replaced later (#325).
    entries = []
    for curve in csvs:
        entry = product_record.lightcurve_input(inst, date, target, curve, runs_root)
        if curve in imported_fit_curves(inst, date, target, curve.parent.name):
            entry.update(level="transit_fit", run_id=curve.parent.name)
        entries.append(entry)
    inputs = pin_product_inputs(entries)
    product_record.write_rerun_record(rdir, product_record.build_record(
        "transit_fit",
        author=user_name,
        inputs=inputs,
        settings={"options": options, "test_run": bool(test_run)},
        tool_versions={"muscat_db": __version__, "timer": _timer_version()},
    ))


def start_fit(
    inst: str,
    date: str,
    target: str,
    options: dict,
    test_run: bool = False,
    selected_csvs: list[str] | None = None,
    user_name: str | None = None,
    authorize_run: Callable[[str], None] | None = None,
) -> dict:
    """Prepare inputs and launch a transit fit using the timer-fit script.

    *authorize_run* is called with the derived run id before the run directory
    is touched; it raises to refuse a launch over a run the caller may not
    replace.

    If *selected_csvs* is given, only CSVs whose filename appears in the list
    are included (useful when the user unchecks some lightcurves in the UI).
    """
    if inst not in FIT_INSTRUMENTS:
        return {"ok": False, "error": f"unknown instrument {inst!r}"}
    if not valid_date(date):
        return {"ok": False, "error": "date must be 6-digit yymmdd"}
    if not (target or "").strip():
        return {"ok": False, "error": "target is required"}
    try:
        _target_dir_name(target)  # fail fast on a bad target name
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    # Validate the fitting configuration before touching the filesystem so bad
    # input fails fast without deleting prior run products.
    err = validate_fit_options(options)
    if err:
        return {"ok": False, "error": err}

    csvs = fit_curve_candidates(inst, date, target, selected_csvs)
    if not csvs:
        return {"ok": False, "error": "No photometry CSV lightcurves found for this target."}
    if selected_csvs is not None:
        selected = set(str(p) for p in selected_csvs)
        csvs = [c for c in csvs if str(c) in selected]
        if not csvs:
            return {"ok": False, "error": "No lightcurves selected for fitting."}

    err = validate_no_duplicate_datasets(inst, date, csvs, fixed_params=set(_resolved_fixed_params(options)))
    if err:
        return {"ok": False, "error": err}

    # A flare peak outside the data can only be checked once the light curves
    # are known, so it runs here, still before the run directory is touched.
    err = validate_flare_times(options, csvs)
    if err:
        return {"ok": False, "error": err}

    _, err = predict_transit_centers(options, csvs)
    if err:
        return {"ok": False, "error": err}

    # Identify this run: site/telescope/mode derived from the selected
    # lightcurves (mixing allowed -> "mixed"), plus the user's run-name label.
    # The run id isolates the working directory so distinct runs never
    # overwrite each other.
    run_name = str(options.get("run_name") or "").strip()
    site, telescope, mode = selected_site_mode(inst, [c.name for c in csvs])
    run_id = build_run_id(site, mode, run_name, telescope=telescope)
    if authorize_run is not None:
        authorize_run(run_id)
    try:
        rdir = fit_output_dir(inst, date, target, run_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    run_type = "test" if test_run else "full"

    # Validate run mode for full fits with existing output
    if run_type == "full":
        run_mode = options.get("run_mode")
        if not run_mode:
            # Legacy support: map old "overwrite" option to new "run_mode"
            # overwrite="true" (checked) -> run_mode="new" (start fresh)
            # overwrite="false" (unchecked) -> run_mode="continue" (resume)
            if options.get("overwrite") == "true":
                run_mode = "new"
            elif options.get("overwrite") == "false":
                run_mode = "continue"
            else:
                run_mode = "new"  # default to "new" for fresh fits

        has_results = _fit_reduction_exists(inst, date, target, run_id)
        if has_results and run_mode not in ("new", "continue"):
            return {
                "ok": False,
                "error": "fit results exist; choose 'New Fit' (start fresh) or 'Continue Sampling'",
            }

    key = fit_job_key(inst, date, target, run_id)
    params_json = json.dumps(
        {"test_run": test_run, "options": options, "selected_csvs": selected_csvs,
         "run_id": run_id, "site": site, "telescope": telescope, "mode": mode, "run_name": run_name},
        separators=(",", ":"),
    )

    with _FIT_LOCK:
        existing = _FIT_JOBS.get(key)

        # The pid file covers a fit launched by another server process, which
        # _FIT_JOBS cannot see; launching over it would truncate its log and
        # overwrite its pid file.
        if jobs.run_is_live(existing.proc if existing else None, rdir / "timer-fit.pid"):
            return {"ok": True, "key": key, "already_running": True, "run_id": run_id}

        # Test runs take no durable slot, so cap them here instead (refuse, not
        # queue: a test fit is a short interactive check).
        if run_type != "full" and _count_running_test() >= _MAX_TEST_JOBS:
            return {
                "ok": False,
                "error": f"{_MAX_TEST_JOBS} test runs are already in progress; wait for one to finish",
            }

        # A zero cap disables full fits entirely; refuse rather than queue a row
        # that can never drain (see photometry.start_run).
        if run_type == "full" and _MAX_FULL_JOBS == 0:
            return {
                "ok": False,
                "error": "full runs are disabled on this instance (MUSCAT_MAX_FULL_JOBS=0); run a test instead",
            }

        # Claim a cross-process concurrency slot for full jobs (test jobs are
        # capped above instead). Not yet claimed here just means queue below.
        # The claim registers the running row in the same transaction, so a
        # concurrent reconcile_slots never sees the slot without it (#325).
        claimed_slot = False
        launch_row = {
            "type_": "transit_fit", "inst": inst, "date": date, "target": target,
            "run_id": run_id, "run_type": run_type, "params": params_json,
            "run_name": run_name, "user_name": user_name, "started_at": time.time(),
        }
        previous = begin_claimed_launch(get_job_store(), launch_row) if run_type == "full" else None
        if run_type == "full":
            claimed_slot = get_job_store().claim_slot("transit_fit", key, _MAX_FULL_JOBS, running_row=launch_row, **claim_caps(user_name))
            if claimed_slot:
                mark_claimed_launch(launch_row)  # under _FIT_LOCK, so sync_jobs skips it until registered
        at_capacity = run_type == "full" and not claimed_slot

        # Queue full jobs when at capacity
        if at_capacity:
            try:
                get_job_store().enqueue(
                    type_="transit_fit",
                    inst=inst, date=date, target=target, run_id=run_id,
                    started_at=time.time(),
                    run_type=run_type,
                    params=params_with_running_cap(params_json, user_name),
                    run_name=run_name,
                    user_name=user_name,
                    **enqueue_caps(user_name),
                )
            except JobLimitExceeded as exc:
                return limit_refusal(exc)
            except Exception as exc:
                return {"ok": False, "error": jobs.server_fault("The job could not be queued because the job database is not writable", exc)}
            return {"ok": True, "key": key, "queued": True, "run_id": run_id}

    try:
        # Working directory
        rdir.mkdir(parents=True, exist_ok=True)

        # Preserve existing products so timer can reuse them when clobber is false.
        # When overwrite is selected, fit.yaml sets clobber=true and timer owns the
        # invalidation/replacement of its cached results.
        # Full fits always clobber — otherwise timer reuses the cached test-run
        # trace (20 draws) and exits immediately, misleading the user into thinking
        # their full-fit request was silently ignored.
        narrowband_aliases = _write_fit_inputs(
            rdir, inst, date, target, csvs, options,
            site=site, telescope=telescope, mode=mode, run_name=run_name, run_id=run_id,
            run_type=run_type)
        _write_fit_product(rdir, inst, date, target, csvs, options, test_run, user_name)

        # Clear cached outputs so the next page load reads fresh results from disk.
        _fit_outputs_cache.clear()

        # Launch process: timer-fit for a full run, the optimize-only helper
        # (no MCMC) for a test run.
        cmd = _fit_command(rdir, run_type)
        log_path = rdir / "timer-fit.log"
        logf = open(log_path, "w")
        _write_log_banner(logf, cmd, options, narrowband_aliases, covariate_drops(rdir),
                          recorded_transit_center_priors(rdir))
        logf.flush()

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(rdir),
                stdout=logf,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
                # Core pinning (architecture issue #51, 2.4): no-op unless
                # MUSCAT_JOB_MAX_THREADS is configured.
                env={**os.environ, **jobs.core_pinning_env()},
            )
            try:
                with open(rdir / "timer-fit.pid", "w") as pidf:
                    pidf.write(str(proc.pid))
            except Exception:
                logger.debug("failed to write timer-fit.pid in %s", rdir, exc_info=True)
        except (FileNotFoundError, OSError) as exc:
            if claimed_slot:
                abandon_claimed_launch(get_job_store(), "transit_fit", key, launch_row, f"Failed to launch: {exc}", previous=previous)
            logf.write(f"\nfailed to launch fitting: {exc}\n")
            logf.close()
            return {"ok": False, "error": jobs.server_fault("The server could not start the transit fit", exc)}
    except _FitInputChanged as exc:
        if claimed_slot:
            abandon_claimed_launch(get_job_store(), "transit_fit", key, launch_row, str(exc), previous=previous)
        return {"ok": False, "error": str(exc)}
    except BaseException:
        if claimed_slot:
            abandon_claimed_launch(get_job_store(), "transit_fit", key, launch_row, "Launch failed before the process started", previous=previous)
        raise

    try:
        with _FIT_LOCK:
            _FIT_JOBS[key] = TransitFitJob(
                key=key, inst=inst, date=date, target=target,
                cmd=cmd, proc=proc, logf=logf, log_path=log_path,
                run_type=run_type, run_id=run_id, site=site, telescope=telescope, mode=mode, run_name=run_name,
            )
            # Record new job in the database
            get_job_store().save(
                type_="transit_fit",
                inst=inst,
                date=date,
                target=target,
                run_id=run_id,
                state="running",
                returncode=None,
                elapsed=0,
                started_at=_FIT_JOBS[key].started_at,
                run_type=run_type,
                params=params_json,
                run_name=run_name,
                user_name=user_name,
                owner=current_owner(),
                instance_id=current_instance_id(),
            )
    finally:
        if claimed_slot:
            finish_claimed_launch(launch_row)

    return {"ok": True, "key": key, "run_id": run_id}


def _pending_status(inst: str, date: str, target: str, run_id: str = "") -> dict | None:
    """Return a queued-job status dict if a pending DB entry exists, else None.

    A full run launched while the single full-job slot is occupied is recorded
    in the DB as ``pending`` but not added to ``_FIT_JOBS``; surface that here so the
    transit fitting page can show a "queued" state instead of silently resetting.
    """
    try:
        db_key = f"transit_fit:{fit_job_key(inst, date, target, run_id)}"
    except ValueError:
        return None
    try:
        for entry in get_job_store().all():
            if (
                entry["key"] == db_key
                and entry["type"] == "transit_fit"
                and entry["state"] == "pending"
            ):
                started = entry.get("started_at") or time.time()
                return {
                    "state": "pending",
                    "returncode": None,
                    "log": "",
                    "elapsed": round(time.time() - started),
                }
    except Exception:
        logger.debug("failed to read pending transit-fit status for %s/%s/%s/%s", inst, date, target, run_id, exc_info=True)
    return None


def _running_status(inst: str, date: str, target: str, run_id: str = "") -> dict | None:
    """Return an active running-job status dict if a running DB entry exists, else None.

    A full run launched while the single full-job slot is occupied is recorded
    in the DB as ``running``; surface that here if the process is active but not in ``_FIT_JOBS``.
    """
    try:
        db_key = f"transit_fit:{fit_job_key(inst, date, target, run_id)}"
    except ValueError:
        return None
    try:
        for entry in get_job_store().all():
            if (
                entry["key"] == db_key
                and entry["type"] == "transit_fit"
                and entry["state"] == "running"
            ):
                try:
                    rdir = fit_output_dir(inst, date, target, run_id or None)
                    lp = rdir / "timer-fit.log"
                except ValueError:
                    lp = None
                started = entry.get("started_at") or time.time()
                return {
                    "state": "running",
                    "returncode": None,
                    "log": _tail(lp) if (lp and lp.is_file()) else "",
                    "elapsed": round(time.time() - started),
                }
    except Exception:
        logger.debug("failed to read running transit-fit status for %s/%s/%s/%s", inst, date, target, run_id, exc_info=True)
    return None


def _persisted_status(inst: str, date: str, target: str, run_id: str = "") -> dict | None:
    """Return a terminal-state status dict from the DB for a job no longer in ``_FIT_JOBS``."""
    try:
        db_key = f"transit_fit:{fit_job_key(inst, date, target, run_id)}"
    except ValueError:
        return None
    try:
        for entry in get_job_store().all():  # newest-first; one row per key
            if entry["key"] != db_key or entry["type"] != "transit_fit":
                continue
            state = entry["state"]
            if state not in ("done", "error", "cancelled"):
                return None  # running/pending handled by the caller
            
            try:
                rdir = fit_output_dir(inst, date, target, run_id or None)
                lp = rdir / "timer-fit.log"
            except ValueError:
                lp = None
            
            return {
                "state": state,
                "returncode": entry.get("returncode"),
                "log": _tail(lp) if (lp and lp.is_file()) else "",
                "elapsed": round(entry.get("elapsed") or 0),
            }
    except Exception:
        logger.debug("failed to read persisted transit-fit status for %s/%s/%s/%s", inst, date, target, run_id, exc_info=True)
    return None


def job_status(inst: str, date: str, target: str, run_id: str = "") -> dict:
    """Retrieve logs and status of an active transit fitting job."""
    try:
        key = fit_job_key(inst, date, target, run_id)
    except ValueError as exc:
        return {"state": "none", "log": "", "returncode": None, "elapsed": 0, "error": str(exc)}
    with _FIT_LOCK:
        job = _FIT_JOBS.get(key)
        if job is None:
            pending = _pending_status(inst, date, target, run_id)
            if pending is not None:
                return pending
            running = _running_status(inst, date, target, run_id)
            if running is not None:
                return running
            persisted = _persisted_status(inst, date, target, run_id)
            if persisted is not None:
                return persisted
            # Check if output exists on disk
            try:
                rdir = fit_output_dir(inst, date, target, run_id or None)
                log_path = rdir / "timer-fit.log"
                if log_path.is_file():
                    # Read completed job log
                    return {"state": "done", "log": _tail(log_path), "returncode": 0, "elapsed": 0}
            except ValueError:
                pass
            return {"state": "none", "log": "", "returncode": None, "elapsed": 0}
        
        state, rc, is_terminal = jobs.resolve_job_state(job, _finalize_config())
        if is_terminal and job.state == "running":
            job.state = state
            job.returncode = rc
            job.elapsed = round(time.time() - job.started_at)
            try: job.logf.close()
            except OSError: pass
        log_path = job.log_path
        elapsed = job.elapsed if job.state not in ("running", "cancelling") and job.elapsed is not None else round(time.time() - job.started_at)

    return {
        "state": state,
        "returncode": rc,
        "log": _tail(log_path),
        "elapsed": round(elapsed),
        "run_type": job.run_type if job else "full",
    }


# Process-group kill helper lives in the shared runner (audit C1).
_kill_after = jobs.kill_after


def delete_fit(inst: str, date: str, target: str, run_id: str = "") -> dict:
    """Delete the selected run's fit results for (inst, date, target) from disk and DB.

    When *run_id* is empty (legacy single-dir run), removes the run's output
    files from the base target directory without touching named-run
    subdirectories. When *run_id* names a specific run, removes that
    subdirectory entirely. Only the matching DB job record and in-memory
    entry are cleared; other runs for the same target are preserved.
    """
    try:
        if run_id:
            rdir = fit_output_dir(inst, date, target, run_id)
        else:
            rdir = fit_output_dir(inst, date, target)
    except ValueError:
        return {"ok": False, "error": "invalid target"}

    with _FIT_LOCK:
        job = _FIT_JOBS.get(fit_job_key(inst, date, target, run_id))
    if jobs.run_is_live(job.proc if job else None, rdir / "timer-fit.pid"):
        return {"ok": False, "error": jobs.LIVE_RUN_DELETE_ERROR}

    removed = 0
    if run_id:
        # Named run subdirectory — remove the whole thing.
        if rdir.is_dir():
            try:
                shutil.rmtree(rdir)
                removed += 1
            except OSError as exc:
                logger.warning("could not delete fit run %s", rdir, exc_info=True)
                invalidate_orphan_fits()  # rmtree may have removed part of it
                return {"ok": False, "delete_failed": True,
                        "error": f"could not delete the run: {exc.strerror or exc}"}
    else:
        # Legacy single-dir run — remove output files from the base target
        # directory without removing the directory itself or named-run
        # subdirectories beneath it.
        if rdir.is_dir():
            legacy_targets = [
                rdir / "out",
                rdir / "timer-fit.log",
                rdir / "fit.yaml",
                rdir / "sys.yaml",
                rdir / "meta.yaml",
            ]
            failed = []
            for p in legacy_targets:
                try:
                    if p.is_dir():
                        shutil.rmtree(p)
                        removed += 1
                    elif p.is_file():
                        p.unlink()
                        removed += 1
                except OSError:
                    logger.warning("could not delete %s", p, exc_info=True)
                    failed.append(p.name)
            if failed:
                invalidate_orphan_fits()  # the other files are already gone
                return {"ok": False, "delete_failed": True,
                        "error": f"could not delete: {', '.join(failed)}"}

    db_key = f"transit_fit:{inst}/{date}/{_target_dir_name(target)}"
    if run_id:
        db_key = f"{db_key}/{_run_dir_name(run_id)}"
    get_job_store().delete(db_key)

    job_key = f"{inst}/{date}/{_target_dir_name(target)}"
    if run_id:
        job_key = f"{job_key}/{_run_dir_name(run_id)}"
    with _FIT_LOCK:
        _FIT_JOBS.pop(job_key, None)

    _fit_outputs_cache.clear()
    invalidate_orphan_fits()

    return {"ok": True, "count": removed}


def cancel_fit(inst: str, date: str, target: str, run_id: str = "") -> dict:
    """Terminate the running or pending fitting process."""
    try:
        key = fit_job_key(inst, date, target, run_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    store = get_job_store()
    with _FIT_LOCK:
        job = _FIT_JOBS.get(key)
        if job is None:
            # May be a pending job (in DB but not yet launched)
            db_key = f"transit_fit:{key}"
            found = [j for j in store.all() if j["key"] == db_key]
            if is_launching(db_key):
                return {"ok": False, "error": "the fit is still starting; try again in a moment"}
            if found and found[0]["state"] == "pending":
                if store.cancel_pending(db_key):
                    return {"ok": True, "key": key}
                # A worker claimed it between the read above and the write:
                # the row is running now, so leave the request its holder
                # acts on instead of overwriting the claim.
                if store.request_cancel(db_key):
                    return {"ok": True, "key": key, "requested": True}
                return {"ok": False, "error": "no job to cancel"}
            if (
                found and found[0]["state"] == "running"
                and jobs.held_by_other_instance(found[0], current_instance_id())
                and store.request_cancel(db_key)
            ):
                # A fleet worker launched it, so only that worker holds the
                # process; it acts on this request from its own sync_jobs pass.
                return {"ok": True, "key": key, "requested": True}
            return {"ok": False, "error": "no job to cancel"}
        if job.proc.poll() is not None:
            return {"ok": True, "already_finished": True}
        job.cancelled = True
        proc = job.proc
        # Immediately record cancellation in the database
        store.save(
            type_="transit_fit",
            inst=inst,
            date=date,
            target=target,
            run_id=run_id,
            state="cancelled",
            returncode=-1,
            elapsed=round(time.time() - job.started_at),
            started_at=job.started_at,
            error_desc="Cancelled by user",
            run_name=job.run_name,
        )

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except OSError:
        try: proc.terminate()
        except OSError: pass
        
    threading.Thread(target=_kill_after, args=(proc,), daemon=True).start()
    return {"ok": True, "key": key}


_fit_outputs_cache = register_cache(ttl=300.0)


def has_fit_outputs(inst: str, date: str, target: str) -> bool:
    """True when *any* transit-fit run (legacy or named) has produced outputs.

    Fits are written to either the legacy ``{target}/out/`` directory or a
    per-run ``{target}/{run_id}/out/`` subdirectory. Checking only the legacy
    layout via ``get_fit_outputs(run_id=None)`` misses every modern run and made
    the Targets/target pages report Fit status ``none`` for run-scoped fits.
    Delegates to :func:`list_fit_runs`, which enumerates both layouts and only
    counts runs that actually hold outputs.
    """
    return bool(list_fit_runs(inst, date, target))


def empty_fit_outputs() -> dict:
    """The outputs record of a run with nothing on disk.

    :func:`get_fit_outputs` fills this in; the ``/api/transit-fit/outputs``
    route returns it unchanged for a run the viewer may not see, so a hidden
    run reads exactly like a missing one.
    """
    return {
        "has_any": False,
        "plots": [],
        "systematics_plots": [],
        "summary": None,
        "detection_snr": None,
        "health": None,
        "has_log": False,
        "has_fit_yaml": False,
        "has_sys_yaml": False,
        "has_meta_yaml": False,
        "extra_files": [],
    }


# ``ror[0]`` for an achromatic fit, ``ror_<band>[0]`` per band for a chromatic
# one. Only planet index 0 is read; the band may itself contain underscores.
_ROR_ROW_RE = re.compile(r"^ror(?:_(?P<band>.+))?\[0\]$")


def _finite_float(value) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _format_with_uncertainty(value: float, unc: float, max_decimals: int = 6) -> tuple[str, str]:
    """Format ``value`` and ``unc`` for display: the uncertainty to two
    significant figures and the value to the same decimal place, never more
    than ``max_decimals`` decimals."""
    decimals = min(max_decimals, max(0, 1 - math.floor(math.log10(unc))))
    return f"{value:.{decimals}f}", f"{unc:.{decimals}f}"


def detection_snr(summary_rows: list[dict]) -> dict | None:
    """Transit detection SNR from the parsed ``summary.csv`` rows (#154).

    ``summary.csv`` carries no detection significance, so judging whether a
    fit found a transit or noise meant comparing ``ror``'s mean with its sd by
    eye. Per band the SNR is ``ror / (2 * sd)``: the depth is ``ror**2`` and
    first-order propagation gives it the fractional uncertainty ``2 * sd / ror``.
    The combined value adds the bands in quadrature because MuSCAT's bands are
    exposed simultaneously (same in-transit coverage, independent noise); for
    a single-band instrument it equals the band value.

    A band whose sd is missing, zero or not a number cannot give an SNR and is
    dropped. Returns None when no usable row exists, so a fit that never
    constrained the planet (e.g. an active star whose systematics model
    absorbed the transit) reads as unavailable rather than 0. Each band
    carries display strings (``*_text``) formatted to the precision of its
    uncertainty, since Jinja has no significant-figure filter.
    """
    bands = []
    for row in summary_rows:
        m = _ROR_ROW_RE.match(row.get("parameter", "") or "")
        if not m:
            continue
        ror = _finite_float(row.get("mean"))
        sd = _finite_float(row.get("sd", row.get("std")))
        if ror is None or sd is None or sd <= 0:
            continue
        snr = ror / (2.0 * sd)
        ror_text, sd_text = _format_with_uncertainty(ror, sd)
        bands.append({
            "band": m.group("band"),
            "ror": ror,
            "ror_sd": sd,
            "ror_text": ror_text,
            "ror_sd_text": sd_text,
            "snr": snr,
            "snr_text": f"{snr:.1f}",
        })
    if not bands:
        return None
    combined = math.sqrt(sum(b["snr"] ** 2 for b in bands))
    return {"bands": bands, "combined": combined, "combined_text": f"{combined:.1f}"}


_DIVERGENCES = re.compile(r"\b(\d+) divergences? after tuning\b", re.I)


_SAMPLED_CHAINS = re.compile(r"\bSampling (\d+) chains? for [\d,_]+ tune", re.I)


def midtime_review(health: dict) -> tuple[list[str], list[str]]:
    """Reasons to opt in to this mid-time, and missing sampler diagnostics."""
    metrics = health.get("metrics") or {}
    divergences = metrics.get("Divergences")
    rhat = metrics.get("Max R-hat")
    reasons = []
    if divergences:
        noun = "divergence" if divergences == 1 else "divergences"
        reasons.append(f"{divergences} {noun} after tuning")
    if health.get("chains") == 1:
        reasons.append("Single chain; convergence unverified")
    if rhat is not None and rhat > 1.01:
        reasons.append(f"Max R-hat {rhat:.6g} above 1.01")
    for label in ("Min bulk ESS", "Min tail ESS"):
        ess = metrics.get(label)
        if ess is not None and ess < 400:
            reasons.append(f"{label} {ess:.6g} below 400")
    unknown = [label for label in ("Max R-hat", "Divergences", "Min bulk ESS", "Min tail ESS")
               if metrics.get(label) is None]
    return reasons, unknown


def _timer_health(rdir, outputs):
    summary = outputs["summary"] or {}
    rows = summary.get("rows", [])
    snr = outputs["detection_snr"] or {}
    count = None
    chains = None
    sampling_finished = False
    optimize_only = False
    outer = rdir / "timer-fit.log"
    log = outer if outer.is_file() else rdir / "out" / "timer-fit.log"
    try:
        with log.open(errors="replace") as lines:
            for line in lines:
                if " - INFO - Output directory: " in line:
                    count = None
                    chains = None
                    sampling_finished = False
                    optimize_only = False
                if "Optimize-only test run started" in line:
                    optimize_only = True
                sampled = _SAMPLED_CHAINS.search(line)
                if sampled:
                    chains = int(sampled.group(1))
                    sampling_finished = " took " in line
                if sampling_finished and count is None and "Timer-fit completed successfully" in line:
                    count = 0
                match = _DIVERGENCES.search(line)
                if match:
                    count = int(match.group(1))
    except OSError:
        pass
    if optimize_only:
        # The optimize-only helper leaves any earlier posterior summary on disk.
        rows = []
        snr = {}
        chains = None
        count = None
    def finite_values(column):
        return (value for row in rows if (value := _finite_float(row.get(column))) is not None)

    metrics = {"Detection SNR": snr.get("combined"), "Divergences": count,
               "Max R-hat": max(finite_values("r_hat"), default=None),
               "Min bulk ESS": min(finite_values("ess_bulk"), default=None),
               "Min tail ESS": min(finite_values("ess_tail"), default=None)}
    health = {"chains": chains, "metrics": metrics}
    health["warnings"], _ = midtime_review(health)
    return health


def get_fit_outputs(inst: str, date: str, target: str, run_id: str | None = None) -> dict:
    """Check and retrieve output files, plots, and summary values from a completed run.

    The run directory's (and its ``out/`` subdir's) mtime is folded into the
    cache key so the result auto-invalidates the moment fit outputs are written
    or removed — mirroring :func:`photometry.get_photometry_status` — instead of
    lingering for up to the cache TTL after a job finishes. This keeps the
    Targets and Transit-fit pages' Fit status live and lets
    :func:`database.refresh_target_status` persist an accurate ``fit_status``.
    """
    try:
        rdir = fit_output_dir(inst, date, target, run_id or None)
    except ValueError:
        # No resolvable run dir (bad run_id / target): key on a stable sentinel;
        # the inner worker re-raises→handles the ValueError and returns "empty".
        return _get_fit_outputs_mtime(inst, date, target, run_id, -1.0)

    mtime = 0.0
    for d in (rdir, rdir / "out", rdir / "out/summary.csv", rdir / "timer-fit.log", rdir / "out/timer-fit.log"):
        try:
            mtime = max(mtime, d.stat().st_mtime)
        except OSError:
            pass
    return _get_fit_outputs_mtime(inst, date, target, run_id, mtime)


@_fit_outputs_cache
def _get_fit_outputs_mtime(
    inst: str, date: str, target: str, run_id: str | None, _cache_mtime: float
) -> dict:
    """Inner cached worker. ``_cache_mtime`` participates only in the cache key
    (see :func:`get_fit_outputs`) and is otherwise unused."""
    outputs = empty_fit_outputs()

    try:
        rdir = fit_output_dir(inst, date, target, run_id or None)
    except ValueError:
        return outputs
    out_dir = rdir / "out"

    if (rdir / "timer-fit.log").is_file():
        outputs["has_log"] = True

    if (rdir / "fit.yaml").is_file():
        outputs["has_fit_yaml"] = True

    if (rdir / "sys.yaml").is_file():
        outputs["has_sys_yaml"] = True

    if (rdir / "meta.yaml").is_file():
        outputs["has_meta_yaml"] = True

    if not out_dir.is_dir():
        return outputs

    # Show PNG plots produced by the run, sorted by name. Timer systematics
    # plots are grouped separately in the UI because there can be one per band.
    for p in sorted(out_dir.glob("*.png")):
        if p.is_file():
            try:
                st = p.stat()
                mtime = st.st_mtime
                version = str(st.st_mtime_ns)
                created_at = datetime.datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M')
            except Exception:
                version = "0"
                created_at = "Unknown"
            plot_info = {
                "file": p.name,
                "created_at": created_at,
                "version": version,
            }
            if p.name.startswith("sys-"):
                outputs["systematics_plots"].append(plot_info)
            else:
                outputs["plots"].append(plot_info)
            outputs["has_any"] = True

    # Collect any other output files for individual download (exclude plots,
    # dedicated links, and internal correlation/pickle artifacts).
    _linked = {"summary.csv"}
    for p in sorted(out_dir.iterdir()):
        if not p.is_file():
            continue
        name_lower = p.name.lower()
        if (
            p.suffix.lower() == ".png"
            or p.name in _linked
            or name_lower.endswith("-cor.csv")
            or p.suffix.lower() == ".pkl"
        ):
            continue
        outputs["extra_files"].append(p.name)
        outputs["has_any"] = True

    # Parse summary.csv
    summary_path = out_dir / "summary.csv"
    if summary_path.is_file():
        try:
            summary_rows = []
            with open(summary_path) as f:
                reader = csv.reader(f)
                headers = next(reader)  # E.g. ["", "mean", "sd", "eti89_lb", "eti89_ub", ...]
                headers[0] = "parameter"
                for row in reader:
                    if row:
                        summary_rows.append(dict(zip(headers, row)))
            if summary_rows:
                outputs["summary"] = {
                    "headers": headers,
                    "rows": summary_rows
                }
                outputs["detection_snr"] = detection_snr(summary_rows)
                outputs["has_any"] = True
        except Exception:
            logger.debug("failed to read timer summary preview from %s", out_dir / "summary.csv", exc_info=True)

    outputs["health"] = _timer_health(rdir, outputs)
    return outputs


@dataclass
class RunDescriptor:
    run_id: str
    site: str
    telescope: str
    mode: str
    run_name: str
    mtime: float
    is_legacy: bool


def _read_run_meta(d: pathlib.Path) -> dict:
    try:
        with open(d / "meta.yaml") as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _run_has_outputs(d: pathlib.Path) -> bool:
    out = d / "out"
    if not out.is_dir():
        return False
    try:
        return any(out.glob("*.png")) or (out / "summary.csv").is_file()
    except OSError:
        return False


def _parse_run_dir_name(name: str) -> tuple[str, str, str, str]:
    """Best-effort split of a run-id dir name into (site, telescope, mode, run_name).

    Used only as a fallback when meta.yaml lacks identity keys. Components are
    hyphen-joined and never themselves contain ``-``. Newer multi-site run ids
    omit the default (non-"full") mode, so a site/telescope-prefixed name
    with no explicit mode is treated as central mode. This helper has no
    instrument context, so site/mode detection uses the union across all
    multi-site instruments (safe: their site/mode code sets don't collide);
    the "central_2k_2x2" default is sinistro's specifically and may be wrong
    for a qhy600 dir name missing its mode token -- acceptable since this is
    already documented as a best-effort fallback path.
    """
    all_sites = {s for sites in MULTISITE_SITES.values() for s in sites}
    all_modes = {m for modes in MULTISITE_MODES.values() for m in modes}
    parts = name.split("-")
    site = telescope = mode = ""
    if parts and parts[0] in (all_sites | {"mixed"}):
        site, parts = parts[0], parts[1:]
    if parts and (parts[0] == "mixed" or (parts[0].startswith("tel") and parts[0][3:].isdigit())):
        telescope, parts = parts[0], parts[1:]
    if parts and parts[0] in (all_modes | {"mixed"}):
        mode, parts = parts[0], parts[1:]
    elif site or telescope:
        mode = "central_2k_2x2"
    return site, telescope, mode, "-".join(parts)


def target_fit_dates(inst: str, target: str) -> list[str]:
    """Find candidate timer nights without resolving every observation night.

    This is uncached directory discovery, not an access decision. Callers must
    still check night and product visibility before exposing any run. Resolve
    matching paths through ``fit_output_dir`` to retain its root confinement.
    """
    try:
        name = _target_dir_name(target)
        instrument = _run_dir_name(inst)
        root = pathlib.Path(os.environ.get(
            "MUSCAT_TIMER_DIR", str(pathlib.Path.home() / "ql" / "timer")
        )).expanduser().resolve(strict=False)
        base = (root / instrument).resolve(strict=False)
        base.relative_to(root)
    except ValueError:
        return []
    if not base.is_dir():
        return []
    dates = []
    for night in base.iterdir():
        if len(night.name) != 6 or not night.name.isascii() or not night.name.isdigit():
            continue
        if not (night / name).is_dir():
            continue
        try:
            fit_output_dir(inst, night.name, target)
        except ValueError:
            continue
        dates.append(night.name)
    return sorted(dates, reverse=True)


def list_fit_runs(inst: str, date: str, target: str) -> list[RunDescriptor]:
    """Enumerate the runs that exist for a target, newest-first.

    Each ``{target}/<run_id>/`` holding outputs is a run; a legacy
    ``{target}/out/`` (no run subdir) is surfaced as an ``is_legacy`` run with
    ``run_id=""``. Identity is read from each run's meta.yaml, falling back to
    splitting the dir name on ``-``.
    """
    try:
        tdir = fit_output_dir(inst, date, target)
    except ValueError:
        return []
    if not tdir.is_dir():
        return []
    runs: list[RunDescriptor] = []

    if _run_has_outputs(tdir):  # legacy single-dir run
        meta = _read_run_meta(tdir)
        runs.append(RunDescriptor(
            run_id="",
            site=str(meta.get("site") or ""),
            telescope=str(meta.get("telescope") or ""),
            mode=str(meta.get("mode") or ""),
            run_name=str(meta.get("run_name") or "") or "legacy",
            mtime=(tdir / "out").stat().st_mtime,
            is_legacy=True,
        ))

    for d in sorted(tdir.iterdir()):
        if not d.is_dir() or d.name == "out" or not _run_has_outputs(d):
            continue
        meta = _read_run_meta(d)
        if meta.get("run_id") or meta.get("run_name"):
            site = str(meta.get("site") or "")
            telescope = str(meta.get("telescope") or "")
            mode = str(meta.get("mode") or "")
            run_name = str(meta.get("run_name") or "")
        else:
            site, telescope, mode, run_name = _parse_run_dir_name(d.name)
            if telescope.startswith("tel") and inst in MULTISITE_INSTRUMENTS:
                telescope = f"{_TELESCOPE_PREFIX[inst]}-{telescope[3:]}"
        runs.append(RunDescriptor(
            run_id=d.name,
            site=site,
            telescope=telescope,
            mode=mode,
            run_name=run_name or d.name,
            mtime=(d / "out").stat().st_mtime,
            is_legacy=False,
        ))

    runs.sort(key=lambda r: r.mtime, reverse=True)
    return runs


def _detect_run_type(rdir: pathlib.Path) -> str:
    # 1. Try reading meta.yaml
    try:
        with open(rdir / "meta.yaml") as f:
            meta = yaml.safe_load(f) or {}
            if "run_type" in meta and meta["run_type"]:
                return str(meta["run_type"])
    except Exception:
        logger.debug("failed to detect run_type for %s from meta.yaml", rdir, exc_info=True)

    # 2. Try reading timer-fit.log to see if "--test_run" was used
    try:
        log_file = rdir / "timer-fit.log"
        if log_file.is_file():
            with open(log_file) as lf:
                for _ in range(30):
                    line = lf.readline()
                    if not line:
                        break
                    if line.startswith("$ ") and (
                        "--test_run" in line or _OPTIMIZE_HELPER.name in line
                    ):
                        return "test"
    except Exception:
        logger.debug("failed to detect run_type for %s from timer-fit.log", rdir, exc_info=True)

    return "full"


def _timer_root() -> pathlib.Path:
    """The fit tree ``_discover_orphan_fits`` walks."""
    return pathlib.Path(
        os.environ.get("MUSCAT_TIMER_DIR", str(pathlib.Path.home() / "ql" / "timer"))
    )


def _discover_orphan_fits(existing: set[str]) -> list[dict]:
    """Scan disk for completed fits not yet in the jobs table.

    Walks ``$MUSCAT_TIMER_DIR/<inst>/<date>/<target>/`` and returns synthetic job
    dicts (state="done") for any run — legacy ``{target}/out/`` (key
    ``transit_fit:{inst}/{date}/{target}``) and per-run ``{target}/<run_id>/out/``
    (key ``…/{target}/{run_id}``) — whose key is not in *existing*.
    """
    base = _timer_root()
    orphans: list[dict] = []
    if not base.is_dir():
        return orphans
    for inst_dir in sorted(base.iterdir()):
        if not inst_dir.is_dir():
            continue
        for date_dir in sorted(inst_dir.iterdir()):
            if not date_dir.is_dir():
                continue
            for target_dir in sorted(date_dir.iterdir()):
                if not target_dir.is_dir():
                    continue
                target = target_dir.name
                inst = inst_dir.name
                date = date_dir.name

                # Each run dir = legacy {target}/ (run_id="") plus per-run
                # {target}/<run_id>/. Skip a child literally named "out" so the
                # legacy out/ is not misread as a run.
                run_dirs: list[tuple[str, pathlib.Path]] = [("", target_dir)]
                for child in sorted(target_dir.iterdir()):
                    if child.is_dir() and child.name != "out":
                        run_dirs.append((child.name, child))

                for run_id, rdir in run_dirs:
                    out_dir = rdir / "out"
                    if not out_dir.is_dir():
                        continue
                    if not any(out_dir.glob("*.png")) and not (
                        (rdir / "production-import.json").is_file() and (out_dir / "summary.csv").is_file()
                    ):
                        continue
                    key = f"transit_fit:{inst}/{date}/{target}"
                    if run_id:
                        key = f"{key}/{run_id}"
                    if key in existing:
                        continue
                    meta = _read_run_meta(rdir)
                    orphans.append({
                        "key": key,
                        "type": "transit_fit",
                        "instrument": inst,
                        "obsdate": date,
                        "target": target,
                        "state": "done",
                        "returncode": 0,
                        "elapsed": 0,
                        "started_at": out_dir.stat().st_mtime,
                        "error_desc": None,
                        "run_type": _detect_run_type(rdir),
                        "run_id": run_id,
                        "run_name": str(meta.get("run_name") or ""),
                        "inst": inst,
                        "date": date,
                    })
    return orphans


# How often the server rescans the fit tree for fits run outside the web UI.
# Request handlers read the last scan instead of walking the tree themselves:
# every Jobs-page poll used to rescan it (about 1.2 s on production), and a
# burst of polls holding every worker thread stalled the server (2026-11-07).
# The cost is that such a fit takes up to this long to appear on the Jobs page.
ORPHAN_SCAN_INTERVAL_S = max(5.0, float(os.environ.get("MUSCAT_ORPHAN_FIT_SCAN_S", "30")))
# A scan older than this means the background refresh has stopped, so the next
# reader rescans rather than serving it indefinitely.
_ORPHAN_SCAN_MAX_AGE_S = 3 * ORPHAN_SCAN_INTERVAL_S


class _OrphanFitSnapshot:
    """The last scan of the fit tree, shared by every request.

    A scan covers every fit on disk; callers drop the keys already in the job
    store when they read it. The scan is tied to its source, the scanner and
    the tree it walked, so swapping ``_discover_orphan_fits`` (the static-site
    export does this to keep live runs out of the public site, and tests do it
    to fake the tree) or pointing ``MUSCAT_TIMER_DIR`` elsewhere takes effect
    on the next read instead of serving rows from the old source.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()  # guards the three fields below
        self._scan_lock = threading.Lock()  # one scan at a time
        self._rows: tuple[dict, ...] | None = None
        self._source: tuple[Callable, pathlib.Path] | None = None
        self._taken_at = 0.0

    def _current(self) -> tuple[tuple[dict, ...] | None, tuple | None, float]:
        with self._lock:
            return self._rows, self._source, self._taken_at

    def _scan(self, source: tuple[Callable, pathlib.Path]) -> tuple[dict, ...]:
        """Caller holds ``_scan_lock``."""
        rows = tuple(source[0](set()))
        with self._lock:
            self._rows, self._source, self._taken_at = rows, source, time.monotonic()
        return rows

    def rows(self) -> tuple[dict, ...]:
        rows, scanned, taken_at = self._current()
        current = (_discover_orphan_fits, _timer_root())
        if rows is not None and scanned == current:
            stale = time.monotonic() - taken_at > _ORPHAN_SCAN_MAX_AGE_S
            # Only one reader rescans a stale snapshot; the rest keep serving
            # it meanwhile instead of queueing behind that scan.
            if stale and self._scan_lock.acquire(blocking=False):
                try:
                    return self._scan(current)
                finally:
                    self._scan_lock.release()
            return rows
        # No usable scan yet (startup, after a delete, or a swapped scanner):
        # wait for one, sharing it with every reader that arrives meanwhile.
        with self._scan_lock:
            rows, scanned, _ = self._current()
            if rows is not None and scanned == current:
                return rows
            return self._scan(current)

    def refresh(self) -> None:
        with self._scan_lock:
            self._scan((_discover_orphan_fits, _timer_root()))

    def invalidate(self) -> None:
        with self._lock:
            self._rows = None


_ORPHAN_FITS = _OrphanFitSnapshot()


def orphan_fits(existing: set[str]) -> list[dict]:
    """Fits on disk that are not in the job store (*existing*), as synthetic
    ``done`` job rows, from the last scan of the fit tree. Each call returns
    fresh copies, so a caller may annotate them freely."""
    return [dict(r) for r in _ORPHAN_FITS.rows() if r["key"] not in existing]


def refresh_orphan_fits() -> None:
    """Rescan the fit tree now. The web server runs this in the background
    every ``ORPHAN_SCAN_INTERVAL_S``."""
    _ORPHAN_FITS.refresh()


def invalidate_orphan_fits() -> None:
    """Drop the last scan so the next read rescans, e.g. after deleting a fit."""
    _ORPHAN_FITS.invalidate()


def _detect_process_running(rdir: pathlib.Path) -> bool:
    return jobs.pid_file_process_alive(rdir / "timer-fit.pid")


def sync_jobs() -> None:
    store = get_job_store()
    jobs.apply_cancel_requests(
        store, "transit_fit", current_instance_id(),
        lambda r: cancel_fit(r["inst"], r["date"], r["target"], r.get("run_id") or ""),
    )
    with _FIT_LOCK:
        db_jobs = store.all()
        running_keys = {j["key"] for j in db_jobs if j["state"] == "running" and j["type"] == "transit_fit"}
        db_by_key = {j["key"]: j for j in db_jobs}

        # Drop finished jobs a newer run has replaced (same key: queued, launched
        # elsewhere, or finished) so their terminal state is not written over it.
        for key in list(_FIT_JOBS.keys()):
            stale = _FIT_JOBS[key]
            stale_key = f"transit_fit:{fit_job_key(stale.inst, stale.date, stale.target, stale.run_id)}"
            if jobs.superseded_by_newer_row(db_by_key.get(stale_key), stale.started_at, stale.proc):
                try:
                    stale.logf.close()
                except OSError:
                    pass
                _FIT_JOBS.pop(key, None)

        for key, job in _FIT_JOBS.items():
            db_key = f"transit_fit:{fit_job_key(job.inst, job.date, job.target, job.run_id)}"
            state, rc, is_terminal = jobs.resolve_job_state(job, _finalize_config())
            if is_terminal and job.state == "running":
                job.state = state
                job.returncode = rc
                job.elapsed = round(time.time() - job.started_at)
                try:
                    job.logf.close()
                except OSError:
                    pass

            # 'finalizing' is a live-view-only state; the DB tracks only
            # running/terminal, so persist a finalizing job as still running.
            # This keeps the Jobs page (which reads state from the DB) consistent
            # with the transit-fit page until the log truly goes quiescent.
            persist_state, persist_rc = jobs.persisted_state(state, rc)

            # Only persist when the row actually changed. A steadily-running job
            # whose DB row already says "running" needs no rewrite; elapsed is
            # computed live in the web layer, so we no longer write every 2s poll
            # just to bump it (each write also fired clear_all_caches, nullifying
            # the directory caches). Terminal transitions still write through.
            existing = db_by_key.get(db_key)

            # For terminal jobs: use stored elapsed (runtime), not time since start
            # For running jobs: calculate from current time
            if job.state not in ("running", "cancelling") and job.elapsed is not None:
                elapsed = job.elapsed  # Use calculated runtime when job hit terminal state
            elif existing is not None and existing.get("state") not in ("running", "cancelling"):
                elapsed = existing.get("elapsed") or 0  # Use existing DB value for completed jobs
            else:
                elapsed = round(time.time() - job.started_at)  # Calculate for running jobs
            unchanged = (
                existing is not None
                and existing.get("state") == persist_state
                and existing.get("returncode") == persist_rc
            )
            running_keys.discard(db_key)
            if unchanged:
                if persist_state == "running":
                    store.heartbeat(db_key, current_instance_id())
                continue

            error_desc = ""
            if persist_state == "error":
                error_desc = _get_error_desc(job.log_path, persist_rc)
            elif persist_state == "cancelled":
                error_desc = "Cancelled by user"

            store.save(
                type_="transit_fit",
                inst=job.inst,
                date=job.date,
                target=job.target,
                run_id=job.run_id,
                params=jobs.with_fit_health(existing, get_fit_outputs(job.inst, job.date, job.target, job.run_id)) if persist_state == "done" else "",
                state=persist_state,
                returncode=persist_rc,
                elapsed=round(elapsed),
                started_at=job.started_at,
                error_desc=error_desc,
                run_name=job.run_name,
            )

            # A terminal transition may have produced new fit outputs; refresh the
            # target's persisted Phot/Fit status so the Targets page reflects it
            # on the next refresh instead of waiting for the daily build_db cron.
            if is_terminal and persist_state in ("done", "error", "cancelled"):
                database.refresh_target_status(job.target)
                # Notify chat once per job (dedup handled in jobs.fire_job_finished).
                jobs.fire_job_finished(
                    job_key=db_key, type_="transit_fit", target=job.target,
                    inst=job.inst, date=job.date, state=persist_state,
                    run_id=job.run_id, started_at=job.started_at,
                )

        for db_key in running_keys:
            # Read identity from the DB row's columns (robust to run_id in the key).
            row = next((j for j in db_jobs if j["key"] == db_key), None)
            if row is None:
                continue
            if is_launching(db_key):
                continue  # claimed by a launch in this process that has not spawned yet
            owner = row.get("owner") or ""
            if owner and owner != current_owner():
                # Another role's process launched this job; only its own
                # sync_jobs() pass may judge it lost. See photometry.py's
                # matching guard for the full rationale.
                continue
            if not jobs.is_orphan_reconcilable(
                row.get("instance_id"), row.get("heartbeat_at"), current_instance_id()
            ):
                # A live sibling instance of this same role still holds this
                # job. See photometry.py's matching guard for the full
                # rationale.
                continue
            inst = row["inst"]
            date = row["date"]
            target = row["target"]
            run_id = row.get("run_id", "")

            # Check if outputs exist on disk (meaning the process finished successfully in the background)
            completed_ok = False
            rdir = None
            try:
                rdir = fit_output_dir(inst, date, target, run_id or None)
                if _run_has_outputs(rdir):
                    log_path = rdir / "timer-fit.log"
                    if log_path.is_file():
                        with open(log_path, errors="replace") as lf:
                            log_content = lf.read()
                            if any(m in log_content for m in _TERMINAL_LOG_MARKERS):
                                completed_ok = True
            except Exception:
                logger.debug("failed to inspect orphan fit completion for %s", rdir, exc_info=True)
                
            if completed_ok:
                store.save(
                    params=jobs.with_fit_health(row, get_fit_outputs(inst, date, target, run_id)),
                    type_="transit_fit",
                    inst=inst,
                    date=date,
                    target=target,
                    run_id=run_id,
                    state="done",
                    returncode=0,
                    elapsed=row["elapsed"],
                    started_at=row["started_at"],
                    error_desc=""
                )
                database.refresh_target_status(target)
            elif rdir is not None and _detect_process_running(rdir):
                # Process is still running on the system, leave state as "running"
                continue
            else:
                # No evidence of completion and the underlying process is gone
                # too -- reclaim-with-attempt-limit: retry by requeuing (the
                # pending-drain loop below relaunches it with its original,
                # preserved params) up to a limit, then give up for good.
                next_state, new_attempts = jobs.next_reconcile_attempt(int(row.get("attempts") or 0))
                if next_state == "pending":
                    logger.warning(
                        "transit_fit job %s orphaned with no evidence of completion; "
                        "retrying (attempt %d)", db_key, new_attempts,
                    )
                    store.save(
                        type_="transit_fit",
                        inst=inst,
                        date=date,
                        target=target,
                        run_id=run_id,
                        state="pending",
                        returncode=None,
                        elapsed=0,
                        started_at=time.time(),
                        error_desc="",
                        attempts=new_attempts,
                    )
                else:
                    store.save(
                        type_="transit_fit",
                        inst=inst,
                        date=date,
                        target=target,
                        run_id=run_id,
                        state="error",
                        returncode=-1,
                        elapsed=row["elapsed"],
                        started_at=row["started_at"],
                        error_desc=f"Process lost (server restart); gave up after {new_attempts} attempts",
                        attempts=new_attempts,
                    )
                database.refresh_target_status(target)

        # Release any concurrency slot whose claimant's persisted job row is
        # no longer 'running' (crashed/restarted without releasing cleanly).
        # Checked against the durable jobs table, so this is safe to run from
        # any process -- unlike the per-process _FIT_JOBS dict above, it does
        # not assume this process is the one that held the slot.
        store.reconcile_slots("transit_fit")

        # Launch pending full jobs if capacity allows
        if store.count_claimed("transit_fit") < _MAX_FULL_JOBS:
            pending = store.pending("transit_fit")
            for entry in pending:
                if store.count_claimed("transit_fit") >= _MAX_FULL_JOBS:
                    break
                # The DB key is prefixed ("transit_fit:..."), so compare against the
                # in-memory job key (unprefixed) to detect a job that is already
                # running and must not be relaunched from its stale pending row.
                entry_run_id = entry.get("run_id", "")
                try:
                    mem_key = fit_job_key(entry["inst"], entry["date"], entry["target"], entry_run_id)
                except ValueError:
                    mem_key = None
                if mem_key is not None and mem_key in _FIT_JOBS:
                    store.save(type_="transit_fit", inst=entry["inst"], date=entry["date"], target=entry["target"], run_id=entry_run_id, state="error", returncode=-1, elapsed=0, started_at=entry["started_at"], error_desc="Duplicate entry", run_name=entry.get("run_name", ""))
                    continue
                try:
                    p = json.loads(entry.get("params") or "{}")
                except (json.JSONDecodeError, TypeError):
                    p = {}
                opts = p.get("options", {})
                test_run = p.get("test_run", False)
                run_type = "test" if test_run else "full"
                selected_csvs = p.get("selected_csvs")
                run_id = p.get("run_id") or entry.get("run_id", "")
                site = p.get("site", "")
                telescope = p.get("telescope", "")
                mode = p.get("mode", "")
                run_name = p.get("run_name", "")
                inst, date, target = entry["inst"], entry["date"], entry["target"]
                try:
                    key = fit_job_key(inst, date, target, run_id)
                    rdir = fit_output_dir(inst, date, target, run_id or None)
                except ValueError:
                    store.save(
                        type_="transit_fit",
                        inst=inst,
                        date=date,
                        target=target,
                        run_id=run_id,
                        state="error",
                        returncode=-1,
                        elapsed=0,
                    started_at=entry["started_at"],
                    error_desc="Invalid target",
                    run_type=entry.get("run_type", ""),
                    params=entry.get("params", ""),
                    run_name=run_name,
                )
                    continue
                # Atomic: the slot and this row's pending -> running move are one
                # transaction, so two workers draining the same pending row can
                # never both launch it, even if a reconcile_slots pass elsewhere
                # frees the slot before the save(state="running") below.
                if not store.claim_slot("transit_fit", key, _MAX_FULL_JOBS, **claim_caps_for_row(entry), pending_key=entry["key"]):
                    continue
                try:
                    rdir.mkdir(parents=True, exist_ok=True)
                    csvs = fit_curve_candidates(inst, date, target, selected_csvs)
                    if selected_csvs is not None:
                        selected = set(str(p) for p in selected_csvs)
                        csvs = [c for c in csvs if str(c) in selected]
                    _, center_err = predict_transit_centers(opts, csvs)
                    if center_err:
                        raise ValueError(center_err)
                    narrowband_aliases = _write_fit_inputs(
                        rdir, inst, date, target, csvs, opts,
                        site=site, telescope=telescope, mode=mode, run_name=run_name, run_id=run_id,
                        run_type=run_type)
                    _write_fit_product(rdir, inst, date, target, csvs, opts, test_run, entry.get("user_name"))
                    _fit_outputs_cache.clear()
                    cmd = _fit_command(rdir, run_type)
                except Exception as exc:
                    # The claim already moved the row to running: leave it
                    # terminal, not for orphan reconcile, which could trust a
                    # previous run's log in this reused directory.
                    logger.warning("failed to prepare queued transit fit %s", key, exc_info=True)
                    store.release_slot("transit_fit", key)
                    store.save(type_="transit_fit", inst=inst, date=date, target=target, run_id=run_id, state="error", returncode=-1, elapsed=0, started_at=entry["started_at"], error_desc=f"Failed to prepare run: {exc}", run_name=run_name)
                    continue
                log_path = rdir / "timer-fit.log"
                try:
                    logf = open(log_path, "w")
                    _write_log_banner(logf, cmd, opts, narrowband_aliases, covariate_drops(rdir),
                                      recorded_transit_center_priors(rdir))
                    logf.flush()
                    proc = subprocess.Popen(cmd, cwd=str(rdir), stdout=logf, stderr=subprocess.STDOUT, text=True, start_new_session=True, env={**os.environ, **jobs.core_pinning_env()})
                    try:
                        with open(rdir / "timer-fit.pid", "w") as pidf:
                            pidf.write(str(proc.pid))
                    except Exception:
                        logger.debug("failed to write timer-fit.pid for queued run %s", rdir, exc_info=True)
                except (FileNotFoundError, OSError) as exc:
                    try: logf.close()
                    except OSError: pass
                    store.release_slot("transit_fit", key)
                    store.save(type_="transit_fit", inst=inst, date=date, target=target, run_id=run_id, state="error", returncode=-1, elapsed=0, started_at=entry["started_at"], error_desc=f"Failed to launch: {exc}", run_name=run_name)
                    continue
                run_type = "test" if test_run else "full"
                _FIT_JOBS[key] = TransitFitJob(key=key, inst=inst, date=date, target=target, cmd=cmd, proc=proc, logf=logf, log_path=log_path, run_type=run_type, run_id=run_id, site=site, telescope=telescope, mode=mode, run_name=run_name)
                try:
                    store.save(type_="transit_fit", inst=inst, date=date, target=target, run_id=run_id, state="running", returncode=None, elapsed=0, started_at=_FIT_JOBS[key].started_at, run_type=run_type, params=entry.get("params", ""), run_name=run_name, owner=current_owner(), instance_id=current_instance_id(), attempts=int(entry.get("attempts") or 0))
                except Exception:
                    logger.debug("failed to persist queued transit-fit launch for %s", run_id, exc_info=True)
                    try: proc.terminate()
                    except OSError: pass
                    try: logf.close()
                    except OSError: pass
                    _FIT_JOBS.pop(key, None)
                    store.release_slot("transit_fit", key)
                    store.save(type_="transit_fit", inst=inst, date=date, target=target, run_id=run_id, state="error", returncode=-1, elapsed=0, started_at=entry["started_at"], error_desc="Database error", run_name=run_name)
