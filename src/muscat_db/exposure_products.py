"""Extract empirical exposure samples from MuSCAT and MuSCAT2 light curves.

Catalog JD-STRT is JD minus 2450000, rounded to six decimals (±0.0432 s).
Legacy GJD_UTC can be exposure start; recent products use mid-exposure.
Identify the convention for a whole CSV before using any of its measurements.
"""

from __future__ import annotations

import csv
import logging
import math
import re
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from astropy.io import fits

from muscat_db import database, exposure, photometry, transit_fit
from muscat_db.band_utils import _FILTER_BAND_ALIAS

logger = logging.getLogger(__name__)
_TOL_DAYS = 0.05 / 86400
_COLUMNS = {"GJD_UTC", "Peak(ADU)", "Bkg(ADU)", "FWHM(pix)"}


@dataclass(frozen=True)
class ProductSample:
    instrument: str
    date: str
    target: str
    band: str
    filename: str
    product: Path
    mag: float
    mag_source: str | None
    mag_is_approx: bool
    exptime: float
    airmass: float
    focus: float | None  # native units: mm (MuSCAT), microns (MuSCAT2)
    fwhm_pix: float
    peak_e: float
    peak_radius_pix: float | None


def _number(value):
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def _match(times, frames, midpoint):
    # Exposure lengths can change within a run. Sort after applying the offset.
    indexed = sorted(
        (frame["jd_start"] + (frame["exptime"] / 172800 if midpoint else 0), i)
        for i, frame in enumerate(frames)
    )
    stamps = [stamp for stamp, _ in indexed]
    ids = []
    ambiguous = 0
    max_error = 0.0
    for time in times:
        lo = bisect_left(stamps, time - _TOL_DAYS)
        hi = bisect_right(stamps, time + _TOL_DAYS)
        if hi - lo == 1:
            ids.append(indexed[lo][1])
            max_error = max(max_error, abs(stamps[lo] - time) * 86400)
        elif hi > lo:
            ambiguous += 1
    duplicates = len(ids) - len(set(ids))
    unmatched = len(times) - len(ids) - ambiguous
    if duplicates or ambiguous or unmatched:
        return None, f"{unmatched} unmatched, {ambiguous} ambiguous, {duplicates} repeated frames"
    if len({frames[i]["ccd"] for i in ids}) != 1:
        return None, "matches span multiple CCDs"
    return (ids, max_error), "matched"


def _gain(inst, date, filename):
    path = exposure._fits_exists(inst, date, filename)
    if path:
        try:
            header = fits.getheader(path, 0)
        except (OSError, ValueError) as exc:
            logger.warning("Cannot read gain for %s: %s", path, exc)
            return None
        if "GAIN" in header:
            return _number(header["GAIN"])
        # MuSCAT camera headers document these e-/ADU settings on GAINID.
        return {1: 4.0, 2: 2.0, 3: 1.0}.get(_number(header.get("GAINID")))
    return None


def _product_samples(path, frames, inst, date, target, band, magnitudes, gain):
    with path.open(newline="") as f:
        reader = csv.DictReader(f, strict=True)
        if not _COLUMNS.issubset(reader.fieldnames or ()):
            logger.warning("Skipping %s: missing light-curve columns", path)
            return
        has_radius = "PeakRadius(pix)" in reader.fieldnames
        rows = list(reader)
    if not rows:
        return
    times = [_number(r["GJD_UTC"]) for r in rows]
    if None in times:
        logger.warning("Skipping %s: invalid GJD_UTC", path)
        return
    times = [time - 2450000 for time in times]
    starts, start_note = _match(times, frames, False)
    mids, mid_note = _match(times, frames, True)
    if bool(starts) == bool(mids):
        reason = (
            "both time conventions match"
            if starts
            else f"start: {start_note}. Midpoint: {mid_note}"
        )
        logger.warning("Skipping %s (%d rows): %s", path, len(rows), reason)
        return
    indices, max_error = mids or starts
    logger.info(
        "%s: %d unique %s matches, largest residual %.4f s",
        path,
        len(rows),
        "midpoint" if mids else "start",
        max_error,
    )
    rejected = Counter()
    for row, index in zip(rows, indices, strict=True):
        frame = frames[index]
        focus = _number(frame["focus"])
        if focus is not None and focus >= 999000:
            rejected["placeholder focus"] += 1
            continue
        peak, sky, width = (_number(row[col]) for col in ("Peak(ADU)", "Bkg(ADU)", "FWHM(pix)"))
        radius = _number(row.get("PeakRadius(pix)"))
        if peak is None or sky is None or peak <= sky or width is None or width <= 0:
            rejected["invalid peak, background or FWHM"] += 1
            continue
        if (has_radius and (radius is None or radius <= 0)) or (not has_radius and width > 10):
            rejected["unusable peak aperture"] += 1
            continue
        airmass = _number(frame["airmass"])
        if airmass is None or airmass < 1:
            rejected["invalid airmass"] += 1
            continue
        _, mags, source, approx, _ = magnitudes(target)
        mag = _number((mags or {}).get(exposure._NARROW_TO_BROADBAND.get(band, band)))
        if mag is None:
            rejected["missing magnitude"] += 1
            continue
        factor = gain(inst, date, frame["filename"])
        if factor is None or factor <= 0:
            rejected["missing or invalid gain"] += 1
            continue
        yield ProductSample(
            instrument=inst,
            date=date,
            target=target,
            band=band,
            filename=frame["filename"],
            product=path,
            mag=mag,
            mag_source=source,
            mag_is_approx=approx,
            exptime=frame["exptime"],
            airmass=airmass,
            focus=focus or None,
            fwhm_pix=width,
            peak_e=(peak - sky) * factor,
            peak_radius_pix=radius,
        )
    if rejected:
        logger.info("%s: excluded rows %s", path, dict(rejected))


def iter_product_rows(inst: str) -> Iterator[ProductSample]:
    """Yield each eligible frame once, preferring aperture peaks, then newer CSVs.

    Read the catalog and products in place. Lookup results (including misses)
    last for one invocation. Keep only one night's frames and gains in memory.
    """
    if inst not in {"muscat", "muscat2"}:
        raise ValueError("Product calibration supports muscat and muscat2")

    magnitudes = cache(exposure.lookup_target_magnitudes)

    with database.get_conn(database.db_path(), readonly=True, row_factory=sqlite3.Row) as conn:
        for date in photometry.output_dates(inst):
            targets = photometry.discovered_targets(inst, date)
            if not targets:
                continue
            grouped = defaultdict(lambda: defaultdict(list))
            names = defaultdict(set)
            for frame in conn.execute(
                "SELECT object, filter, ccd, filename, jd_start, exptime, focus, airmass FROM frames "
                "WHERE instrument=? AND obsdate=? AND jd_start IS NOT NULL AND exptime>0",
                (inst, date),
            ):
                target = frame["object"]
                band = _FILTER_BAND_ALIAS.get(frame["filter"])
                if target and band:
                    names[target.replace(" ", "")].add(target)
                    grouped[target][band].append(frame)

            gain = cache(_gain)
            for token in targets:
                candidates = names[token]
                if len(candidates) != 1:
                    logger.warning(
                        "Skipping %s/%s/%s: %d matching target names",
                        inst,
                        date,
                        token,
                        len(candidates),
                    )
                    continue
                (target,) = candidates
                pattern = re.compile(rf"{re.escape(token)}_{inst}_(.+)_\d{{6}}\.csv")
                best = {}
                products = transit_fit.get_csv_lightcurves(inst, date, target)
                for path in products:
                    match = pattern.fullmatch(path.name)
                    if not match:
                        continue
                    band = _FILTER_BAND_ALIAS.get(match[1])
                    if not band:
                        continue
                    try:
                        mtime = path.stat().st_mtime_ns
                        for sample in _product_samples(
                            path, grouped[target][band], inst, date, target, band, magnitudes, gain
                        ):
                            priority = (sample.peak_radius_pix is not None, mtime, path)
                            previous = best.get(sample.filename)
                            if previous is None or priority > previous[0]:
                                best[sample.filename] = priority, sample
                    except (OSError, UnicodeError, csv.Error) as exc:
                        logger.warning("Skipping %s: %s", path, exc)
                for _, sample in best.values():
                    yield sample
