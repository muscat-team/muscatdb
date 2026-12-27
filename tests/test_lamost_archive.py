"""The target page's LAMOST archive lookup (DR11 TAP plus the DR8 cone search).

The sky is synthetic: one target, with a bright neighbour 45 arcsec away.
"""

from __future__ import annotations

import math
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from muscat_db import http_client, web
from muscat_db.web import app

RA, DEC = 150.0, 20.0
TARGET_GAIA, NEIGHBOUR_GAIA = "111", "222"
ARCSEC = 1.0 / 3600.0
URL = "/api/targets/lamost-archive?name=SYNTH-1"


def _row(obsid, *, gaia=TARGET_GAIA, sep=0.5, **extra):
    """A catalogue row ``sep`` arcsec north of the target."""
    return {"obsid": str(obsid), "ra": f"{RA}", "dec": f"{DEC + sep * ARCSEC:.10f}",
            "gaia_source_id": gaia, "obsdate": "2014-01-01", **extra}


MRS_NEIGHBOUR = _row(900, gaia=NEIGHBOUR_GAIA, sep=45.0, band="B", snr="75.0")
MRS_TARGET = _row(901, obsdate="2020-01-01", band="R", snr="40.0")
# rv is deliberately not c * z, so a velocity derived from z would show.
LRS_TARGET = _row(100, snrg="16.06", snri="99.25", z="-0.0001", z_err="0.00001", rv="-31.5", rv_err="2.8")
LRS_DR8_ONLY = _row(101, obsdate="2018-01-01", snrg="22.6", snri="59.0", z="-0.0002", z_err="0.00002")


def _votable(rows, version, prefix=""):
    cols = list(dict.fromkeys(k for r in rows for k in r)) or ["obsid"]
    fields = "".join(f'<FIELD name="{prefix}{c}" datatype="char"/>' for c in cols)
    body = "".join("<TR>" + "".join(f"<TD>{r.get(c, '')}</TD>" for c in cols) + "</TR>" for r in rows)
    return (f'<VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v{version}"><RESOURCE><TABLE>{fields}'
            f"<DATA><TABLEDATA>{body}</TABLEDATA></DATA></TABLE></RESOURCE></VOTABLE>")


class FakeLamost:
    """Answers each service with the rows inside the cone it was asked for."""

    def __init__(self, mrs=(), lrs=(), dr8=(), fail=None):
        self.tables = {"mrs": mrs, "lrs": lrs, "dr8": dr8}
        self.fail = {k: list(v) for k, v in (fail or {}).items()}
        self.calls = []

    async def get(self, url, params=None, **kwargs):
        if "dr8" in url:
            service, radius = "dr8", float(params["sr"])
        else:
            service = "mrs" if "med_combined" in params["QUERY"] else "lrs"
            radius = float(re.search(r"CIRCLE\([^,]+,[^,]+,\s*([\d.e-]+)\)", params["QUERY"])[1])
        self.calls.append(service)
        if self.fail.get(service):
            raise self.fail[service].pop(0)
        rows = [r for r in self.tables[service] if math.fabs(float(r["dec"]) - DEC) <= radius]
        text = _votable(rows, "1.2", "catalogue_") if service == "dr8" else _votable(rows, "1.3")
        return httpx.Response(200, text=text, request=httpx.Request("GET", url))


@pytest.fixture
def lookup(monkeypatch):
    def run(fake, pmra=None, pmdec=None):
        monkeypatch.setattr(web, "resolve_target_astrometry", lambda name: {
            "ra": RA, "dec": DEC, "source": "toi", "epoch": 2015.5, "pmra": pmra, "pmdec": pmdec})
        monkeypatch.setattr(http_client, "get_async_client", lambda: fake)
        return TestClient(app).get(URL)
    return run


def test_neighbour_is_not_listed_as_the_target(lookup):
    body = lookup(FakeLamost(mrs=[MRS_NEIGHBOUR])).json()
    assert body["ok"] is True
    assert body["rows"] == []


def test_low_resolution_spectrum_is_listed_with_its_velocity(lookup):
    body = lookup(FakeLamost(mrs=[MRS_NEIGHBOUR], lrs=[LRS_TARGET])).json()
    assert body["total"] == 1
    row = body["rows"][0]
    assert (row["obsid"], row["survey"], row["release"]) == ("100", "LRS", "DR11")
    assert row["gaia_source_id"] == TARGET_GAIA
    assert float(row["sep_arcsec"]) == pytest.approx(0.5, abs=0.05)
    assert (row["rv_km_s"], row["rv_err_km_s"]) == ("-31.50", "2.80")  # LAMOST's rv, not c * z
    assert set(row) >= set(body["columns"])


def test_surveys_are_merged_newest_first(lookup):
    rows = lookup(FakeLamost(mrs=[MRS_TARGET], lrs=[LRS_TARGET])).json()["rows"]
    assert [(r["obsid"], r["survey"]) for r in rows] == [("901", "MRS"), ("100", "LRS")]
    assert (rows[0]["band"], rows[0]["rv_km_s"]) == ("R", "")


def test_dr8_adds_only_spectra_missing_from_dr11(lookup):
    rows = lookup(FakeLamost(lrs=[LRS_TARGET], dr8=[LRS_TARGET, LRS_DR8_ONLY])).json()["rows"]
    assert [(r["obsid"], r["release"]) for r in rows] == [("101", "DR8"), ("100", "DR11")]
    assert (rows[0]["rv_km_s"], rows[0]["rv_err_km_s"]) == ("", "")  # DR8 has z but no rv


def test_missing_value_sentinels_are_blank(lookup):
    bad = {**LRS_TARGET, "gaia_source_id": "-9999", "rv": "-9999.0", "rv_err": "-9999.0"}
    row = lookup(FakeLamost(lrs=[bad])).json()["rows"][0]
    assert (row["gaia_source_id"], row["rv_km_s"], row["rv_err_km_s"]) == ("", "", "")


def test_velocity_left_blank_by_lamost_stays_blank(lookup):
    """DR11 has a redshift but no rv for some low-S/N spectra (Kepler-210, obsid 154013250)."""
    blank = {**LRS_TARGET, "rv": "", "rv_err": ""}
    row = lookup(FakeLamost(lrs=[blank])).json()["rows"][0]
    assert (row["rv_km_s"], row["rv_err_km_s"]) == ("", "")


def test_radius_widens_with_proper_motion(lookup):
    moved = _row(102, sep=12.0)
    assert lookup(FakeLamost(lrs=[moved])).json()["total"] == 0
    assert lookup(FakeLamost(lrs=[moved]), pmra=600.0, pmdec=-800.0).json()["total"] == 1


def test_dr8_outage_keeps_dr11_rows_and_says_so(lookup):
    fake = FakeLamost(lrs=[LRS_TARGET], fail={"dr8": [httpx.ConnectError("down")]})
    body = lookup(fake).json()
    assert body["total"] == 1
    assert "DR8" in body["warning"]


def test_timeout_is_retried_once(lookup):
    fake = FakeLamost(lrs=[LRS_TARGET], fail={"lrs": [httpx.ReadTimeout("")]})
    body = lookup(fake).json()
    assert body["total"] == 1
    assert body["warning"] is None
    assert fake.calls.count("lrs") == 2


@pytest.mark.parametrize("service", ["mrs", "lrs"])
def test_repeated_dr11_timeout_is_an_error(lookup, service):
    fake = FakeLamost(fail={service: [httpx.ReadTimeout(""), httpx.ReadTimeout("")]})
    r = lookup(fake)
    assert r.status_code == 504
    assert "timed out" in r.json()["error"]
    assert fake.calls.count(service) == 2


def test_dr11_http_error_is_reported(lookup):
    request = httpx.Request("GET", "https://lamost.invalid")
    error = httpx.HTTPStatusError("", request=request, response=httpx.Response(503, request=request))
    r = lookup(FakeLamost(fail={"mrs": [error]}))
    assert r.status_code == 502
    assert "503" in r.json()["error"]
