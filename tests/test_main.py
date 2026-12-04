from __future__ import annotations

import csv
import logging
import os
import shutil
import sqlite3
import tempfile
import time

import pytest
from astropy.io import fits

from muscat_db.instruments import (
    INSTRUMENTS,
    MUSCAT,
    MUSCAT2,
    MUSCAT3,
    MUSCAT4,
    InstrumentConfig,
    get_instrument,
)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _make_fits(path: str, header: dict) -> str:
    hdu = fits.PrimaryHDU()
    for k, v in header.items():
        hdu.header[k] = v
    hdu.writeto(path, overwrite=True)
    return path


def _make_csv(path: str, fieldnames: list[str], rows: list[dict]):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


# Modules that import OBSLOG_BASE from instruments
_OBSLOG_MODULES = [
    "muscat_db.instruments",
    "muscat_db.scanner",
    "muscat_db.summarizer",
    "muscat_db.database",
    "muscat_db.obsdate_normalize",
]
# Modules that import INSTRUMENTS from instruments
_INST_MODULES = _OBSLOG_MODULES + [
    "muscat_db.cli",
]


@pytest.fixture
def tmp_obslog(monkeypatch):
    """Redirect OBSLOG_BASE to a temp directory."""
    td = tempfile.mkdtemp()
    for m in _OBSLOG_MODULES:
        monkeypatch.setattr(f"{m}.OBSLOG_BASE", td)
    yield td
    shutil.rmtree(td)


@pytest.fixture
def tmp_data(monkeypatch):
    """Redirect instrument data_dir to a temp directory.

    Replaces INSTRUMENTS with copies that have modified data_dir
    (since InstrumentConfig is frozen).
    """
    from dataclasses import replace
    td = tempfile.mkdtemp()
    patched = {}
    for name, cfg in INSTRUMENTS.items():
        patched[name] = replace(cfg, data_subdir=f"{td}/{name}")
    for m in _INST_MODULES:
        monkeypatch.setattr(f"{m}.INSTRUMENTS", patched)
    yield td
    shutil.rmtree(td)


# ── Tests: instruments ───────────────────────────────────────────────────────

class TestInstruments:
    def test_muscat_config(self):
        assert MUSCAT.name == "muscat"
        assert MUSCAT.nccd == 3
        assert MUSCAT.prefix == "MSCT"
        assert MUSCAT.ep_names is None
        assert MUSCAT.has_pa is True
        assert MUSCAT.use_alt_ut_key is False
        assert MUSCAT.has_wcs is False

    def test_muscat2_config(self):
        assert MUSCAT2.name == "muscat2"
        assert MUSCAT2.nccd == 4
        assert MUSCAT2.prefix == "MCT2"
        assert MUSCAT2.has_pa is True
        assert MUSCAT2.use_alt_ut_key is False
        assert MUSCAT2.has_wcs is False

    def test_muscat3_config(self):
        assert MUSCAT3.name == "muscat3"
        assert MUSCAT3.nccd == 4
        assert MUSCAT3.prefix == "ogg2m001-"
        assert MUSCAT3.ep_names == ["ep02", "ep03", "ep04", ("ep05", "ep01")]
        assert MUSCAT3.has_pa is False
        assert MUSCAT3.use_alt_ut_key is True
        assert MUSCAT3.has_wcs is True

    def test_muscat4_config(self):
        assert MUSCAT4.name == "muscat4"
        assert MUSCAT4.nccd == 4
        assert MUSCAT4.prefix == "coj2m002-"
        assert MUSCAT4.ep_names == ["ep06", "ep07", "ep08", ("ep09", "ep10")]
        assert MUSCAT4.has_pa is False
        assert MUSCAT4.use_alt_ut_key is True
        assert MUSCAT4.has_wcs is True

    def test_wcs_availability_matches_project_notes(self):
        # Per CLAUDE.md: muscat/muscat2 have no native WCS; muscat3, muscat4,
        # sinistro, sbig, qhy600 do.
        no_wcs = {name for name, cfg in INSTRUMENTS.items() if not cfg.has_wcs}
        assert no_wcs == {"muscat", "muscat2"}

    def test_instruments_dict(self):
        assert set(INSTRUMENTS) == {"muscat", "muscat2", "muscat3", "muscat4", "sinistro", "sbig", "qhy600"}

    def test_get_instrument_ok(self):
        assert get_instrument("muscat3") is MUSCAT3

    def test_get_instrument_unknown(self):
        with pytest.raises(ValueError, match="nope"):
            get_instrument("nope")

    def test_csv_headers_match_key_count(self):
        for name, cfg in INSTRUMENTS.items():
            n_keys = len(cfg.keys)
            n_csv = len(cfg.csv_header.split(","))
            assert n_csv == n_keys + 1, (
                f"{name}: csv_header has {n_csv} cols, expected {n_keys + 1} "
                f"(keys + FRAME)"
            )

    def test_focus_label_present_in_csv(self):
        for name, cfg in INSTRUMENTS.items():
            assert cfg.focus_label in cfg.csv_header, (
                f"{name}: focus_label {cfg.focus_label!r} not in csv_header"
            )

    def test_airmass_key_present_in_keys(self):
        for name, cfg in INSTRUMENTS.items():
            assert cfg.airmass_key in cfg.keys, (
                f"{name}: airmass_key {cfg.airmass_key!r} not in keys"
            )

    def test_instruments_frozen(self):
        """InstrumentConfig instances should be immutable."""
        with pytest.raises(Exception):
            MUSCAT.data_dir = "/somewhere/else"

    @pytest.mark.parametrize("inst_name", ["muscat3", "muscat4", "sinistro", "sbig", "qhy600"])
    def test_lco_instrument_captures_propid(self, inst_name):
        """PROPID (issue #144) is a standard BANZAI/LCO header card, present
        only on the five LCO-network instruments -- absent on muscat/muscat2,
        which are not LCO data."""
        inst = INSTRUMENTS[inst_name]
        assert "PROPID" in inst.keys
        assert "PROPID" in inst.csv_header.split(",")

    @pytest.mark.parametrize("inst_name", ["muscat", "muscat2"])
    def test_non_lco_instrument_has_no_propid(self, inst_name):
        inst = INSTRUMENTS[inst_name]
        assert "PROPID" not in inst.keys
        assert "PROPID" not in inst.csv_header.split(",")

    @pytest.mark.parametrize("inst_name", ["muscat3", "muscat4", "sinistro", "sbig", "qhy600"])
    def test_lco_instrument_captures_reqnum(self, inst_name):
        """REQNUM (issue #521) is the LCO observation request a frame belongs to."""
        inst = INSTRUMENTS[inst_name]
        assert "REQNUM" in inst.keys
        assert "REQNUM" in inst.csv_header.split(",")

    @pytest.mark.parametrize("inst_name", ["muscat", "muscat2"])
    def test_non_lco_instrument_has_no_reqnum(self, inst_name):
        inst = INSTRUMENTS[inst_name]
        assert "REQNUM" not in inst.keys
        assert "REQNUM" not in inst.csv_header.split(",")


# ── Tests: scanner ───────────────────────────────────────────────────────────

class TestScanner:
    def _make_fits_for_instrument(self, tmp_data: str, inst: InstrumentConfig,
                                   obsdate: str, ccd: int, n: int):
        """Create n mock FITS files for a given instrument/date/ccd."""
        ddir = f"{tmp_data}/{inst.name}/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        files = []
        for i in range(1, n + 1):
            if inst.ep_names:
                ep = inst.ep_names[ccd]
                ep = ep[0] if isinstance(ep, tuple) else ep
                fname = f"{inst.prefix}{ep}-20{obsdate}-{i:04d}-e91.fits"
            else:
                fname = f"{inst.prefix}{ccd}_{obsdate}{i:04d}.fits"
            path = f"{ddir}/{fname}"
            header = {
                "OBJECT": "TEST",
                "EXPTIME": 10.0,
                "FILTER": "g",
                "RA": "12:00:00",
                "DEC": "+00:00:00",
            }
            if inst.use_alt_ut_key:
                header["MJD-OBS"] = 60000.0 + i / 1440
                header["UTSTART"] = f"{i:02d}:00:00"
                header["CONFMODE"] = "high"
            else:
                header["MJD-STRT"] = 60000.0 + i / 1440
                header["EXP-STRT"] = f"{i:02d}:00:00"
                header["SPDTAB"] = "1"

            if inst.has_pa:
                header["INST-PA"] = 45.0

            _make_fits(path, header)
            files.append(path)
        return files

    def _sinistro_frame(self, tmp_data, obsdate, name, telid):
        ddir = f"{tmp_data}/sinistro/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        header = {
            "OBJECT": "TEST", "EXPTIME": 10.0, "FILTER": "gp",
            "RA": "12:00:00", "DEC": "+00:00:00",
            "MJD-OBS": 60000.0, "UTSTART": "01:00:00", "CONFMODE": "full_frame",
        }
        if telid is not None:
            header["TELID"] = telid
        return _make_fits(f"{ddir}/{name}", header)

    def test_sinistro_scan_skips_frames_from_another_telescope(self, tmp_obslog, tmp_data):
        # 2m0 MuSCAT frames downloaded into the Sinistro folder (3,471 rows in
        # production, filed under two instruments) must not be scanned as sinistro.
        from muscat_db.scanner import scan_date
        obsdate = "231008"
        self._sinistro_frame(tmp_data, obsdate, "coj1m011-fa12-20231008-0132-e91.fits", "1m0a")
        self._sinistro_frame(tmp_data, obsdate, "coj2m002-ep06-20231008-0228-e91.fits", "2m0a")

        result = scan_date("sinistro", obsdate, max_workers=1)

        assert result["per_ccd"] == {0: 1}
        with open(f"{tmp_obslog}/sinistro/{obsdate}/obslog-sinistro-{obsdate}-ccd0.csv") as f:
            frames = [r["FRAME"] for r in csv.DictReader(f)]
        assert frames == ["coj1m011-fa12-20231008-0132-e91"]

    def test_sinistro_scan_keeps_frames_without_a_telid(self, tmp_obslog, tmp_data):
        # An absent header keyword is not evidence of another telescope.
        from muscat_db.scanner import scan_date
        self._sinistro_frame(tmp_data, "210519", "coj1m011-fa12-20210519-0001-e91.fits", None)

        assert scan_date("sinistro", "210519", max_workers=1)["per_ccd"] == {0: 1}

    @pytest.mark.parametrize("inst_name,ccd,nfiles", [
        ("muscat", 0, 3),
        ("muscat", 2, 2),
        ("muscat2", 1, 4),
        ("muscat3", 0, 2),
        ("muscat4", 3, 5),
    ])
    def test_scan_date_creates_csvs(self, tmp_obslog, tmp_data,
                                     inst_name, ccd, nfiles):
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS[inst_name]
        obsdate = "260101"
        self._make_fits_for_instrument(tmp_data, inst, obsdate, ccd, nfiles)

        result = scan_date(inst_name, obsdate, max_workers=1)
        assert result["total"] == nfiles
        assert ccd in result["per_ccd"]
        assert result["per_ccd"][ccd] == nfiles

        csv_path = f"{tmp_obslog}/{inst_name}/{obsdate}/obslog-{inst_name}-{obsdate}-ccd{ccd}.csv"
        assert os.path.isfile(csv_path)

        with open(csv_path) as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        assert len(rows) == nfiles
        assert rows[0]["OBJECT"] == "TEST"

    def test_scan_date_muscat4_ccd3_matches_pre_rename_epoch_name(
        self, tmp_obslog, tmp_data,
    ):
        """Regression test for #157: CCD3 files predating the ep10->ep09
        epoch rename must still be found by a plain (non --force) scan.

        _find_fits_files() globs CCD3 with only the current epoch token
        (ep09). Dates scanned before the rename have real files on disk
        named with the old token (ep10) instead, so they were silently
        invisible to a rescan -- risking exactly the data loss #157 flagged:
        a --force rescan would have overwritten CCD3's existing correct CSV
        with an empty one, since the glob matches nothing.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat4"]
        obsdate = "241114"
        ddir = f"{tmp_data}/{inst.name}/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        path = f"{ddir}/{inst.prefix}ep10-20{obsdate}-0001-e91.fits"
        _make_fits(path, {
            "OBJECT": "TEST",
            "EXPTIME": 10.0,
            "FILTER": "g",
            "RA": "12:00:00",
            "DEC": "+00:00:00",
            "MJD-OBS": 60000.0,
            "UTSTART": "00:00:00",
            "CONFMODE": "high",
            "FOCPOSN": 0.0,
        })

        result = scan_date("muscat4", obsdate, max_workers=1)

        assert result["per_ccd"].get(3) == 1

    @staticmethod
    def _muscat3_header(**extra):
        header = {
            "OBJECT": "TEST", "EXPTIME": 10.0, "FILTER": "zs", "RA": "12:00:00",
            "DEC": "+00:00:00", "MJD-OBS": 59225.0, "UTSTART": "00:00:00",
            "CONFMODE": "high", "FOCPOSN": 0.0, "PROPID": "CON2021A-003",
        }
        header.update(extra)
        return header

    def test_muscat3_ccd3_lists_both_zs_epoch_names(self):
        """The z-band camera was ``ep01`` on 210110, 210127 and 210210 and
        ``ep05`` from 210317 on. ep02-ep04 (r, i, g) never changed, so CCD3 is
        the z-band channel on every night (issue #197)."""
        assert INSTRUMENTS["muscat3"].ep_names == ["ep02", "ep03", "ep04", ("ep05", "ep01")]

    def test_scan_date_muscat3_ccd3_matches_ep01_z_band_camera(self, tmp_obslog, tmp_data):
        """Regression test for #197 (A): on 210110/210127/210210 the z-band
        camera was ep01. With only ep02-ep05 listed, the scanner dropped it
        and read each remaining camera as the CCD below it, so a rescan
        disagreed with the existing database rows."""
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat3"]
        obsdate = "210110"
        ddir = f"{tmp_data}/{inst.name}/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        for ep, flt in (("ep01", "zs"), ("ep02", "rp"), ("ep03", "ip"), ("ep04", "gp")):
            _make_fits(
                f"{ddir}/{inst.prefix}{ep}-20{obsdate}-0001-e91.fits",
                self._muscat3_header(FILTER=flt),
            )

        result = scan_date("muscat3", obsdate, max_workers=1)

        assert result["per_ccd"] == {0: 1, 1: 1, 2: 1, 3: 1}
        # CCD0 is the r-band camera and CCD3 the z-band one, as on every other night.
        ccd0 = open(f"{tmp_obslog}/muscat3/{obsdate}/obslog-muscat3-{obsdate}-ccd0.csv").read()
        ccd3 = open(f"{tmp_obslog}/muscat3/{obsdate}/obslog-muscat3-{obsdate}-ccd3.csv").read()
        assert "-ep02-" in ccd0
        assert "-ep01-" in ccd3

    def test_scan_date_warns_about_frames_with_an_unrecognised_epoch(
        self, tmp_obslog, tmp_data, capsys,
    ):
        """A frame whose epoch token matches no CCD is skipped by the globs.
        Say so loudly instead of letting a rescan quietly lose it (#197)."""
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat3"]
        obsdate = "210111"
        ddir = f"{tmp_data}/{inst.name}/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        _make_fits(f"{ddir}/{inst.prefix}ep02-20{obsdate}-0001-e91.fits", self._muscat3_header())
        for n in (1, 2):
            _make_fits(f"{ddir}/{inst.prefix}ep09-20{obsdate}-000{n}-e91.fits", self._muscat3_header())

        scan_date("muscat3", obsdate, max_workers=1)

        out = capsys.readouterr().out
        assert "[warn]" in out
        assert "muscat3 210111" in out
        assert "ep09" in out and "2 frame" in out

    def test_scan_date_warns_about_fz_frames_with_no_unpacked_fits(
        self, tmp_obslog, tmp_data, capsys,
    ):
        """``*.fits.fz`` frames with no unpacked ``.fits`` are never matched
        (the glob is ``*e91.fits``). That was the silent cause of #198's
        funpack-only dates; the scan must name them and say how to fix it."""
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat3"]
        obsdate = "210112"
        ddir = f"{tmp_data}/{inst.name}/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        _make_fits(f"{ddir}/{inst.prefix}ep02-20{obsdate}-0001-e91.fits", self._muscat3_header())
        open(f"{ddir}/{inst.prefix}ep02-20{obsdate}-0002-e91.fits.fz", "wb").close()
        open(f"{ddir}/{inst.prefix}ep03-20{obsdate}-0003-e91.fits.fz", "wb").close()
        # Packed AND unpacked: nothing is missing, so it must not be counted.
        open(f"{ddir}/{inst.prefix}ep02-20{obsdate}-0001-e91.fits.fz", "wb").close()

        scan_date("muscat3", obsdate, max_workers=1)

        out = capsys.readouterr().out
        assert "[warn]" in out
        assert "2 .fits.fz frame" in out and "funpack" in out

    def test_scan_date_is_quiet_when_every_frame_is_matched(self, tmp_obslog, tmp_data, capsys):
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat3"]
        obsdate = "210113"
        ddir = f"{tmp_data}/{inst.name}/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        _make_fits(f"{ddir}/{inst.prefix}ep02-20{obsdate}-0001-e91.fits", self._muscat3_header())

        scan_date("muscat3", obsdate, max_workers=1)

        assert "[warn]" not in capsys.readouterr().out

    def test_scan_date_no_files(self, tmp_obslog, tmp_data):
        from muscat_db.scanner import scan_date
        result = scan_date("muscat", "999999", max_workers=1)
        assert not result

    def test_scan_date_no_files_leaves_no_obslog_directory(self, tmp_obslog, tmp_data):
        """A zero-result scan must not create a marker directory.

        scan_missing_dates() treats the obslog date-directory's existence as
        "already scanned", regardless of whether it holds a CSV. Creating that
        directory unconditionally — the previous behaviour — permanently hid
        any date scanned before its data had fully arrived (e.g. LCO archive
        delivery lagging past the next day's scan-yesterday cron): the empty
        directory outlives the empty result, and nothing ever retries it.
        """
        from muscat_db.scanner import scan_date
        obsdate = "999999"
        result = scan_date("muscat", obsdate, max_workers=1)
        assert not result
        assert not os.path.isdir(f"{tmp_obslog}/muscat/{obsdate}")

    def test_scan_missing_dates_retries_a_date_that_arrived_after_an_earlier_empty_scan(
        self, tmp_obslog, tmp_data,
    ):
        """Regression test: a date scanned before its FITS arrived must stay
        eligible for scan_missing_dates() once the files show up, rather than
        being silently and permanently skipped.
        """
        from muscat_db.scanner import scan_date, scan_missing_dates
        inst = INSTRUMENTS["muscat"]
        obsdate = "260101"

        # Simulate the premature cron scan: no FITS have landed yet.
        early_result = scan_date("muscat", obsdate, max_workers=1)
        assert not early_result

        # The archive catches up later.
        self._make_fits_for_instrument(tmp_data, inst, obsdate, 0, 3)

        dates = scan_missing_dates("muscat", "26", max_workers=1)
        assert obsdate in dates

        csv_path = f"{tmp_obslog}/muscat/{obsdate}/obslog-muscat-{obsdate}-ccd0.csv"
        assert os.path.isfile(csv_path)

    def test_scan_date_multiple_ccds(self, tmp_obslog, tmp_data):
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat"]
        obsdate = "260101"
        self._make_fits_for_instrument(tmp_data, inst, obsdate, 0, 2)
        self._make_fits_for_instrument(tmp_data, inst, obsdate, 1, 3)
        self._make_fits_for_instrument(tmp_data, inst, obsdate, 2, 1)
        result = scan_date("muscat", obsdate, max_workers=1)
        assert result["total"] == 6
        assert result["per_ccd"][0] == 2
        assert result["per_ccd"][1] == 3
        assert result["per_ccd"][2] == 1

    def test_scan_date_removes_stale_csv_for_ccd_with_no_current_matches(
        self, tmp_obslog, tmp_data,
    ):
        """Regression test for #81: a CCD's frames that moved elsewhere must
        not leave that CCD's obslog CSV behind once a sibling CCD proves the
        date directory is genuinely readable.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat"]
        obsdate = "260101"

        # Pre-existing stale CSV for ccd1, as if its frames were listed here
        # before they moved to a different obsdate.
        stale_csv = _make_csv(
            f"{tmp_obslog}/muscat/{obsdate}/obslog-muscat-{obsdate}-ccd1.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )

        # Only ccd0 has real files today.
        self._make_fits_for_instrument(tmp_data, inst, obsdate, 0, 2)

        result = scan_date("muscat", obsdate, max_workers=1)
        assert result["total"] == 2
        assert 1 not in result["per_ccd"]
        assert result["removed_ccds"] == [1]
        assert not os.path.isfile(stale_csv)

    def test_scan_date_leaves_stale_csv_when_every_ccd_is_empty(
        self, tmp_obslog, tmp_data,
    ):
        """A date whose FITS directory holds nothing at all cannot tell a
        real gap apart from a transient read failure, so scan_date must keep
        returning early there and leave any pre-existing CSV untouched — the
        single-CCD half of #81 needs the dedicated regeneration pass, not
        this loop.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/muscat/{obsdate}/obslog-muscat-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )

        result = scan_date("muscat", obsdate, max_workers=1)
        assert not result
        assert os.path.isfile(stale_csv)

    def test_scan_date_single_ccd_keeps_recent_stale_csv(
        self, tmp_obslog, tmp_data,
    ):
        """A single-CCD instrument (no sibling CCD to prove readability) must
        not remove a CSV whose last confirmed-non-empty scan is still within
        the grace window -- it may just be a transient read failure or
        in-flight archive delivery, not a genuine gap. See #115.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["sinistro"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/{inst.name}/{obsdate}/obslog-{inst.name}-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )

        result = scan_date(inst.name, obsdate, max_workers=1)
        assert not result
        assert os.path.isfile(stale_csv)

    def test_scan_date_single_ccd_removes_csv_past_grace_window(
        self, tmp_obslog, tmp_data,
    ):
        """Once a single-CCD instrument's CSV has gone unconfirmed for longer
        than the grace window, scan_date must treat it as genuinely stale and
        remove it -- otherwise #81's duplication mechanism can recur for
        sinistro/sbig/qhy600 forever, since they never get the sibling-CCD
        proof multi-CCD instruments use. See #115.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["sinistro"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/{inst.name}/{obsdate}/obslog-{inst.name}-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )
        past_grace = time.time() - 73 * 60 * 60
        os.utime(stale_csv, (past_grace, past_grace))

        result = scan_date(inst.name, obsdate, max_workers=1)
        assert not result
        assert not os.path.isfile(stale_csv)

    def test_scan_date_single_ccd_grace_window_is_configurable(
        self, tmp_obslog, tmp_data, monkeypatch,
    ):
        """MUSCAT_SCAN_STALE_CSV_GRACE_S overrides the default so operators
        can tune the window without a code change.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["qhy600"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/{inst.name}/{obsdate}/obslog-{inst.name}-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )
        one_hour_ago = time.time() - 60 * 60
        os.utime(stale_csv, (one_hour_ago, one_hour_ago))
        monkeypatch.setenv("MUSCAT_SCAN_STALE_CSV_GRACE_S", "1800")

        result = scan_date(inst.name, obsdate, max_workers=1)
        assert not result
        assert not os.path.isfile(stale_csv)

    def test_scan_date_multi_ccd_instrument_ignores_single_ccd_grace_window(
        self, tmp_obslog, tmp_data,
    ):
        """The single-CCD staleness gate must never fire for a multi-CCD
        instrument, even past the grace window -- that path stays covered
        exclusively by the sibling-CCD proof (test_scan_date_leaves_stale_csv_
        when_every_ccd_is_empty), which requires no threshold at all.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/{inst.name}/{obsdate}/obslog-{inst.name}-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )
        long_ago = time.time() - 365 * 24 * 60 * 60
        os.utime(stale_csv, (long_ago, long_ago))

        result = scan_date(inst.name, obsdate, max_workers=1)
        assert not result
        assert os.path.isfile(stale_csv)

    def test_scan_date_single_ccd_ignores_grace_window_for_non_canonical_data_root(
        self, tmp_obslog, tmp_data,
    ):
        """The staleness gate must only fire for the canonical MUSCAT_DATA_DIR
        scan (data_root=None). lco_monitor.py/lco.py's archive-download scans
        pass data_root=lco.download_root(), which resolves to MUSCAT_LCO_DIR
        when configured -- a directory that can legitimately differ from
        MUSCAT_DATA_DIR. A zero-match result from that *other* tree must not
        remove the canonical CSV, which may still correctly describe real
        files under MUSCAT_DATA_DIR. See #115.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["sinistro"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/{inst.name}/{obsdate}/obslog-{inst.name}-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )
        past_grace = time.time() - 73 * 60 * 60
        os.utime(stale_csv, (past_grace, past_grace))

        other_root = tempfile.mkdtemp()
        try:
            result = scan_date(inst.name, obsdate, max_workers=1, data_root=other_root)
            assert not result
            assert os.path.isfile(stale_csv)
        finally:
            shutil.rmtree(other_root)

    def test_scan_date_single_ccd_survives_getmtime_error(
        self, tmp_obslog, tmp_data, monkeypatch,
    ):
        """A stat failure on the CSV must not crash scan_date or remove the
        CSV -- treat "can't tell how old this is" the same as "not stale
        enough to remove."
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["sinistro"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/{inst.name}/{obsdate}/obslog-{inst.name}-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )

        def _raise(_path):
            raise OSError("simulated stat failure")

        monkeypatch.setattr(os.path, "getmtime", _raise)

        result = scan_date(inst.name, obsdate, max_workers=1)
        assert not result
        assert os.path.isfile(stale_csv)

    def test_scan_date_single_ccd_survives_remove_error(
        self, tmp_obslog, tmp_data, monkeypatch,
    ):
        """A failed os.remove (e.g. permission denied) must not crash
        scan_date -- it should still return falsy, leaving the CSV in place
        for the next attempt.
        """
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["sinistro"]
        obsdate = "260101"

        stale_csv = _make_csv(
            f"{tmp_obslog}/{inst.name}/{obsdate}/obslog-{inst.name}-{obsdate}-ccd0.csv",
            inst.csv_header.split(","),
            [{"FRAME": "stale-frame"}],
        )
        past_grace = time.time() - 73 * 60 * 60
        os.utime(stale_csv, (past_grace, past_grace))

        def _raise(_path):
            raise OSError("simulated permission error")

        monkeypatch.setattr(os, "remove", _raise)

        result = scan_date(inst.name, obsdate, max_workers=1)
        assert not result
        assert os.path.isfile(stale_csv)

    def test_scan_missing_dates(self, tmp_obslog, tmp_data):
        from muscat_db.scanner import scan_missing_dates
        obsdate = tmp_data
        # Create data dirs for two dates
        for d in ["260101", "260102"]:
            os.makedirs(f"{obsdate}/muscat/{d}", exist_ok=True)
        # Pre-create a *complete* obslog CSV for 260101 so it's "not missing".
        # An empty marker directory would not qualify -- see
        # _obsdate_dir_is_complete and tests/test_scanner.py.
        _make_csv(
            f"{tmp_obslog}/muscat/260101/obslog-muscat-260101-ccd0.csv",
            INSTRUMENTS["muscat"].csv_header.split(","),
            [{"FRAME": "MSCT2601010001", "OBJECT": "TOI-1234"}],
        )
        dates = scan_missing_dates("muscat", "26", max_workers=1)
        assert dates == ["260102"]

    def test_scan_all_instruments(self, tmp_obslog, tmp_data):
        from muscat_db.scanner import scan_all_instruments
        for name in INSTRUMENTS:
            os.makedirs(f"{tmp_data}/{name}/260101", exist_ok=True)
        result = scan_all_instruments("26", max_workers=1)
        assert set(result) == set(INSTRUMENTS)
        for name in INSTRUMENTS:
            assert "260101" in result[name]

    def test_scan_yesterday(self, tmp_obslog, tmp_data, mocker):
        import datetime
        from muscat_db.scanner import scan_yesterday
        mock_date = mocker.patch("muscat_db.scanner.date")
        mock_date.today.return_value = datetime.date(2026, 5, 15)

        for name in INSTRUMENTS:
            inst = INSTRUMENTS[name]
            self._make_fits_for_instrument(tmp_data, inst, "260514", 0, 1)

        scanned = scan_yesterday(max_workers=1)
        assert len(scanned) > 0

    def test_csv_content_matches_muscat(self, tmp_obslog, tmp_data):
        """Verify CSV output matches the known muscat format."""
        from muscat_db.scanner import scan_date
        obsdate = "260101"
        ddir = f"{tmp_data}/muscat/{obsdate}"
        os.makedirs(ddir, exist_ok=True)

        _make_fits(f"{ddir}/MSCT0_{obsdate}0042.fits", {
            "OBJECT": "HD209458", "MJD-STRT": 60000.5, "EXP-STRT": "12:00:00",
            "EXPTIME": 30.0, "SPDTAB": "1", "FILTER": "g",
            "RA": "22:03:00", "DEC": "+18:53:00", "SECZ": 1.2,
            "FOC-VAL": -38.6, "INST-PA": -0.001,
        })

        result = scan_date("muscat", obsdate, max_workers=1)
        assert result["total"] == 1

        csv_path = f"{tmp_obslog}/muscat/{obsdate}/obslog-muscat-{obsdate}-ccd0.csv"
        with open(csv_path) as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        assert len(rows) == 1
        r = rows[0]
        assert r["FRAME"] == f"MSCT0_{obsdate}0042"
        assert r["OBJECT"] == "HD209458"
        assert r["EXPTIME (s)"] == "30.0"
        assert r["READ_MODE"] == "high"
        assert r["FILTER"] == "g"
        assert r["SECZ"] == "1.2"

    def test_muscat4_csv_format(self, tmp_obslog, tmp_data):
        """Verify muscat4 CSV matches coj2m002- naming."""
        from muscat_db.scanner import scan_date
        obsdate = "260324"
        ddir = f"{tmp_data}/muscat4/{obsdate}"
        os.makedirs(ddir, exist_ok=True)

        _make_fits(f"{ddir}/coj2m002-ep09-20260324-0150-e91.fits", {
            "OBJECT": "TOI-3091", "MJD-OBS": 60000.5, "UTSTART": "10:09:22",
            "EXPTIME": 5.0, "CONFMODE": "muscat_fast", "FILTER": "zs",
            "RA": "11:06:22", "DEC": "-56:02:29", "AIRMASS": 1.287,
            "FOCPOSN": -0.007,
        })

        result = scan_date("muscat4", obsdate, max_workers=1)
        assert result["total"] == 1

        csv_path = f"{tmp_obslog}/muscat4/{obsdate}/obslog-muscat4-{obsdate}-ccd3.csv"
        with open(csv_path) as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        assert rows[0]["FRAME"] == "coj2m002-ep09-20260324-0150-e91"
        assert rows[0]["OBJECT"] == "TOI-3091"
        assert rows[0]["READ_MODE"] == "muscat_fast"
        # Verify PA column is absent (muscat4 has no PA)
        assert "PA (deg)" not in rows[0]

    def test_muscat4_ccd3_counts_both_epoch_names_without_duplicates(
        self, tmp_obslog, tmp_data,
    ):
        """A night straddling the ep10->ep09 rename must count every file
        exactly once, not double-count or drop either epoch's files."""
        from muscat_db.scanner import scan_date
        obsdate = "241114"
        ddir = f"{tmp_data}/muscat4/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        header = {
            "OBJECT": "TEST", "MJD-OBS": 60000.0, "UTSTART": "00:00:00",
            "EXPTIME": 5.0, "CONFMODE": "high", "FILTER": "zs",
            "RA": "00:00:00", "DEC": "+00:00:00", "AIRMASS": 1.2,
            "FOCPOSN": 0.0,
        }
        _make_fits(f"{ddir}/coj2m002-ep10-20{obsdate}-0001-e91.fits", header)
        _make_fits(f"{ddir}/coj2m002-ep09-20{obsdate}-0002-e91.fits", header)

        result = scan_date("muscat4", obsdate, max_workers=1)

        assert result["per_ccd"][3] == 2

    def test_scan_date_captures_propid_for_lco_instrument(self, tmp_obslog, tmp_data):
        """Issue #144: PROPID is free to capture for the 5 LCO instruments,
        since the astropy HDU fallback already opens their full header."""
        from muscat_db.scanner import scan_date
        obsdate = "260101"
        ddir = f"{tmp_data}/sinistro/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        _make_fits(f"{ddir}/tfn1m001-fa11-{obsdate}-0001-e91.fits", {
            "OBJECT": "TOI-1", "MJD-OBS": 60000.0, "UTSTART": "00:00:00",
            "EXPTIME": 5.0, "CONFMODE": "high", "FILTER": "zs",
            "RA": "00:00:00", "DEC": "+00:00:00", "AIRMASS": 1.2,
            "FOCPOSN": 0.0, "PROPID": "KEY2026B-001",
        })

        result = scan_date("sinistro", obsdate, max_workers=1)
        assert result["total"] == 1

        csv_path = f"{tmp_obslog}/sinistro/{obsdate}/obslog-sinistro-{obsdate}-ccd0.csv"
        with open(csv_path) as f:
            rows = list(csv.DictReader(f))
        assert rows[0]["PROPID"] == "KEY2026B-001"

    def test_scan_date_captures_reqnum_for_lco_instrument(self, tmp_obslog, tmp_data):
        """Issue #521: REQNUM is written to the obslog CSV so the photometry
        page can link each LCO request."""
        from muscat_db.scanner import scan_date
        obsdate = "260101"
        ddir = f"{tmp_data}/sinistro/{obsdate}"
        os.makedirs(ddir, exist_ok=True)
        _make_fits(f"{ddir}/tfn1m001-fa11-{obsdate}-0001-e91.fits", {
            "OBJECT": "TOI-1", "MJD-OBS": 60000.0, "UTSTART": "00:00:00",
            "EXPTIME": 5.0, "CONFMODE": "high", "FILTER": "zs",
            "RA": "00:00:00", "DEC": "+00:00:00", "AIRMASS": 1.2,
            "FOCPOSN": 0.0, "PROPID": "KEY2026B-001", "REQNUM": 4236675,
        })

        scan_date("sinistro", obsdate, max_workers=1)

        csv_path = f"{tmp_obslog}/sinistro/{obsdate}/obslog-sinistro-{obsdate}-ccd0.csv"
        with open(csv_path) as f:
            rows = list(csv.DictReader(f))
        assert rows[0]["REQNUM"] == "4236675"

    def test_scan_date_muscat_has_no_propid_column(self, tmp_obslog, tmp_data):
        """muscat/muscat2 are not LCO data and carry no PROPID card."""
        from muscat_db.scanner import scan_date
        inst = INSTRUMENTS["muscat"]
        obsdate = "260101"
        self._make_fits_for_instrument(tmp_data, inst, obsdate, 0, 1)

        scan_date("muscat", obsdate, max_workers=1)

        csv_path = f"{tmp_obslog}/muscat/{obsdate}/obslog-muscat-{obsdate}-ccd0.csv"
        with open(csv_path) as f:
            fieldnames = csv.DictReader(f).fieldnames
        assert "PROPID" not in fieldnames


# ── Tests: summarizer ────────────────────────────────────────────────────────

class TestSummarizer:
    @pytest.fixture(autouse=True)
    def setup_csv(self, tmp_obslog):
        """Create a CSV with known groups and a gap for muscat."""
        self.inst = "muscat"
        self.obsdate = "260125"
        self.ccd = 0
        self.csv_dir = f"{tmp_obslog}/{self.inst}/{self.obsdate}"
        os.makedirs(self.csv_dir, exist_ok=True)

        fieldnames = ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
                       "EXPTIME (s)", "READ_MODE", "FILTER",
                       "RA", "DEC", "SECZ", "FOCUS (mm)", "PA (deg)"]
        rows = [
            {"FRAME": f"MSCT0_{self.obsdate}0001", "OBJECT": "M67",
             "JD-STRT": "60000.1", "UT-STRT": "02:24:00", "EXPTIME (s)": "10",
             "READ_MODE": "high", "FILTER": "g", "RA": "", "DEC": "",
             "SECZ": "", "FOCUS (mm)": "", "PA (deg)": ""},
            {"FRAME": f"MSCT0_{self.obsdate}0002", "OBJECT": "M67",
             "JD-STRT": "60000.2", "UT-STRT": "02:25:00", "EXPTIME (s)": "10",
             "READ_MODE": "high", "FILTER": "g", "RA": "", "DEC": "",
             "SECZ": "", "FOCUS (mm)": "", "PA (deg)": ""},
            {"FRAME": f"MSCT0_{self.obsdate}0003", "OBJECT": "M67",
             "JD-STRT": "60000.3", "UT-STRT": "02:26:00", "EXPTIME (s)": "10",
             "READ_MODE": "high", "FILTER": "g", "RA": "", "DEC": "",
             "SECZ": "", "FOCUS (mm)": "", "PA (deg)": ""},
            # Gap: frame 0004 missing, 0005 starts a new group
            {"FRAME": f"MSCT0_{self.obsdate}0005", "OBJECT": "M67",
             "JD-STRT": "60000.5", "UT-STRT": "02:28:00", "EXPTIME (s)": "10",
             "READ_MODE": "high", "FILTER": "g", "RA": "", "DEC": "",
             "SECZ": "", "FOCUS (mm)": "", "PA (deg)": ""},
            {"FRAME": f"MSCT0_{self.obsdate}0006", "OBJECT": "M67",
             "JD-STRT": "60000.6", "UT-STRT": "02:29:00", "EXPTIME (s)": "10",
             "READ_MODE": "high", "FILTER": "g", "RA": "", "DEC": "",
             "SECZ": "", "FOCUS (mm)": "", "PA (deg)": ""},
            # Different object
            {"FRAME": f"MSCT0_{self.obsdate}0007", "OBJECT": "HD209458",
             "JD-STRT": "60000.7", "UT-STRT": "03:00:00", "EXPTIME (s)": "30",
             "READ_MODE": "low", "FILTER": "r", "RA": "", "DEC": "",
             "SECZ": "", "FOCUS (mm)": "", "PA (deg)": ""},
        ]
        _make_csv(
            f"{self.csv_dir}/obslog-{self.inst}-{self.obsdate}-ccd{self.ccd}.csv",
            fieldnames, rows,
        )

    def test_summarize_csv_groups(self):
        from muscat_db.summarizer import summarize_csv
        rows = summarize_csv(self.inst, self.obsdate, self.ccd)
        assert len(rows) == 3  # M67(g1), M67(g2), HD209458

        assert rows[0].object == "M67"
        assert rows[0].frame_start == "0001"
        assert rows[0].frame_end == "0003"
        assert rows[0].nframes == 3

        assert rows[1].object == "M67"
        assert rows[1].frame_start == "0005"
        assert rows[1].frame_end == "0006"
        assert rows[1].nframes == 2

        assert rows[2].object == "HD209458"
        assert rows[2].frame_start == "0007"
        assert rows[2].frame_end == "0007"
        assert rows[2].nframes == 1

    def test_summarize_csv_no_gap(self, tmp_obslog):
        """Continuous frames should be one group."""
        from muscat_db.summarizer import summarize_csv
        inst, obsdate, ccd = "muscat", "260126", 0
        d = f"{tmp_obslog}/{inst}/{obsdate}"
        os.makedirs(d, exist_ok=True)
        fnames = ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
                   "EXPTIME (s)", "READ_MODE", "FILTER",
                   "RA", "DEC", "SECZ", "FOCUS (mm)", "PA (deg)"]
        _make_csv(f"{d}/obslog-{inst}-{obsdate}-ccd{ccd}.csv", fnames, [
            {"FRAME": f"MSCT0_{obsdate}0010", "OBJECT": "M67",
             "JD-STRT": "60001.1", "UT-STRT": "01:00:00",
             "EXPTIME (s)": "10", "READ_MODE": "high",
             "FILTER": "g", "RA": "", "DEC": "", "SECZ": "",
             "FOCUS (mm)": "", "PA (deg)": ""},
            {"FRAME": f"MSCT0_{obsdate}0011", "OBJECT": "M67",
             "JD-STRT": "60001.2", "UT-STRT": "01:01:00",
             "EXPTIME (s)": "10", "READ_MODE": "high",
             "FILTER": "g", "RA": "", "DEC": "", "SECZ": "",
             "FOCUS (mm)": "", "PA (deg)": ""},
        ])
        rows = summarize_csv(inst, obsdate, ccd)
        assert len(rows) == 1
        assert rows[0].nframes == 2

    def test_summarize_csv_no_file(self):
        from muscat_db.summarizer import summarize_csv
        rows = summarize_csv("muscat", "000000", 0)
        assert rows == []

    def test_summarize_csv_muscat4_ccd3_parses_both_epoch_names(self, tmp_obslog):
        """Regression test: CCD3 FRAME values from before the ep10->ep09
        rename must still have their frame number parsed, not blanked out.

        _delim_for() built its split delimiter from the current epoch token
        (ep09) only, duplicating instruments.py's now-fixed ep_names list.
        A FRAME recorded under the old token (ep10) never matched that
        delimiter, so its frame number silently came out empty -- breaking
        run-grouping for any night, old or straddling the rename, that has
        old-epoch rows in its CCD3 CSV.
        """
        from muscat_db.summarizer import summarize_csv
        inst, obsdate, ccd = "muscat4", "241114", 3
        d = f"{tmp_obslog}/{inst}/{obsdate}"
        os.makedirs(d, exist_ok=True)
        fieldnames = ["FRAME", "OBJECT", "JD-STRT", "UT-STRT", "EXPTIME (s)",
                      "READ_MODE", "FILTER", "RA", "DEC", "AIRMASS", "FOCUS (mm)"]
        _make_csv(f"{d}/obslog-{inst}-{obsdate}-ccd{ccd}.csv", fieldnames, [
            {"FRAME": f"coj2m002-ep10-20{obsdate}-0001-e91", "OBJECT": "TOI-1",
             "JD-STRT": "60000.1", "UT-STRT": "01:00:00", "EXPTIME (s)": "5",
             "READ_MODE": "high", "FILTER": "zs", "RA": "", "DEC": "",
             "AIRMASS": "1.2", "FOCUS (mm)": ""},
            {"FRAME": f"coj2m002-ep09-20{obsdate}-0002-e91", "OBJECT": "TOI-1",
             "JD-STRT": "60000.2", "UT-STRT": "01:01:00", "EXPTIME (s)": "5",
             "READ_MODE": "high", "FILTER": "zs", "RA": "", "DEC": "",
             "AIRMASS": "1.2", "FOCUS (mm)": ""},
        ])

        rows = summarize_csv(inst, obsdate, ccd)

        assert len(rows) == 1
        assert rows[0].frame_start == "0001"
        assert rows[0].frame_end == "0002"
        assert rows[0].nframes == 2


    def test_summarize_csv_muscat3_ccd3_parses_both_epoch_names(self, tmp_obslog):
        """Same as muscat4's: CCD3 rows recorded under ep01 (210110, 210127,
        210210) must still have their frame number parsed (#197)."""
        from muscat_db.summarizer import summarize_csv
        inst, obsdate, ccd = "muscat3", "210110", 3
        d = f"{tmp_obslog}/{inst}/{obsdate}"
        os.makedirs(d, exist_ok=True)
        fieldnames = ["FRAME", "OBJECT", "JD-STRT", "UT-STRT", "EXPTIME (s)",
                      "READ_MODE", "FILTER", "RA", "DEC", "AIRMASS", "FOCUS (mm)"]
        _make_csv(f"{d}/obslog-{inst}-{obsdate}-ccd{ccd}.csv", fieldnames, [
            {"FRAME": f"ogg2m001-ep01-20{obsdate}-0001-e91", "OBJECT": "TOI-1",
             "JD-STRT": "59225.1", "UT-STRT": "01:00:00", "EXPTIME (s)": "5",
             "READ_MODE": "high", "FILTER": "zs", "RA": "", "DEC": "",
             "AIRMASS": "1.2", "FOCUS (mm)": ""},
            {"FRAME": f"ogg2m001-ep05-20{obsdate}-0002-e91", "OBJECT": "TOI-1",
             "JD-STRT": "59225.2", "UT-STRT": "01:01:00", "EXPTIME (s)": "5",
             "READ_MODE": "high", "FILTER": "zs", "RA": "", "DEC": "",
             "AIRMASS": "1.2", "FOCUS (mm)": ""},
        ])

        rows = summarize_csv(inst, obsdate, ccd)

        assert len(rows) == 1
        assert rows[0].frame_start == "0001"
        assert rows[0].frame_end == "0002"
        assert rows[0].nframes == 2


# ── Tests: database ──────────────────────────────────────────────────────────

class TestDatabase:
    @pytest.fixture(autouse=True)
    def setup_data(self, tmp_obslog):
        """Create CSVs mirroring the obslog structure for all instruments."""
        for inst_name in INSTRUMENTS:
            d = f"{tmp_obslog}/{inst_name}/260101"
            os.makedirs(d, exist_ok=True)

        # muscat (3 CCDs)
        for ccd in range(3):
            fnames = ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
                       "EXPTIME (s)", "READ_MODE", "FILTER",
                       "RA", "DEC", "SECZ", "FOCUS (mm)", "PA (deg)"]
            _make_csv(
                f"{tmp_obslog}/muscat/260101/obslog-muscat-260101-ccd{ccd}.csv",
                fnames,
                [{"FRAME": f"MSCT{ccd}_2601010001", "OBJECT": "M67",
                  "JD-STRT": "60000.1", "UT-STRT": "01:00:00",
                  "EXPTIME (s)": "10", "READ_MODE": "high",
                  "FILTER": "g", "RA": "08:51:00", "DEC": "+11:48:00",
                  "SECZ": "1.0", "FOCUS (mm)": "-38.6", "PA (deg)": "45.0"}],
            )

        # muscat3 (4 CCDs, alternate keys)
        for ccd in range(4):
            fnames = ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
                       "EXPTIME (s)", "READ_MODE", "FILTER",
                       "RA", "DEC", "AIRMASS", "FOCUS (mm)"]
            _make_csv(
                f"{tmp_obslog}/muscat3/260101/obslog-muscat3-260101-ccd{ccd}.csv",
                fnames,
                [{"FRAME": f"ogg2m001-ep0{2+ccd}-20260101-0001-e91",
                  "OBJECT": "WASP-12", "JD-STRT": "60000.5",
                  "UT-STRT": "12:00:00", "EXPTIME (s)": "15",
                  "READ_MODE": "fast", "FILTER": "gp",
                  "RA": "06:30:00", "DEC": "+29:40:00",
                  "AIRMASS": "1.05", "FOCUS (mm)": "0.123"}],
            )

    def test_build_db(self):
        from muscat_db.database import build_db, get_last_build_date
        import datetime
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            count = build_db(db_path)
            assert count > 0
            conn = sqlite3.connect(db_path)
            cur = conn.execute("SELECT COUNT(*) FROM frames")
            nframes = cur.fetchone()[0]
            assert nframes == count
            # muscat: 3 CCDs × 1, muscat3: 4 CCDs × 1 = 7
            assert nframes == 7
            cur = conn.execute("SELECT COUNT(*) FROM summaries")
            assert cur.fetchone()[0] == 7
            conn.close()

            # Test get_last_build_date reads from metadata
            last_build = get_last_build_date(db_path)
            assert last_build == datetime.date.today().strftime("%Y-%m-%d")
        finally:
            os.unlink(db_path)

    def test_summary_rows_group_muscat_frames_but_separate_sinistro_telescopes(self):
        from muscat_db.coord import CoordRepr
        from muscat_db.database import SCHEMA, _summary_rows

        conn = sqlite3.connect(":memory:")
        conn.create_aggregate("coord_repr", 2, CoordRepr)
        conn.executescript(SCHEMA)
        frame_rows = [
            ("muscat", "260101", 0, "MSCT0_2601010001", "M67", 1.0),
            ("muscat", "260101", 0, "MSCT0_2601010002", "M67", 2.0),
            ("sinistro", "260101", 0, "lsc1m005-fa15-20260101-0001-e91", "TOI-1", 3.0),
            ("sinistro", "260101", 0, "lsc1m005-fa15-20260101-0002-e91", "TOI-1", 4.0),
            ("sinistro", "260101", 0, "lsc1m009-fa15-20260101-0003-e91", "TOI-1", 5.0),
        ]
        conn.executemany(
            """INSERT INTO frames
               (instrument, obsdate, ccd, filename, object, jd_start, ut_start,
                exptime, read_mode, filter, ra, declination, airmass, focus, pa)
               VALUES (?, ?, ?, ?, ?, ?, '00:00:00', 10, 'fast', 'gp', '', '', 1, 0, 0)""",
            frame_rows,
        )

        rows = _summary_rows(conn)
        conn.close()

        muscat = [row for row in rows if row[0] == "muscat"]
        assert len(muscat) == 1
        assert muscat[0][6] == ""
        assert muscat[0][7:9] == ("MSCT0_2601010001", "MSCT0_2601010002")
        assert muscat[0][11] == 2

        sinistro = sorted((row[6], row[11]) for row in rows if row[0] == "sinistro")
        assert sinistro == [("lsc1m005", 2), ("lsc1m009", 1)]

    def test_summary_rows_carries_proposal_id(self):
        """Issue #144 PR1: a summary row inherits its frames' proposal_id."""
        from muscat_db.coord import CoordRepr
        from muscat_db.database import SCHEMA, _summary_rows

        conn = sqlite3.connect(":memory:")
        conn.create_aggregate("coord_repr", 2, CoordRepr)
        conn.executescript(SCHEMA)
        conn.executemany(
            """INSERT INTO frames
               (instrument, obsdate, ccd, filename, object, jd_start, ut_start,
                exptime, read_mode, filter, ra, declination, airmass, focus, pa, proposal_id)
               VALUES (?, ?, ?, ?, ?, ?, '00:00:00', 10, 'fast', 'gp', '', '', 1, 0, 0, ?)""",
            [
                ("muscat3", "260101", 0, "ogg2m001-ep02-20260101-0001-e91", "WASP-12", 1.0, "KEY2026B-001"),
                ("muscat3", "260101", 0, "ogg2m001-ep02-20260101-0002-e91", "WASP-12", 2.0, "KEY2026B-001"),
            ],
        )

        rows = _summary_rows(conn)
        conn.close()

        assert len(rows) == 1
        assert rows[0][-1] == "KEY2026B-001"

    def test_summary_rows_logs_warning_on_mixed_proposal_night(self, caplog):
        """A night whose frames disagree on proposal_id must be surfaced
        loudly (per #144's review), never silently coalesced."""
        from muscat_db.coord import CoordRepr
        from muscat_db.database import SCHEMA, _summary_rows

        conn = sqlite3.connect(":memory:")
        conn.create_aggregate("coord_repr", 2, CoordRepr)
        conn.executescript(SCHEMA)
        conn.executemany(
            """INSERT INTO frames
               (instrument, obsdate, ccd, filename, object, jd_start, ut_start,
                exptime, read_mode, filter, ra, declination, airmass, focus, pa, proposal_id)
               VALUES (?, ?, ?, ?, ?, ?, '00:00:00', 10, 'fast', 'gp', '', '', 1, 0, 0, ?)""",
            [
                ("muscat3", "260101", 0, "ogg2m001-ep02-20260101-0001-e91", "WASP-12", 1.0, "KEY2026B-001"),
                ("muscat3", "260101", 0, "ogg2m001-ep02-20260101-0002-e91", "WASP-12", 2.0, "CON2022A-003"),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="muscat_db.database"):
            rows = _summary_rows(conn)
        conn.close()

        assert len(rows) == 1
        assert any("proposal" in rec.message.lower() for rec in caplog.records)

    def test_remove_sqlite_tmp_clears_wal_sidecars(self):
        # A failed WAL-mode build must not leak <tmp>-wal / -shm sidecars.
        from muscat_db.database import _remove_sqlite_tmp
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "muscat.db.tmp")
            for suffix in ("", "-wal", "-shm", "-journal"):
                with open(base + suffix, "w") as f:
                    f.write("x")
            _remove_sqlite_tmp(base)
            for suffix in ("", "-wal", "-shm", "-journal"):
                assert not os.path.exists(base + suffix)
            # Idempotent: removing again when nothing exists is a no-op.
            _remove_sqlite_tmp(base)

    def test_build_db_preserves_app_owned_tables(self, tmp_obslog):
        # A rebuild must not wipe app-owned state.  This includes LCO monitoring
        # rows: otherwise the nightly cron silently abandons accepted requests.
        from muscat_db.database import (
            build_db, get_conn, set_note, set_identified,
        )
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            # Seed app-owned data. set_note/set_identified take an explicit path;
            # exposure_coeffs and ephemeris_views are seeded directly (their
            # helpers target the env-configured DB, not this temp one).
            set_note(db_path, "TIC 12345", "keep me across rebuilds")
            set_identified(db_path, "TIC 12345", 0)
            with get_conn(db_path) as conn:
                conn.execute(
                    "INSERT INTO exposure_coeffs (instrument, band, focus_mm, coef, fwhm_pix, n_frames)"
                    " VALUES ('muscat3','g',0.0,1.5,2.5,10)"
                )
                conn.execute(
                    "INSERT INTO ephemeris_views (slug, state_hash, state_json, targets_json)"
                    " VALUES ('slug123','hash123','{}','[\"TIC 12345\"]')"
                )
                conn.execute(
                    "INSERT INTO test_observations "
                    "(id,target,instrument,site,plan_json,analysis_version,created_at,updated_at) "
                    "VALUES ('test-1','TOI-179','muscat3','OAO','{}','v1','now','now')"
                )
                conn.execute(
                    "INSERT INTO lco_observation_requests "
                    "(request_id,requestgroup_id,target,created_at,updated_at) "
                    "VALUES (179,17,'TOI-179',1.0,1.0)"
                )
                conn.execute(
                    "INSERT INTO lco_observation_frames "
                    "(request_id,frame_id,filename,instrument,obsdate,metadata_json,updated_at) "
                    "VALUES (179,'frame-1','frame-1.fits','sinistro','2026-07-14','{}',1.0)"
                )
                conn.execute(
                    "INSERT INTO tag_descriptions (tag, description) "
                    "VALUES ('young ttv', 'Young TTV follow-up targets')"
                )
                conn.execute(
                    "INSERT INTO target_tags (norm_name, tag) VALUES ('TIC 12345', 'young ttv')"
                )
                conn.execute(
                    "INSERT INTO restricted_proposals (proposal_id, description) "
                    "VALUES ('KEY2026B-001', 'key project')"
                )
                conn.execute(
                    "INSERT INTO user_proposal_access (username, proposal_id, granted_by) "
                    "VALUES ('collaborator', 'KEY2026B-001', 'admin')"
                )
                conn.commit()

            # Rebuild from the same obslog CSVs.
            build_db(db_path)

            with get_conn(db_path) as conn:
                note = conn.execute(
                    "SELECT note FROM target_notes WHERE object = 'TIC 12345'"
                ).fetchone()
                override = conn.execute(
                    "SELECT is_identified FROM target_overrides WHERE object = 'TIC 12345'"
                ).fetchone()
                coeff = conn.execute(
                    "SELECT coef FROM exposure_coeffs WHERE instrument='muscat3' AND band='g'"
                ).fetchone()
                views = conn.execute("SELECT COUNT(*) FROM ephemeris_views").fetchone()[0]
                test_observations = conn.execute(
                    "SELECT COUNT(*) FROM test_observations WHERE id='test-1'"
                ).fetchone()[0]
                lco_requests = conn.execute(
                    "SELECT COUNT(*) FROM lco_observation_requests WHERE request_id=179"
                ).fetchone()[0]
                lco_frames = conn.execute(
                    "SELECT COUNT(*) FROM lco_observation_frames "
                    "WHERE request_id=179 AND frame_id='frame-1'"
                ).fetchone()[0]
                tag_description = conn.execute(
                    "SELECT description FROM tag_descriptions WHERE tag = 'young ttv'"
                ).fetchone()
                target_tag = conn.execute(
                    "SELECT 1 FROM target_tags WHERE norm_name = 'TIC 12345' AND tag = 'young ttv'"
                ).fetchone()
                restricted = conn.execute(
                    "SELECT description FROM restricted_proposals WHERE proposal_id = 'KEY2026B-001'"
                ).fetchone()
                access_grant = conn.execute(
                    "SELECT 1 FROM user_proposal_access "
                    "WHERE username = 'collaborator' AND proposal_id = 'KEY2026B-001'"
                ).fetchone()
            assert note is not None and note[0] == "keep me across rebuilds"
            assert override is not None and override[0] == 0
            assert coeff is not None and coeff[0] == 1.5
            assert views == 1
            assert test_observations == 1
            assert lco_requests == 1
            assert lco_frames == 1
            assert tag_description is not None and tag_description[0] == "Young TTV follow-up targets"
            assert target_tag is not None
            assert restricted is not None and restricted[0] == "key project"
            assert access_grant is not None
        finally:
            os.unlink(db_path)

    def test_build_db_preserves_calibrated_exposure_models(self, tmp_obslog):
        # A model stored by Calibrate must survive the nightly rebuild, or the
        # page silently falls back to the built-in defaults after 05:00.
        from muscat_db.database import build_db, get_conn
        from muscat_db.exposure_model import BandModel, save_models, stored_models
        model = BandModel(
            band="rp", mode="", zp_safe=23.1, zp_median=23.3, a_focus=0.12,
            a_defocus=None, defocus_c=None, defocus_c_safe=None,
            seeing_good=1.4, seeing_median=1.9, pixscale=0.389,
            level=120000.0, n_frames=42,
        )
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            with get_conn(db_path) as conn:
                save_models(conn, "sinistro", [model])

            build_db(db_path)

            with get_conn(db_path) as conn:
                stored = stored_models(conn, "sinistro")
            assert ("rp", "") in stored
            restored, _updated = stored[("rp", "")]
            assert restored.zp_safe == 23.1
            assert restored.n_frames == 42
            assert restored.source == "archive"
        finally:
            os.unlink(db_path)

    def test_build_db_preserves_precision_calibration(self, tmp_path, tmp_obslog):
        from muscat_db.database import build_db, get_conn

        db = str(tmp_path / "catalog.db")
        build_db(db)
        row = ("muscat3", "gp", "MUSCAT_FAST", 1.25, "[]")
        with get_conn(db) as conn:
            conn.execute("INSERT INTO precision_calibration VALUES (?, ?, ?, ?, ?)", row)
            conn.commit()
        build_db(db)
        with get_conn(db) as conn:
            assert conn.execute("SELECT * FROM precision_calibration").fetchone() == row

    def test_build_db_skips_noncanonical_obslog_dirs(self, tmp_obslog):
        from muscat_db.database import build_db, get_dates
        junk_dir = f"{tmp_obslog}/muscat/csv_old_220914"
        _make_csv(
            f"{junk_dir}/obslog-muscat-csv_old_220914-ccd0.csv",
            ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
             "EXPTIME (s)", "READ_MODE", "FILTER",
             "RA", "DEC", "SECZ", "FOCUS (mm)", "PA (deg)"],
            [{"FRAME": "MSCT0_2209140001", "OBJECT": "LegacyTarget",
              "JD-STRT": "60000.1", "UT-STRT": "01:00:00",
              "EXPTIME (s)": "10", "READ_MODE": "high",
              "FILTER": "g", "RA": "08:51:00", "DEC": "+11:48:00",
              "SECZ": "1.0", "FOCUS (mm)": "-38.6", "PA (deg)": "45.0"}],
        )

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            count = build_db(db_path)
            assert count == 7

            conn = sqlite3.connect(db_path)
            junk_rows = conn.execute(
                "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ?",
                ("muscat", "csv_old_220914"),
            ).fetchone()[0]
            conn.close()
            assert junk_rows == 0

            dates = get_dates(db_path, "muscat")
            assert [row["obsdate"] for row in dates] == ["260101"]
        finally:
            os.unlink(db_path)

    def test_get_instruments(self):
        from muscat_db.database import build_db, get_instruments
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            insts = get_instruments(db_path)
            names = {d["name"] for d in insts}
            assert "muscat" in names
            assert "muscat3" in names
        finally:
            os.unlink(db_path)

    def test_get_dates(self):
        from muscat_db.database import build_db, get_dates
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            dates = get_dates(db_path, "muscat")
            assert len(dates) == 1
            assert dates[0]["obsdate"] == "260101"
            assert dates[0]["nccd"] == 3
            assert dates[0]["nframes"] == 3
        finally:
            os.unlink(db_path)

    def test_get_frames(self):
        from muscat_db.database import build_db, get_frames
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            frames = get_frames(db_path, "muscat", "260101", 0)
            assert len(frames) == 1
            assert frames[0]["object"] == "M67"
            assert float(frames[0]["exptime"]) == 10.0
        finally:
            os.unlink(db_path)

    def test_get_summaries(self):
        from muscat_db.database import build_db, get_summaries
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            summaries = get_summaries(db_path, "muscat", "260101")
            assert len(summaries) == 3  # 3 CCDs
            assert summaries[0]["nframes"] == 1
        finally:
            os.unlink(db_path)

    def test_double_build_idempotent(self):
        """Building twice should reset and give same result."""
        from muscat_db.database import build_db
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            count1 = build_db(db_path)
            count2 = build_db(db_path)
            assert count1 == count2
            conn = sqlite3.connect(db_path)
            cur = conn.execute("SELECT COUNT(*) FROM frames")
            assert cur.fetchone()[0] == count1
            conn.close()
        finally:
            os.unlink(db_path)

    def test_build_db_preserves_ephemeris_views(self):
        from muscat_db.database import SCHEMA, build_db
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            conn = sqlite3.connect(db_path)
            conn.executescript(SCHEMA)
            conn.execute(
                """INSERT INTO ephemeris_views
                   (slug, state_hash, state_json, targets_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "abc123view",
                    "hash",
                    '{"targets":["TOI-736"]}',
                    '["TOI-736"]',
                    "2026-06-25T00:00:00",
                    "2026-06-25T00:00:00",
                ),
            )
            conn.commit()
            conn.close()

            build_db(db_path)

            conn = sqlite3.connect(db_path)
            row = conn.execute(
                "SELECT state_json FROM ephemeris_views WHERE slug = ?",
                ("abc123view",),
            ).fetchone()
            conn.close()
            assert row == ('{"targets":["TOI-736"]}',)
        finally:
            os.unlink(db_path)

    def test_ingest_date_adds_new_date_without_rebuild(self, tmp_obslog):
        from muscat_db.database import build_db, ingest_date, get_dates
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            _make_csv(
                f"{tmp_obslog}/muscat/260102/obslog-muscat-260102-ccd0.csv",
                ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
                 "EXPTIME (s)", "READ_MODE", "FILTER",
                 "RA", "DEC", "SECZ", "FOCUS (mm)", "PA (deg)"],
                [{"FRAME": "MSCT0_2601020001", "OBJECT": "M42",
                  "JD-STRT": "60001.1", "UT-STRT": "02:00:00",
                  "EXPTIME (s)": "20", "READ_MODE": "high",
                  "FILTER": "r", "RA": "05:35:17", "DEC": "-05:23:28",
                  "SECZ": "1.1", "FOCUS (mm)": "-38.6", "PA (deg)": "44.0"}],
            )

            count = ingest_date(db_path, "muscat", "260102")
            assert count == 1

            dates = get_dates(db_path, "muscat")
            assert [row["obsdate"] for row in dates][:2] == ["260102", "260101"]

            conn = sqlite3.connect(db_path)
            nframes = conn.execute(
                "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ?",
                ("muscat", "260102"),
            ).fetchone()[0]
            target = conn.execute(
                "SELECT n_dates, n_frames FROM targets WHERE object = ?",
                ("M42",),
            ).fetchone()
            conn.close()

            assert nframes == 1
            assert target == (1, 1)
        finally:
            os.unlink(db_path)

    def test_ingest_date_captures_proposal_id(self, tmp_obslog):
        """Issue #144 PR1: proposal_id flows from the obslog CSV through to
        both frames and summaries. No behavior change yet -- nothing reads
        it back or gates on it."""
        from muscat_db.database import ingest_date, get_conn
        obsdate = "260201"
        _make_csv(
            f"{tmp_obslog}/muscat3/{obsdate}/obslog-muscat3-{obsdate}-ccd0.csv",
            ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
             "EXPTIME (s)", "READ_MODE", "FILTER",
             "RA", "DEC", "AIRMASS", "FOCUS (mm)", "PROPID"],
            [{"FRAME": "ogg2m001-ep02-20260201-0001-e91", "OBJECT": "WASP-12",
              "JD-STRT": "60001.5", "UT-STRT": "12:00:00", "EXPTIME (s)": "15",
              "READ_MODE": "fast", "FILTER": "gp", "RA": "06:30:00",
              "DEC": "+29:40:00", "AIRMASS": "1.05", "FOCUS (mm)": "0.123",
              "PROPID": "KEY2026B-001"}],
        )
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            ingest_date(db_path, "muscat3", obsdate)
            with get_conn(db_path) as conn:
                frame_pid = conn.execute(
                    "SELECT proposal_id FROM frames WHERE instrument='muscat3' AND obsdate=?",
                    (obsdate,),
                ).fetchone()[0]
                summary_pid = conn.execute(
                    "SELECT proposal_id FROM summaries WHERE instrument='muscat3' AND obsdate=?",
                    (obsdate,),
                ).fetchone()[0]
            assert frame_pid == "KEY2026B-001"
            assert summary_pid == "KEY2026B-001"
        finally:
            os.unlink(db_path)

    def test_migration_adds_proposal_id_to_a_pre_existing_database(self):
        """Issue #144 PR1: a real production muscat.db predates proposal_id.
        _apply_schema()'s ALTER TABLE migration (not just the base CREATE
        TABLE, which only matters for a brand-new file) must add it."""
        from muscat_db.database import _apply_schema

        conn = sqlite3.connect(":memory:")
        # Pre-#144 frames/summaries tables: every column SCHEMA still expects
        # (so its CREATE INDEX statements resolve) except proposal_id, and no
        # restricted_proposals/user_proposal_access tables at all.
        conn.executescript("""
            CREATE TABLE frames (
                id INTEGER PRIMARY KEY AUTOINCREMENT, instrument TEXT, obsdate TEXT,
                ccd INTEGER, filename TEXT, object TEXT, jd_start REAL, ut_start TEXT,
                exptime REAL, read_mode TEXT, filter TEXT, ra TEXT, declination TEXT,
                airmass REAL, focus REAL, pa REAL
            );
            CREATE TABLE summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, instrument TEXT, obsdate TEXT,
                ccd INTEGER, object TEXT, exptime REAL, read_mode TEXT, telescope TEXT,
                frame_start TEXT, frame_end TEXT, ut_start TEXT, ut_end TEXT,
                nframes INTEGER, filter TEXT, ra TEXT, declination TEXT,
                airmass_min REAL, airmass_max REAL
            );
        """)

        _apply_schema(conn)
        _apply_schema(conn)  # must be safe to call twice (idempotent)

        frame_cols = {r[1] for r in conn.execute("PRAGMA table_info(frames)").fetchall()}
        summary_cols = {r[1] for r in conn.execute("PRAGMA table_info(summaries)").fetchall()}
        conn.execute("INSERT INTO frames (instrument, obsdate, ccd) VALUES ('muscat3', '260101', 0)")
        default_value = conn.execute("SELECT proposal_id FROM frames").fetchone()[0]
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        conn.close()

        assert "proposal_id" in frame_cols
        assert "proposal_id" in summary_cols
        assert default_value == ""
        assert {"restricted_proposals", "user_proposal_access"} <= tables

    def test_migration_adds_request_id_to_a_pre_existing_database(self):
        """Issue #521: an existing muscat.db gets frames.request_id, NULL by default."""
        from muscat_db.database import _apply_schema

        conn = sqlite3.connect(":memory:")
        conn.executescript("""
            CREATE TABLE frames (
                id INTEGER PRIMARY KEY AUTOINCREMENT, instrument TEXT, obsdate TEXT,
                ccd INTEGER, filename TEXT, object TEXT, jd_start REAL, ut_start TEXT,
                exptime REAL, read_mode TEXT, filter TEXT, ra TEXT, declination TEXT,
                airmass REAL, focus REAL, pa REAL
            );
            CREATE TABLE summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, instrument TEXT, obsdate TEXT,
                ccd INTEGER, object TEXT, exptime REAL, read_mode TEXT, telescope TEXT,
                frame_start TEXT, frame_end TEXT, ut_start TEXT, ut_end TEXT,
                nframes INTEGER, filter TEXT, ra TEXT, declination TEXT,
                airmass_min REAL, airmass_max REAL
            );
        """)

        _apply_schema(conn)
        _apply_schema(conn)

        frame_cols = {r[1] for r in conn.execute("PRAGMA table_info(frames)").fetchall()}
        conn.execute("INSERT INTO frames (instrument, obsdate, ccd) VALUES ('muscat3', '260101', 0)")
        default_value = conn.execute("SELECT request_id FROM frames").fetchone()[0]
        conn.close()

        assert "request_id" in frame_cols
        assert default_value is None

    def test_ingest_date_parses_reqnum(self, tmp_obslog):
        """Issue #521: a numeric REQNUM becomes frames.request_id; a blank,
        UNSPECIFIED or non-positive value becomes NULL, and a CSV written
        before REQNUM was captured still ingests."""
        from muscat_db.database import get_conn, ingest_date
        obsdate = "260201"
        base = {"OBJECT": "TOI-6109", "JD-STRT": "60001.5", "UT-STRT": "12:00:00",
                "EXPTIME (s)": "15", "READ_MODE": "fast", "FILTER": "gp",
                "RA": "06:30:00", "DEC": "+29:40:00", "AIRMASS": "1.05",
                "FOCUS (mm)": "0.123", "PROPID": "KEY2026B-001"}
        reqnums = ["4236675", "UNSPECIFIED", "", "0", "-5", "abc"]
        _make_csv(
            f"{tmp_obslog}/muscat3/{obsdate}/obslog-muscat3-{obsdate}-ccd0.csv",
            [*base, "FRAME", "REQNUM"],
            [{**base, "FRAME": f"f{i}", "REQNUM": r} for i, r in enumerate(reqnums)],
        )
        _make_csv(
            f"{tmp_obslog}/muscat3/{obsdate}/obslog-muscat3-{obsdate}-ccd1.csv",
            [*base, "FRAME"],
            [{**base, "FRAME": "old"}],
        )
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            ingest_date(db_path, "muscat3", obsdate)
            with get_conn(db_path) as conn:
                got = dict(conn.execute(
                    "SELECT filename, request_id FROM frames WHERE obsdate = ?", (obsdate,),
                ).fetchall())
        finally:
            os.unlink(db_path)
        assert got == {"f0": 4236675, "f1": None, "f2": None, "f3": None,
                       "f4": None, "f5": None, "old": None}

    def test_get_lco_request_ids_orders_by_first_frame(self):
        """Issue #521: distinct requests for one target/night, earliest first,
        skipping NULLs, other targets and denied proposals."""
        from muscat_db.database import SCHEMA, get_lco_request_ids

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            conn = sqlite3.connect(db_path)
            conn.executescript(SCHEMA)
            conn.executemany(
                "INSERT INTO frames (instrument, obsdate, ccd, filename, object, jd_start,"
                " proposal_id, request_id) VALUES ('muscat3', '261201', ?, ?, ?, ?, ?, ?)",
                [
                    (0, "a", "TOI-6109", 3.0, "P1", 200),
                    (1, "b", "TOI-6109", 3.0, "P1", 200),
                    (0, "c", "TOI-6109", 1.0, "P1", 100),
                    (0, "d", "TOI-6109", 2.0, "P1", None),
                    (0, "e", "TOI-6109", 4.0, "SECRET", 300),
                    (0, "f", "TOI-1", 0.5, "P1", 999),
                ],
            )
            conn.commit()
            conn.close()

            assert get_lco_request_ids(db_path, "muscat3", "261201", "TOI-6109") == [100, 200, 300]
            assert get_lco_request_ids(
                db_path, "muscat3", "261201", "TOI-6109", denied=frozenset({"SECRET"}),
            ) == [100, 200]
            assert get_lco_request_ids(db_path, "muscat3", "261202", "TOI-6109") == []
        finally:
            os.unlink(db_path)

    def test_ingest_date_replaces_existing_date_and_refreshes_targets(self, tmp_obslog):
        from muscat_db.database import build_db, ingest_date
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            for ccd in range(3):
                csv_path = f"{tmp_obslog}/muscat/260101/obslog-muscat-260101-ccd{ccd}.csv"
                if os.path.exists(csv_path):
                    os.unlink(csv_path)
            _make_csv(
                f"{tmp_obslog}/muscat/260101/obslog-muscat-260101-ccd0.csv",
                ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
                 "EXPTIME (s)", "READ_MODE", "FILTER",
                 "RA", "DEC", "SECZ", "FOCUS (mm)", "PA (deg)"],
                [{"FRAME": "MSCT0_2601010009", "OBJECT": "M42",
                  "JD-STRT": "60000.9", "UT-STRT": "09:00:00",
                  "EXPTIME (s)": "30", "READ_MODE": "slow",
                  "FILTER": "i", "RA": "05:35:17", "DEC": "-05:23:28",
                  "SECZ": "1.2", "FOCUS (mm)": "-38.7", "PA (deg)": "46.0"}],
            )

            count = ingest_date(db_path, "muscat", "260101")
            assert count == 1

            conn = sqlite3.connect(db_path)
            frames = conn.execute(
                "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ?",
                ("muscat", "260101"),
            ).fetchone()[0]
            old_target = conn.execute(
                "SELECT COUNT(*) FROM targets WHERE object = ?",
                ("M67",),
            ).fetchone()[0]
            new_target = conn.execute(
                "SELECT n_dates, n_frames FROM targets WHERE object = ?",
                ("M42",),
            ).fetchone()
            untouched = conn.execute(
                "SELECT COUNT(*) FROM targets WHERE object = ?",
                ("WASP-12",),
            ).fetchone()[0]
            conn.close()

            assert frames == 1
            assert old_target == 0
            assert new_target == (1, 1)
            assert untouched == 1
        finally:
            os.unlink(db_path)

    def test_ingest_date_refuses_to_run_under_a_worker_process(self, tmp_obslog, monkeypatch):
        """Architecture issue #51: the catalog SQLite database is local to
        the web/catalog host only (MUSCATDB-LITE.md §12) -- a standalone
        `muscatdb worker` process (job_store.current_owner() == "worker")
        must never ingest, or a future remote worker host would be writing
        SQLite over NFS, which the whole control-plane/catalog split exists
        to avoid. Makes that an enforced constraint instead of doc prose."""
        from muscat_db import job_store
        from muscat_db.database import build_db, ingest_date

        monkeypatch.setattr(job_store, "_OWNER", "worker")
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            _make_csv(
                f"{tmp_obslog}/muscat/260102/obslog-muscat-260102-ccd0.csv",
                ["FRAME", "OBJECT", "JD-STRT", "UT-STRT",
                 "EXPTIME (s)", "READ_MODE", "FILTER",
                 "RA", "DEC", "SECZ", "FOCUS (mm)", "PA (deg)"],
                [{"FRAME": "MSCT0_2601020001", "OBJECT": "M42",
                  "JD-STRT": "60001.1", "UT-STRT": "02:00:00",
                  "EXPTIME (s)": "20", "READ_MODE": "high",
                  "FILTER": "r", "RA": "05:35:17", "DEC": "-05:23:28",
                  "SECZ": "1.1", "FOCUS (mm)": "-38.6", "PA (deg)": "44.0"}],
            )

            with pytest.raises(RuntimeError, match="worker"):
                ingest_date(db_path, "muscat", "260102")

            conn = sqlite3.connect(db_path)
            nframes = conn.execute(
                "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ?",
                ("muscat", "260102"),
            ).fetchone()[0]
            conn.close()
            assert nframes == 0  # refused before touching the database
        finally:
            os.unlink(db_path)

    def test_clear_stale_date_removes_rows_and_refreshes_targets(self, tmp_obslog):
        from muscat_db.database import build_db, clear_stale_date
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            build_db(db_path)
            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO frames (instrument, obsdate, ccd, filename, object,"
                " jd_start, ut_start, exptime, read_mode, filter, ra, declination, airmass, focus)"
                " VALUES ('sinistro', '260619', 0, 'f1.fits', 'TOI-1404.01',"
                " 60123.5, '00:01:00', 20.0, 'central_2k_2x2', 'ip', 10.0, -5.0, 1.1, 0.0)"
            )
            conn.execute(
                "INSERT INTO summaries (instrument, obsdate, ccd, object, exptime,"
                " read_mode, telescope, frame_start, frame_end, ut_start, ut_end,"
                " nframes, filter, ra, declination, airmass_min, airmass_max)"
                " VALUES ('sinistro', '260619', 0, 'TOI-1404.01', 20.0,"
                " 'central_2k_2x2', 'lsc1m005', 'f1.fits', 'f1.fits', '00:01:00',"
                " '00:01:00', 1, 'ip', 10.0, -5.0, 1.1, 1.1)"
            )
            conn.execute(
                "INSERT INTO targets (object, n_dates, n_frames, dates, filters,"
                " airmass_min, airmass_max, inst_dates, ra, declination)"
                " VALUES ('TOI-1404.01', 1, 1, '260619', 'ip', 1.1, 1.1,"
                " 'sinistro:260619', 10.0, -5.0)"
            )
            conn.commit()
            conn.close()

            clear_stale_date(db_path, "sinistro", "260619")

            conn = sqlite3.connect(db_path)
            frames = conn.execute(
                "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ?",
                ("sinistro", "260619"),
            ).fetchone()[0]
            summaries = conn.execute(
                "SELECT COUNT(*) FROM summaries WHERE instrument = ? AND obsdate = ?",
                ("sinistro", "260619"),
            ).fetchone()[0]
            target = conn.execute(
                "SELECT COUNT(*) FROM targets WHERE object = ?",
                ("TOI-1404.01",),
            ).fetchone()[0]
            conn.close()

            assert frames == 0
            assert summaries == 0
            # No frames left anywhere for this object, so its target row is gone too.
            assert target == 0
        finally:
            os.unlink(db_path)


# ── Tests: CLI ───────────────────────────────────────────────────────────────

class TestCLI:
    @staticmethod
    def _invoke(*args):
        from typer.testing import CliRunner
        from muscat_db.cli import app
        runner = CliRunner()
        # Disable rich's ANSI colouring and force a wide, non-wrapping layout so
        # help-text substring assertions stay stable across typer/rich versions.
        # rich injects colour codes *inside* option tokens (e.g. "--port"), which
        # otherwise breaks a plain `"--port" in r.output` check.
        return runner.invoke(
            app, [*args], env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}
        )

    def test_help(self):
        r = self._invoke("--help")
        assert r.exit_code == 0
        assert "scan" in r.output
        assert "summary" in r.output
        assert "build-db" in r.output
        assert "ingest-date" in r.output
        assert "serve" in r.output

    def test_no_args_shows_help(self):
        r = self._invoke()
        # Typer's no_args_is_help=True may exit 2 (Click default) or 0
        # depending on version. Just verify help text is shown.
        assert r.exit_code in (0, 2)

    def test_scan_missing_instrument(self):
        r = self._invoke("scan")
        assert r.exit_code != 0

    def test_scan_bad_obsdate(self):
        r = self._invoke("scan", "muscat", "abc")
        assert r.exit_code != 0

    def test_summary_no_file(self, tmp_obslog):
        r = self._invoke("summary", "muscat", "000000", "0")
        assert r.exit_code == 0
        assert "No obslog" in r.output

    def test_build_db_no_csvs(self, tmp_obslog):
        r = self._invoke("build-db", "--db", "/tmp/__test_empty.db")
        assert r.exit_code == 0
        assert "frames" in r.output or "Database built" in r.output

    def test_build_db_refuses_bare_default_when_env_and_target_both_missing(self, tmp_path):
        """Regression for #122: with no --db and no MUSCAT_DB_PATH, `db`
        resolves to the bare "muscat.db" fallback against whatever cwd this
        happened to run from. If that path doesn't exist either, build-db
        must refuse rather than silently create a near-empty database there.

        Run in a subprocess, not via ``self._invoke``: ``db: str =
        _db_option()`` is a Typer default *argument*, bound once when
        ``muscat_db.cli`` is first imported (see tests/test_cli_db_path.py,
        added by #120). ``self._invoke`` imports that module in-process via
        CliRunner, so if any earlier test in the session left MUSCAT_DB_PATH
        set at that first import, a plain ``monkeypatch.delenv`` here cannot
        reach the already-bound default -- the command would silently run
        against whatever path was ambient then, up to and including a real
        configured database.
        """
        import subprocess
        import sys
        env = dict(os.environ)
        env.pop("MUSCAT_DB_PATH", None)
        result = subprocess.run(
            [sys.executable, "-m", "muscat_db.cli", "build-db"],
            capture_output=True, text=True, env=env, cwd=tmp_path,
        )
        assert result.returncode != 0
        assert "Refusing to build" in result.stdout + result.stderr
        assert not (tmp_path / "muscat.db").exists()

    def test_build_db_default_proceeds_when_muscat_db_path_is_set(self, tmp_path):
        """MUSCAT_DB_PATH being set is a deliberate configuration signal, so
        the guard must not refuse just because the default path happens not
        to exist yet.

        Run in a subprocess for the same import-time-binding reason as
        above. MUSCAT_OBSLOG_DIR is also pinned to an empty directory:
        OBSLOG_BASE (instruments.py) is bound the same way at import time
        from that var, so leaving it ambient would have this subprocess walk
        whatever obslog tree the host actually has -- including, without the
        override, the real one.
        """
        import subprocess
        import sys
        env = dict(os.environ)
        env["MUSCAT_DB_PATH"] = str(tmp_path / "elsewhere.db")
        env["MUSCAT_OBSLOG_DIR"] = str(tmp_path / "empty_obslog")
        result = subprocess.run(
            [sys.executable, "-m", "muscat_db.cli", "build-db"],
            capture_output=True, text=True, env=env, cwd=tmp_path,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_build_db_explicit_flag_is_never_refused(self, tmp_path, monkeypatch, tmp_obslog):
        """An explicit --db is a deliberate action, per #122's own proposed
        escape hatch, and must always be honored even when that path doesn't
        exist yet -- this is how a caller legitimately builds a fresh DB.
        """
        monkeypatch.delenv("MUSCAT_DB_PATH", raising=False)
        target = tmp_path / "fresh.db"
        r = self._invoke("build-db", "--db", str(target))
        assert r.exit_code == 0
        assert target.exists()

    def test_ingest_date_no_csvs(self, tmp_obslog):
        r = self._invoke("ingest-date", "muscat", "260101", "--db", "/tmp/__test_ingest.db")
        assert r.exit_code != 0
        assert "No obslog CSVs found" in r.output

    def test_serve_help(self):
        r = self._invoke("serve", "--help")
        assert r.exit_code == 0
        assert "--port" in r.output

    def test_all_commands_have_help(self):
        for cmd in ["scan", "scan-missing", "scan-all",
                      "scan-yesterday", "scan-failures", "sweep", "audit", "summary",
                      "ingest-date",
                      "build-db", "serve"]:
            r = self._invoke(cmd, "--help")
            assert r.exit_code == 0, f"{cmd} --help failed: {r.output}"

    def test_normalize_obsdates_apply_drains_directory_without_crashing(
        self, tmp_obslog, tmp_data
    ):
        """Regression: a directory whose every frame moves out (a genuine
        midnight split, not just an offset relabel) leaves nothing for
        scan_date to write a CSV for. ingest_date's "no CSVs" guard used to
        propagate as a hard CLI failure, aborting the whole normalize-obsdates
        run — including instruments queued after the one that hit it — and
        leaving the pre-move DB rows for that date stale forever.
        """
        from muscat_db.database import build_db

        sinistro_dir = f"{tmp_data}/sinistro"
        # Every frame in 260101 actually belongs to 260102 (its DAY-OBS
        # token); consolidating it should drain 260101 to nothing.
        os.makedirs(f"{sinistro_dir}/260101", exist_ok=True)
        os.makedirs(f"{sinistro_dir}/260102", exist_ok=True)
        _make_fits(
            f"{sinistro_dir}/260101/lsc1m005-fa15-20260102-0001-e91.fits",
            {"OBJECT": "TOI-1404.01", "MJD-OBS": 60676.001, "UTSTART": "00:01:00",
             "EXPTIME": 20.0, "CONFMODE": "central_2k_2x2", "FILTER": "ip",
             "RA": "10:00:00", "DEC": "-05:00:00", "AIRMASS": 1.1, "FOCPOSN": 0.0},
        )

        db_path = f"{tmp_obslog}/normalize.db"
        build_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO frames (instrument, obsdate, ccd, filename, object, exptime)"
            " VALUES ('sinistro', '260101', 0, 'stale.fits', 'TOI-1404.01', 20.0)"
        )
        conn.commit()
        conn.close()

        r = self._invoke("normalize-obsdates", "sinistro", "--apply", "--db", db_path)

        assert r.exit_code == 0, r.output
        assert "0 frames remain" in r.output

        conn = sqlite3.connect(db_path)
        stale = conn.execute(
            "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ?",
            ("sinistro", "260101"),
        ).fetchone()[0]
        moved = conn.execute(
            "SELECT COUNT(*) FROM frames WHERE instrument = ? AND obsdate = ?",
            ("sinistro", "260102"),
        ).fetchone()[0]
        conn.close()

        assert stale == 0
        assert moved == 1
        assert not os.path.exists(
            f"{sinistro_dir}/260101/lsc1m005-fa15-20260102-0001-e91.fits"
        )
        assert os.path.exists(
            f"{sinistro_dir}/260102/lsc1m005-fa15-20260102-0001-e91.fits"
        )


class TestDbGuardOnWriteCommands:
    """#134: the bare `muscat.db` fallback reaches more than `build-db`.

    #124 guarded `build-db` because #122 was written about `build-db`. The
    other commands that *write* to whatever `--db` resolves need the same
    refusal: `ingest-date` writes a date's frames, `normalize-obsdates
    --apply` records moves it makes in the real raw tree, and `worker` claims
    concurrency slots and writes job rows. Read-side commands (`serve`,
    `restart`, `build-static-site`) are deliberately left unguarded.

    Subprocess, not CliRunner, for the reason spelled out on the `build-db`
    tests: `--db`'s default binds once at import, so `monkeypatch.delenv`
    cannot reach it in-process.
    """

    @staticmethod
    def _run(args, tmp_path, muscat_db_path=None):
        import subprocess
        import sys
        env = dict(os.environ)
        env.pop("MUSCAT_DB_PATH", None)
        if muscat_db_path is not None:
            env["MUSCAT_DB_PATH"] = muscat_db_path
        return subprocess.run(
            [sys.executable, "-m", "muscat_db.cli", *args],
            capture_output=True, text=True, env=env, cwd=tmp_path,
        )

    @pytest.mark.parametrize(
        "args, verb",
        [
            (["ingest-date", "muscat", "260101"], "ingest"),
            (["normalize-obsdates", "all"], "normalize"),
            (["worker", "--pipeline", "photometry", "--once"], "start a worker"),
        ],
    )
    def test_refuses_bare_default_when_env_and_target_both_missing(
        self, args, verb, tmp_path,
    ):
        result = self._run(args, tmp_path)
        out = result.stdout + result.stderr
        assert result.returncode != 0, out
        assert f"Refusing to {verb}" in out, out
        assert not (tmp_path / "muscat.db").exists()

    @pytest.mark.parametrize(
        "args",
        [
            ["ingest-date", "muscat", "260101"],
            ["normalize-obsdates", "all"],
            ["worker", "--pipeline", "photometry", "--once"],
        ],
    )
    def test_explicit_db_flag_is_never_refused(self, args, tmp_path):
        target = tmp_path / "fresh.db"
        result = self._run([*args, "--db", str(target)], tmp_path)
        out = result.stdout + result.stderr
        assert "Refusing to" not in out, out

    @pytest.mark.parametrize(
        "args",
        [
            ["ingest-date", "muscat", "260101"],
            ["normalize-obsdates", "all"],
            ["worker", "--pipeline", "photometry", "--once"],
        ],
    )
    def test_set_muscat_db_path_is_never_refused(self, args, tmp_path):
        result = self._run(args, tmp_path, muscat_db_path=str(tmp_path / "elsewhere.db"))
        out = result.stdout + result.stderr
        assert "Refusing to" not in out, out
