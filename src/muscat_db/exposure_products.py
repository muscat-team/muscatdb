"""Extract exposure-model samples from MuSCAT3 and MuSCAT4 light curves.

The samples check the BANZAI-header exposure models against peaks measured on
real targets. Exposure time and defocus are settings of a sequence (one night,
target and band), so they come from the obslog rather than from a per-frame
match. A sequence that mixes settings is skipped.

MuSCAT and MuSCAT2 refocus within a sequence, so they need a per-frame match and
are not supported here.
"""

from __future__ import annotations

import csv
import logging
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from muscat_db import database, exposure, photometry, product_record
from muscat_db.band_utils import _FILTER_BAND_ALIAS

logger = logging.getLogger(__name__)

PRODUCT_INSTRUMENTS = frozenset({"muscat3", "muscat4"})
# First prose2 release that searches for the peak inside the photometric
# aperture (jpdeleon/prose2#54). Older ones used a fixed 11x11 pixel box, which
# misses the ring of a defocused star.
_APERTURE_PEAK_VERSION = (3, 6)
_FIXED_BOX_MAX_FWHM_PIX = 10.0
# Focus tracking moves the recorded offset by at most 0.04 mm within a
# sequence of 100 or more frames. Deliberate changes are 1 mm or more.
_SAME_FOCUS_MM = 0.1
_DIFFUSER_SUFFIX = "*diffuser"


@dataclass(frozen=True)
class ProductSample:
    instrument: str
    date: str
    target: str
    band: str
    product: Path
    mag: float
    mag_source: str | None
    mag_is_approx: bool
    exptime: float
    airmass: float
    defocus_mm: float
    fwhm_pix: float
    peak_e: float  # sky subtracted
    is_aperture_peak: bool


@dataclass(frozen=True)
class _Sequence:
    target: str
    exptime: float
    defocus_mm: float


@dataclass(frozen=True)
class _Product:
    path: Path
    band: str
    is_aperture_peak: bool
    mtime_ns: int


def _number(value) -> float | None:
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def _sequences(conn, inst: str, date: str) -> dict[tuple[str, str], _Sequence]:
    """``(target without spaces, band) -> settings`` for a night's unmixed sequences."""
    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT object, filter, exptime, MIN(focus) AS low, MAX(focus) AS high, "
        "COUNT(*) > COUNT(focus) AS has_unknown_focus FROM frames "
        "WHERE instrument=? AND obsdate=? AND object<>'' AND filter<>'' AND exptime>0 "
        "GROUP BY object, filter, exptime",
        (inst, date),
    ):
        band = _FILTER_BAND_ALIAS.get(row["filter"].removesuffix(_DIFFUSER_SUFFIX))
        if band:
            groups.setdefault((row["object"].replace(" ", ""), band), []).append(row)

    sequences = {}
    for key, rows in groups.items():
        problem = None
        if any(r["filter"].endswith(_DIFFUSER_SUFFIX) for r in rows):
            problem = "diffuser in the beam"
        elif any(r["has_unknown_focus"] for r in rows):
            problem = "frames without a recorded focus"
        elif len({r["exptime"] for r in rows}) > 1:
            problem = "more than one exposure time"
        elif max(r["high"] for r in rows) - min(r["low"] for r in rows) > _SAME_FOCUS_MM:
            problem = "more than one defocus"
        if problem:
            logger.info("Skipping sequence %s/%s/%s/%s: %s", inst, date, *key, problem)
            continue
        middle = (max(r["high"] for r in rows) + min(r["low"] for r in rows)) / 2
        sequences[key] = _Sequence(rows[0]["object"], rows[0]["exptime"], abs(middle))
    return sequences


def _has_aperture_peak(rdir: Path) -> bool:
    """Whether the run's recorded prose2 version measures peaks in the aperture."""
    record = product_record.read_record(rdir) or {}
    version = (record.get("tool_versions") or {}).get("prose")
    match = re.match(r"(\d+)\.(\d+)", version or "")
    return bool(match) and (int(match[1]), int(match[2])) >= _APERTURE_PEAK_VERSION


def _products(inst: str, date: str, target: str) -> list[_Product]:
    """Light curves of the target's full runs, best first.

    Aperture peaks come before fixed-box ones, then newer files before older.
    """
    token = target.replace(" ", "")
    pattern = re.compile(rf"{re.escape(token)}_{inst}_(.+)_\d{{6}}\.csv")
    products = []
    runs, _ = photometry.list_photometry_runs(inst, date, target)
    for run in runs:
        if run.run_type == "test":
            continue
        rdir = photometry.run_output_dir(inst, date, target, run.run_id or None)
        coverage = photometry.read_band_coverage(inst, date, target, run.run_id)
        excluded = {
            _FILTER_BAND_ALIAS.get(name, name)
            for name, row in coverage["bands"].items()
            if row.get("outcome") in {"failed", "unverified"}
        } if coverage else set()
        # Targets share the legacy directory, so its record may be another's.
        is_aperture_peak = not run.is_legacy and _has_aperture_peak(rdir)
        for path in rdir.glob("*.csv"):
            match = pattern.fullmatch(path.name)
            band = _FILTER_BAND_ALIAS.get(match[1]) if match else None
            if band and band not in excluded:
                products.append(_Product(path, band, is_aperture_peak, path.stat().st_mtime_ns))
    return sorted(products, key=lambda p: (p.is_aperture_peak, p.mtime_ns, p.path), reverse=True)


def _measurements(product: _Product) -> list[tuple[float, float, float]]:
    """``(airmass, FWHM in pixels, sky-subtracted peak)`` of each usable row."""
    with product.path.open(newline="") as f:
        reader = csv.DictReader(f, strict=True)
        # BANZAI pixels are electrons (GAIN=1). Older products label them ADU.
        columns = {name.split("(")[0]: name for name in reader.fieldnames or ()}
        if not {"Airmass", "FWHM", "Peak", "Bkg"}.issubset(columns):
            logger.warning("Skipping %s: missing light-curve columns", product.path)
            return []
        rows = list(reader)

    kept = []
    rejected = Counter()
    for row in rows:
        airmass, width, peak, sky = (
            _number(row[columns[name]]) for name in ("Airmass", "FWHM", "Peak", "Bkg")
        )
        if peak is None or sky is None or peak <= sky or width is None or width <= 0:
            rejected["invalid peak, background or FWHM"] += 1
        elif not product.is_aperture_peak and width > _FIXED_BOX_MAX_FWHM_PIX:
            rejected["image wider than the fixed peak box"] += 1
        elif airmass is None or airmass < 1:
            rejected["invalid airmass"] += 1
        else:
            kept.append((airmass, width, peak - sky))
    if rejected:
        logger.info("%s: excluded rows %s", product.path, dict(rejected))
    return kept


def _best_measurements(products: list[_Product]) -> dict[str, tuple[_Product, list]]:
    """The first product with usable rows for each band."""
    best = {}
    for product in products:
        if product.band in best:
            continue
        try:
            measurements = _measurements(product)
        except (OSError, UnicodeError, csv.Error) as exc:
            logger.warning("Skipping %s: %s", product.path, exc)
            continue
        if measurements:
            best[product.band] = product, measurements
    return best


def iter_product_rows(inst: str) -> Iterator[ProductSample]:
    """Yield the usable light-curve rows of one product per night, target and band.

    Bands reported as failed or unverified are skipped. Historical products with
    no band report or fallback warning remain eligible.
    Magnitudes are looked up once per target name for each call, misses included.
    """
    if inst not in PRODUCT_INSTRUMENTS:
        raise ValueError(f"Product calibration supports {', '.join(sorted(PRODUCT_INSTRUMENTS))}")

    magnitudes = cache(exposure.lookup_target_magnitudes)
    with database.get_conn(database.db_path(), readonly=True, row_factory=sqlite3.Row) as conn:
        for date in photometry.output_dates(inst):
            sequences = _sequences(conn, inst, date)
            targets = {token: seq.target for (token, _), seq in sequences.items()}
            for token, target in sorted(targets.items()):
                products = [p for p in _products(inst, date, target) if (token, p.band) in sequences]
                for band, (product, measurements) in _best_measurements(products).items():
                    sequence = sequences[token, band]
                    _, mags, source, is_approx, _ = magnitudes(sequence.target)
                    mag = _number((mags or {}).get(exposure._NARROW_TO_BROADBAND.get(band, band)))
                    if mag is None:
                        logger.info("Skipping %s: no %s magnitude", product.path, band)
                        continue
                    for airmass, width, peak in measurements:
                        yield ProductSample(
                            instrument=inst,
                            date=date,
                            target=sequence.target,
                            band=band,
                            product=product.path,
                            mag=mag,
                            mag_source=source,
                            mag_is_approx=is_approx,
                            exptime=sequence.exptime,
                            airmass=airmass,
                            defocus_mm=sequence.defocus_mm,
                            fwhm_pix=width,
                            peak_e=peak,
                            is_aperture_peak=product.is_aperture_peak,
                        )
