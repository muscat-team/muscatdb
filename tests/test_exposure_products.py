import csv
import sqlite3

import pytest
from astropy.io import fits

from muscat_db import database, exposure, exposure_products as products


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Catalog times rounded as in the obslog, plus real FITS gain cards."""
    db = tmp_path / "catalog.db"
    monkeypatch.setenv("MUSCAT_DB_PATH", str(db))
    monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "prose"))
    monkeypatch.setenv("MUSCAT_DATA_DIR", str(tmp_path / "raw"))
    date = "170831"
    raw = tmp_path / "raw/MuSCAT2" / date
    raw.mkdir(parents=True)
    starts = [7997.576533556, 7997.5767192, 7997.5769162]
    with sqlite3.connect(db) as conn:
        conn.executescript(database.SCHEMA)
        for i, start in enumerate(starts):
            filename = f"MCT21_{date}000{i}"
            hdu = fits.PrimaryHDU()
            hdu.header["GAINID"] = 2
            hdu.writeto(raw / f"{filename}.fits")
            conn.execute(
                "INSERT INTO frames(instrument,obsdate,object,filter,ccd,filename,jd_start,"
                "exptime,airmass,focus) VALUES ('muscat2',?,'Test Star','Na_D',1,?,?,15,1.061,?)",
                (date, filename, round(start, 6), [70400, 0, 999991][i]),
            )

    def write(run, offsets, *, radius=True, widths=(16, 9, 8)):
        folder = tmp_path / "prose/muscat2" / date
        if run:
            folder = folder / "_runs/TestStar" / run
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "TestStar_muscat2_Na_D_170901.csv"
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            columns = ["GJD_UTC", "Peak(ADU)", "Bkg(ADU)", "FWHM(pix)"]
            writer.writerow(columns + (["PeakRadius(pix)"] if radius else []))
            for start, offset, width in zip(starts, offsets, widths, strict=True):
                writer.writerow(
                    [2450000 + start + offset / 86400, 1000, 100, width]
                    + ([19.0] if radius else [])
                )
        return path

    calls = []

    def lookup(target):
        calls.append(target)
        return None, {"rp": 12.4}, "SDSS", False, None

    monkeypatch.setattr(exposure, "lookup_target_magnitudes", lookup)
    return write, calls, db


def test_reprocessed_legacy_and_stale_products(archive, caplog):
    write, calls, _ = archive
    legacy = write(None, [0] * 3, radius=False)
    samples = list(products.iter_product_rows("muscat2"))
    assert len(samples) == 1
    assert samples[0].product == legacy
    assert samples[0].focus is None
    assert samples[0].peak_radius_pix is None

    calls.clear()
    recent = write("reprocessed", [7.5] * 3)
    write("stale", [97.5] * 3)
    samples = list(products.iter_product_rows("muscat2"))
    assert calls == ["Test Star"]
    assert len(samples) == 2
    assert {s.focus for s in samples} == {70400, None}
    assert {s.product for s in samples} == {recent}
    for s in samples:
        assert (s.peak_e, s.band, s.mag, s.peak_radius_pix) == (1800, "Na_D", 12.4, 19)
        assert (s.mag_source, s.mag_is_approx) == ("SDSS", False)
        assert (s.exptime, s.airmass) == (15, 1.061)
    assert "3 unmatched" in caplog.text


@pytest.mark.parametrize(
    "problem", ["collision", "two conventions", "mixed times", "missing magnitude"]
)
def test_unusable_product(archive, monkeypatch, problem):
    write, _, db = archive
    offsets = [7.5] * 3
    if problem == "mixed times":
        offsets[0] = 0
    if problem == "missing magnitude":
        monkeypatch.setattr(exposure, "lookup_target_magnitudes", lambda target: (None,) * 5)
    if problem in {"collision", "two conventions"}:
        with sqlite3.connect(db) as conn:
            offset = 0 if problem == "collision" else 7.5
            conn.execute(
                "INSERT INTO frames(instrument,obsdate,object,filter,ccd,filename,jd_start,"
                "exptime,airmass,focus) SELECT instrument,obsdate,object,filter,ccd,"
                "filename || 'b',jd_start + ?/86400.,exptime,airmass,focus FROM frames",
                (offset,),
            )
    write("test", offsets)
    assert list(products.iter_product_rows("muscat2")) == []


def test_use_header_gain_and_skip_frame_without_gain(archive, tmp_path):
    write, _, _ = archive
    write("test", [7.5] * 3)
    raw = tmp_path / "raw/MuSCAT2/170831"
    fits.setval(raw / "MCT21_1708310000.fits", "GAIN", value=1.5)
    fits.delval(raw / "MCT21_1708310001.fits", "GAINID")
    samples = list(products.iter_product_rows("muscat2"))
    assert [(s.filename, s.peak_e) for s in samples] == [("MCT21_1708310000", 1350)]


def test_repeated_csv_time_rejects_whole_product(archive, caplog):
    write, _, _ = archive
    p = write("test", [7.5] * 3)
    rows = p.read_text().splitlines()
    p.write_text("\n".join([*rows, rows[1]]) + "\n")
    assert list(products.iter_product_rows("muscat2")) == []
    assert "1 repeated frames" in caplog.text
