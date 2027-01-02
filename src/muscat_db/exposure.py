"""Exposure Time Calculator for MuSCAT instruments.

Calibrates peak-count coefficients from observed FITS frames, then predicts
exposure times or peak counts for any target + band + focus + airmass.

Calibration formula (empirical, following peak_count_estimator):
    log10(peak_ADU) = coef - 0.4 * (mag + k * (airmass - 1.1)) + log10(exp / 60)

    → peak_ADU = 10^coef * 10^(-0.4*mag_eff) * exp / 60
    → exp  = target_ADU * 60 / 10^(coef - 0.4*mag_eff)
"""

from __future__ import annotations

import math
import time
import sqlite3
import pathlib
import logging
import json
import os
import re
import threading
import uuid
from functools import lru_cache
from collections.abc import Callable
from contextvars import ContextVar

import numpy as np
from astropy.io import fits
from astropy.coordinates import SkyCoord
import astropy.units as u
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeoutError
try:
    from astroquery.vizier import Vizier as _Vizier
    _HAS_ASTROQUERY = True
except ImportError:
    _Vizier = None  # type: ignore
    _HAS_ASTROQUERY = False

from muscat_db import exposure_model
from muscat_db.instruments import INSTRUMENTS
from muscat_db.database import connect, db_path, SCHEMA

logger = logging.getLogger(__name__)

_CATALOG_CALL_LIMIT = max(1, int(os.environ.get("MUSCAT_CATALOG_GLOBAL_WORKERS", "8")))
_CATALOG_CALL_SLOTS = threading.BoundedSemaphore(_CATALOG_CALL_LIMIT)

# nginx's proxy_read_timeout is 60 s; past it the page gets an HTML 504 instead
# of the fallback. lookup_target_magnitudes therefore runs on one wall-clock
# budget, and each stage gets at most its cap of what is left, so a hung
# resolver (a CDS outage) or a slow catalog cannot starve the stages after it.
_LOOKUP_TOTAL_TIMEOUT_S = 50.0
_LOOKUP_STAGE_CAP_S = {
    "resolve": 15.0, "measured": 15.0, "exofop": 10.0, "tic": 10.0, "sdss": 10.0, "gaia": 10.0,
}
_LOOKUP_STAGE_EXECUTOR = ThreadPoolExecutor(max_workers=_CATALOG_CALL_LIMIT, thread_name_prefix="mag-lookup")
_STAGE_TIMED_OUT = object()


def _run_stage(stage: str, deadline: float, fn, *args, **kwargs):
    """``fn(*args, **kwargs)`` bounded by its stage cap and the lookup *deadline*.

    Returns ``_STAGE_TIMED_OUT`` when the budget runs out. A stage with no
    budget left is never submitted, and one still queued is cancelled, so
    neither contacts its service. A call already running cannot be
    interrupted; it finishes in the background and fills its own cache with a
    complete answer, never a truncated one.
    """
    budget = min(_LOOKUP_STAGE_CAP_S[stage], deadline - time.monotonic())
    if budget <= 0:
        logger.warning("Magnitude lookup: no time left for the %s stage", stage)
        return _STAGE_TIMED_OUT
    future = _LOOKUP_STAGE_EXECUTOR.submit(fn, *args, **kwargs)
    try:
        return future.result(timeout=budget)
    except FutureTimeoutError:
        future.cancel()
        logger.warning("Magnitude lookup: %s stage timed out after %.1f s", stage, budget)
        return _STAGE_TIMED_OUT

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Atmospheric extinction coefficients (mag/airmass above 1 airmass)
# Standard values for a good site, per band.
EXTINCTION = {
    "g": 0.15,
    "r": 0.09,
    "i": 0.07,
    "z": 0.05,
    "gp": 0.15,
    "rp": 0.09,
    "ip": 0.07,
    "zs": 0.05,
    "g_narrow": 0.15,
    "Na_D": 0.08,
    "i_narrow": 0.07,
    "z_narrow": 0.05,
    "r_narrow": 0.09,
}

# MuSCAT SDSS-like filter mapping for Pan-STARRS lookup.
# g/r/i/z from PS1 map to MuSCAT gp/rp/ip/zs
PS1_TO_BAND = {"gmag": "gp", "rmag": "rp", "imag": "ip", "zmag": "zs"}

# Catalogs queried for griz photometry, in priority order. Pan-STARRS DR1
# covers Dec > -30; SkyMapper DR2 fills the southern sky. ``dec_range`` gates
# each catalog to where it has coverage so we don't waste queries.
CDS_VIZIER = "vizier.cds.unistra.fr"
HARVARD_VIZIER = "vizier.cfa.harvard.edu"
# Pan-STARRS at its home archive, which does not depend on VizieR.
_MAST_PS1 = "catalogs.mast.stsci.edu"

# "servers" are asked in order until one answers.
_GRIZ_CATALOGS = (
    {
        "name": "II/349/ps1",  # Pan-STARRS DR1
        "label": "Pan-STARRS DR1",
        "cols": {"gmag": "gp", "rmag": "rp", "imag": "ip", "zmag": "zs"},
        "dec_range": (-30.0, 90.0),
        "servers": (CDS_VIZIER, _MAST_PS1),
    },
    {
        "name": "II/358/smss",  # SkyMapper DR2
        "label": "SkyMapper DR2",
        "cols": {"gPSF": "gp", "rPSF": "rp", "iPSF": "ip", "zPSF": "zs"},
        "dec_range": (-90.0, 10.0),
        "servers": (CDS_VIZIER, HARVARD_VIZIER),
    },
)

# Progressively widen the cone search until a match is found.
_LOOKUP_RADII_ARCSEC = (3.0, 5.0, 10.0)

# The CDS timeout is short so that a CDS that hangs leaves the next server most
# of the "measured" stage above.
_VIZIER_CDS_TIMEOUT_S = 5.0
_VIZIER_TIMEOUT_S = 60.0
_MAST_PS1_TIMEOUT_S = 10.0
# Harvard has redirected queries to themselves (2027-01-02).
VIZIER_MAX_REDIRECTS = 3
_VIZIER_BACKOFF_SEC = 1.0

# Telescope reference values used to scale the MuSCAT3 calibration and set
# saturation limits. gain is in electrons/ADU, pixel_scale in arcsec/pixel,
# and aperture_m in metres. full_well is in electrons.
#
# muscat/muscat2 saturate at the same level in every band (prose2's
# muscat_*.telescope / muscat2_*.telescope files all agree per instrument),
# so one full_well constant per instrument is accurate for them.
#
# muscat3/muscat4 do NOT: prose2's muscat3_*.telescope / muscat4_*.telescope
# files give a different `saturation` (ADU) per band, and live BANZAI headers
# confirm the same ordering (ip/zs saturate well before gp/rp). full_well is
# therefore per band here: telescope-file saturation[ADU] x gain[e-/ADU].
# Narrowband filters (g_narrow, i_narrow, ...) fall back to their broadband
# parent via _NARROW_TO_BROADBAND (see _full_well_gain below).
#
# sinistro has no per-band saturation in its .telescope file (site/camera
# dependent -- LCO runs a dozen+ physical Sinistro units across sites) and
# BANZAI headers show real full wells of ~217,000-299,000 e- with gain
# already normalized to 1.0. full_well below is the median MAXLIN sampled
# from 9 distinct Sinistro telescopes (coj/cpt/elp/lsc/tfn); MAXLIN (onset of
# non-linearity) is used rather than the sometimes-higher SATURATE keyword
# since it's the safer threshold for precision photometry. This remains a
# per-instrument approximation -- individual sites can differ.
INSTRUMENT_PARAMS = {
    "muscat": {
        "full_well": 55000,
        "gain": 1.0,
        "pixel_scale": 0.358,
        "aperture_m": 1.88,
        "site": "Okayama Astrophysical Observatory (1.88m)",
        "fov": "6.1' × 6.1'",
        "bands": "3 (g, r, z_s)",
        "url": "https://arxiv.org/abs/1509.03154",
    },
    "muscat2": {
        "full_well": 62000,
        "gain": 1.0,
        "pixel_scale": 0.44,
        "aperture_m": 1.52,
        "site": "Teide Observatory (1.52m TCS)",
        "fov": "7.4' × 7.4'",
        "bands": "4 (g, r, i, z_s)*",
        "url": "https://arxiv.org/abs/1807.01908",
    },
    "muscat3": {
        "full_well": {"gp": 113684, "rp": 114894, "ip": 82001, "zs": 90000},
        "gain": 1.8,
        "pixel_scale": 0.267,
        "aperture_m": 2.0,
        "site": "Faulkes Telescope North (2.0m FTN / Haleakala)",
        "fov": "9.1' × 9.1'",
        "bands": "4 (g', r', i', z_s)*",
        "url": "https://ui.adsabs.harvard.edu/abs/2020SPIE11447E..5KN/abstract",
    },
    "muscat4": {
        "full_well": {"gp": 115200, "rp": 115200, "ip": 82800, "zs": 115200},
        "gain": 1.8,
        "pixel_scale": 0.267,
        "aperture_m": 2.0,
        "site": "Siding Spring Observatory (2.0m FTS / COJ)",
        "fov": "9.1' × 9.1'",
        "bands": "4 (g', r', i', z_s)*",
        "url": "https://ui.adsabs.harvard.edu/abs/2020SPIE11447E..5KN/abstract",
    },
    "sinistro": {
        "full_well": 246400,
        "gain": 1.0,
        "pixel_scale": 0.39,
        "aperture_m": 1.0,
        "site": "LCO 1.0m Global Network",
        "fov": "26.5' × 26.5'",
        "bands": "Broadband optical filters",
        "url": "https://lco.global/observatory/instruments/sinistro/",
    },
    # Verified on real /data/SBIGSTL6303 BANZAI e91 headers: SATURATE=102400
    # e- at GAIN=1.0, PIXSCALE=0.58. Aperture is the LCO 0.4m network's
    # historical 400mm optical tube. No site/fov/bands/url yet: unlike the
    # instruments above, no prose2 .telescope file exists for this camera to
    # verify field of view or filter set against.
    "sbig": {"full_well": 102400, "gain": 1.0, "pixel_scale": 0.58, "aperture_m": 0.4},
    # Verified on a real archived QHY600CMOS header
    # (coj0m416-sq36-20260804-0098-e91, central30x30 mode): SATURATE=MAXLIN=
    # 47400 e- at GAIN=1.0, PIXSCALE=0.74. Aperture is the DeltaRho 350's
    # published 350mm optical tube. fov is the central30x30 readout mode (the
    # one muscat-db uses, matching pixel_scale/full_well above), quoted from
    # lco.global; the wider full_frame mode (1.9deg x 1.2deg) is not used here.
    "qhy600": {
        "full_well": 47400,
        "gain": 1.0,
        "pixel_scale": 0.74,
        "aperture_m": 0.35,
        "site": "LCO 0.4m Global Network (DeltaRho 350)",
        "fov": "30' × 30'",
        "bands": "Broadband + narrowband filters",
        "url": "https://lco.global/observatory/instruments/qhy600-delta-rho-350/",
    },
}

# Empirical coefficients for MuSCAT3 from peak_count_estimator.
# coef_b[band][focus_idx] = log10(peak_ADU) for mag=0, exp=60s, airmass=1.1, seeing=0.8"
# focus_idx maps: 0→0mm, 1→1mm, 2→2mm, 3→3mm, 4→4mm, 5→5mm, 6→6mm
# These serve as defaults; DB calibration overrides them.
_MUSCAT3_COEF_B = {
    "gp": [10.51276637, 10.2636757,  9.99203702,  9.72257331,  9.51637384,  9.44039911, 9.28810117],
    "rp": [10.509745,   10.28773524, 10.23136096,  9.9569031,   9.64339266,  9.53424511, 9.35282711],
    "ip": [10.24247762, 10.08295809,  9.88549464,  9.57156006,  9.30655855,  9.24200499, 9.05599536],
    # zs coefs are pre-adjusted (+0.4) relative to the original peak_count_estimator
    # so that all bands use the same formula: logpeak = coef - 0.4 * mag
    "zs": [10.24187978, 10.07468481,  9.95641629,  9.65645003,  9.366079,    9.29227852, 9.10435107],
}
_MUSCAT3_FWHM_PIX = {
    "gp": [3.0, 3.95666667, 5.91166667, 9.135,     12.93333333, 15.49833333, 19.60166667],
    "rp": [3.0, 3.88833333, 4.19666667, 6.24833333, 10.24666667, 12.75666667, 16.68833333],
    "ip": [3.0, 3.50166667, 4.62666667, 7.545,      11.53833333, 13.89833333, 17.99333333],
    "zs": [3.0, 3.6,        4.36333333, 6.81333333, 10.76,       13.35333333, 17.45      ],
}
_MUSCAT3_GAIN = {"gp": 1.9, "rp": 1.88, "ip": 1.8, "zs": 2.0}

# Default coefficient for uncalibrated instruments/bands.
_DEFAULT_COEF = 10.0
_DEFAULT_FWHM = 3.0

# Narrowband → broadband parent mapping
_NARROW_TO_BROADBAND = {
    "g_narrow": "gp",
    "r_narrow": "rp",
    "i_narrow": "ip",
    "z_narrow": "zs",
    "Na_D": "rp",
}


def _full_well_gain(instrument: str, band: str) -> tuple[float, float]:
    """Full well [e-] and gain [e-/ADU] for one instrument+band.

    muscat3/muscat4 store full_well per band (see INSTRUMENT_PARAMS); every
    other instrument shares one saturation level across all its bands.
    Narrowband filters resolve to their broadband parent; an unrecognized
    band falls back to the lowest (most conservative) band on record rather
    than raising, since a band variant we don't yet know about should be
    treated as if it could saturate first.
    """
    params = INSTRUMENT_PARAMS.get(instrument, {})
    gain = float(params.get("gain", 1.0))
    full_well = params.get("full_well", 100000)
    if isinstance(full_well, dict):
        key = band if band in full_well else _NARROW_TO_BROADBAND.get(band, band)
        full_well = full_well.get(key, min(full_well.values()))
    return float(full_well), gain


# BANZAI-reduced instruments deliver science pixels already in electrons
# (header GAIN=1), so a measured/calibrated peak from those frames is *already*
# in electrons and must not be multiplied by the CCD gain again. Raw frames
# (muscat/muscat2) are in ADU and use their CCD gain (e-/ADU) for the
# native->electron conversion. The physical gain in INSTRUMENT_PARAMS (1.8 for
# muscat3/muscat4) is retained only for cross-instrument coef scaling
# (_scale_coef), not for this conversion.
_ELECTRON_NATIVE_INSTRUMENTS = frozenset({"muscat3", "muscat4", "sinistro", "sbig", "qhy600"})


def _electron_gain(instrument: str) -> float:
    """Factor converting a measured native-unit peak to electrons.

    1.0 for BANZAI-reduced data (already electrons); the CCD gain otherwise.
    Not the same as :func:`detector_gain`, which converts electrons to the
    raw detector ADU an observer quotes.
    """
    if instrument in _ELECTRON_NATIVE_INSTRUMENTS:
        return 1.0
    return float(INSTRUMENT_PARAMS.get(instrument, {}).get("gain", 1.0))


# Units a peak count can be given in: raw detector ADU or electrons.
PEAK_UNITS = ("adu", "e")


def detector_gain(instrument: str) -> float:
    """Detector gain (e-/ADU): converts electrons to the raw ADU observers quote.

    BANZAI frames are in electrons (header GAIN=1), but the raw detector
    counts observers plan in -- e.g. MuSCAT3's peak_count_estimator -- are
    electrons / gain (1.8 for muscat3/muscat4, as in prose2's .telescope
    files). sinistro/sbig/qhy600 carry gain 1.0 here, so ADU = e- for them.
    Not the same as :func:`_electron_gain`, which converts a measured
    frame's native units (already e- for BANZAI) to electrons.
    """
    return float(INSTRUMENT_PARAMS.get(instrument, {}).get("gain", 1.0))


# Approximate filter FWHM bandwidth, in nm. Placeholder values pending real
# transmission-curve measurements; update here if exact filter specs become
# available. Used to scale exposure time by filter width: a narrower filter
# passes proportionally fewer photons/sec for the same source (assuming a
# ~flat SED over the band), so it needs a proportionally longer exposure to
# reach the same peak ADU. The star's *magnitude* does not change between
# broad and narrow bands -- only the coefficient (photons/sec) does.
_FILTER_WIDTH_NM = {
    "gp": 140.0, "rp": 100.0, "ip": 100.0, "zs": 100.0,
    "g_narrow": 10.0, "Na_D": 5.0, "i_narrow": 5.0, "z_narrow": 5.0, "r_narrow": 10.0,
}


def _narrowband_offset(band: str) -> float:
    """log10(filter_width_ratio) to apply to a broadband coef for ``band``.

    Returns 0.0 for broadband/unknown bands (no scaling).
    """
    parent = _NARROW_TO_BROADBAND.get(band)
    if parent is None:
        return 0.0
    narrow_w = _FILTER_WIDTH_NM.get(band)
    parent_w = _FILTER_WIDTH_NM.get(parent)
    if not narrow_w or not parent_w:
        return 0.0
    return math.log10(narrow_w / parent_w)

# Band → focus_idx converter
_FOCUS_MM = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


def _muscat3_coef(band: str, focus_mm: float) -> tuple[float, float]:
    """Interpolate MuSCAT3 empirical coef and FWHM for a given band and focus (mm).

    Narrowbands are derived from their broadband parent with a filter-width offset.
    """
    # Resolve narrowband → broadband parent
    parent = _NARROW_TO_BROADBAND.get(band)
    coefs = _MUSCAT3_COEF_B.get(parent or band)
    fwhms = _MUSCAT3_FWHM_PIX.get(parent or band)
    if coefs is None or fwhms is None:
        return (_DEFAULT_COEF, _DEFAULT_FWHM)
    focus_mm = max(0.0, min(6.0, focus_mm))
    idx = focus_mm  # integer focus mm maps directly to index
    lo = int(idx)
    hi = min(lo + 1, 6)
    frac = idx - lo
    if frac == 0:
        c = coefs[lo]
        f = fwhms[lo]
    else:
        c = coefs[lo] + (coefs[hi] - coefs[lo]) * frac
        f = fwhms[lo] + (fwhms[hi] - fwhms[lo]) * frac
    # Apply narrowband offset
    offset = _narrowband_offset(band)
    return (c + offset, f)

# ---------------------------------------------------------------------------
# DB table
# ---------------------------------------------------------------------------

SCHEMA_EXPOSURE = """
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
"""

# Ensure the exposure schema is included when creating the DB.
# We add it to the SCHEMA used by database.py.

# ---------------------------------------------------------------------------
# Helper: read peak from a FITS image
# ---------------------------------------------------------------------------


# Peak-measurement geometry. The box is centred on the target and must be wide
# enough to contain a heavily defocused donut (FWHM up to ~20 px at 6 mm) yet
# small enough to exclude neighbouring stars. ``_PEAK_RANK`` uses the Nth
# brightest pixel in the box (not the single max) so cosmic rays and hot pixels
# don't inflate the measured peak, while a defocused donut's bright rim -- many
# pixels near the true peak -- is still captured.
_PEAK_BOX_HALF = 35
_PEAK_RANK = 5


def _science_image(hdul) -> tuple[np.ndarray, "fits.Header"] | tuple[None, None]:
    """Return (2D science data, header) from a FITS HDU list.

    Prefers BANZAI's named ``SCI`` extension (muscat3/muscat4/sinistro), then
    falls back to the first HDU that holds a 2D image (raw muscat/muscat2, whose
    data lives in the primary HDU).
    """
    try:
        sci = hdul["SCI"]
        if sci.data is not None and getattr(sci.data, "ndim", 0) >= 2 and sci.data.size:
            return sci.data, sci.header
    except (KeyError, IndexError):
        pass
    for hdu in hdul:
        data = hdu.data
        if data is not None and getattr(data, "ndim", 0) >= 2 and data.size:
            return data, hdu.header
    return None, None


def _target_pixel(header, ra: float | None, dec: float | None) -> tuple[float, float] | None:
    """Pixel (x=col, y=row) of the target via the image WCS, or None.

    Returns None when coordinates are missing or the header carries no usable
    celestial WCS (raw muscat/muscat2 have no WCS), so the caller can fall back
    to the frame centre -- where the target is placed by the observer.
    """
    if ra is None or dec is None:
        return None
    try:
        from astropy.wcs import WCS

        wcs = WCS(header)
        if not wcs.has_celestial:
            return None
        coord = SkyCoord(ra=ra, dec=dec, unit=(u.deg, u.deg), frame="icrs")
        x, y = wcs.celestial.world_to_pixel(coord)
        x, y = float(x), float(y)
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        return x, y
    except Exception:
        return None


def _measure_peak(
    fits_path: str,
    ra: float | None = None,
    dec: float | None = None,
) -> float | None:
    """Measure the *target star's* peak pixel value (native units, background-subtracted).

    The target is located via the science-image WCS (BANZAI muscat3/muscat4/
    sinistro); for frames without a celestial WCS (raw muscat/muscat2) the
    target is assumed centred and the box is placed at the frame centre. The
    peak is the ``_PEAK_RANK``-th brightest pixel in a box around the target
    minus the frame's median background -- a cosmic-ray/hot-pixel-robust
    estimate of the star's true peak, which is the quantity that saturates.

    This replaces an earlier whole-frame 99.9th-percentile estimate, which
    measured a field-background level (~hundreds of counts) rather than the
    target's peak and made calibrated coefficients unrelated to real stellar
    peaks. Returns the peak in the frame's native units (electrons for
    BANZAI-reduced data, ADU for raw frames), or None on failure.
    """
    try:
        with fits.open(fits_path, memmap=False) as hdul:
            data, header = _science_image(hdul)
            if data is None:
                return None
            data = np.asarray(data, dtype=float)
            if data.ndim > 2:
                data = data.reshape((-1,) + data.shape[-2:])[0]
            ny, nx = data.shape
            pix = _target_pixel(header, ra, dec)
            cx, cy = (nx / 2.0, ny / 2.0) if pix is None else pix
            cx, cy = int(round(cx)), int(round(cy))
            if not (0 <= cx < nx and 0 <= cy < ny):
                cx, cy = nx // 2, ny // 2
            half = _PEAK_BOX_HALF
            box = data[max(0, cy - half):cy + half + 1,
                       max(0, cx - half):cx + half + 1]
            finite = box[np.isfinite(box)]
            if finite.size == 0:
                return None
            baseline = float(np.median(data[np.isfinite(data)]))
            rank = min(_PEAK_RANK, finite.size)
            peak = float(np.partition(finite.ravel(), -rank)[-rank]) - baseline
            return max(0.0, peak)
    except Exception as exc:
        logger.debug("Failed to read peak from %s: %s", fits_path, exc)
        return None


def _measure_header_fwhm_pix(fits_path: str, instrument: str) -> float | None:
    """Read BANZAI's FWHM estimate and convert arcseconds to pixels.

    ``L1FWHM`` is the BANZAI per-frame seeing estimate in arcseconds.  A
    missing, non-finite, or non-positive value is not a measurement and must
    not be replaced by a plausible-looking constant during calibration.
    """
    pixel_scale = INSTRUMENT_PARAMS.get(instrument, {}).get("pixel_scale")
    if not pixel_scale or pixel_scale <= 0:
        return None
    try:
        value = float(fits.getheader(fits_path, 0).get("L1FWHM"))
    except (OSError, TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value / float(pixel_scale)


# ---------------------------------------------------------------------------
# Magnitude lookup (Pan-STARRS DR1 via Vizier)
# ---------------------------------------------------------------------------

# Thresholds: exclude stars fainter than this from calibration (likely too noisy)
_MAX_CALIB_MAG = 19.0


def _clean_mag(val) -> float | None:
    """Coerce a Vizier table cell to a usable magnitude, or None.

    Rejects masked cells, NaN, non-numeric values, and non-positive magnitudes
    (which signal a missing/flagged measurement in these catalogs).
    """
    if val is None:
        return None
    # astropy masked columns expose a per-cell ``mask`` attribute.
    if getattr(val, "mask", False):
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval) or fval <= 0:
        return None
    return fval


def _query_ps1_mast(coord, radius_arcsec: float):
    """Pan-STARRS DR1 mean PSF magnitudes at MAST, as VizieR's II/349/ps1 names them."""
    from astropy.table import Table
    from muscat_db import http_client

    mags = {"gmag": "gMeanPSFMag", "rmag": "rMeanPSFMag", "imag": "iMeanPSFMag", "zmag": "zMeanPSFMag"}
    response = http_client.get_sync_client().get(
        f"https://{_MAST_PS1}/api/v0.1/panstarrs/dr1/mean.json",
        params={
            "ra": coord.ra.deg, "dec": coord.dec.deg, "radius": radius_arcsec / 3600,
            "nDetections.gt": 2, "pagesize": 50,
            "columns": f"[raMean,decMean,{','.join(mags.values())}]",
        },
        timeout=_MAST_PS1_TIMEOUT_S, follow_redirects=True,
    )
    response.raise_for_status()
    rows = response.json()["data"]
    if not rows:
        return None
    ra, dec, *bands = zip(*rows)
    table = Table({name: np.round(values, 4) for name, values in zip(mags, bands)})
    table["_r"] = coord.separation(SkyCoord(ra * u.deg, dec * u.deg)).arcsec
    table.sort("_r")
    return table


def _query_vizier_catalog(coord, catalog: str, columns: list[str], radius_arcsec: float,
                          servers: list[str]):
    """Query a VizieR catalog at the first of *servers* that answers.

    A server that fails is removed from *servers*, so a caller that passes the
    same list again does not wait for it twice. The last one is kept and gets a
    second try. An answer without a match ends the query.

    Returns the matched, distance-sorted table, or None if no rows or all
    attempts failed.
    """
    from muscat_db.fov import _vizier_server_error

    attempts = len(servers) + 1
    last_exc: Exception | None = None
    for attempt in range(attempts):
        server = servers[0]
        try:
            if server == _MAST_PS1:
                return _query_ps1_mast(coord, radius_arcsec)
            # One instance per request: the shared one is not safe to
            # reconfigure while other threads query with it.
            vizier = _Vizier(
                vizier_server=server, columns=columns, row_limit=-1,
                timeout=_VIZIER_CDS_TIMEOUT_S if server == CDS_VIZIER else _VIZIER_TIMEOUT_S,
            )
            vizier._session.max_redirects = VIZIER_MAX_REDIRECTS
            # astroquery keeps answers on disk, error pages with status 200
            # included, so only the first attempt may use that cache.
            response = vizier.query_region_async(
                coord, radius=radius_arcsec * u.arcsec, catalog=catalog, cache=attempt == 0
            )
            # astroquery parses a failed answer to an empty result, which would
            # pass for "no match".
            response.raise_for_status()
            error = _vizier_server_error(response.text)
            if error or not response.text.startswith("<?xml"):
                raise RuntimeError(error or "VizieR did not return a VOTable")
            result = vizier._parse_result(response)
        except Exception as exc:  # network/server error → next attempt
            last_exc = exc
            if len(servers) > 1:
                servers.pop(0)
            elif attempt < attempts - 1:
                time.sleep(_VIZIER_BACKOFF_SEC)
            continue
        if not result or catalog not in [r.meta.get("name") for r in result]:
            return None
        cat = result[catalog]
        if "_r" in cat.colnames:
            cat.sort("_r")
        return cat if len(cat) else None
    logger.warning("Vizier query for %s failed after %d attempts: %s",
                   catalog, attempts, last_exc)
    return None


def _extract_mags(cat, col_map: dict[str, str]) -> dict[str, float]:
    """Pull g/r/i/z mags, preferring the most complete source in the cone.

    Catalog deblending can place an *incomplete fragment* closer to the target
    than the star itself (e.g. a 2-band detection 0.4" out while the real 4-band
    source sits 1" out). Taking the strictly-nearest source then backfills that
    fragment's spurious magnitudes. Instead, the primary source is the one with
    the most valid bands, ties broken by proximity (the table is distance
    sorted). Any band still missing from the primary is backfilled from the next
    best source, in the same (completeness, proximity) order.
    """
    valid_cols = [c for c in col_map if c in cat.colnames]
    if not valid_cols or len(cat) == 0:
        return {}

    def _valid_count(entry) -> int:
        return sum(1 for c in valid_cols if _clean_mag(entry[c]) is not None)

    # Sort by descending valid-band count, then ascending distance (row order).
    order = sorted(range(len(cat)), key=lambda i: (-_valid_count(cat[i]), i))

    mags: dict[str, float] = {}
    for i in order:
        entry = cat[i]
        for col in valid_cols:
            band = col_map[col]
            if band in mags:
                continue
            cleaned = _clean_mag(entry[col])
            if cleaned is not None:
                mags[band] = cleaned
        if len(mags) == len(col_map):
            break
    return mags


def lookup_magnitudes(
    ra: float,
    dec: float,
    radius_arcsec: float | None = None,
    return_source: bool = False,
):
    """Query catalogs for g/r/i/z magnitudes at the given position.

    Tries Pan-STARRS DR1 first, then SkyMapper DR2 for southern targets, each
    gated to its declination coverage. Within a catalog the cone search widens
    progressively (3→5→10 arcsec) until a match is found, queries are retried on
    transient failures, and missing bands are backfilled from nearby sources.

    Returns a dict like {'gp': 12.5, 'rp': 12.0, 'ip': 11.8, 'zs': 11.5}
    or None if no match found. When ``return_source`` is True, returns a
    ``(mags, source)`` tuple where ``source`` describes the catalog and match
    radius (or None when nothing matched).

    Requires ``astroquery`` (install via ``pip install astroquery`` or
    use the ``prose`` conda env which includes it).
    """
    def _result(mags, source):
        return (mags, source) if return_source else mags

    if not _HAS_ASTROQUERY:
        logger.warning("astroquery not available; install it for catalog lookup")
        return _result(None, None)
    try:
        coord = SkyCoord(ra=ra, dec=dec, unit=(u.deg, u.deg), frame="icrs")
    except Exception as exc:
        logger.warning("Invalid coordinates (%r, %r): %s", ra, dec, exc)
        return _result(None, None)

    radii = (radius_arcsec,) if radius_arcsec is not None else _LOOKUP_RADII_ARCSEC

    cds_failed = False
    for entry in _GRIZ_CATALOGS:
        dec_lo, dec_hi = entry["dec_range"]
        if not (dec_lo <= dec <= dec_hi):
            continue
        col_map = entry["cols"]
        columns = ["_r", *col_map.keys()]
        # A server that fails is dropped for the rest of this lookup.
        servers = [s for s in entry["servers"] if not (cds_failed and s == CDS_VIZIER)]
        for radius in radii:
            # One process-wide gate covers single lookups, batch lookups, and
            # calibration workers. Per-request executors can therefore never
            # multiply outbound catalog concurrency beyond this ceiling.
            with _CATALOG_CALL_SLOTS:
                cat = _query_vizier_catalog(coord, entry["name"], columns, radius, servers)
            cds_failed = CDS_VIZIER not in servers
            if cat is None:
                continue
            mags = _extract_mags(cat, col_map)
            if mags:
                source = f"{entry['label']} (within {radius:.0f}\")"
                logger.info(
                    "Found %d band(s) for (%.4f, %.4f) in %s",
                    len(mags), ra, dec, source,
                )
                return _result(mags, source)

    logger.info("No griz photometry found for (%.4f, %.4f)", ra, dec)
    return _result(None, None)


@lru_cache(maxsize=256)
def _fetch_tic_cached(tic: str, cache_epoch: int) -> dict | None:
    """Exact-ID MAST lookup, bounded to one request with a 20-second timeout.

    The caller supplies an hourly cache epoch; failures are cached as well.
    Never use MAST name resolution, which could itself depend on CDS.
    """
    from muscat_db import http_client

    request = {
        "service": "Mast.Catalogs.Filtered.Tic", "format": "json",
        "params": {
            "columns": "ID,gmag,rmag,imag,zmag,GAIAmag,gaiabp,gaiarp",
            "filters": [{"paramName": "ID", "values": [tic]}],
        },
    }
    try:
        with _CATALOG_CALL_SLOTS:
            response = http_client.get_sync_client().post(
                "https://mast.stsci.edu/api/v0/invoke",
                data={"request": json.dumps(request)}, timeout=20,
            )
            response.raise_for_status()
            data = response.json()
        if data.get("status") != "COMPLETE":
            return None
        for row in data.get("data", []):
            if str(row.get("ID")) == tic:
                return row
    except Exception as exc:
        logger.warning("TIC lookup failed for %s: %s", tic, exc)
    return None


@lru_cache(maxsize=256)
def _fetch_gaia_dr3_cached(ra: float, dec: float, cache_epoch: int) -> dict | None:
    """One small MAST cone, accepting only an unambiguous match within 1 arcsec.

    Fail closed for crowded fields and large epoch/proper-motion offsets.
    A cone result is not assumed to share the TIC's Gaia DR2 source ID.
    """
    from muscat_db import http_client

    request = {
        "service": "Mast.Catalogs.GaiaDR3.Cone", "format": "json",
        "params": {"ra": ra, "dec": dec, "radius": 1 / 3600},
    }
    try:
        with _CATALOG_CALL_SLOTS:
            response = http_client.get_sync_client().post(
                "https://mast.stsci.edu/api/v0/invoke",
                data={"request": json.dumps(request)}, timeout=20,
            )
            response.raise_for_status()
            data = response.json()
        if data.get("status") != "COMPLETE" or len(data.get("data", [])) != 1:
            return None
        row = data["data"][0]
        separation = SkyCoord(ra, dec, unit="deg").separation(
            SkyCoord(float(row["ra"]), float(row["dec"]), unit="deg")
        ).arcsec
        if math.isfinite(separation) and separation <= 1:
            return row
    except Exception as exc:
        logger.warning("Gaia DR3 lookup failed: %s", exc)
    return None


@lru_cache(maxsize=256)
def _fetch_sdss_cached(ra: float, dec: float, cache_epoch: int):
    """Measured PSF griz from SDSS DR17 directly, independent of CDS/MAST.

    Accept one primary clean stellar detection within three arcseconds and
    reject bad individual bands. Return (magnitudes, failure explanation).
    https://www.sdss4.org/dr17/algorithms/photo_flags_recommend/
    """
    from muscat_db import http_client

    ra, dec = float(ra), float(dec)
    if not (math.isfinite(ra) and math.isfinite(dec) and 0 <= ra < 360 and -90 <= dec <= 90):
        return None, "SDSS: invalid coordinates."
    columns = ",".join(f"p.psfMag_{b},p.flags_{b}" for b in "griz")
    # Coordinates are finite floats; no target-name text enters the SQL.
    query = (
        f"SELECT TOP 2 p.ra,p.dec,{columns} FROM PhotoPrimary p "
        f"JOIN dbo.fGetNearbyObjEq({ra:.10f},{dec:.10f},0.05) n ON p.objID=n.objID "
        "WHERE p.type=6 AND p.clean=1 ORDER BY n.distance"
    )
    try:
        with _CATALOG_CALL_SLOTS:
            response = http_client.get_sync_client().get(
                "https://skyserver.sdss.org/dr17/SkyServerWS/SearchTools/SqlSearch",
                params={"cmd": query, "format": "json"}, timeout=20,
            )
            response.raise_for_status()
            rows = response.json()[0]["Rows"]
        if not rows:
            return None, "SDSS: no clean stellar match within 3 arcsec."
        if len(rows) != 1:
            return None, "SDSS: ambiguous stellar matches within 3 arcsec."
        row = {k.lower(): v for k, v in rows[0].items()}
        separation = SkyCoord(ra, dec, unit="deg").separation(
            SkyCoord(float(row["ra"]), float(row["dec"]), unit="deg")
        ).arcsec
        if not math.isfinite(separation) or separation > 3:
            return None, "SDSS: match outside 3 arcsec."
        mags = {}
        # clean is primarily r-band quality; also reject saturated, edge,
        # no-profile, interpolated PSF, and bad-count detections in each band.
        bad_flags = 0x40000 | 0x4 | 0x80 | 0x800000000000 | 0x10000000000
        for b, band in zip("griz", ("gp", "rp", "ip", "zs")):
            mag = _clean_mag(row.get(f"psfmag_{b}"))
            flags = row.get(f"flags_{b}")
            if flags is None:
                continue
            flags = int(flags)
            if mag is not None and mag < 99 and flags & 0x10000000 and not flags & bad_flags:
                mags[band] = mag
        return (mags, None) if mags else (None, "SDSS: no usable unsaturated griz bands.")
    except Exception as exc:
        logger.warning("SDSS lookup failed: %s", exc)
        return None, "SDSS: service unavailable or invalid response."


def lookup_target_magnitudes(target: str):
    """Return coordinates, magnitudes, source, is_approx and approximation reason.

    Measured catalogs always win. ExoFOP/TIC, direct SDSS, and Gaia DR3 at
    MAST keep the fallback independent of CDS. Every empirical result explains
    why measured photometry was unavailable. The whole lookup shares one
    wall-clock budget (``_LOOKUP_TOTAL_TIMEOUT_S``); a stage that runs out of
    time counts as unavailable and the next fallback is tried.

    The position comes from the local NASA/TOI catalogs when they list the
    target, so those names need no online name service.
    """
    from muscat_db import catalog, exofop

    deadline = time.monotonic() + _LOOKUP_TOTAL_TIMEOUT_S
    reasons = []
    local = catalog.resolve_target_astrometry(target, allow_remote=False)
    if local:
        coords = (local["ra"], local["dec"])
    else:
        coords = _run_stage("resolve", deadline, resolve_target_coords, target)
        if coords is _STAGE_TIMED_OUT:
            coords = None
    if coords:
        mags = source = None
        try:
            found = _run_stage("measured", deadline, lookup_magnitudes, *coords, return_source=True)
            if found is not _STAGE_TIMED_OUT:
                mags, source = found
        except Exception as exc:
            logger.warning("Catalog lookup failed for %s: %s", target, exc)
        if mags:
            return coords, mags, source, False, None
        reasons.append("Pan-STARRS/SkyMapper: no usable measurements returned (no match, service unavailable or timed out).")
    else:
        reasons.append("CDS name resolution failed or timed out; Pan-STARRS/SkyMapper were not queried.")
    data = _run_stage("exofop", deadline, exofop.fetch_target_by_name, target)
    if data is _STAGE_TIMED_OUT:
        data = None
    if coords is None and data:
        position = data.get("coordinates") or {}
        try:
            ra, dec = float(position["ra"]), float(position["dec"])
            if not (math.isfinite(ra) and math.isfinite(dec) and 0 <= ra < 360 and -90 <= dec <= 90):
                raise ValueError("Invalid ExoFOP coordinates")
            coords = (ra, dec)
        except (KeyError, TypeError, ValueError):
            pass
    if coords is None:
        return None, None, None, False, None
    epoch = int(time.time() // 3600)
    if data:
        tic = exofop.normalize_tic_input(data["basic_info"]["tic_id"])
        row = _run_stage("tic", deadline, _fetch_tic_cached, tic, epoch)
        if row is _STAGE_TIMED_OUT:
            reasons.append(f"TIC {tic}: timed out.")
        elif row is not None:
            mags = {band: mag for column, band in PS1_TO_BAND.items()
                    if (mag := _clean_mag(row.get(column))) is not None}
            if mags:
                return coords, mags, f"TIC {tic} (MAST)", False, None
            reasons.append(f"TIC {tic}: no usable measured griz.")
        else:
            reasons.append(f"TIC {tic}: unavailable or no matching record.")
    else:
        reasons.append("ExoFOP/TIC: target unresolved, service unavailable or timed out.")
    sdss = _run_stage("sdss", deadline, _fetch_sdss_cached, *coords, epoch)
    mags, sdss_reason = (None, "SDSS: timed out.") if sdss is _STAGE_TIMED_OUT else sdss
    if mags:
        return coords, mags, "SDSS DR17 PSF photometry (within 3 arcsec)", False, None
    reasons.append(sdss_reason)
    # TIC v8 uses Gaia DR2: obtain DR3 rather than silently mixing releases.
    gaia = _run_stage("gaia", deadline, _fetch_gaia_dr3_cached, *coords, epoch)
    if gaia and gaia is not _STAGE_TIMED_OUT:
        g = _clean_mag(gaia.get("phot_g_mean_mag"))
        bp = _clean_mag(gaia.get("phot_bp_mean_mag"))
        rp = _clean_mag(gaia.get("phot_rp_mean_mag"))
        if g is not None and bp is not None and rp is not None:
            mags = gaia_to_griz_transform(g, bp - rp)
            if mags:
                reason = " ".join(reasons) + " Using an empirical Gaia DR3 color relation; these are estimates, not measured griz."
                return coords, mags, "Gaia DR3 to SDSS (approx)", True, reason
    return coords, None, None, False, None


# ---------------------------------------------------------------------------
# Gaia (G, BP-RP) -> griz fallback, for comparison stars with no PS1/SkyMapper match
# ---------------------------------------------------------------------------

# ESA Gaia DR3 documentation, section 5.5.1, Tables 5.8 and 5.10:
# https://gea.esac.esa.int/archive/documentation/GDR3/Data_processing/chap_cu5pho/cu5pho_sec_photSystem/cu5pho_ssec_photRelations.html
# Coefficients are ascending powers of BP-RP for G - SDSS_band, NOT band - G.
# The common range is 0.5 < BP-RP < 2.0 (i is the limiting band); this also
# excludes the g/r red-color region restricted to M giants. See docs/exposure.md.
_GAIA_DR3_SDSS_COEFFS = {
    "gp": (0.2199, -0.6365, -0.1548, 0.0064),
    "rp": (-0.09837, 0.08592, 0.1907, -0.1701, 0.02263),
    "ip": (-0.293, 0.6404, -0.09609, -0.002104),
    "zs": (-0.4619, 0.8992, -0.08271, 0.005029),
}


def gaia_to_griz_transform(gmag: float, bp_rp: float | None) -> dict[str, float] | None:
    """Approximate all four SDSS-like bands from Gaia DR3 G and BP-RP.

    Use only release-matched Gaia DR3/EDR3 photometry, not TIC's DR2 values.
    Reject missing/nonfinite inputs and colors outside the common published
    validity interval. These are exposure-planning estimates, not calibration
    measurements or guaranteed saturation limits.
    """
    if (bp_rp is None or not math.isfinite(bp_rp) or not math.isfinite(gmag)
            or not 0.5 < bp_rp < 2.0):
        return None
    return {band: gmag - sum(c * bp_rp ** power for power, c in enumerate(coeffs))
            for band, coeffs in _GAIA_DR3_SDSS_COEFFS.items()}


def lookup_magnitudes_with_fallback(
    ra: float,
    dec: float,
    gmag: float | None = None,
    bp_rp: float | None = None,
) -> tuple[dict[str, float] | None, str | None, bool]:
    """Griz magnitudes for a star: real catalog first, Gaia-transform fallback second.

    Tries the same Pan-STARRS DR1 / SkyMapper DR2 lookup used for the primary
    target (:func:`lookup_magnitudes`). If that finds no match and a Gaia
    ``(gmag, bp_rp)`` is supplied, falls back to
    :func:`gaia_to_griz_transform`. Which path was used (or that neither
    found anything) is always logged and returned explicitly via
    ``is_approx`` / ``source``, since a UI showing this magnitude needs to be
    able to tell real photometry from an approximation.

    Returns ``(mags, source, is_approx)``; ``mags`` is ``None`` if neither
    path found anything.
    """
    mags, source = lookup_magnitudes(ra, dec, return_source=True)
    if mags:
        logger.info("Griz for (%.4f, %.4f): real catalog match (%s)", ra, dec, source)
        return mags, source, False

    if gmag is not None:
        transformed = gaia_to_griz_transform(gmag, bp_rp)
        if transformed:
            source = "Gaia DR3 color transform (approx): empirical estimate because Pan-STARRS/SkyMapper returned no usable measured griz"
            logger.info(
                "Griz for (%.4f, %.4f): no catalog match, using %s (G=%.2f, BP-RP=%s)",
                ra, dec, source, gmag, bp_rp,
            )
            return transformed, source, True

    logger.info(
        "Griz for (%.4f, %.4f): no catalog match or usable Gaia DR3 color",
        ra, dec,
    )
    return None, None, False


# Matches a leading catalog-prefix token (letters, optionally followed by
# digits -- e.g. "GJ", "K2", "HD") and separates it from the remainder.
# Names that don't start with a letter (e.g. "2MASS J...") don't match, and
# are left to resolve (or not) on the unmodified string only.
_CATALOG_PREFIX_RE = re.compile(r"^([A-Za-z]+[0-9]*)[\s\-]+(.+)$")


def _target_name_variants(name: str) -> list[str]:
    """Alternate spellings of ``name`` to retry against the Sesame resolver.

    CDS Sesame (queried by ``SkyCoord.from_name``) is inconsistently case-
    and separator-sensitive across catalog conventions -- confirmed
    empirically against the live service, not assumed:

    - "GJ 12" resolves, "gj 12" doesn't, but "gj12"/"GJ12" (no separator,
      either case) and "gj 1214" (same lowercase+space shape, different
      number) both do. GJ's dictionary entry is case-sensitive only for the
      space-separated form, and only for some running numbers.
    - "KELT-9" and "TRAPPIST-1" resolve; "KELT 9"/"kelt9"/"KELT9" and
      "TRAPPIST 1"/"trappist1"/"TRAPPIST1" don't. For these the hyphen is
      mandatory and case is irrelevant.
    - "K2-18" resolves; "K2 18"/"k218"/"K218" don't -- same hyphen-only
      pattern.

    There's no single deterministic rule, so on a resolution failure we
    retry the leading prefix token against the plausible separator/case
    combinations (hyphen, space, none) instead of hard-coding a per-catalog
    table that would need updating for every new survey.
    """
    match = _CATALOG_PREFIX_RE.match(name)
    if not match:
        return []

    prefix, rest = match.groups()
    rest = rest.strip()
    prefix_upper = prefix.upper()

    candidates = [
        f"{prefix_upper}-{rest}",
        f"{prefix_upper} {rest}",
        f"{prefix_upper}{rest}",
        f"{prefix}-{rest}",
    ]

    seen = {name}
    variants = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            variants.append(candidate)
    return variants


# Request-scoped deadline: never mutate Astropy's process-wide timeout config.
# The photometry caller bounds its wait separately, including an in-flight I/O.
_COORD_RESOLUTION_DEADLINE = ContextVar("coordinate_resolution_deadline", default=None)


def _query_sesame_coords(name: str) -> SkyCoord:
    """Query Sesame with a per-request timeout without changing global astropy settings."""
    from urllib.parse import quote
    import httpx
    from muscat_db import http_client

    # Preserve astropy's primary and mirror endpoints, with explicit timeouts.
    endpoints = (
        "https://cds.unistra.fr/cgi-bin/nph-sesame/",
        "http://vizier.cfa.harvard.edu/viz-bin/nph-sesame/",
    )
    for index, endpoint in enumerate(endpoints):
        try:
            response = http_client.get_sync_client().get(
                endpoint + "SNV?" + quote(name, safe=""), timeout=5.0,
                follow_redirects=True,
            )
            response.raise_for_status()
            break
        except (httpx.TransportError, httpx.HTTPStatusError):
            if index == len(endpoints) - 1:
                raise
    match = re.search(r"^%J\s+(\S+)\s+(\S+)", response.text, re.MULTILINE)
    if match is None:
        raise ValueError("No Sesame coordinates")
    ra, dec = map(float, match.groups())
    if not (math.isfinite(ra) and math.isfinite(dec) and 0 <= ra < 360 and -90 <= dec <= 90):
        raise ValueError("Invalid Sesame coordinates")
    return SkyCoord(ra=ra * u.deg, dec=dec * u.deg)


def resolve_target_coords(target_name: str) -> tuple[float, float] | None:
    """Resolve a target name to (ra, dec) in degrees using CDS Sesame.

    Network failures stop spelling retries so callers can try an independent
    service promptly. Each request has a five-second inactivity timeout.

    Tries the name exactly as given first. If Sesame rejects it, retries a
    handful of normalized spellings (see :func:`_target_name_variants`)
    before giving up -- see that function's docstring for why a simple
    ``.upper()`` isn't enough.
    """
    import httpx

    stripped = target_name.strip()
    if not stripped:
        return None
    attempts = [stripped, *_target_name_variants(stripped)]

    last_exc: Exception | None = None
    for attempt in attempts:
        deadline = _COORD_RESOLUTION_DEADLINE.get()
        if deadline is not None and time.monotonic() >= deadline:
            return None
        try:
            coord = _query_sesame_coords(attempt)
        except httpx.TransportError as exc:
            last_exc = exc
            break
        except httpx.HTTPStatusError as exc:
            last_exc = exc
            if exc.response.status_code != 404:
                break
            continue
        except Exception as exc:
            last_exc = exc
            continue
        if attempt != stripped:
            logger.info(
                "Resolved target '%s' via normalized spelling '%s'", target_name, attempt
            )
        return (float(coord.ra.deg), float(coord.dec.deg))

    logger.warning(
        "Could not resolve target '%s' (tried %s): %s", target_name, attempts, last_exc
    )
    return None


# ---------------------------------------------------------------------------
# Coeff storage helpers
# ---------------------------------------------------------------------------


_EXPOSURE_SCHEMA_PATHS: set[str] = set()
_EXPOSURE_SCHEMA_LOCK = threading.Lock()


def _conn():
    """Get a connection to the main muscat DB."""
    path = db_path()
    c = connect(path)
    if path not in _EXPOSURE_SCHEMA_PATHS:
        with _EXPOSURE_SCHEMA_LOCK:
            if path not in _EXPOSURE_SCHEMA_PATHS:
                c.executescript(SCHEMA)
                c.executescript(SCHEMA_EXPOSURE)
                c.executescript(exposure_model.SCHEMA)
                _EXPOSURE_SCHEMA_PATHS.add(path)
    return c


def save_coeff(instrument: str, band: str, focus_mm: float, coef: float, fwhm_pix: float, n_frames: int):
    conn = _conn()
    # Round focus to nearest 0.5 mm for binning
    focus_bin = round(focus_mm * 2) / 2
    conn.execute(
        """INSERT OR REPLACE INTO exposure_coeffs
           (instrument, band, focus_mm, coef, fwhm_pix, n_frames, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
        (instrument, band, focus_bin, coef, fwhm_pix, n_frames),
    )
    conn.commit()
    conn.close()


def load_coeffs(instrument: str) -> dict[tuple[str, float], tuple[float, float, int]]:
    """Load all coefficients for an instrument.

    Returns {(band, focus_mm): (coef, fwhm_pix, n_frames)}
    """
    conn = _conn()
    rows = conn.execute(
        "SELECT band, focus_mm, coef, fwhm_pix, n_frames FROM exposure_coeffs WHERE instrument = ?",
        (instrument,),
    ).fetchall()
    conn.close()
    return {(r[0], r[1]): (r[2], r[3], r[4]) for r in rows}


def _scale_coef(instrument: str, band: str, focus_mm: float) -> tuple[float, float]:
    """Scale MuSCAT3 empirical coef for other instruments.

    The scaling accounts for differences in collecting area and pixel scale:
    peak ∝ A_tel * pixel_scale²  (more area = more photons; a star much wider
    than a pixel puts more of its light in a bigger pixel)

    Only the raw-frame instruments (muscat, muscat2) still use this: the
    BANZAI-reduced ones use the archive-calibrated exposure_model instead.
    It is unvalidated for them -- their frames carry no photometric zeropoint
    to check it against.
    """
    coef, fwhm = _muscat3_coef(band, focus_mm)
    params = INSTRUMENT_PARAMS.get(instrument, {})
    muscat3_params = INSTRUMENT_PARAMS.get("muscat3", {})
    area_ratio = (params.get("aperture_m", 1.0) / muscat3_params.get("aperture_m", 2.0)) ** 2
    ps_ratio = (params.get("pixel_scale", 0.267) / muscat3_params.get("pixel_scale", 0.267)) ** 2
    gain_ratio = params.get("gain", 1.8) / muscat3_params.get("gain", 1.8)
    coef = coef + math.log10(area_ratio) + math.log10(ps_ratio) + math.log10(gain_ratio)
    # Scale FWHM by pixel scale ratio (coarser pixels = fewer pixels for same PSF)
    fwhm = fwhm * (params.get("pixel_scale", 0.267) / muscat3_params.get("pixel_scale", 0.267))
    return (coef, fwhm)


def get_coeff(instrument: str, band: str, focus_mm: float, coeffs: dict | None = None):
    """Get (coef, fwhm_pix) for a given instrument+band+focus, interpolating if needed.

    Returns (coef, fwhm_pix), preferring DB-calibrated values. Falls back to
    MuSCAT3 empirical data (scaled for other instruments) when uncalibrated.
    """
    if coeffs is None:
        coeffs = load_coeffs(instrument)

    focus_bin = round(focus_mm * 2) / 2

    # Exact match in DB coeffs
    key = (band, focus_bin)
    if key in coeffs:
        c, f, _ = coeffs[key]
        return (c, f)

    # Nearest-neighbor interpolation among DB coeffs
    candidates = [
        (fb, c, f)
        for (b, fb), (c, f, _) in coeffs.items()
        if b == band
    ]
    if candidates:
        candidates.sort(key=lambda x: abs(x[0] - focus_bin))
        return (candidates[0][1], candidates[0][2])

    # No DB coeffs: fall back to MuSCAT3 empirical data (scaled for other instruments)
    return _scale_coef(instrument, band, focus_mm)


def calibration_status(instrument: str) -> dict:
    """Return count of calibrated bands and focus points for an instrument."""
    if instrument in exposure_model.MODEL_INSTRUMENTS:
        conn = _conn()
        try:
            stored = exposure_model.stored_models(conn, instrument)
        finally:
            conn.close()
        bands = [{"band": band, "mode": mode, "n_frames": model.n_frames, "updated_at": updated}
                 for (band, mode), (model, updated) in sorted(stored.items())]
        return {"n_bands": len(bands), "bands": bands, "model": "archive",
                "source": "archive" if bands else "default"}
    conn = _conn()
    rows = conn.execute(
        """SELECT band, COUNT(*), SUM(n_frames), MAX(updated_at)
           FROM exposure_coeffs WHERE instrument = ?
           GROUP BY band ORDER BY band""",
        (instrument,),
    ).fetchall()
    conn.close()
    return {
        "n_bands": len(rows),
        "bands": [{"band": r[0], "n_focus": r[1], "n_frames": r[2], "updated_at": r[3]} for r in rows],
    }


_CALIBRATION_WORKERS = max(1, int(os.environ.get("MUSCAT_EXPOSURE_CALIBRATION_WORKERS", "2")))
_CALIBRATION_STALE_S = max(300, int(os.environ.get("MUSCAT_EXPOSURE_CALIBRATION_STALE_S", "21600")))
_CALIBRATION_EXECUTOR = ThreadPoolExecutor(
    max_workers=_CALIBRATION_WORKERS,
    thread_name_prefix="exposure-calibration",
)
_CALIBRATION_LOCK = threading.Lock()
_CALIBRATION_CANCEL: dict[str, threading.Event] = {}


def _write_calibration_job(job_id: str, state: str, progress: dict) -> None:
    now = time.time()
    conn = _conn()
    conn.execute(
        "UPDATE exposure_jobs SET state = ?, progress = ?, updated_at = ? WHERE id = ?",
        (state, json.dumps(progress, sort_keys=True), now, job_id),
    )
    conn.commit()
    conn.close()


def _run_calibration_job(job_id: str, instrument: str, cancel_event: threading.Event) -> None:
    def report(phase: str, completed: int, total: int) -> None:
        _write_calibration_job(
            job_id,
            "cancelling" if cancel_event.is_set() else "running",
            {"phase": phase, "completed": completed, "total": total},
        )

    try:
        if cancel_event.is_set():
            _write_calibration_job(job_id, "cancelled", {"phase": "cancelled"})
            return
        _write_calibration_job(job_id, "running", {"phase": "selecting", "completed": 0, "total": 0})
        result = calibrate_instrument(
            instrument,
            cancel_event=cancel_event,
            progress=report,
        )
        if result.get("cancelled"):
            state = "cancelled"
        else:
            state = "done" if result.get("ok") else "error"
        _write_calibration_job(job_id, state, {"phase": state, "result": result})
    except Exception as exc:
        logger.exception("Exposure calibration job %s failed", job_id)
        _write_calibration_job(job_id, "error", {"phase": "error", "error": str(exc)})
    finally:
        with _CALIBRATION_LOCK:
            _CALIBRATION_CANCEL.pop(job_id, None)


def start_calibration(instrument: str) -> dict:
    """Queue one tracked calibration, deduplicated per instrument."""
    if instrument not in INSTRUMENTS:
        raise ValueError("Invalid instrument")
    now = time.time()
    job_id = uuid.uuid4().hex[:16]
    progress = {"phase": "pending", "completed": 0, "total": 0}
    with _CALIBRATION_LOCK:
        conn = _conn()
        # A process crash cannot update its row. Expire only genuinely stale
        # claims so a second live worker is not mistaken for an orphan.
        conn.execute(
            """UPDATE exposure_jobs
               SET state = 'error', progress = ?, updated_at = ?
               WHERE state IN ('pending', 'running', 'cancelling')
                 AND updated_at < ?""",
            (json.dumps({"phase": "error", "error": "stale job recovered after process exit"}), now, now - _CALIBRATION_STALE_S),
        )
        try:
            conn.execute(
                """INSERT INTO exposure_jobs(id, instrument, state, progress, started_at, updated_at)
                   VALUES (?, ?, 'pending', ?, ?, ?)""",
                (job_id, instrument, json.dumps(progress), now, now),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.close()
            raise RuntimeError(f"Calibration is already active for {instrument}") from exc
        conn.close()
        cancel_event = threading.Event()
        _CALIBRATION_CANCEL[job_id] = cancel_event
        try:
            _CALIBRATION_EXECUTOR.submit(_run_calibration_job, job_id, instrument, cancel_event)
        except Exception:
            _CALIBRATION_CANCEL.pop(job_id, None)
            _write_calibration_job(
                job_id, "error", {"phase": "error", "error": "could not queue calibration"}
            )
            raise
    return calibration_job(job_id)


def calibration_job(job_id: str) -> dict:
    conn = _conn()
    row = conn.execute(
        "SELECT id, instrument, state, progress, started_at, updated_at FROM exposure_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    conn.close()
    if row is None:
        raise KeyError(job_id)
    try:
        progress = json.loads(row[3] or "{}")
    except json.JSONDecodeError:
        progress = {}
    return {
        "job_id": row[0], "instrument": row[1], "state": row[2],
        "progress": progress, "started_at": row[4], "updated_at": row[5],
    }


def calibration_jobs(limit: int = 20) -> list[dict]:
    conn = _conn()
    rows = conn.execute(
        """SELECT id FROM exposure_jobs ORDER BY started_at DESC LIMIT ?""",
        (max(1, min(int(limit), 100)),),
    ).fetchall()
    conn.close()
    return [calibration_job(row[0]) for row in rows]


def cancel_calibration(job_id: str) -> dict:
    job = calibration_job(job_id)
    if job["state"] not in {"pending", "running", "cancelling"}:
        return job
    with _CALIBRATION_LOCK:
        event = _CALIBRATION_CANCEL.get(job_id)
        if event is None:
            raise RuntimeError("Calibration worker is not available in this process")
        event.set()
    _write_calibration_job(job_id, "cancelling", {"phase": "cancelling"})
    return calibration_job(job_id)


# ---------------------------------------------------------------------------
# Calibration engine
# ---------------------------------------------------------------------------


def _band_from_filter(filter_val: str) -> str | None:
    """Map raw FITS FILTER value to a canonical band name for the calculator."""
    from muscat_db.band_utils import _FILTER_BAND_ALIAS
    return _FILTER_BAND_ALIAS.get(filter_val)


def _fits_exists(instrument: str, obsdate: str, filename: str) -> str | None:
    """Try to locate a FITS file on disk.

    The filename column in the DB stores the base name without .fits.
    """
    cfg = INSTRUMENTS.get(instrument)
    if not cfg:
        return None
    base = pathlib.Path(cfg.data_dir) / obsdate
    for suffix in (".fits", ".fits.fz", ".fz"):
        p = base / f"{filename}{suffix}"
        if p.is_file():
            return str(p)
    return None


def calibrate_instrument(
    instrument: str,
    max_frames_per_bin: int = 50,
    max_workers: int = 4,
    force: bool = False,
    cancel_event: threading.Event | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> dict:
    """Calibrate exposure coefficients for an instrument from observed FITS frames.

    Strategy:
    1. Query DB for all frames with valid filter, focus, exptime, airmass.
    2. Group by (band, focus_bin) to ensure diverse sampling.
    3. For each frame: read FITS peak, look up target magnitude.
    4. Solve for coefficient.
    5. Average per (band, focus_bin) and save.

    Returns {"ok": bool, "bands_calibrated": int, "total_frames": int, ...}
    """
    from muscat_db.database import _TARGET_EXCLUDE_EXACT

    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "cancelled": True, "instrument": instrument}
    if instrument in exposure_model.MODEL_INSTRUMENTS:
        return exposure_model.calibrate(
            instrument, INSTRUMENTS[instrument].data_dir, EXTINCTION, _conn,
            cancel_event=cancel_event, progress=progress,
        )

    conn = _conn()
    exact_clause = ", ".join(f"'{s}'" for s in _TARGET_EXCLUDE_EXACT)

    # Get frames with valid data for calibration
    frames = conn.execute(
        f"""SELECT filename, obsdate, object, filter, exptime, airmass, focus, ccd, ra, declination
            FROM frames
            WHERE instrument = ?
              AND filter IS NOT NULL AND filter != ''
              AND object IS NOT NULL AND TRIM(object) <> ''
              AND exptime IS NOT NULL AND exptime > 0
              AND airmass IS NOT NULL AND airmass > 0
              AND LOWER(TRIM(object)) NOT IN ({exact_clause})
              AND LOWER(TRIM(object)) NOT LIKE '%flat%'
              AND LOWER(TRIM(object)) NOT LIKE 'dark%'
              AND LOWER(TRIM(object)) NOT LIKE 'bias%'
              AND LOWER(TRIM(object)) NOT LIKE '%test%'
              AND TRIM(object) NOT GLOB '*:*:*'
            ORDER BY RANDOM()""",
        (instrument,),
    ).fetchall()
    conn.close()

    if not frames:
        return {"ok": False, "error": "No usable frames found in DB"}

    # Group by (band, focus_bin) and sample up to max_frames_per_bin
    from collections import defaultdict
    bins: dict[tuple[str, float], list[dict]] = defaultdict(list)

    for row in frames:
        band = _band_from_filter(row[3])
        if band is None:
            continue
        exptime = float(row[4]) if row[4] else 0
        airmass = float(row[5]) if row[5] else 1.0
        focus_val = float(row[6]) if row[6] else 0.0
        if exptime <= 0:
            continue
        focus_bin = round(focus_val * 2) / 2
        key = (band, focus_bin)
        if len(bins[key]) < max_frames_per_bin:
            bins[key].append({
                "filename": row[0],
                "obsdate": row[1],
                "object": row[2],
                "filter": row[3],
                "exptime": exptime,
                "airmass": airmass,
                "focus": focus_val,
                "ccd": row[7],
                "ra": row[8],
                "dec": row[9],
                "band": band,
            })

    if not bins:
        return {"ok": False, "error": "No frames matched known band filters"}

    total_jobs = sum(len(v) for v in bins.values())
    logger.info("Calibrating %s: %d frames in %d band/focus bins",
                instrument, total_jobs, len(bins))
    if progress is not None:
        progress("processing", 0, total_jobs)

    # Cache SIMBAD name → coordinate lookups (shared across threads)
    _simbad_cache: dict[str, tuple[float, float] | None] = {}
    _simbad_lock = threading.Lock()

    def _resolve(item: dict) -> tuple[float, float] | None:
        """Resolve target to (ra, dec) via SIMBAD with caching."""
        obj = item["object"]
        with _simbad_lock:
            if obj in _simbad_cache:
                return _simbad_cache[obj]
        try:
            coord = SkyCoord.from_name(obj)
            result = (float(coord.ra.deg), float(coord.dec.deg))
        except Exception:
            result = None
        with _simbad_lock:
            _simbad_cache[obj] = result
        return result

    # Cache Vizier queries
    _vizier_cache: dict[tuple[float, float], dict | None] = {}
    _vizier_lock = threading.Lock()

    def _lookup(ra: float, dec: float) -> dict | None:
        key = (round(ra, 4), round(dec, 4))
        with _vizier_lock:
            if key in _vizier_cache:
                return _vizier_cache[key]
        # Tight radius for calibration: the SIMBAD-resolved coordinate is the
        # actual target, so avoid widening into neighboring sources.
        mags = lookup_magnitudes(ra, dec, radius_arcsec=3.0)
        with _vizier_lock:
            _vizier_cache[key] = mags
        return mags

    # Process frames: resolve target -> look up magnitude -> measure its peak.
    def _process(item: dict) -> dict | None:
        fits_path = _fits_exists(instrument, item["obsdate"], item["filename"])
        if not fits_path:
            return None

        # Resolve target name via SIMBAD (cached) and look up Pan-STARRS mags
        # first: the coordinate is needed to locate the star in the frame, and
        # skipping the peak read when there's no usable magnitude is cheaper.
        coords = _resolve(item)
        if not coords:
            return None
        mags = _lookup(*coords)
        if not mags:
            return None

        band = item["band"]
        # Narrowband filters share their broadband parent's magnitude (a star's
        # magnitude doesn't change with filter width), so narrow frames can be
        # calibrated directly from data instead of being dropped -- which is what
        # happened before, since lookup_magnitudes only returns broadband keys.
        mag = mags.get(band)
        if mag is None:
            parent = _NARROW_TO_BROADBAND.get(band)
            if parent is not None:
                mag = mags.get(parent)
        if mag is None or mag > _MAX_CALIB_MAG:
            return None

        # Measure the target star's peak at its resolved sky position.
        peak_adu = _measure_peak(fits_path, ra=coords[0], dec=coords[1])
        if peak_adu is None or peak_adu <= 0:
            return None
        fwhm_pix = _measure_header_fwhm_pix(fits_path, instrument)

        item["mags"] = mags
        item["mag_used"] = mag
        item["peak_adu"] = peak_adu
        item["fwhm_pix"] = fwhm_pix
        return item

    processed = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_process, item): item for item_list in bins.values() for item in item_list}
        completed = 0
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                for pending in futures:
                    pending.cancel()
                return {"ok": False, "cancelled": True, "instrument": instrument}
            try:
                result = future.result()
                if result:
                    processed.append(result)
            except Exception as exc:
                logger.debug("Frame processing failed: %s", exc)
            completed += 1
            if progress is not None:
                progress("processing", completed, total_jobs)

    if not processed:
        return {"ok": False, "error": "No frames could be calibrated (check FITS paths and magnitude lookups)"}
    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "cancelled": True, "instrument": instrument}

    # Aggregate by (band, focus_bin)
    agg: dict[tuple[str, float], list[float]] = defaultdict(list)
    fwhm_data: dict[tuple[str, float], list[float]] = defaultdict(list)
    mag_used: dict[tuple[str, float], list[float]] = defaultdict(list)

    for item in processed:
        band = item["band"]
        focus_bin = round(item["focus"] * 2) / 2
        key = (band, focus_bin)
        # ``mag_used`` resolves narrowband parents; ``mags[band]`` would KeyError
        # for narrow bands, whose key is absent from the broadband-only lookup.
        mag = item["mag_used"]
        airmass = item["airmass"]
        exptime = item["exptime"]
        peak_adu = item["peak_adu"]

        # Airmass correction
        k = EXTINCTION.get(band, 0.10)
        mag_eff = mag + k * (airmass - 1.1)

        # Solve: peak_ADU = 10^coef * 10^(-0.4*mag_eff) * exp / 60
        # → coef = log10(peak_ADU) + 0.4*mag_eff - log10(exp/60)
        c = math.log10(peak_adu) + 0.4 * mag_eff - math.log10(exptime / 60.0)
        agg[key].append(c)
        mag_used[key].append(mag)

        if item["fwhm_pix"] is not None:
            fwhm_data[key].append(item["fwhm_pix"])

    bands_calibrated = 0
    total_calib_frames = 0

    for (band, focus_bin), coefs in agg.items():
        coef_mean = float(np.mean(coefs))
        n = len(coefs)
        measured_fwhms = fwhm_data.get((band, focus_bin))
        if measured_fwhms:
            avg_fwhm = float(np.mean(measured_fwhms))
        elif instrument == "muscat3":
            avg_fwhm = _muscat3_coef(band, focus_bin)[1]
        else:
            avg_fwhm = _DEFAULT_FWHM
        save_coeff(instrument, band, focus_bin, coef_mean, avg_fwhm, n)
        bands_calibrated += 1
        total_calib_frames += n

    if progress is not None:
        progress("saving", len(agg), len(agg))

    return {
        "ok": True,
        "instrument": instrument,
        "bands_calibrated": bands_calibrated,
        "total_frames": total_calib_frames,
    }


# ---------------------------------------------------------------------------
# Prediction functions
# ---------------------------------------------------------------------------


class UncalibratedBandError(ValueError):
    """No model exists for this instrument band (and readout mode)."""


def _archive_model(instrument: str, band: str, confmode: str | None) -> exposure_model.BandModel:
    conn = _conn()
    try:
        models = exposure_model.models_for(conn, instrument)
    finally:
        conn.close()
    model = exposure_model.lookup(
        models, instrument, band, confmode, _NARROW_TO_BROADBAND,
        lambda b: 2.5 * _narrowband_offset(b),
    )
    if model is None:
        raise UncalibratedBandError(f"no exposure model for {instrument} band {band}")
    return model


def _archive_result(instrument: str, band: str, mag: float, focus_mm: float, exptime: float,
                    airmass: float, confmode: str | None, seeing: float | None,
                    peak_e: float | None = None) -> dict:
    """calc_peak's result shape from the archive model (peaks in e-, and in ADU at the detector gain)."""
    model = _archive_model(instrument, band, confmode)
    k = EXTINCTION.get(band, 0.10)
    rate = exposure_model.peak_rate(model, mag, airmass, k, focus_mm, seeing)
    if peak_e is None:
        peak_e = rate * exptime
    else:
        exptime = peak_e / rate
    fwhm = exposure_model.fwhm_arcsec(model, focus_mm, seeing, safe=True)
    pct = peak_e / model.level * 100.0
    return {
        "band": band, "mag": mag, "exptime": round(exptime, 1), "focus_mm": focus_mm, "airmass": airmass,
        "peak_adu": round(peak_e / detector_gain(instrument), 0), "peak_electrons": round(peak_e, 0),
        "fwhm_pix": round(fwhm / model.pixscale, 2), "fwhm_arcsec": round(fwhm, 2),
        "pct_full_well": round(pct, 1), "is_saturated": peak_e >= model.level,
        "full_well": model.level, "seeing_arcsec": round(seeing or model.seeing_good, 2),
        "readout_mode": model.mode or None, "model_source": model.source,
    }


def calc_peak(
    instrument: str,
    band: str,
    mag: float,
    focus_mm: float,
    exptime: float,
    airmass: float = 1.1,
    confmode: str | None = None,
    seeing: float | None = None,
) -> dict:
    """Estimate peak pixel count (ADU and electrons) and FWHM.

    BANZAI-reduced instruments use the archive-calibrated model
    (:mod:`muscat_db.exposure_model`), where ``confmode`` selects the readout
    mode and ``seeing`` (arcsec) defaults to the instrument's good seeing.
    muscat/muscat2 use the legacy coefficient table and ignore both.

    Returns:
        {
            "band": str,
            "mag": float,
            "exptime": float,
            "focus_mm": float,
            "airmass": float,
            "peak_adu": float,
            "peak_electrons": float,
            "fwhm_pix": float,
            "fwhm_arcsec": float,
        }
    """
    if instrument in exposure_model.MODEL_INSTRUMENTS:
        return _archive_result(instrument, band, mag, focus_mm, exptime, airmass, confmode, seeing)
    coeffs = load_coeffs(instrument)
    coef, fwhm_pix = get_coeff(instrument, band, focus_mm, coeffs)
    k = EXTINCTION.get(band, 0.10)
    mag_eff = mag + k * (airmass - 1.1)
    logpeak = coef - 0.4 * mag_eff + math.log10(exptime / 60.0)
    peak_adu = 10.0 ** logpeak
    params = INSTRUMENT_PARAMS.get(instrument, {})
    pixel_scale = params.get("pixel_scale", 0.4)
    full_well, _gain_val = _full_well_gain(instrument, band)
    peak_electrons = peak_adu * _electron_gain(instrument)
    pct_full_well = (peak_electrons / full_well) * 100.0 if full_well > 0 else 0.0
    return {
        "band": band,
        "mag": mag,
        "exptime": exptime,
        "focus_mm": focus_mm,
        "airmass": airmass,
        "peak_adu": round(peak_adu, 0),
        "peak_electrons": round(peak_electrons, 0),
        "fwhm_pix": round(fwhm_pix, 2),
        "fwhm_arcsec": round(fwhm_pix * pixel_scale, 2),
        "pct_full_well": round(pct_full_well, 1),
        "is_saturated": peak_electrons >= full_well,
    }


def calc_exptime(
    instrument: str,
    band: str,
    mag: float,
    focus_mm: float,
    target_adu: float,
    airmass: float = 1.1,
    confmode: str | None = None,
    seeing: float | None = None,
) -> dict:
    """Estimate exposure time needed to reach a target peak in detector ADU.

    Returns same dict as calc_peak but with exptime as the derived value.
    """
    if instrument in exposure_model.MODEL_INSTRUMENTS:
        peak_e = target_adu * detector_gain(instrument)
        return _archive_result(instrument, band, mag, focus_mm, 0.0, airmass, confmode, seeing, peak_e=peak_e)
    coeffs = load_coeffs(instrument)
    coef, fwhm_pix = get_coeff(instrument, band, focus_mm, coeffs)
    k = EXTINCTION.get(band, 0.10)
    mag_eff = mag + k * (airmass - 1.1)
    # peak_ADU = 10^coef * 10^(-0.4*mag_eff) * exp / 60
    # → exp = target_ADU * 60 / (10^coef * 10^(-0.4*mag_eff))
    exptime = target_adu * 60.0 / (10.0 ** (coef - 0.4 * mag_eff))
    params = INSTRUMENT_PARAMS.get(instrument, {})
    pixel_scale = params.get("pixel_scale", 0.4)
    full_well, _gain_val = _full_well_gain(instrument, band)
    peak_electrons = target_adu * _electron_gain(instrument)
    pct_full_well = (peak_electrons / full_well) * 100.0 if full_well > 0 else 0.0
    return {
        "band": band,
        "mag": mag,
        "exptime": round(exptime, 1),
        "focus_mm": focus_mm,
        "airmass": airmass,
        "peak_adu": round(target_adu, 0),
        "peak_electrons": round(peak_electrons, 0),
        "fwhm_pix": round(fwhm_pix, 2),
        "fwhm_arcsec": round(fwhm_pix * pixel_scale, 2),
        "pct_full_well": round(pct_full_well, 1),
        "is_saturated": peak_electrons >= full_well,
    }


def full_well_e(instrument: str, band: str, confmode: str | None = None) -> float:
    """Saturation level (e-) for one instrument band and readout mode."""
    if instrument in exposure_model.MODEL_INSTRUMENTS:
        return _archive_model(instrument, band, confmode).level
    return _full_well_gain(instrument, band)[0]


# Focus grid for the model's coefficient table, per kind family (mm).
_MODEL_FOCUS_STEP_MM = {"qhy600": 0.1}


def model_coeff_rows(instrument: str, confmode: str | None = None) -> list[dict]:
    """The archive model expressed as the legacy coefficient table.

    ``coef`` is log10 of the peak (e-) a mag-0 star gives in 60 s at airmass
    1.1, the quantity the legacy table stored, so the page's table and plot
    keep their meaning. Focus runs up to LCO's defocus limit.
    """
    from muscat_db import lco

    conn = _conn()
    try:
        models = exposure_model.models_for(conn, instrument)
    finally:
        conn.close()
    mode = confmode if confmode in exposure_model.MODEL_MODES.get(instrument, ()) else exposure_model.default_mode(instrument)
    limit = min(lco._DEFOCUS_LIMIT_MM.get(instrument, 6.0), 6.0)
    step = _MODEL_FOCUS_STEP_MM.get(instrument, 0.5)
    rows = []
    for (band, model_mode), model in sorted(models.items()):
        if model_mode != mode:
            continue
        for i in range(int(round(limit / step)) + 1):
            focus = round(i * step, 3)
            rate = exposure_model.peak_rate(model, 0.0, 1.1, EXTINCTION.get(band, 0.10), focus)
            fwhm = exposure_model.fwhm_arcsec(model, focus, safe=True)
            rows.append({"band": band, "focus_mm": focus, "coef": round(math.log10(rate * 60.0), 4),
                         "fwhm_pix": round(fwhm / model.pixscale, 2), "n_frames": model.n_frames})
    return rows


def model_summary(instrument: str) -> dict:
    """Per readout mode and band: saturation level, default seeing, pixel scale, source."""
    if instrument not in exposure_model.MODEL_INSTRUMENTS:
        return {}
    conn = _conn()
    try:
        models = exposure_model.models_for(conn, instrument)
    finally:
        conn.close()
    summary: dict = {}
    for (band, mode), model in sorted(models.items()):
        summary.setdefault(mode, {})[band] = {
            "level": model.level, "seeing_good": round(model.seeing_good, 2),
            "pixscale": model.pixscale, "source": model.source,
        }
    return summary


def calc_all_bands(
    instrument: str,
    mags: dict[str, float],
    focus_mm: float,
    airmass: float = 1.1,
    sat_frac: float = 0.5,
    mode: str = "exptime",
    exptime: float | None = None,
    target_peak: float | None = None,
    confmode: str | None = None,
    extra_sources: list[dict] | None = None,
    seeing: float | None = None,
    peak_unit: str = "adu",
) -> dict:
    """Calculate for all bands, optionally across the target plus extra sources.

    mode="exptime": returns exposure time to reach sat_frac of full well.
    mode="peak": returns peak count for a given exptime.

    Full well is looked up per band (see ``_full_well_gain``): muscat3/muscat4
    saturate at meaningfully different levels per band, so the sat_frac-derived
    target ADU is computed separately for each band rather than once for the
    whole instrument. When ``target_peak`` is provided (custom peak mode), it
    overrides the sat_frac-derived target uniformly across all bands;
    ``peak_unit`` says whether it is in detector ADU ("adu") or electrons ("e").

    confmode: readout mode of a multi-site instrument (Sinistro
    "central_2k_2x2"/"full_frame", QHY600 "central30x30"/"full_frame"). It
    sets the pixel scale and saturation level: Sinistro's 2x2-binned mode
    saturates near 2x the unbinned level. ``seeing`` (arcsec) defaults to the
    instrument's good seeing.

    ``extra_sources`` is an optional list of ``{"label": str, "mags": {band: mag}}``
    dicts (e.g. bright comparison stars from the FOV optimizer). MuSCAT
    instruments expose every star in the field simultaneously, so a
    comparison star that saturates before the target caps the usable
    exposure just as much as a limiting band does. Each source's bands are
    calculated the same way as the target's and tagged with ``source_label``
    / ``is_target`` in the returned per-band dict; ``recommended_exptime`` is
    the minimum across every (source, band) pair, not just the target's.
    """
    if peak_unit not in PEAK_UNITS:
        raise ValueError(f"peak_unit must be one of {PEAK_UNITS}, not {peak_unit!r}")
    gain = detector_gain(instrument)
    target_adu = None
    if target_peak is not None:
        target_adu = target_peak / gain if peak_unit == "e" else target_peak
    sources = [{"label": "Target", "mags": mags}, *(extra_sources or [])]

    # Sort by band order: gp, rp, ip, zs, then narrow; ties broken by source
    # order (target first) so same-band rows from different sources stay
    # grouped together in the output.
    band_order = {"gp": 0, "rp": 1, "ip": 2, "zs": 3,
                  "g_narrow": 4, "r_narrow": 5, "Na_D": 6, "i_narrow": 7, "z_narrow": 8}

    results: list[dict] = []
    for source_idx, source in enumerate(sources):
        label = source.get("label") or ("Target" if source_idx == 0 else f"Comp {source_idx}")
        for band, mag in source["mags"].items():
            if mode == "exptime":
                if target_adu is not None:
                    band_target_adu = target_adu
                else:
                    # full_well is in electrons; calc_exptime takes detector ADU.
                    band_target_adu = full_well_e(instrument, band, confmode) * sat_frac / gain
                r = calc_exptime(instrument, band, mag, focus_mm, band_target_adu, airmass, confmode, seeing)
            else:
                r = calc_peak(instrument, band, mag, focus_mm, exptime or 30.0, airmass, confmode, seeing)
            r["source_label"] = label
            r["is_target"] = source_idx == 0
            r["_sort_key"] = (band_order.get(band, 99), source_idx)
            results.append(r)

    results.sort(key=lambda r: r["_sort_key"])
    for r in results:
        del r["_sort_key"]

    # Recommended exposure time: minimum among all (source, band) pairs that
    # keeps everyone below saturation.
    if mode == "exptime":
        rec = min(r["exptime"] for r in results) if results else 0
    else:
        rec = None

    return {
        "instrument": instrument,
        "focus_mm": focus_mm,
        "airmass": airmass,
        "sat_frac": sat_frac,
        "mode": mode,
        "peak_unit": peak_unit,
        "results": results,
        "recommended_exptime": round(rec, 1) if rec else None,
    }
