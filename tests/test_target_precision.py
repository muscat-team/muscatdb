"""Achieved-precision figures behind the target page's Photometric Precision section."""

from __future__ import annotations

import json
import math
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest

from muscat_db import target_precision as tp
from muscat_db.photometry import RunDescriptor

DAY = 86400.0


def _white_lightcurve(cadence_s: float, hours: float, sigma: float, seed: int = 1):
    rng = np.random.default_rng(seed)
    t = np.arange(0.0, hours * 3600.0, cadence_s) / DAY + 2461000.0
    return t, 1.0 + rng.normal(0.0, sigma, t.size)


def test_binned_scatter_recovers_white_noise_averaged_over_the_bin():
    t, f = _white_lightcurve(cadence_s=60.0, hours=48.0, sigma=2e-3)
    sigma, n_bins = tp.binned_scatter(t, f)
    assert n_bins == 288
    assert sigma == pytest.approx(2e-3 / math.sqrt(10), rel=0.15)


def test_binned_scatter_ignores_a_transit():
    t, f = _white_lightcurve(cadence_s=60.0, hours=8.0, sigma=2e-3)
    flat, _ = tp.binned_scatter(t, f)
    hours = (t - t[0]) * 24
    dipped = np.where((hours > 3) & (hours < 5), f - 0.01, f)
    with_transit, _ = tp.binned_scatter(t, dipped)
    assert with_transit == pytest.approx(flat, rel=0.2)
    assert np.std(dipped) > 2 * np.std(f)  # a plain std would be dominated by the transit


def test_binned_scatter_needs_enough_bins():
    t, f = _white_lightcurve(cadence_s=35.0, hours=0.13, sigma=2e-3)  # a 10-frame test sequence
    assert tp.binned_scatter(t, f) == (None, 1)
    assert tp.binned_scatter(np.array([]), np.array([])) == (None, 0)


def test_binned_scatter_withholds_a_light_curve_too_short_to_measure():
    # K2-136 MuSCAT3 251030: 0.94 h gives 6 bins, whose 5 differences read
    # 0.03 ppt in z (beta 0.09), below white noise. Two hours is the minimum.
    t, f = _white_lightcurve(cadence_s=18.2, hours=0.94, sigma=2e-3)
    assert tp.binned_scatter(t, f) == (None, 6)
    t, f = _white_lightcurve(cadence_s=18.2, hours=2.0, sigma=2e-3)
    sigma, n_bins = tp.binned_scatter(t, f)
    assert n_bins == tp.MIN_BINS == 12 and sigma is not None


def test_binned_scatter_drops_sparse_bins_and_nans():
    # 13 bins of two frames each; a NaN leaves bin 0 with one frame, and a lone
    # outlier frame sits in bin 13. Both bins are dropped.
    t = np.concatenate([[k * 600.0, k * 600.0 + 10.0] for k in range(13)] + [[13 * 600.0]]) / DAY
    f = np.ones(t.size)
    f[1] = np.nan
    f[-1] = 5.0
    sigma, n_bins = tp.binned_scatter(t, f)
    assert n_bins == 12
    assert sigma == 0.0


def test_scatter_requires_adjacent_occupied_bins():
    seconds = np.arange(12)[:, None] * 1200 + np.arange(10) * 30
    t = seconds.ravel() / DAY
    assert tp.binned_scatter(t, np.ones(t.size)) == (None, 12)


def _run(run_id, telescope="", site="", run_type="full"):
    return RunDescriptor(run_id=run_id, telescope=telescope, site=site, run_type=run_type)


def test_latest_runs_keeps_newest_full_run_per_telescope():
    runs = [  # newest first, as list_photometry_runs returns them
        _run("t08-test", "1m0-08", run_type="test"),
        _run("t08-new", "1m0-08"),
        _run("t06", "1m0-06"),
        _run("t08-old", "1m0-08"),
    ]
    assert [r.run_id for r in tp.latest_runs("sinistro", runs, {}, lambda run, out: True)] == ["t08-new", "t06"]


def test_latest_runs_treats_sites_as_separate_datasets():
    runs = [_run("ogg-default", site="ogg"), _run("tfn-default", site="tfn"), _run("ogg-old", site="ogg")]
    assert [r.run_id for r in tp.latest_runs("sinistro", runs, {}, lambda run, out: True)] == ["ogg-default", "tfn-default"]


def test_band_label_joins_obslog_filters_to_prose_bands():
    assert tp.band_label("g") == tp.band_label("gp")
    assert tp.band_label("z_s") == tp.band_label("zs")
    assert tp.band_label("i_narrow") != tp.band_label("ip")


def test_band_row_scales_noise_budget_to_the_bin():
    stats = {"cadence_s": 60.0, "n_points": 300, "duration_h": 5.0, "fwhm_pix": 6.0,
             "sigma10": 0.5e-3, "n_bins": 30}
    budget = {"expected_ppt": 1.0, "achieved_ptp_ppt": 1.5, "ratio": 1.5}
    row = tp.band_row(stats, budget, exptime_s=30.0)
    scale = math.sqrt(60.0 / 600.0)
    assert row["sigma10_ppt"] == pytest.approx(0.5)
    assert row["sigma10_expected_ppt"] == pytest.approx(1.0 * scale)
    assert row["beta"] == pytest.approx(0.5 / (1.5 * scale))
    assert row["duty"] == pytest.approx(0.5)
    assert row["ratio"] == 1.5


def test_band_row_without_noise_budget_or_exposure():
    stats = {"cadence_s": 60.0, "n_points": 9, "duration_h": 0.1, "fwhm_pix": None,
             "sigma10": None, "n_bins": 1}
    row = tp.band_row(stats, None, exptime_s=None)
    assert row["sigma10_ppt"] is None and row["beta"] is None
    assert row["sigma10_expected_ppt"] is None and row["duty"] is None


def test_band_row_flags_short_sequences_as_tests():
    stats = {"cadence_s": 35.0, "n_points": tp.MIN_SCIENCE_POINTS - 1, "duration_h": 1.0,
             "fwhm_pix": None, "sigma10": 1e-3, "n_bins": 6}
    assert tp.band_row(stats, None, 30.0)["is_test"] is True
    stats["n_points"] = tp.MIN_SCIENCE_POINTS
    assert tp.band_row(stats, None, 30.0)["is_test"] is False


def _row(inst, mode, band, exp, sigma, ratio=None, is_test=False, defocus=None, fwhm=None):
    return {"instrument": inst, "read_mode": mode, "band_label": band, "band_chip": {"label": band},
            "exptime_s": exp, "defocus_mm": defocus, "sigma10_ppt": sigma, "ratio": ratio, "beta": None,
            "duty": 0.5, "fwhm_pix": fwhm, "is_test": is_test}


def test_summarize_leaves_test_sequences_out_of_the_ranking():
    rows = [
        _row("muscat3", "MUSCAT_FAST", "Na_D", 30.0, None, ratio=0.56, is_test=True),
        _row("muscat3", "MUSCAT_FAST", "r", 4.0, 0.4, ratio=1.2),
        _row("muscat3", "MUSCAT_FAST", "r", 4.0, None, ratio=0.3, is_test=True),
    ]
    (only,) = tp.summarize(rows)
    assert (only["band_label"], only["n_datasets"], only["ratio_median"]) == ("r", 1, 1.2)
    assert tp.summarize(rows[:1]) == []


def test_summarize_groups_by_setting_best_first():
    rows = [
        _row("sinistro", "full_frame", "z", 35.0, 0.5, ratio=1.2),
        _row("sinistro", "full_frame", "z", 35.0, 0.3, ratio=1.4),
        _row("sinistro", "full_frame", "z", 35.0, 0.4),
        _row("sinistro", "central_2k_2x2", "r", 4.0, 0.35),
        _row("muscat3", "MUSCAT_FAST", "g", 12.0, None),
    ]
    out = tp.summarize(rows)
    assert [(s["read_mode"], s["n_datasets"]) for s in out] == [
        ("central_2k_2x2", 1), ("full_frame", 3), ("MUSCAT_FAST", 1)
    ]
    full = out[1]
    assert full["sigma10_median_ppt"] == pytest.approx(0.4)
    assert (full["sigma10_min_ppt"], full["sigma10_max_ppt"]) == (0.3, 0.5)
    assert full["ratio_median"] == pytest.approx(1.3)
    assert out[2]["sigma10_median_ppt"] is None
    assert out[0]["sigma10_min_ppt"] is None  # one light curve has no range


def test_summarize_gives_no_range_when_only_one_night_is_long_enough():
    rows = [_row("muscat3", "MUSCAT_FAST", "r", 15.0, 0.26), _row("muscat3", "MUSCAT_FAST", "r", 15.0, None)]
    (only,) = tp.summarize(rows)
    assert only["n_datasets"] == 2 and only["sigma10_median_ppt"] == 0.26
    assert only["sigma10_min_ppt"] is None and only["sigma10_max_ppt"] is None


def test_summarize_separates_defocus_and_reports_median_fwhm():
    rows = [
        _row("muscat3", "MUSCAT_FAST", "r", 4.0, 0.30, defocus=2.0, fwhm=14.0),
        _row("muscat3", "MUSCAT_FAST", "r", 4.0, 0.34, defocus=2.0, fwhm=16.0),
        _row("muscat3", "MUSCAT_FAST", "r", 4.0, 0.50, defocus=0.0, fwhm=5.0),
    ]
    out = tp.summarize(rows)
    assert [(s["defocus_mm"], s["n_datasets"], s["fwhm_median_pix"]) for s in out] == [(2.0, 2, 15.0), (0.0, 1, 5.0)]


def test_defocus_instruments_are_those_logging_an_offset():
    assert {"muscat3", "muscat4", "sinistro", "sbig", "qhy600"} == tp.DEFOCUS_INSTRUMENTS


def test_lightcurve_stats_reads_prose_csv(tmp_path):
    t, f = _white_lightcurve(cadence_s=60.0, hours=5.0, sigma=1e-3)
    path = tmp_path / "lc.csv"
    lines = ["BJD_TDB,Flux,Err,FWHM(pix)"] + [f"{a:.8f},{b:.6f},0.001,{6.0 + (i % 3)}" for i, (a, b) in enumerate(zip(t, f))]
    path.write_text("\n".join(lines) + "\n")
    stats = tp.lightcurve_stats(path)
    assert stats["n_points"] == t.size
    assert stats["cadence_s"] == pytest.approx(60.0, abs=0.01)
    assert stats["duration_h"] == pytest.approx(5.0, abs=0.02)
    assert stats["fwhm_pix"] == 7.0
    assert stats["sigma10"] == pytest.approx(1e-3 / math.sqrt(10), rel=0.35)
    assert tp.lightcurve_stats(tmp_path / "missing.csv") is None


def test_dominant_band_settings_takes_the_setting_with_most_frames(tmp_path):
    from muscat_db import web
    from muscat_db.database import SCHEMA

    db = tmp_path / "muscat.db"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO summaries (instrument, obsdate, ccd, object, exptime, read_mode, nframes, filter, proposal_id)"
        " VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?)",
        [
            ("muscat2", "260128", "TOI-1", 5.0, "high", 2696, "g", ""),
            ("muscat2", "260128", "TOI-1", 10.0, "high", 3, "g", ""),
            ("muscat2", "260128", "TOI-1", 5.0, "high", 2696, "z_s", ""),
            ("sinistro", "251009", "TOI-1", 4.1, "full_frame", 1, "zs", ""),
            ("sinistro", "251009", "TOI-1", 35.0, "full_frame", 449, "zs", ""),
            ("sinistro", "251010", "TOI-1", 35.0, "full_frame", 449, "zs", "SECRET-1"),
        ],
    )
    frames = (
        [("muscat2", "260128", "TOI-1", "g", -36.5, "")] * 3
        + [("sinistro", "251009", "TOI-1", "zs", 2.004, "")] * 5
        + [("sinistro", "251009", "TOI-1", "zs", -0.01, "")] * 2
        + [("sinistro", "251010", "TOI-1", "zs", 5.0, "SECRET-1")] * 9
    )
    conn.executemany(
        "INSERT INTO frames (instrument, obsdate, ccd, filename, object, filter, focus, proposal_id)"
        " VALUES (?, ?, 0, 'f.fits', ?, ?, ?, ?)",
        frames,
    )
    conn.execute("UPDATE frames SET read_mode='full_frame' WHERE instrument='sinistro'")
    conn.commit()
    conn.close()
    datasets = [
        {"instrument": "muscat2", "date": "260128", "object": "TOI-1"},
        {"instrument": "sinistro", "date": "251009", "object": "TOI-1"},
        {"instrument": "sinistro", "date": "251010", "object": "TOI-1"},
    ]
    out = web._dominant_band_settings(str(db), datasets, frozenset({"SECRET-1"}))
    # MuSCAT2 logs an absolute focus position, so it has no defocus.
    assert out[("muscat2", "260128", "TOI-1")] == {
        ("", tp.band_label("gp")): {"high": {"exptime": 5.0, "read_mode": "high", "defocus_mm": None}},
        ("", tp.band_label("zs")): {"high": {"exptime": 5.0, "read_mode": "high", "defocus_mm": None}},
    }
    assert out[("sinistro", "251009", "TOI-1")] == {
        ("", tp.band_label("zs")): {"full_frame": {"exptime": 35.0, "read_mode": "full_frame", "defocus_mm": 2.0}}
    }
    assert ("sinistro", "251010", "TOI-1") not in out


@pytest.mark.parametrize("status", ["full", "partial"])
def test_precision_rows_choose_visible_runs_and_each_telescopes_settings(tmp_path, monkeypatch, status):
    from muscat_db import photometry, web
    from muscat_db.database import SCHEMA

    db = tmp_path / "obs.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(SCHEMA)
        for unit, exposure, mode, focus in [("06", 15, "full_frame", 2), ("08", 5, "central_2k_2x2", 0)]:
            prefix = "elp1m0" + unit
            conn.execute("INSERT INTO summaries (instrument, obsdate, object, ccd, filter, telescope, exptime, "
                         "read_mode, nframes) VALUES ('sinistro','251009','A',0,'ip',?,?,?,42)", (prefix, exposure, mode))
            conn.execute("INSERT INTO frames (instrument, obsdate, object, ccd, filter, filename, focus) "
                         "VALUES ('sinistro','251009','A',0,'ip',?,?)", (prefix + '-frame', focus))

        conn.execute("INSERT INTO summaries (instrument, obsdate, object, ccd, filter, telescope, exptime, "
                     "read_mode, nframes) VALUES ('sinistro','251009','A',0,'ip','elp1m008',35,'full_frame',150)")
        conn.execute("UPDATE frames SET read_mode=CASE WHEN filename LIKE 'elp1m008%' "
                     "THEN 'central_2k_2x2' ELSE 'full_frame' END")
        for i in range(3):
            conn.execute("INSERT INTO frames (instrument, obsdate, object, ccd, filter, filename, focus, read_mode) "
                         "VALUES ('sinistro','251009','A',0,'ip',?,5,'full_frame')", (f'elp1m008-other-{i}',))

    runs = [_run("hidden", "1m0-06"), _run("six", "1m0-06"), _run("eight", "1m0-08")]
    outputs = {r.run_id: {"bands": {"ip": {"csv": {"file": "lc.csv"}}}} for r in runs}
    outputs["eight"].update(site="elp", mode="central_2k_2x2")
    if status == "full":
        legacy = _run("")
        runs.append(legacy)
        outputs[None] = dict(outputs["eight"], telescope="1m0-08")
    (tmp_path / "lc.csv").write_text("BJD_TDB,Flux\n2461000,1\n2461000.001,1\n")
    monkeypatch.setattr(photometry, "list_photometry_runs", lambda *args: (runs, outputs))
    monkeypatch.setattr(photometry, "run_output_dir", lambda *args: tmp_path)
    dataset = {"instrument": "sinistro", "date": "251009", "object": "A", "phot": status}
    monkeypatch.setattr(web, "_get_datasets_for_normalized_target", lambda *args: ([dataset], None))
    monkeypatch.setattr(web, "_db_path", lambda: str(db))
    monkeypatch.setattr(web, "_viewer_denied", lambda: frozenset({"SECRET"}))
    monkeypatch.setattr(web, "_product_visibility", lambda denied: SimpleNamespace(hidden=lambda *args: args[-1] == "hidden"))
    runs.insert(0, _run("rerun", "1m0-06"))
    outputs["rerun"] = {"bands": {"ip": {"ref": {"file": "reference.png"}}}}
    rows = json.loads(web.api_target_precision("A").body)["rows"]
    assert [r["run_id"] for r in rows] == ["six", "eight"]
    assert [(r["run_id"], r["exptime_s"], r["read_mode"], r["defocus_mm"]) for r in rows] == [
        ("six", 15, "full_frame", 2), ("eight", 5, "central_2k_2x2", 0)
    ]
    (tmp_path / "unfinished.csv").write_text("BJD_TDB,Flux\n2461000,nan\n2461000.001,nan\n")
    outputs["rerun"]["bands"]["ip"]["csv"] = {"file": "unfinished.csv"}
    rows = json.loads(web.api_target_precision("A").body)["rows"]
    assert [r["run_id"] for r in rows] == ["six", "eight"]
    outputs["rerun"]["bands"]["ip"]["csv"] = {"file": "lc.csv"}
    rows = json.loads(web.api_target_precision("A").body)["rows"]
    assert [r["run_id"] for r in rows] == ["rerun", "eight"]
