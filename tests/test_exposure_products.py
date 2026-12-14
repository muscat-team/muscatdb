import csv
import json
import os
import sqlite3

import pytest

from muscat_db import database, exposure, photometry, product_record
from muscat_db import exposure_products as products

DATE = "241107"
APERTURE, FIXED_BOX = "3.6.0+git.abc", "3.5.3+git.abc"


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """An obslog and prose output tree, with writers for both."""
    db = tmp_path / "catalog.db"
    monkeypatch.setenv("MUSCAT_DB_PATH", str(db))
    monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "prose"))
    with sqlite3.connect(db) as conn:
        conn.executescript(database.SCHEMA)
    lookups = []

    def lookup(target):
        lookups.append(target)
        return None, {"gp": 12.4, "rp": 11.9}, "PS1", False, None

    monkeypatch.setattr(exposure, "lookup_target_magnitudes", lookup)

    class Archive:
        target_lookups = lookups
        ages = 0

        def observe(self, *focus, band="gp", exptime=30.0):
            with sqlite3.connect(db) as conn:
                conn.executemany(
                    "INSERT INTO frames(instrument,obsdate,object,filter,ccd,filename,exptime,focus) "
                    "VALUES ('muscat3',?,'Test Star',?,1,'f',?,?)",
                    [(DATE, band, exptime, value) for value in focus],
                )

        def reduce(self, run, rows=((1.2, 8, 1000, 100),), *, prose=None, band="gp",
                   unit="e-", run_type="full", radius=False):
            """Write one light curve; each call is newer than the one before."""
            folder = tmp_path / "prose/muscat3" / DATE
            if run:
                folder = folder / "_runs/TestStar" / run
            folder.mkdir(parents=True, exist_ok=True)
            if run:
                (folder / photometry._RUN_META_NAME).write_text(
                    json.dumps({"run_id": run, "run_type": run_type})
                )
            if prose:
                product_record.write_record(folder, product_record.build_record(
                    "photometry", author="", inputs=None, settings={},
                    tool_versions={"prose": prose},
                ))
            path = folder / f"TestStar_muscat3_{band}_{DATE}.csv"
            with path.open("w", newline="") as f:
                writer = csv.writer(f)
                columns = ["Airmass", "FWHM(pix)", f"Peak({unit})", f"Bkg({unit})"]
                writer.writerow(columns + ["PeakRadius(pix)"] * radius)
                writer.writerows([*row, 19] if radius else row for row in rows)
            self.ages += 1
            os.utime(path, (1e9 + self.ages, 1e9 + self.ages))
            return path

    return Archive()


def samples():
    return list(products.iter_product_rows("muscat3"))


def test_settings_come_from_the_obslog_and_the_rest_from_the_light_curve(archive):
    archive.observe(-2.012, -2.0, -1.988)
    path = archive.reduce("a", [(1.2, 16, 1000, 100), (1.3, 17, 900, 100)], prose=APERTURE)
    first, second = samples()
    assert (first.target, first.band, first.product) == ("Test Star", "gp", path)
    assert (first.exptime, first.defocus_mm) == (30, pytest.approx(2.0))
    assert (first.mag, first.mag_source, first.mag_is_approx) == (12.4, "PS1", False)
    assert (first.airmass, first.fwhm_pix, first.peak_e) == (1.2, 16, 900)
    assert (second.airmass, second.fwhm_pix, second.peak_e) == (1.3, 17, 800)
    assert archive.target_lookups == ["Test Star"]


@pytest.mark.parametrize("label", ["ADU", "e-"])
def test_banzai_peaks_are_electrons_under_either_label(archive, label):
    archive.observe(0)
    archive.reduce("a", prose=APERTURE, unit=label)
    assert [s.peak_e for s in samples()] == [900]


@pytest.mark.parametrize("extra", [
    {"focus": 2.0}, {"focus": None}, {"exptime": 10.0}, {"band": "gp*diffuser"},
])
def test_mixed_sequence_is_skipped_without_affecting_other_bands(archive, extra):
    archive.observe(0, 0.04)
    archive.observe(0, band="rp")
    archive.reduce("a", prose=APERTURE)
    archive.reduce("a", prose=APERTURE, band="rp")
    assert {s.band for s in samples()} == {"gp", "rp"}
    archive.observe(extra.pop("focus", 0), **extra)
    assert {s.band for s in samples()} == {"rp"}


@pytest.mark.parametrize("name", ["rp*diffuser", "zp*diffuser"])
def test_diffuser_frames_do_not_calibrate_the_plain_band(archive, name):
    band = {"rp": "rp", "zp": "zs"}[name[:2]]
    archive.observe(0, band=name)
    archive.reduce("a", prose=APERTURE, band=band)
    assert samples() == []


@pytest.mark.parametrize(("prose", "is_aperture_peak"), [
    (APERTURE, True), ("3.10.0", True), ("4.0.0", True),
    (FIXED_BOX, False), ("unknown", False), (None, False),
])
def test_recorded_version_decides_how_the_peak_was_measured(archive, prose, is_aperture_peak):
    """A PeakRadius column says nothing: only the recorded version counts."""
    archive.observe(0)
    archive.reduce("a", prose=prose, radius=not is_aperture_peak)
    assert [s.is_aperture_peak for s in samples()] == [is_aperture_peak]


def test_fixed_box_peaks_are_kept_only_for_narrow_images(archive):
    archive.observe(0)
    rows = [(1.2, 10, 1000, 100), (1.2, 10.1, 1000, 100)]
    archive.reduce("a", rows, prose=FIXED_BOX)
    assert [s.fwhm_pix for s in samples()] == [10]
    archive.reduce("a", rows, prose=APERTURE)
    assert [s.fwhm_pix for s in samples()] == [10, 10.1]


def test_shared_legacy_directory_record_is_not_trusted(archive):
    archive.observe(0)
    archive.reduce(None, prose=APERTURE)
    assert [s.is_aperture_peak for s in samples()] == [False]


def test_one_product_per_sequence_prefers_aperture_peaks_then_newer(archive):
    archive.observe(0)
    archive.reduce("z-old", prose=APERTURE)
    newer = archive.reduce("a-new", prose=APERTURE)
    archive.reduce("fixed", prose=FIXED_BOX)
    archive.reduce("test", prose=APERTURE, run_type="test")
    assert [s.product for s in samples()] == [newer]


def test_product_without_usable_rows_falls_back_to_the_next(archive):
    archive.observe(0)
    good = archive.reduce("good", prose=APERTURE)
    archive.reduce("bad", [
        (1.2, 8, 100, 100), (1.2, 8, "", 100), (1.2, 0, 1000, 100), (0.5, 8, 1000, 100),
    ], prose=APERTURE)
    broken = archive.reduce("broken", prose=APERTURE)
    broken.write_text("BJD_TDB,Flux\n1,1\n")
    assert [s.product for s in samples()] == [good]


def test_narrowband_uses_the_parent_magnitude(archive):
    archive.observe(0, band="Na_D")
    archive.reduce("a", prose=APERTURE, band="Na_D")
    assert [(s.band, s.mag) for s in samples()] == [("Na_D", 11.9)]


def test_missing_magnitude_yields_nothing(archive, monkeypatch):
    archive.observe(0)
    archive.reduce("a", prose=APERTURE)
    monkeypatch.setattr(exposure, "lookup_target_magnitudes", lambda target: (None,) * 5)
    assert samples() == []


@pytest.mark.parametrize("inst", ["muscat", "muscat2", "sinistro"])
def test_other_instruments_are_refused(inst):
    with pytest.raises(ValueError, match="muscat3, muscat4"):
        list(products.iter_product_rows(inst))


@pytest.mark.parametrize("evidence", ["web log", "band report"])
def test_rejected_band_uses_next_product_or_drops_out(archive, evidence):
    archive.observe(0)
    archive.observe(0, band="rp")
    older = archive.reduce("older", prose=APERTURE)
    gp = archive.reduce("newer", prose=APERTURE)
    rp = archive.reduce("newer", prose=APERTURE, band="rp")
    if evidence == "web log":
        log = photometry._run_log_path(gp.parent, "muscat3", DATE, "Test Star", "newer")
        log.write_text("[gp] 10 frames; building reference\n"
                       "Falling back to source 0 (brightest detected star)\n")
    else:
        (gp.parent / "band_outcomes.json").write_text(json.dumps({
            "version": 1, "target": "Test Star",
            "bands": {"gp": {"outcome": "failed"}, "rp": {"outcome": "usable"}},
        }))

    assert {s.product for s in samples()} == {older, rp}
    older.unlink()
    assert [s.product for s in samples()] == [rp]
