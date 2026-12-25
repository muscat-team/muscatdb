import json

import pytest
from fastapi.testclient import TestClient

from muscat_db import photometry as phot
from muscat_db import web


@pytest.fixture
def dataset(mock_db, monkeypatch, tmp_path):
    monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))
    target = "V1298Tau"
    inst = "muscat3"
    date = "261116"
    run = "default"
    rdir = phot.run_output_dir(inst, date, target, run)
    rdir.mkdir(parents=True)
    row = dict(object=target, instrument=inst, date=date, filters=["gp"], filter_chips=[],
               airmass_min=None, airmass_max=None, n_frames=214, phot="full", fit="none")
    monkeypatch.setattr(web, "_get_datasets_for_normalized_target", lambda *args: ([row], ""))
    return rdir, dict(inst=inst, date=date, target=target, run=run)


@pytest.mark.parametrize("usable", [4, 3, 0])
def test_finalized_coverage_on_both_pages(dataset, usable, monkeypatch):
    rdir, params = dataset
    bands = dict.fromkeys(["gp", "rp", "ip", "zs"])
    for i, band in enumerate(bands):
        bands[band] = dict(outcome="usable" if i < usable else "failed",
                           failure_reason=None if i < usable else "no matching frames",
                           target_index=0 if i < usable else None,
                           identification_method="explicit_index" if i < usable else None,
                           comparison_stars=[2, 3] if i < usable else None,
                           aperture_radius_px=3.25 if i < usable else None)
    (rdir / "band_outcomes.json").write_text(json.dumps(
        dict(version=1, target=params["target"], test_run=False, bands=bands)))
    client = TestClient(web.app)
    label = f"{usable}/4 usable bands"
    with monkeypatch.context() as m:
        m.setattr(web, "_run_has_active_job", lambda *args: True)
        assert label not in client.get("/photometry", params=params).text
        assert label not in client.get("/target", params={"name": params["target"]}).text
    status = client.get("/api/photometry/status", params=params)
    assert status.json()["band_outcomes"] == bands
    target = client.get("/target", params={"name": params["target"]})
    assert label in target.text
    assert "run=default" in target.text
    result = client.get("/photometry", params=params)
    assert label in result.text
    if usable:
        assert "explicit index" in result.text and "2, 3" in result.text
        assert "3.25" in result.text
    if usable < 4:
        assert "no matching frames" in result.text


def test_historical_v1298tau_warning(dataset):
    rdir, params = dataset
    (rdir / "V1298Tau_muscat3_gp_261116.csv").write_text("BJD_TDB,Flux,Err\n")
    log = phot._run_log_path(rdir, params["inst"], params["date"], params["target"], params["run"])
    log.write_text(
        "INFO: [gp] 214 frames; building reference\n"
        "WARNING: Falling back to source 0 (brightest detected star). Use --tID to override.\n"
        "WARNING: defaulting to source 0 (brightest); verify with --tID\n"
        "INFO: [rp] 246 frames; building reference\nINFO: reference rp.fits: target idx 0\n")
    client = TestClient(web.app)
    for response in (client.get("/photometry", params=params),
                     client.get("/target", params={"name": params["target"]})):
        assert "Brightest-star fallback (gp)" in response.text
        assert "Brightest-star fallback (rp)" not in response.text


def test_legacy_zero_coverage_stays_with_its_target(dataset):
    _, params = dataset
    inst, date, target = params["inst"], params["date"], params["target"]
    rdir = phot.run_output_dir(inst, date, target)
    (rdir / "band_outcomes.json").write_text(json.dumps(
        dict(version=1, target=target, bands={"gp": {"outcome": "failed"}})))
    runs, _ = phot.list_photometry_runs(inst, date, target)
    assert [r.run_id for r in runs] == [""]
    runs, _ = phot.list_photometry_runs(inst, date, "Other")
    assert runs == []
