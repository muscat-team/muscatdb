"""Telescope chips on a multi-site night (#512).

A sinistro/sbig/qhy600 night can be observed by several physical telescopes.
The photometry page shows one chip per observed telescope, lists a run only
under a telescope it has products for, and treats an explicit telescope as
strict so an unreduced one reads as empty instead of showing another's
lightcurves.
"""

from __future__ import annotations

import sqlite3

import pytest

from muscat_db import photometry as phot
from muscat_db import web
from muscat_db.database import _apply_schema

DATE = "261003"
TARGET = "TOI-1000"
ELP06 = ("elp", "1m0-06")
ELP08 = ("elp", "1m0-08")
LSC05 = ("lsc", "1m0-05")


def _run(run_id="r", site="", telescope="", mode=""):
    return phot.RunDescriptor(run_id=run_id, site=site, telescope=telescope, mode=mode)


def _outputs(*scopes):
    return {"scopes": [list(s) for s in scopes]}


class TestRunInScope:
    def test_scoped_products_match_only_their_telescope(self):
        run = _run()
        outputs = _outputs(ELP06)
        assert phot.run_in_scope(run, outputs, *ELP06)
        assert not phot.run_in_scope(run, outputs, *ELP08)

    def test_without_products_the_run_metadata_decides(self):
        run = _run(site="lsc", telescope="1m0-05")
        assert phot.run_in_scope(run, {}, *LSC05)
        assert not phot.run_in_scope(run, {}, *ELP06)

    def test_site_only_products_belong_to_every_telescope_at_that_site(self):
        outputs = _outputs(("elp", ""))
        assert phot.run_in_scope(_run(), outputs, *ELP06)
        assert phot.run_in_scope(_run(), outputs, *ELP08)
        assert not phot.run_in_scope(_run(), outputs, *LSC05)

    def test_products_with_no_identifiers_belong_everywhere(self):
        outputs = _outputs(("", ""))
        assert phot.run_in_scope(_run(), outputs, *ELP06)
        assert phot.run_in_scope(_run(), outputs, *LSC05)

    def test_missing_product_tokens_fall_back_to_run_metadata(self):
        # Products carry only a telescope token; the run records the site.
        run = _run(site="elp")
        outputs = _outputs(("", "1m0-06"))
        assert phot.run_in_scope(run, outputs, *ELP06)
        assert not phot.run_in_scope(run, outputs, "lsc", "1m0-06")


class TestTelescopeScopes:
    def test_every_observed_telescope_gets_a_chip(self):
        run = _run("tel06-default")
        scopes = phot.telescope_scopes(
            [LSC05, ELP08, ELP06], [run], {"tel06-default": _outputs(ELP06)}
        )
        assert [(s.site, s.telescope, s.has_run) for s in scopes] == [
            ("elp", "1m0-06", True),
            ("elp", "1m0-08", False),
            ("lsc", "1m0-05", False),
        ]
        assert scopes[0].label == "elp · 1m0-06"

    def test_a_reduced_telescope_missing_from_the_obslog_still_gets_a_chip(self):
        run = _run("r")
        scopes = phot.telescope_scopes([ELP06], [run], {"r": _outputs(ELP08)})
        assert [(s.telescope, s.has_run) for s in scopes] == [("1m0-06", False), ("1m0-08", True)]

    def test_legacy_run_is_looked_up_under_none(self):
        legacy = phot.RunDescriptor(run_id="", is_legacy=True)
        scopes = phot.telescope_scopes([ELP06], [legacy], {None: _outputs(ELP06)})
        assert scopes == [phot.TelescopeScope("elp", "1m0-06", True)]

    def test_no_obslog_and_no_runs_gives_no_chips(self):
        assert phot.telescope_scopes([], [], {}) == []


@pytest.fixture
def prose_night(monkeypatch, tmp_path):
    base = tmp_path / "prose"
    rdir = base / "sinistro" / DATE
    rdir.mkdir(parents=True)
    monkeypatch.setenv("MUSCAT_PROSE_DIR", str(base))

    def write(stem):
        (rdir / f"{TARGET}_sinistro_{stem}_ip_{DATE}.csv").write_text("BJD_TDB,Flux\n1,1\n")
        (rdir / f"{TARGET}_sinistro_{stem}_{DATE}_lightcurves.png").write_bytes(b"\x89PNG\r\n")

    return write


class TestListOutputsTelescope:
    def test_scopes_lists_every_site_telescope_pair(self, prose_night):
        prose_night("elp_tel06")
        prose_night("lsc_tel05")
        out = phot.list_outputs("sinistro", DATE, TARGET)
        assert out["scopes"] == [ELP06, LSC05]

    def test_unreduced_telescope_returns_no_products(self, prose_night):
        # Before #512 an absent telescope fell back to the newest one, which
        # showed tel06's lightcurves under a 1m0-08 selection.
        prose_night("elp_tel06")
        out = phot.list_outputs("sinistro", DATE, TARGET, telescope="1m0-08")
        assert not out["has_any"]
        assert out["bands"] == {}
        assert out["scopes"] == [ELP06]

    def test_unscoped_products_serve_a_telescope_at_their_site(self, prose_night):
        prose_night("elp")
        out = phot.list_outputs("sinistro", DATE, TARGET, site="elp", telescope="1m0-08")
        assert out["has_any"]
        assert out["site"] == "elp"
        assert out["bands"]["ip"]["csv"]["file"] == f"{TARGET}_sinistro_elp_ip_{DATE}.csv"

    def test_exact_telescope_wins_over_unscoped_products(self, prose_night):
        prose_night("elp")
        prose_night("elp_tel08")
        out = phot.list_outputs("sinistro", DATE, TARGET, site="elp", telescope="1m0-08")
        assert out["telescope"] == "1m0-08"
        assert out["bands"]["ip"]["csv"]["file"] == f"{TARGET}_sinistro_elp_tel08_ip_{DATE}.csv"


class TestSummaryTelescopes:
    def test_keeps_only_physical_units_of_a_multisite_instrument(self):
        values = "elp1m008,elp1m006,1m0-06,,lsc0m409"
        assert web._summary_telescopes("sinistro", values) == ["elp1m006", "elp1m008"]

    def test_single_site_instruments_have_no_telescope_ids(self):
        assert web._summary_telescopes("muscat3", "ogg2m001") == []

    def test_no_values(self):
        assert web._summary_telescopes("sinistro", None) == []


@pytest.fixture
def summaries_db(tmp_path):
    path = str(tmp_path / "muscat.db")
    rows = [
        ("sinistro", "elp1m006", "ip", 10, "KEY-A"),
        ("sinistro", "elp1m008", "gp", 5, "KEY-A"),
        ("muscat3", "ogg2m001", "r", 7, "KEY-A"),
        ("qhy600", "coj0m416", "rp", 3, "KEY-B"),
    ]
    with sqlite3.connect(path) as conn:
        _apply_schema(conn)
        for ccd, (inst, tel, band, n, pid) in enumerate(rows):
            conn.execute(
                "INSERT INTO summaries (instrument, obsdate, ccd, object, telescope, filter, nframes, proposal_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (inst, DATE, ccd, TARGET, tel, band, n, pid),
            )
    return path


class TestTargetNightSummaries:
    def test_combines_instruments_sharing_a_night(self, summaries_db):
        frames, filters, cameras = web._target_night_summaries(summaries_db)
        key = (TARGET, DATE)
        assert frames == {key: 25}
        assert filters == {key: ["gp", "ip", "r", "rp"]}
        assert cameras == {key: {
            "muscat3": [],
            "qhy600": ["coj0m416"],
            "sinistro": ["elp1m006", "elp1m008"],
        }}

    def test_denied_proposals_are_left_out(self, summaries_db):
        frames, filters, cameras = web._target_night_summaries(summaries_db, denied=frozenset({"KEY-B"}))
        key = (TARGET, DATE)
        assert frames[key] == 22
        assert "qhy600" not in cameras[key]
        assert "rp" not in filters[key]

    def test_an_empty_object_list_queries_nothing(self, summaries_db):
        assert web._target_night_summaries(summaries_db, objects=[]) == ({}, {}, {})

    def test_object_list_scopes_the_query(self, summaries_db):
        frames, _, _ = web._target_night_summaries(summaries_db, objects=["someone-else"])
        assert frames == {}
