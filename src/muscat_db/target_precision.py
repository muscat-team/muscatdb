"""Achieved photometric precision of a target's datasets, for the target page.

One row per (night, telescope, band) from the most recent finished photometry
run of each night and telescope. The headline figure is the scatter of the
light curve averaged over a fixed 10-minute bin, which counts each frame's
readout overhead through the measured cadence. It therefore compares settings
with different exposure times, read modes and binning on equal terms, which
per-point scatter does not.

The per-point expected noise, achieved point-to-point scatter and their ratio
come from prose2's own noise budget in the run's ``.npz`` (only runs made with
a prose2 that writes it have them). Only the binned scatter is computed here,
because prose2 does not produce it.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

import numpy as np

from muscat_db.database import _normalize_filters
from muscat_db.instruments import INSTRUMENTS
from muscat_db.precision import DEFAULT_BIN_S
from muscat_db.product_visibility import ProductVisibility

SECONDS_PER_DAY = 86400.0
# Sigma of a Gaussian from its median absolute deviation.
MAD_TO_SIGMA = 1.4826
# A bin mean needs at least this many frames, and the scatter at least this
# many bins: two hours of 10-minute bins. With fewer, the MAD of a handful of
# bin-to-bin differences is not a usable spread (K2-136 MuSCAT3 251030, 0.94 h
# and 6 bins, read 0.03 ppt in z, far below its white-noise expectation).
MIN_POINTS_PER_BIN = 2
MIN_BINS = 12
# Light curves shorter than this are test sequences: a few frames each at
# varying exposure time, defocus, FOV and band. They are listed per night but
# kept out of the settings ranking, whose labels and medians assume one setting
# held through a science sequence.
MIN_SCIENCE_POINTS = 100
PPT = 1e3
# LCO instruments log FOCPOSN, the secondary-mirror offset in mm, so its size is
# the defocus. MuSCAT and MuSCAT2 log FOC-VAL, an absolute focus position with
# no recorded in-focus reference, so they have no defocus here; the median
# FWHM shows the effect for every instrument.
DEFOCUS_INSTRUMENTS = frozenset(name for name, cfg in INSTRUMENTS.items() if "FOCPOSN" in cfg.keys)
# Defocus is grouped in these steps, as the schedule page's obslog lookup does.
DEFOCUS_STEP_MM = 0.5


def band_label(band: str) -> str:
    """Display label shared by obslog filters and prose2 band names.

    MuSCAT and MuSCAT2 log ``g``/``z_s`` while prose2 names the bands
    ``gp``/``zs``; both map to the same filter-chip label.
    """
    chips = _normalize_filters([band])
    return chips[0]["label"] if chips else band


def binned_scatter(t_days: np.ndarray, flux: np.ndarray, bin_s: float = DEFAULT_BIN_S) -> tuple[float | None, int]:
    """Robust scatter of a light curve averaged in ``bin_s`` bins: ``(sigma, n_bins)``.

    Frames are grouped into fixed bins from the first timestamp; each bin with
    at least :data:`MIN_POINTS_PER_BIN` finite frames gives one mean. The
    scatter is the MAD sigma of consecutive bin-mean differences over sqrt(2),
    so a transit or a slow trend barely moves it. Returns ``(None, n_bins)``
    when there are fewer than ``MIN_BINS - 1`` adjacent pairs.
    """
    t = np.asarray(t_days, dtype=float)
    f = np.asarray(flux, dtype=float)
    good = np.isfinite(t) & np.isfinite(f)
    t, f = t[good], f[good]
    if t.size == 0:
        return None, 0
    idx = np.floor((t - t.min()) * SECONDS_PER_DAY / bin_s).astype(int)
    counts = np.bincount(idx)
    sums = np.bincount(idx, weights=f)
    keep = counts >= MIN_POINTS_PER_BIN
    means = sums[keep] / counts[keep]
    adjacent = np.diff(np.flatnonzero(keep)) == 1
    d = np.diff(means)[adjacent]
    if d.size < MIN_BINS - 1:
        return None, int(means.size)
    mad = np.median(np.abs(d - np.median(d)))
    return float(MAD_TO_SIGMA * mad / math.sqrt(2)), int(means.size)


@lru_cache(maxsize=1024)
def _lightcurve_stats_cached(path: str, _mtime_ns: int) -> dict | None:
    import pandas as pd

    try:
        df = pd.read_csv(path)
    except (OSError, ValueError):
        return None
    if "BJD_TDB" not in df or "Flux" not in df or len(df) < 2:
        return None
    t = pd.to_numeric(df["BJD_TDB"], errors="coerce").to_numpy()
    f = pd.to_numeric(df["Flux"], errors="coerce").to_numpy()
    usable = np.isfinite(t) & np.isfinite(f)
    finite_t = np.sort(t[usable])
    if finite_t.size < 2:
        return None
    sigma, n_bins = binned_scatter(t, f)
    fwhm = None
    if "FWHM(pix)" in df:
        values = pd.to_numeric(df["FWHM(pix)"], errors="coerce").to_numpy()
        values = values[np.isfinite(values)]
        fwhm = float(np.median(values)) if values.size else None
    return {
        "n_points": int(finite_t.size),
        "cadence_s": float(np.median(np.diff(finite_t)) * SECONDS_PER_DAY),
        "duration_h": float((finite_t[-1] - finite_t[0]) * 24.0),
        "sigma10": sigma,
        "n_bins": n_bins,
        "fwhm_pix": fwhm,
    }


def lightcurve_stats(path: Path) -> dict | None:
    """Cadence, length, median FWHM and 10-minute binned scatter of a light-curve CSV.

    Cached on the file's mtime, so a re-run is picked up on the next request.
    """
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return None
    return _lightcurve_stats_cached(str(path), mtime_ns)


def latest_runs(inst: str, runs: Iterable, outputs: Mapping, has_lightcurve: Callable) -> list:
    """The newest finished run of each (site, telescope), from newest-first ``runs``.

    A night's runs on different telescopes are separate datasets; runs on the
    same telescope are re-reductions, of which only the most recent counts.
    Test runs are skipped.
    """
    from muscat_db import photometry as phot

    chosen: dict[tuple[str, str], object] = {}
    for run in runs:
        if run.run_type != "full":
            continue
        out = outputs.get(run.run_id or None) or {}
        site = out.get("site") or run.site
        telescope = out.get("telescope") or run.telescope
        if telescope.startswith("tel") and telescope[3:].isdigit():
            telescope = phot._telescope_token_to_value(telescope[3:], inst)
        key = (site, telescope)
        if key not in chosen and has_lightcurve(run, out):
            chosen[key] = replace(run, site=site, telescope=telescope)
    return list(chosen.values())


def _ppt(value: float | None) -> float | None:
    return None if value is None or not math.isfinite(value) else value * PPT


def band_row(
    stats: Mapping,
    budget: Mapping | None,
    exptime_s: float | None,
    defocus_mm: float | None = None,
    bin_s: float = DEFAULT_BIN_S,
) -> dict:
    """Precision figures for one band of one run.

    ``sigma10_expected`` is prose2's expected per-point noise scaled to the bin
    as white noise; ``beta`` is the measured binned scatter over prose2's
    achieved point-to-point scatter scaled the same way (1 for white noise,
    above 1 when correlated noise does not bin down).
    """
    budget = budget or {}
    cadence = stats["cadence_s"]
    scale = math.sqrt(cadence / bin_s) if cadence > 0 else None
    pp_expected = budget.get("expected_ppt")
    pp_achieved = budget.get("achieved_ptp_ppt")
    sigma10 = _ppt(stats["sigma10"])
    sigma10_expected = pp_expected * scale if pp_expected is not None and scale else None
    white_achieved = pp_achieved * scale if pp_achieved is not None and scale else None
    beta = sigma10 / white_achieved if sigma10 is not None and white_achieved else None
    duty = exptime_s / cadence if exptime_s and cadence > 0 else None
    return {
        "is_test": stats["n_points"] < MIN_SCIENCE_POINTS,
        "exptime_s": exptime_s,
        "defocus_mm": defocus_mm,
        "cadence_s": cadence,
        "duty": duty,
        "n_points": stats["n_points"],
        "duration_h": stats["duration_h"],
        "fwhm_pix": stats["fwhm_pix"],
        "n_bins": stats["n_bins"],
        "sigma10_ppt": sigma10,
        "sigma10_expected_ppt": sigma10_expected,
        "pp_expected_ppt": pp_expected,
        "pp_achieved_ppt": pp_achieved,
        "ratio": budget.get("ratio"),
        "beta": beta,
    }


def _median(values: Iterable[float | None]) -> float | None:
    finite = [v for v in values if v is not None and math.isfinite(v)]
    return statistics.median(finite) if finite else None


def summarize(rows: Iterable[Mapping]) -> list[dict]:
    """Group science rows by setting (instrument, read mode, band, exposure, defocus), best first.

    Test sequences (``is_test``) are left out. Settings are ordered by median
    10-minute scatter; a setting with no measurable scatter sorts last.
    """
    groups: dict[tuple, list[Mapping]] = {}
    for row in rows:
        if row["is_test"]:
            continue
        key = (row["instrument"], row["read_mode"] or "", row["band_label"], row["exptime_s"], row["defocus_mm"])
        groups.setdefault(key, []).append(row)
    out = []
    for (instrument, read_mode, label, exptime, defocus), members in groups.items():
        sigmas = [m["sigma10_ppt"] for m in members if m["sigma10_ppt"] is not None]
        out.append({
            "instrument": instrument,
            "read_mode": read_mode,
            "band_label": label,
            "band_chip": members[0]["band_chip"],
            "exptime_s": exptime,
            "defocus_mm": defocus,
            "n_datasets": len(members),
            "sigma10_median_ppt": _median(sigmas),
            # A range needs two measured light curves; a short one has no sigma10.
            "sigma10_min_ppt": min(sigmas) if len(sigmas) > 1 else None,
            "sigma10_max_ppt": max(sigmas) if len(sigmas) > 1 else None,
            "ratio_median": _median(m["ratio"] for m in members),
            "beta_median": _median(m["beta"] for m in members),
            "duty_median": _median(m["duty"] for m in members),
            "fwhm_median_pix": _median(m["fwhm_pix"] for m in members),
        })
    out.sort(key=lambda s: (s["sigma10_median_ppt"] is None, s["sigma10_median_ppt"] or 0.0))
    return out


def dataset_rows(
    inst: str, date: str, target: str, settings: Mapping[tuple[str, str], Mapping], visibility: ProductVisibility,
) -> list[dict]:
    """Rows for one dataset: each band of the newest run per telescope.

    ``settings`` maps a telescope prefix and band label to read modes ordered by frame count, each with its dominant ``exptime``,
    ``read_mode`` and ``defocus_mm`` for that night (see :func:`band_label`).
    """
    from muscat_db import photometry as phot

    runs, outputs = phot.list_photometry_runs(inst, date, target)
    rows = []
    visible = (r for r in runs if not visibility.hidden("photometry", inst, date, target, r.run_id))

    def has_lightcurve(run, out):
        run_dir = phot.run_output_dir(inst, date, target, run.run_id or None)
        for products in (out.get("bands") or {}).values():
            csv = (products.get("csv") or {}).get("file")
            if csv and lightcurve_stats(run_dir / csv) is not None:
                return True
        return False

    for run in latest_runs(inst, visible, outputs, has_lightcurve):
        out = outputs.get(run.run_id or None) or {}
        run_dir = phot.run_output_dir(inst, date, target, run.run_id or None)
        site, telescope = run.site, run.telescope
        mode = (out.get("mode") or run.mode) if inst in phot.MULTISITE_MODES else ""
        scopes = {scope for scope, _ in settings}
        matches = [scope for scope in scopes if (not site or scope.startswith(site))
                   and (not telescope or scope[3:] == telescope.replace("-", ""))]
        scope = matches[0] if len(matches) == 1 else None
        budgets = out.get("noise_budget") or {}
        for band, products in (out.get("bands") or {}).items():
            csv = (products.get("csv") or {}).get("file")
            stats = lightcurve_stats(run_dir / csv) if csv else None
            if stats is None:
                continue
            label = band_label(band)
            modes = settings.get((scope, label), {})
            # The obslog query orders settings by frame count, most common first.
            setting = modes.get(mode.lower(), {}) if mode else next(iter(modes.values()), {})
            row = band_row(stats, budgets.get(band), setting.get("exptime"), setting.get("defocus_mm"))
            chips = _normalize_filters([band])
            rows.append({
                "instrument": inst,
                "date": date,
                "object": target,
                "run_id": run.run_id or "__legacy__",
                "run_name": run.run_name,
                "site": site,
                "telescope": telescope,
                "band": band,
                "band_label": label,
                "band_chip": chips[0] if chips else {"label": band, "color": "other", "narrow": False},
                "read_mode": setting.get("read_mode") or mode or "",
                **row,
            })
    return rows
