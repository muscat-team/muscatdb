"""LAMOST archive spectra near a target position.

DR11 is queried over TAP, in both the medium-resolution (MRS) and
low-resolution (LRS) tables. DR8 has no TAP service, so its cone search is used
to add the LRS spectra that later releases no longer carry.

Radial velocities are LAMOST's own DR11 ``rv``, shown as given: LAMOST leaves it
blank for some low-S/N spectra that still have a redshift, so it is not derived
from ``z``. The DR8 cone search returns no ``rv``, so DR8 rows have none.
"""

from __future__ import annotations

import asyncio
import logging
import math
import xml.etree.ElementTree as ET

import httpx

from muscat_db import http_client
from muscat_db.catalog import _angular_sep_arcsec

logger = logging.getLogger(__name__)

DR11_TAP_URL = "https://www.lamost.org/dr11/v2.0/voservice/tap/sync"
DR8_CONE_URL = "https://www.lamost.org/dr8/v2.0/voservice/conesearch"
MRS_TABLE, MRS_COLUMNS = "public.med_combined", "band, snr"
LRS_TABLE, LRS_COLUMNS = "public.combined", "snrg, snri, rv, rv_err"
TIMEOUT_S = 30.0

# A fibre is about 3.3 arcsec across; the rest allows for catalogue offsets.
MATCH_RADIUS_ARCSEC = 5.0
# LAMOST input positions and ours can differ in epoch by up to J2000 to J2016.
EPOCH_SPAN_YR = 16.0
MISSING = -9999.0  # LAMOST's null, in numeric and ID columns alike

COLUMNS = [
    "sep_arcsec", "gaia_source_id", "survey", "release", "obsid", "obsdate", "band", "snr",
    "snrg", "snri", "rv_km_s", "rv_err_km_s", "designation", "planid", "spid", "fiberid",
]


def match_radius_arcsec(pmra: float | None, pmdec: float | None) -> float:
    """Search radius, widened by how far the star moves between epochs (mas/yr in)."""
    return MATCH_RADIUS_ARCSEC + math.hypot(pmra or 0.0, pmdec or 0.0) * EPOCH_SPAN_YR / 1000.0


def _parse_votable(xml_text: str) -> list[dict]:
    """Rows of a VOTable of any version, keyed by column name.

    DR8 prefixes every column with its table name ("catalogue_obsid").
    """
    root = ET.fromstring(xml_text)
    cols = [f.get("name", "").removeprefix("catalogue_") for f in root.iterfind(".//{*}FIELD")]
    rows = ([td.text or "" for td in tr.iterfind("{*}TD")] for tr in root.iterfind(".//{*}TR"))
    return [dict(zip(cols, vals)) for vals in rows if len(vals) == len(cols)]


async def _fetch(url: str, params: dict) -> list[dict]:
    """GET a VOTable, retrying one timeout: the service has transient stalls."""
    for attempt in (1, 2):
        try:
            resp = await http_client.get_async_client().get(url, params=params, timeout=TIMEOUT_S)
            resp.raise_for_status()
            return _parse_votable(resp.text)
        except httpx.TimeoutException:
            logger.warning("LAMOST timeout from %s (attempt %d/2)", url, attempt)
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


def _tap_params(table: str, columns: str, ra: float, dec: float, radius_deg: float) -> dict:
    adql = (
        f"SELECT TOP 200 obsid, ra, dec, gaia_source_id, obsdate, designation, planid, spid, fiberid, {columns} "
        f"FROM {table} WHERE CONTAINS(POINT(ra, dec), CIRCLE({ra}, {dec}, {radius_deg:.7f})) = 1 "
        "ORDER BY obsdate DESC"
    )
    return {"REQUEST": "doQuery", "LANG": "ADQL", "QUERY": adql}


def _velocity(value: str | None) -> str:
    """A LAMOST velocity in km/s, blank when LAMOST gives none."""
    if not value or float(value) <= MISSING:
        return ""
    return f"{float(value):.2f}"


def _display_row(raw: dict, survey: str, release: str, ra: float, dec: float) -> dict:
    gaia = raw.get("gaia_source_id", "")
    return {
        **{col: raw.get(col, "") for col in COLUMNS},
        "sep_arcsec": f"{_angular_sep_arcsec(ra, dec, float(raw['ra']), float(raw['dec'])):.1f}",
        "gaia_source_id": "" if gaia.startswith("-") else gaia,
        "survey": survey,
        "release": release,
        "rv_km_s": _velocity(raw.get("rv")),
        "rv_err_km_s": _velocity(raw.get("rv_err")),
    }


async def find_spectra(ra: float, dec: float, radius_arcsec: float) -> tuple[list[dict], str | None]:
    """Spectra within ``radius_arcsec``, newest first, and a warning or None.

    A DR11 failure raises. A DR8 failure only costs the withdrawn spectra, so it
    is returned as the warning.
    """
    radius_deg = radius_arcsec / 3600.0
    mrs, lrs, dr8 = await asyncio.gather(
        _fetch(DR11_TAP_URL, _tap_params(MRS_TABLE, MRS_COLUMNS, ra, dec, radius_deg)),
        _fetch(DR11_TAP_URL, _tap_params(LRS_TABLE, LRS_COLUMNS, ra, dec, radius_deg)),
        _fetch(DR8_CONE_URL, {"ra": ra, "dec": dec, "sr": f"{radius_deg:.7f}"}),
        return_exceptions=True,
    )
    for result in (mrs, lrs):
        if isinstance(result, BaseException):
            raise result
    warning = None
    if isinstance(dr8, BaseException):
        logger.warning("LAMOST DR8 lookup failed: %r", dr8)
        warning = "LAMOST DR8 could not be reached, so spectra missing from DR11 are not listed."
        dr8 = []
    in_dr11 = {row["obsid"] for row in lrs}
    withdrawn = [row for row in dr8 if row["obsid"] not in in_dr11]
    rows = [
        _display_row(row, survey, release, ra, dec)
        for group, survey, release in ((mrs, "MRS", "DR11"), (lrs, "LRS", "DR11"), (withdrawn, "LRS", "DR8"))
        for row in group
    ]
    return sorted(rows, key=lambda row: row["obsdate"], reverse=True), warning
