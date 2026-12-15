from __future__ import annotations

import os
import json
import re
import sqlite3
import zipfile
import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response
from unittest.mock import patch

from muscat_db.database import save_job, get_persisted_jobs
from muscat_db.web import app, _annotate_lco_archive_results, _script_json


# --------------------------------------------------------------------------
# XSS: JSON embedded in inline <script> (toi.html / nexsci.html use | safe)
# --------------------------------------------------------------------------
def test_script_json_neutralizes_script_breakout():
    evil = {"comment": "</script><img src=x onerror=alert(1)>", "amp": "a & b"}
    out = _script_json(evil)
    # No character that could close the <script> element or start a tag/comment.
    assert "<" not in out and ">" not in out and "&" not in out
    assert "</script>" not in out
    assert "\\u003c" in out and "\\u003e" in out and "\\u0026" in out


def test_script_json_escapes_js_line_separators():
    # U+2028/U+2029 are valid in JSON strings but are line terminators in JS
    # source, which would break the `const X = {...}` literal. Build them with
    # chr() so this test file stays pure ASCII.
    ls, ps = chr(0x2028), chr(0x2029)
    out = _script_json({"u": f"a{ls}b{ps}c"})
    assert ls not in out and ps not in out
    assert "\\u2028" in out and "\\u2029" in out


def test_script_json_round_trips_to_original_values():
    ls, ps = chr(0x2028), chr(0x2029)
    original = {"name": "TOI-1234 </script>", "amp": "x & y", "sep": f"a{ls}b{ps}c"}
    out = _script_json(original)
    # A JS engine parses \\uXXXX escapes back to the identical characters, so the
    # data the page sees is unchanged - only the transport is made safe.
    decoded = (
        out.replace("\\u003c", "<").replace("\\u003e", ">")
        .replace("\\u0026", "&").replace("\\u2028", ls).replace("\\u2029", ps)
    )
    assert json.loads(decoded) == original


def test_jobs_status_response_counts_and_started_at(mock_db, monkeypatch):
    # Save a running job, a cancelling job, and a done job on different targets to avoid key collisions
    save_job(
        type_="photometry",
        inst="muscat3",
        date="260101",
        target="WASP-12b",
        state="running",
        returncode=None,
        elapsed=10,
        started_at=1700000000.0,
        run_name="Run1",
        user_name="test_user1"
    )
    save_job(
        type_="transit_fit",
        inst="muscat3",
        date="260101",
        target="HAT-P-1b",
        state="cancelling",
        returncode=None,
        elapsed=20,
        started_at=1700000100.0,
        run_name="Run2"
        # user_name omitted: stays "" (no nginx user), never the OS account
    )
    save_job(
        type_="photometry",
        inst="muscat3",
        date="260101",
        target="TrES-3b",
        state="done",
        returncode=0,
        elapsed=100,
        started_at=1700000200.0,
        run_name="Run3",
        user_name="test_user3"
    )

    client = TestClient(app)
    response = client.get("/api/jobs/status")
    assert response.status_code == 200
    data = response.json()
    
    # 1. Check counts
    assert data["counts"]["running"] == 2
    assert data["counts"]["done"] == 1
    assert data["counts"]["pending"] == 0
    assert data["counts"]["error"] == 0
    assert data["counts"]["cancelled"] == 0
    
    # 2. Check running list includes raw started_at and user_name
    running_jobs = data["running"]
    assert len(running_jobs) == 2
    
    user1_found = False
    empty_user_found = False
    for job in running_jobs:
        assert "started_at" in job
        assert "user_name" in job
        if job["user_name"] == "test_user1":
            user1_found = True
        elif job["user_name"] == "":
            empty_user_found = True

    assert user1_found
    # A job saved without a user_name keeps an empty attribution (rendered as
    # "—"), never the OS account that runs the server process.
    assert empty_user_found


def test_state_update_preserves_nginx_user(mock_db):
    """A job created by an nginx-authenticated user must keep that attribution
    when later state transitions (sync_jobs/watchdog/cancel) re-save the row
    without a user_name. Regression: the OS account used to overwrite it."""
    common = dict(
        type_="photometry",
        inst="muscat3",
        date="260101",
        target="WASP-33b",
        run_name="Run1",
    )
    # 1. Creation carries the nginx user.
    save_job(
        **common,
        state="running",
        returncode=None,
        elapsed=0,
        started_at=1700000000.0,
        user_name="alice",
    )
    # 2. Terminal transition omits user_name, as sync_jobs does.
    save_job(
        **common,
        state="done",
        returncode=0,
        elapsed=42,
        started_at=1700000000.0,
    )

    rows = [j for j in get_persisted_jobs() if j["target"] == "WASP-33b"]
    assert len(rows) == 1
    assert rows[0]["state"] == "done"
    assert rows[0]["user_name"] == "alice"


def test_ttv_output_file_rejects_paths_outside_run(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path / "ttv"))
    secret = tmp_path / "secret.txt"
    secret.write_text("server secret")
    run_dir = tmp_path / "ttv" / "TOI123" / "_runs" / "default"
    run_dir.mkdir(parents=True)

    response = TestClient(app).get(
        "/api/ttv-fit/output-file",
        params={"target": "TOI123", "file": str(secret)},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid filename"


def test_ttv_output_file_opens_inline_not_download(tmp_path, monkeypatch):
    """TTV output files should render in a new tab, never prompt a download."""
    import gzip

    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path / "ttv"))
    # An empty database: nothing restricted, so no product record is needed. The
    # default path is the repo's real muscat.db, which restricts a proposal.
    monkeypatch.setenv("MUSCAT_DB_PATH", str(tmp_path / "empty.db"))
    run_dir = tmp_path / "ttv" / "TOI123" / "_runs" / "default"
    run_dir.mkdir(parents=True)
    (run_dir / "data.csv").write_text("bjd,flux\n1.0,0.99\n")
    (run_dir / "config.ini").write_text("[params]\nfoo=bar\n")
    (run_dir / "harmonic.log").write_text("INFO starting\n")
    (run_dir / "args.txt").write_text("--walkers 100\n")
    (run_dir / "fit_config.json").write_text('{"a": 1}\n')
    (run_dir / "meta.yaml").write_text("key: value\n")
    with gzip.open(run_dir / "samples.csv.gz", "wt") as fh:
        fh.write("p0,p1\n0.1,0.2\n")

    client = TestClient(app)
    renderable = {"text/plain", "application/json"}
    for name in [
        "data.csv", "config.ini", "harmonic.log",
        "args.txt", "fit_config.json", "meta.yaml", "samples.csv.gz",
    ]:
        resp = client.get(
            "/api/ttv-fit/output-file", params={"target": "TOI123", "file": name}
        )
        assert resp.status_code == 200, name
        assert "attachment" not in (resp.headers.get("content-disposition") or ""), name
        base_type = resp.headers["content-type"].split(";")[0].strip()
        assert base_type in renderable, f"{name}: {base_type}"

    # samples.csv.gz is served gzip-encoded so the browser transparently
    # decompresses and renders the underlying CSV inline.
    resp = client.get(
        "/api/ttv-fit/output-file", params={"target": "TOI123", "file": "samples.csv.gz"}
    )
    assert resp.headers.get("content-encoding") == "gzip"
    assert resp.text == "p0,p1\n0.1,0.2\n"


def test_jobs_status_elapsed_uses_latest_rerun_started_at(mock_db, monkeypatch):
    save_job(
        type_="photometry",
        inst="muscat3",
        date="260101",
        target="WASP-12b",
        state="done",
        returncode=0,
        elapsed=100,
        started_at=1000.0,
    )
    save_job(
        type_="photometry",
        inst="muscat3",
        date="260101",
        target="WASP-12b",
        state="running",
        returncode=None,
        elapsed=0,
        started_at=2000.0,
    )
    monkeypatch.setattr("muscat_db.web.time.time", lambda: 2030.0)

    response = TestClient(app).get("/api/jobs/status")

    assert response.status_code == 200
    data = response.json()
    assert len(data["running"]) == 1
    assert data["running"][0]["elapsed"] == 30


def test_jobs_page_always_shows_lco_archive_download_section(mock_db):
    r = TestClient(app).get("/jobs")

    assert r.status_code == 200
    assert "LCO Archive Downloads" in r.text
    assert 'id="lco-archive-jobs-section"' in r.text
    assert 'data-always-visible="1"' in r.text
    assert "No LCO archive downloads are currently tracked" in r.text


def test_jobs_page_includes_lco_archive_download(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_download_jobs",
        lambda: [{
            "job_id": "abc123",
            "state": "running",
            "frames_total": 2628,
            "frames_done": 1119,
            "results": [],
            "instruments": ["muscat3"],
            "obsdates": ["260102"],
            "objects": ["WASP-12"],
            "dest_dirs": ["/data/MuSCAT3/260102"],
            "started_at": 1700000000.0,
            "finished_at": None,
            "error": None,
        }],
    )
    r = TestClient(app).get("/jobs")
    assert r.status_code == 200
    assert "LCO Archive Downloads" in r.text
    assert 'data-type="lco_archive_download"' in r.text
    assert "1119/2628 frames" in r.text
    assert "/data/MuSCAT3/260102" in r.text
    assert "WASP-12" in r.text


def test_jobs_page_lco_archive_done_row_links_to_photometry(mock_db, monkeypatch):
    with sqlite3.connect(mock_db) as conn:
        conn.execute(
            "INSERT INTO summaries (instrument, obsdate, ccd, object, nframes) VALUES (?, ?, ?, ?, ?)",
            ("muscat3", "260102", 0, "WASP-12", 2),
        )
    monkeypatch.setattr(
        "muscat_db.lco.archive_download_jobs",
        lambda: [{
            "job_id": "abc123",
            "state": "done",
            "frames_total": 2,
            "frames_done": 2,
            "phase": "done",
            "funpack_total": 2,
            "funpack_done": 2,
            "results": [],
            "funpack_results": [{"status": "unpacked"}, {"status": "exists"}],
            "instruments": ["muscat3"],
            "obsdates": ["260102"],
            "objects": ["WASP-12"],
            "dest_dirs": ["/data/MuSCAT3/260102"],
            "started_at": 1700000000.0,
            "finished_at": 1700000010.0,
            "error": None,
            "photometry_url": "/photometry?inst=muscat3&date=260102&target=WASP-12",
        }],
    )
    r = TestClient(app).get("/jobs")
    assert r.status_code == 200
    assert "lco-actions-head" in r.text
    assert "lco-actions-cell" in r.text
    assert 'data-lco-followup-ready="1"' in r.text
    assert "runLcoArchiveCommand" not in r.text
    assert "Scan</button>" not in r.text
    assert "Ingest</button>" not in r.text
    assert "🔭" in r.text
    assert 'href="/photometry?inst=muscat3&amp;date=260102&amp;target=WASP-12"' in r.text
    assert 'class="mono obsdate-cell"' in r.text
    assert 'href="/muscat3/260102"' in r.text


def test_jobs_page_persists_lco_archive_done_row_across_refresh(mock_db, monkeypatch):
    completed_job = {
        "job_id": "abc123",
        "state": "done",
        "frames_total": 2,
        "frames_done": 2,
        "phase": "done",
        "funpack_total": 2,
        "funpack_done": 2,
        "results": [],
        "funpack_results": [{"status": "unpacked"}, {"status": "exists"}],
        "instruments": ["muscat3"],
        "obsdates": ["260102"],
        "objects": ["WASP-12"],
        "dest_dirs": ["/data/MuSCAT3/260102"],
        "started_at": 1700000000.0,
        "finished_at": 1700000010.0,
        "error": None,
        "photometry_url": "/photometry?inst=muscat3&date=260102&target=WASP-12",
    }
    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [completed_job])
    first = TestClient(app).get("/jobs")
    assert first.status_code == 200
    assert "🔭" in first.text

    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [])
    refreshed = TestClient(app).get("/jobs")

    assert refreshed.status_code == 200
    assert "🔭" in refreshed.text
    assert "/photometry?inst=muscat3" in refreshed.text
    assert 'data-key="lco_archive_download:abc123"' in refreshed.text


def test_jobs_orphaned_running_lco_archive_row_resolves_to_error(mock_db, monkeypatch):
    """A running row whose in-memory job is gone (server restart/--reload killed
    the worker thread) must not stay 'running' forever."""
    running_job = {
        "job_id": "orph1", "state": "running", "frames_total": 4, "frames_done": 2,
        "phase": "downloading", "results": [], "funpack_results": [],
        "instruments": ["sinistro"], "obsdates": ["230902"], "objects": ["WASP-12"],
        "dest_dirs": [], "started_at": 1700000000.0, "finished_at": None, "error": None,
    }
    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [running_job])
    first = TestClient(app).get("/api/jobs/status").json()
    assert [r["key"] for r in first["running"]] == ["lco_archive_download:orph1"]

    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [])
    after = TestClient(app).get("/api/jobs/status").json()
    assert after["running"] == []
    assert "lco_archive_download:orph1" in after["finished"]


def test_jobs_status_includes_lco_archive_download(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_download_jobs",
        lambda: [{
            "job_id": "abc123",
            "state": "running",
            "frames_total": 2628,
            "frames_done": 1119,
            "results": [],
            "instruments": ["muscat3"],
            "obsdates": ["260102"],
            "objects": ["WASP-12"],
            "dest_dirs": ["/data/MuSCAT3/260102"],
            "started_at": 1700000000.0,
            "finished_at": None,
            "error": None,
        }],
    )
    data = TestClient(app).get("/api/jobs/status").json()
    assert data["counts"]["running"] == 1
    assert data["running"][0]["key"] == "lco_archive_download:abc123"
    assert data["running"][0]["type"] == "lco_archive_download"
    assert data["running"][0]["inst"] == "muscat3"
    assert data["running"][0]["date"] == "260102"
    assert data["running"][0]["target"] == "WASP-12"
    assert data["running"][0]["run_name"] == "1119/2628 frames"
    assert data["running"][0]["details"] == "/data/MuSCAT3/260102"
    active = TestClient(app).get("/api/jobs/status?active_only=1").json()["active"]
    assert active == [{"key": "lco_archive_download:abc123", "state": "running"}]


def test_jobs_status_returns_terminal_lco_archive_even_if_baseline_missed(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_download_jobs",
        lambda: [{
            "job_id": "abc123",
            "state": "done",
            "frames_total": 2,
            "frames_done": 2,
            "phase": "done",
            "funpack_total": 2,
            "funpack_done": 2,
            "results": [],
            "funpack_results": [{"status": "unpacked"}, {"status": "exists"}],
            "instruments": ["muscat3"],
            "obsdates": ["260102"],
            "objects": ["WASP-12"],
            "dest_dirs": ["/data/MuSCAT3/260102"],
            "started_at": 1700000000.0,
            "finished_at": 1700000010.0,
            "error": None,
            "photometry_url": "/photometry?inst=muscat3&date=260102&target=WASP-12",
        }],
    )

    data = TestClient(app).get("/api/jobs/status").json()

    finished = data["finished"]["lco_archive_download:abc123"]
    assert finished["key"] == "lco_archive_download:abc123"
    assert finished["type"] == "lco_archive_download"
    assert finished["inst"] == "muscat3"
    assert finished["date"] == "260102"
    assert finished["target"] == "WASP-12"
    assert finished["state"] == "done"
    assert finished["run_name"] == "2/2 frames"
    assert finished["details"] == "/data/MuSCAT3/260102"
    assert finished["action_inst"] == "muscat3"
    assert finished["action_date"] == "260102"
    assert finished["can_run_dataset_action"] is True
    assert finished["photometry_url"].startswith("/photometry?inst=muscat3")


def test_jobs_lco_archive_scan_endpoint(mock_db, monkeypatch):
    called = {}

    def fake_scan(inst, obsdate):
        called["args"] = (inst, obsdate)
        return {"total": 2, "per_ccd": {0: 2}}

    monkeypatch.setattr("muscat_db.scanner.scan_date", fake_scan)
    r = TestClient(app).post("/api/jobs/lco-archive/scan", json={"inst": "muscat3", "date": "260102"})
    assert r.status_code == 200
    assert r.json()["command"] == "muscat-db scan muscat3 260102"
    assert called["args"] == ("muscat3", "260102")


def test_jobs_lco_archive_ingest_date_endpoint(mock_db, monkeypatch):
    called = {}

    def fake_ingest(db, inst, obsdate):
        called["args"] = (db, inst, obsdate)
        return 2

    monkeypatch.setattr("muscat_db.database.ingest_date", fake_ingest)
    r = TestClient(app).post("/api/jobs/lco-archive/ingest-date", json={"inst": "muscat3", "date": "260102"})
    assert r.status_code == 200
    assert r.json()["command"] == "muscat-db ingest-date muscat3 260102"
    assert r.json()["count"] == 2
    assert r.json()["obslog_url"] == "/muscat3/260102"
    assert called["args"][1:] == ("muscat3", "260102")


def test_target_without_name_redirects_to_targets_table(mock_db):
    response = TestClient(app).get("/target", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/targets"


def test_legacy_logs_route_redirects_to_obs(mock_db):
    response = TestClient(app).get("/logs", follow_redirects=False)

    assert response.status_code == 301
    assert response.headers["location"] == "/obs"
    follow = TestClient(app).get("/logs")
    assert follow.status_code == 200
    assert "Live LC Monitor" in follow.text or "Instruments" in follow.text


def test_index_exposes_normalized_target_direct_link(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.web._get_targets",
        lambda _db: [{
            "object": "V1298Tau_b",
            "is_identified": True,
            "norm_name": "V1298TAU",
            "ra": "04:05:23.4940",
            "declination": "+20:11:36.595",
            "filters": ["gp", "rp"],
            "filter_chips": [
                {"label": "gp", "color": "g", "narrow": False},
                {"label": "rp", "color": "r", "narrow": False},
            ],
            "n_frames": 42,
            "n_dates": 1,
            "airmass_min": 1.1,
            "airmass_max": 1.4,
            "instruments": ["muscat4"],
            "dates": ["260101"],
            "date_to_inst": {"260101": "muscat4"},
            "note": "young star",
        }],
    )

    response = TestClient(app).get("/targets")

    assert response.status_code == 200
    html = response.text
    assert "Normalized Target" in html
    assert 'data-norm-name="V1298TAU"' in html
    assert 'href="/target?name=V1298TAU"' in html
    assert "V1298Tau_b V1298TAU" in html


def test_target_detail_has_no_standalone_target_nav_item(mock_db, monkeypatch):
    """An individual target page lives under the Targets nav item rather than
    getting its own -- no separate "Target" link or per-target remember-me
    plumbing, just the shared photometry/transit-fit/ephemeris ones."""
    monkeypatch.setattr(
        "muscat_db.web._get_datasets_for_normalized_target",
        lambda _db, norm_name, _denied=frozenset(): ([], "2026-07-01"),
    )

    response = TestClient(app).get("/target?name=V1298Tau_b")

    assert response.status_code == 200
    html = response.text
    assert 'id="target-nav-link"' not in html
    assert "rememberTarget" not in html
    assert 'href="/targets" data-nav-section="targets"' in html
    assert 'id="photometry-nav-link" href="/photometry"' in html
    assert 'id="transit-fit-nav-link" href="/transit-fit"' in html
    assert 'id="ephemeris-nav-link" href="/ephemeris"' in html


def test_target_detail_has_lco_schedule_and_archive_buttons(mock_db, monkeypatch):
    from muscat_db import web
    web._index_cache.clear()
    monkeypatch.setattr(
        "muscat_db.web._get_datasets_for_normalized_target",
        lambda _db, norm_name, _denied=frozenset(): ([], "2026-07-01"),
    )
    monkeypatch.setattr(web, "_target_tic_id", lambda target_name, datasets=None: "12345")

    response = TestClient(app).get("/target?name=V1298Tau_b")

    assert response.status_code == 200
    html = response.text
    assert "Schedule LCO" in html
    assert "Search LCO archive" in html
    assert 'href="/lco/schedule?target=V1298TAU"' in html
    assert 'href="/lco/archive?target=V1298TAU"' in html
    assert (
        '<a href="https://exoplanetarchive.ipac.caltech.edu/overview/V1298TAU" '
        'target="_blank" rel="noopener">NASA Archive</a>'
    ) in html
    assert (
        '<a href="https://exofop.ipac.caltech.edu/tess/target.php?id=12345" '
        'target="_blank" rel="noopener">ExoFOP-TESS</a>'
    ) in html
    assert (
        '<a href="https://tess.cuikaiming.com/12345" '
        'target="_blank" rel="noopener">TESS Viewer</a>'
    ) in html
    assert 'then save your token in <a href="/settings">Settings</a>.' in html
    assert "then set the token as" not in html


def test_target_detail_harps_panel_is_lazy_loaded(mock_db, monkeypatch):
    from muscat_db import web
    web._index_cache.clear()
    monkeypatch.setattr(web, "_HARPS_MATCH_ARCSEC", 5.0)
    monkeypatch.setattr(
        web,
        "_get_datasets_for_normalized_target",
        lambda _db, norm_name, _denied=frozenset(): ([
            {
                "object": "HD 209458",
                "date": "260101",
                "instrument": "muscat3",
                "filters": ["gp"],
                "filter_chips": [{"label": "gp", "color": "g", "narrow": False}],
                "airmass_min": 1.1,
                "airmass_max": 1.3,
                "n_frames": 10,
                "ra": "22:03:10.772",
                "dec": "+18:53:03.55",
                "phot": "none",
                "fit": "none",
                "note": "",
            }
        ], "2026-07-01"),
    )

    def fail_if_called(target_name=None, datasets=None):
        raise AssertionError("HARPS rows should not be loaded during target page render")

    monkeypatch.setattr(web, "_harps_data_for_target", fail_if_called)

    r = TestClient(app).get("/target?name=HD209458")
    assert r.status_code == 200
    assert "HARPS RVBank Data" in r.text
    assert "/api/targets/harps-rv?name=" in r.text
    assert "Open this section to load coordinate-matched HARPS RVBank rows." in r.text
    assert "Match tolerance: 5 arcsec." in r.text
    assert "2451000.123456" not in r.text


def test_target_harps_rv_api_returns_table_payload(mock_db, monkeypatch):
    from muscat_db import web
    monkeypatch.setattr(web, "_HARPS_MATCH_ARCSEC", 5.0)
    monkeypatch.setattr(
        web,
        "_get_datasets_for_normalized_target",
        lambda _db, norm_name, _denied=frozenset(): ([
            {
                "object": "HD 209458",
                "date": "260101",
                "instrument": "muscat3",
                "filters": ["gp"],
                "filter_chips": [{"label": "gp", "color": "g", "narrow": False}],
                "airmass_min": 1.1,
                "airmass_max": 1.3,
                "n_frames": 10,
                "ra": "22:03:10.772",
                "dec": "+18:53:03.55",
                "phot": "none",
                "fit": "none",
                "note": "",
            }
        ], "2026-07-01"),
    )
    monkeypatch.setattr(
        web,
        "_harps_data_for_target",
        lambda target_name=None, datasets=None: {
            "columns": ["target", "BJD", "RV_mlc_nzp"],
            "rows": [{"target": "HD209458", "BJD": "2451000.123456", "RV_mlc_nzp": "-2.5"}],
            "total_rows": 1,
            "display_rows": 1,
            "truncated": False,
            "matched_targets": [{"target": "HD209458", "ra": 330.794883, "dec": 18.884319}],
            "source_kind": "local",
            "source": "data/HARPS_RVBank_ver02.csv.zip",
            "error": "",
        },
    )

    r = TestClient(app).get("/api/targets/harps-rv?name=HD209458")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["target"] == "HD209458"
    assert data["match_arcsec"] == 5.0
    assert data["has_data"] is True
    assert data["harps_rv"]["total_rows"] == 1
    assert data["harps_rv"]["rows"][0]["BJD"] == "2451000.123456"
    assert data["harps_rv"]["source"] == "data/HARPS_RVBank_ver02.csv.zip"


_LAMOST_VOTABLE_ONE_ROW = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v1.3" version="1.3">'
    '<RESOURCE type="results"><TABLE>'
    '<FIELD name="obsid" datatype="long"/>'
    '<FIELD name="ra" datatype="double"/>'
    '<DATA><TABLEDATA>'
    '<TR><TD>123</TD><TD>197.1</TD></TR>'
    '</TABLEDATA></DATA>'
    '</TABLE></RESOURCE></VOTABLE>'
)


class _FakeAsyncClient:
    """Async client double whose ``get`` replays a scripted list of behaviours
    (an ``httpx.Response`` to return, or an ``Exception`` to raise) per call."""

    def __init__(self, behaviours):
        self._behaviours = list(behaviours)
        self.calls = 0
        self.kwargs = []

    async def get(self, url, **kwargs):
        b = self._behaviours[min(self.calls, len(self._behaviours) - 1)]
        self.calls += 1
        self.kwargs.append(kwargs)
        if isinstance(b, Exception):
            raise b
        return b


def test_lamost_archive_retries_once_on_timeout(monkeypatch):
    import httpx
    from muscat_db import catalog, http_client

    monkeypatch.setattr(catalog, "_resolve_archive_coords", lambda name: (197.1, 55.0, "toi"))
    resp = httpx.Response(200, text=_LAMOST_VOTABLE_ONE_ROW, request=httpx.Request("GET", "https://lamost.invalid"))
    fake = _FakeAsyncClient([httpx.ReadTimeout(""), resp])  # timeout, then success
    monkeypatch.setattr(http_client, "get_async_client", lambda: fake)

    r = TestClient(app).get("/api/targets/lamost-archive?name=TOI3891")

    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["total"] == 1
    assert fake.calls == 2  # first attempt timed out, retry succeeded


def test_lamost_archive_timeout_returns_clear_error(monkeypatch):
    import httpx
    from muscat_db import catalog, http_client

    monkeypatch.setattr(catalog, "_resolve_archive_coords", lambda name: (197.1, 55.0, "toi"))
    fake = _FakeAsyncClient([httpx.ReadTimeout(""), httpx.ReadTimeout("")])  # both attempts time out
    monkeypatch.setattr(http_client, "get_async_client", lambda: fake)

    r = TestClient(app).get("/api/targets/lamost-archive?name=TOI3891")

    assert r.status_code == 504
    body = r.json()
    assert body["ok"] is False
    # Error must be non-empty and describe the timeout (the old code leaked "").
    assert "timed out" in body["error"].lower()
    assert fake.calls == 2


def _eso_tap_json(target_names):
    """Minimal ESO TAP JSON envelope with one 'target_name' column."""
    return {"metadata": [{"name": "target_name"}], "data": [[n] for n in target_names]}


def test_eso_archive_name_hit_skips_cone(monkeypatch):
    import httpx
    from muscat_db import http_client, web

    resp = httpx.Response(200, json=_eso_tap_json(["WASP-12"]), request=httpx.Request("GET", "https://eso.invalid"))
    fake = _FakeAsyncClient([resp])
    monkeypatch.setattr(http_client, "get_async_client", lambda: fake)

    # The cone-search is lazy: it must not resolve coords or query when the name hits.
    cone = {"resolved": False}

    def _resolve(name):
        cone["resolved"] = True
        return (197.1, 55.0, "toi")

    monkeypatch.setattr(web, "_resolve_archive_coords", _resolve)

    r = TestClient(app).get("/api/targets/eso-archive?name=WASP-12")

    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["query_method"] == "name"
    assert body["total"] == 1
    assert cone["resolved"] is False  # cone path never entered
    assert fake.calls == 1  # only the name query


def test_eso_archive_cone_retries_on_timeout(monkeypatch):
    import httpx
    from muscat_db import http_client, web

    name_empty = httpx.Response(200, json=_eso_tap_json([]), request=httpx.Request("GET", "https://eso.invalid"))
    cone_ok = httpx.Response(
        200, json=_eso_tap_json_coords([("NearbyStar", 197.1, 55.0)]), request=httpx.Request("GET", "https://eso.invalid")
    )
    # name(empty) -> cone(timeout) -> cone(success)
    fake = _FakeAsyncClient([name_empty, httpx.ReadTimeout(""), cone_ok])
    monkeypatch.setattr(http_client, "get_async_client", lambda: fake)
    monkeypatch.setattr(web, "_resolve_archive_coords", lambda name: (197.1, 55.0, "toi"))

    r = TestClient(app).get("/api/targets/eso-archive?name=NONAME999")

    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["total"] == 1
    assert "cone" in body["query_method"]
    assert fake.calls == 3  # name + timed-out cone + retried cone


def _eso_tap_json_coords(rows):
    """ESO TAP JSON envelope with target_name, s_ra, s_dec columns."""
    return {
        "metadata": [{"name": "target_name"}, {"name": "s_ra"}, {"name": "s_dec"}],
        "data": [list(r) for r in rows],
    }


def test_eso_archive_cone_uses_indexed_box_not_contains(monkeypatch):
    # ESO's ObsCore answers s_ra/s_dec range filters from an index in ~1 s, but
    # CONTAINS(POINT(s_ra, s_dec), CIRCLE(...)) took >120 s for TOI-5169, so the
    # endpoint outlived nginx's 60 s proxy timeout and the page showed an HTML 504.
    import httpx
    from muscat_db import http_client, web

    req = httpx.Request("GET", "https://eso.invalid")
    name_empty = httpx.Response(200, json=_eso_tap_json([]), request=req)
    # One row 2 arcsec away (inside 1 arcmin), one in the box corner (outside the circle).
    cone_rows = httpx.Response(
        200,
        json=_eso_tap_json_coords([
            ("Near", 154.868917, 6.582766 + 2 / 3600),
            ("Corner", 154.868917 + 0.0166, 6.582766 + 0.0166),
        ]),
        request=req,
    )
    fake = _FakeAsyncClient([name_empty, cone_rows])
    monkeypatch.setattr(http_client, "get_async_client", lambda: fake)
    monkeypatch.setattr(web, "_resolve_archive_coords", lambda name: (154.868917, 6.582766, "toi"))

    r = TestClient(app).get("/api/targets/eso-archive?name=TOI5169")

    assert r.status_code == 200
    body = r.json()
    cone_adql = fake.kwargs[1]["params"]["QUERY"]
    assert "CONTAINS" not in cone_adql
    assert "s_ra BETWEEN" in cone_adql and "s_dec BETWEEN" in cone_adql
    assert [row["target_name"] for row in body["rows"]] == ["Near"]
    assert body["total"] == 1


def test_eso_archive_total_timeout_fits_inside_nginx_proxy_timeout(monkeypatch):
    # Every ESO call timing out must still end before nginx's default 60 s
    # proxy_read_timeout, so the browser gets our JSON, never nginx's HTML 504.
    import httpx
    from muscat_db import http_client, web

    req = httpx.Request("GET", "https://eso.invalid")
    name_empty = httpx.Response(200, json=_eso_tap_json([]), request=req)
    token_no_id = httpx.Response(200, json={}, request=req)
    fake = _FakeAsyncClient([token_no_id, name_empty, httpx.ReadTimeout(""), httpx.ReadTimeout("")])
    monkeypatch.setattr(http_client, "get_async_client", lambda: fake)
    monkeypatch.setattr(web, "_resolve_archive_coords", lambda name: (154.868917, 6.582766, "toi"))
    monkeypatch.setenv("ESO_USERNAME", "u")
    monkeypatch.setenv("ESO_PASSWORD", "p")

    r = TestClient(app).get("/api/targets/eso-archive?name=TOI5169")

    assert r.headers["content-type"].startswith("application/json")
    # Per-operation caps remain useful, but the outer deadline is the ceiling.
    assert sum(kw["timeout"] for kw in fake.kwargs) < 60.0
    assert 0 < web._ESO_TOTAL_TIMEOUT_S < 60.0
    assert "timed out" in r.json().get("warning", "")


def test_eso_archive_applies_circle_before_result_limit(monkeypatch):
    import httpx
    from muscat_db import catalog, http_client, web

    # A service with 200 newer box-corner rows and one older in-circle row.
    # Execute its generated SELECT against SQLite, translating only TAP's TOP
    # syntax and geometry primitives, so filter/limit order is exercised.
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.create_function("POINT", 3, lambda frame, ra, dec: json.dumps([ra, dec]))
    db.create_function(
        "DISTANCE", 2,
        lambda a, b: web._angular_sep_arcsec(*json.loads(a), *json.loads(b)) / 3600,
    )
    db.execute("ATTACH DATABASE ':memory:' AS ivoa")
    db.execute("CREATE TABLE ivoa.ObsCore (target_name, instrument_name, obs_collection, "
               "dataproduct_type, t_min, t_max, s_fov, proposal_id, obs_release_date, "
               "obs_id, access_url, s_ra, s_dec)")
    for i in range(201):
        corner = i < 200
        db.execute(
            "INSERT INTO ivoa.ObsCore (target_name, t_min, s_ra, s_dec) VALUES (?, ?, ?, ?)",
            ("Corner" if corner else "Inside", 10 if corner else 1,
             100.015 if corner else 100., .015 if corner else 0.),
        )

    class QueryClient:
        async def get(self, url, **kwargs):
            adql = kwargs["params"]["QUERY"]
            if "s_ra BETWEEN" not in adql:
                result = _eso_tap_json_coords([])
            else:
                match = re.search(r"SELECT TOP (\d+)", adql)
                sql = re.sub(r"SELECT TOP \d+", "SELECT", adql)
                if match:
                    sql += " LIMIT " + match.group(1)
                cursor = db.execute(sql)
                result = {"metadata": [{"name": col[0]} for col in cursor.description],
                          "data": cursor.fetchall()}
            return httpx.Response(200, json=result, request=httpx.Request("GET", url))

    monkeypatch.setattr(catalog, "_resolve_all_aliases", lambda name: set())
    monkeypatch.setattr(web, "_resolve_archive_coords", lambda name: (100., 0., "toi"))
    monkeypatch.setattr(http_client, "get_async_client", QueryClient)
    try:
        body = TestClient(app).get("/api/targets/eso-archive?name=NONAME999").json()
    finally:
        db.close()
    assert [row["target_name"] for row in body["rows"]] == ["Inside"]


@pytest.mark.parametrize("slow_stage", ["token", "aliases", "name", "coords", "cone"])
def test_eso_archive_deadline_covers_resolution_and_http(monkeypatch, slow_stage):
    import asyncio
    import time
    import httpx
    from muscat_db import catalog, http_client, web

    def aliases(name):
        if slow_stage == "aliases":
            time.sleep(.15)
        return set()

    def coords(name):
        if slow_stage == "coords":
            time.sleep(.15)
        return (100., 0., "toi")

    cancelled = []
    class SlowClient:
        async def get(self, url, **kwargs):
            query = kwargs.get("params", {}).get("QUERY", "")
            stage = "token" if "oidc" in url else ("name" if "target_name LIKE" in query else "cone")
            if stage == slow_stage:
                try:
                    await asyncio.sleep(.15)
                except asyncio.CancelledError:
                    cancelled.append(stage)
                    raise
            payload = {} if stage == "token" else _eso_tap_json_coords([])
            return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(catalog, "_resolve_all_aliases", aliases)
    monkeypatch.setattr(web, "_resolve_archive_coords", coords)
    monkeypatch.setattr(http_client, "get_async_client", SlowClient)
    # raising=False lets this regression run before the deadline is added.
    monkeypatch.setattr(web, "_ESO_TOTAL_TIMEOUT_S", .03, raising=False)
    monkeypatch.setenv("ESO_USERNAME", "test-user")
    monkeypatch.setenv("ESO_PASSWORD", "test-password")

    async def call():
        started = time.monotonic()
        response = await web.api_target_eso_archive(name="NONAME999")
        return response, time.monotonic() - started

    response, elapsed = asyncio.run(call())
    assert response.status_code == 504
    assert "timed out" in json.loads(response.body)["error"].lower()
    assert elapsed < .12
    if slow_stage in {"token", "name", "cone"}:
        assert cancelled == [slow_stage]


@pytest.mark.parametrize(
    "ra, dec, expect",
    [
        (154.87, 6.58, ["s_ra BETWEEN"]),
        (0.005, 10.0, ["s_ra >= 359.", "s_ra <= 0.0"]),  # wraps below 0
        (359.995, 10.0, ["s_ra >= 359.", "s_ra <= 0.0"]),  # wraps above 360
    ],
)
def test_eso_cone_box_where_handles_ra_wrap(ra, dec, expect):
    from muscat_db.web import _eso_cone_box_where

    where = _eso_cone_box_where(ra, dec, 1.0 / 60.0)
    for frag in expect:
        assert frag in where
    assert "s_dec BETWEEN" in where


def test_eso_cone_box_where_drops_ra_limit_at_pole():
    from muscat_db.web import _eso_cone_box_where

    where = _eso_cone_box_where(12.0, 89.995, 1.0 / 60.0)
    assert "s_ra" not in where
    assert "s_dec BETWEEN 89.978" in where and "AND 90.0" in where


def test_ephemeris_targets_are_normalized_unique_names(mock_db):
    save_job(
        type_="transit_fit",
        inst="muscat4",
        date="260101",
        target="V1298Tau_b",
        state="done",
        returncode=0,
        elapsed=10,
        started_at=1000.0,
    )
    save_job(
        type_="transit_fit",
        inst="muscat4",
        date="260102",
        target="V1298Tauc",
        state="done",
        returncode=0,
        elapsed=12,
        started_at=1001.0,
    )
    save_job(
        type_="transit_fit",
        inst="sinistro",
        date="260103",
        target="HIP 67522",
        state="done",
        returncode=0,
        elapsed=14,
        started_at=1002.0,
    )

    response = TestClient(app).get("/api/ephemeris/targets")

    assert response.status_code == 200
    assert response.json()["targets"] == ["HIP67522", "V1298TAU"]


def test_ephemeris_target_info_lists_only_full_transit_fit_runs(
    mock_db, monkeypatch, tmp_path, mock_target_coord_resolution
):
    target = "ZZZ ephemeris run filter"
    for run_id, run_type in (("production", "full"), ("preview", "test")):
        save_job(
            type_="transit_fit",
            inst="muscat4",
            date="260101",
            target=target,
            state="done",
            returncode=0,
            elapsed=10,
            started_at=1000.0,
            run_type=run_type,
            run_id=run_id,
            run_name=run_id,
        )

    monkeypatch.setattr("muscat_db.web.fit.sync_jobs", lambda: None)
    monkeypatch.setattr("muscat_db.web.fit._discover_orphan_fits", lambda keys: [])
    monkeypatch.setattr("muscat_db.web.fit.get_fit_outputs", lambda *args: {"has_any": True})
    monkeypatch.setattr("muscat_db.web.fit.fit_output_dir", lambda *args: tmp_path)
    monkeypatch.setattr("muscat_db.web._get_run_fitted_params", lambda *args: {})

    response = TestClient(app).get(
        "/api/ephemeris/target-info", params={"target": target}
    )

    assert response.status_code == 200
    datasets = response.json()["datasets"]
    assert [dataset["run_id"] for dataset in datasets] == ["production"]
    assert "run_type" not in datasets[0]


def test_midtime_enriches_older_job_diagnostics(mock_db, monkeypatch, tmp_path, mock_target_coord_resolution):
    from muscat_db import transit_fit

    target = "ZZZ older health"
    save_job(type_="transit_fit", inst="muscat4", date="260101", target=target,
             state="done", returncode=0, elapsed=10, started_at=1000, run_type="full",
             run_id="fit1", params=json.dumps({"fit_health": {"metrics": {
                 "Detection SNR": 2, "Max R-hat": 1.01, "Divergences": None}}}))
    monkeypatch.setattr(transit_fit, "sync_jobs", lambda: None)
    monkeypatch.setattr(transit_fit, "_discover_orphan_fits", lambda keys: [])
    monkeypatch.setattr(transit_fit, "fit_output_dir", lambda *args: tmp_path)
    monkeypatch.setattr("muscat_db.web._get_run_fitted_params", lambda *args: {})
    _write_timer_run(tmp_path, "b 2460114 0.001",
                     summary=",ess_bulk,ess_tail\nt0[0],399,400\n")
    with (tmp_path / "timer-fit.log").open("a") as log:
        log.write("Sampling 4 chains for 1000 tune and 1000 draw iterations took 60 seconds.\n"
                  "Timer-fit completed successfully in 90 seconds\n")
    response = TestClient(app).get("/api/ephemeris/target-info", params={"target": target})
    assert response.status_code == 200
    dataset, = response.json()["datasets"]
    assert dataset["fit_warnings"] == ["Min bulk ESS 399 below 400"]
    assert dataset["unknown_diagnostics"] == []
    assert dataset["detection_snr"] == 2


def _write_timer_run(rdir, tc_line, ref_time=2460114, summary=None):
    """A minimal timer run directory: fit.yaml, timer-fit.log and out/tc.txt."""
    out = rdir / "out"
    out.mkdir(parents=True, exist_ok=True)
    (rdir / "fit.yaml").write_text("planets: b\n")
    (rdir / "timer-fit.log").write_text(
        "2026-08-04 13:45:02 - INFO - loading data: lc_gp.csv\n"
        f"2026-08-04 13:45:02 - INFO - ref. time: {ref_time}\n"
    )
    if tc_line is not None:
        (out / "tc.txt").write_text(tc_line + "\n")
    if summary is not None:
        (out / "summary.csv").write_text(summary)
    return rdir


@pytest.mark.parametrize(
    ("tc_line", "expected_tc"),
    [
        # Post-de8180f timer writes the light curve's own system (BJD_TDB).
        ("b 2460114.529475892 0.001763186", 2460114.529475892),
        # Pre-de8180f timer subtracted the Kepler zero point.
        ("b 5281.529475892 0.001763186", 2460114.529475892),
    ],
    ids=["native_bjd", "legacy_bkjd"],
)
def test_run_fitted_params_normalises_tc_txt_time_system(
    tmp_path, monkeypatch, tc_line, expected_tc
):
    """Both timer conventions for tc.txt must resolve to the same BJD.

    timer dropped its hardcoded -2454833 offset in de8180f, so runs written
    either side of the engine update coexist on disk and cannot be offset
    unconditionally.
    """
    from muscat_db import web

    rdir = _write_timer_run(tmp_path / "run", tc_line)
    monkeypatch.setattr(web.fit, "fit_output_dir", lambda *args: rdir)

    fitted = web._get_run_fitted_params("muscat2", "230618", "TOI01404.01", "default")

    assert fitted["b"]["tc"] == pytest.approx(expected_tc, abs=1e-6)
    assert fitted["b"]["unc"] == pytest.approx(0.001763186)


def test_run_fitted_params_tc_txt_falls_back_to_magnitude_without_ref_time(
    tmp_path, monkeypatch
):
    """Without timer-fit.log the reading is still separable by magnitude alone."""
    from muscat_db import web

    rdir = _write_timer_run(tmp_path / "run", "b 5281.529475892 0.001763186")
    (rdir / "timer-fit.log").unlink()
    monkeypatch.setattr(web.fit, "fit_output_dir", lambda *args: rdir)

    fitted = web._get_run_fitted_params("muscat2", "230618", "TOI01404.01", "default")

    assert fitted["b"]["tc"] == pytest.approx(2460114.529475892, abs=1e-6)


def test_run_fitted_params_summary_t0_is_relative_to_ref_time(tmp_path, monkeypatch):
    """summary.csv t0 is always relative, so it takes ref_time and no offset."""
    from muscat_db import web

    rdir = _write_timer_run(
        tmp_path / "run",
        tc_line=None,
        summary=(
            ",mean,sd\n"
            "t0[0],0.529475892,0.001763186\n"
            "dur[0],0.125,0.002\n"
        ),
    )
    monkeypatch.setattr(web.fit, "fit_output_dir", lambda *args: rdir)

    fitted = web._get_run_fitted_params("muscat2", "230618", "TOI01404.01", "default")

    assert fitted["b"]["tc"] == pytest.approx(2460114.529475892, abs=1e-6)
    assert fitted["b"]["dur"] == pytest.approx(3.0)


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (99.90, 100.10, "full"),
        (99.90, 100.00, "ing"),
        (100.00, 100.10, "egr"),
    ],
)
def test_ephemeris_transit_coverage_uses_lightcurve_contacts(
    tmp_path, start, end, expected
):
    from muscat_db.web import _classify_transit_coverage

    (tmp_path / "lightcurve.csv").write_text(
        f"BJD_TDB,Flux,Err\n{start},1,0.001\n{end},1,0.001\n"
    )
    ephemerides = {
        "b": {"t0": 100.0, "period": 3.0, "duration": 2.0}
    }

    assert _classify_transit_coverage(
        tmp_path, "b", ephemerides, {}
    ) == expected


@pytest.mark.parametrize("checked", [False, True])
def test_ephemeris_calculate_only_returns_requested_production_datasets(
    mock_db, monkeypatch, checked
):
    target = "ZZZ ephemeris calculate filter"
    for date, run_id, run_type in (
        ("260101", "production", "full"),
        ("260102", "with_spline", "test"),
        ("260103", "hidden_production", "full"),
    ):
        save_job(
            type_="transit_fit",
            inst="muscat4",
            date=date,
            target=target,
            state="done",
            returncode=0,
            elapsed=10,
            started_at=1000.0,
            run_type=run_type,
            run_id=run_id,
            run_name=run_id,
        )

    monkeypatch.setattr("muscat_db.web.fit.sync_jobs", lambda: None)
    monkeypatch.setattr("muscat_db.web.fit._discover_orphan_fits", lambda keys: [])
    monkeypatch.setattr(
        "muscat_db.web._get_run_fitted_params",
        lambda inst, date, job_target, run_id: {
            "b": {
                "tc": 2458000.0 if run_id == "production" else 2458002.5,
                "unc": 0.001,
            }
        },
    )

    response = TestClient(app).post(
        "/api/ephemeris/calculate",
        json={
            "target": [target],
            "planets_ephem": {"b": {"t0": 2458000.0, "period": 2.5}},
            # Include the old hidden test row as a stale/forged request too:
            # the calculation endpoint must enforce the table's production
            # policy rather than trusting browser state alone.
            "datasets": [
                {
                    "instrument": "muscat4",
                    "date": "260101",
                    "run_id": "production",
                    "target": target,
                    "checked": checked,
                },
                {
                    "instrument": "muscat4",
                    "date": "260102",
                    "run_id": "with_spline",
                    "target": target,
                    "checked": True,
                },
            ],
            "manual_points": [],
            "fit_method": "unweighted",
        },
    )

    assert response.status_code == 200
    points = response.json()["results"]["b"]["points"]
    assert [(point["date"], point["run_id"], point["checked"]) for point in points] == [
        ("260101", "production", checked)
    ]


def _post_manual_calculate(planets_ephem, manual_points, fit_method=None):
    """POST /api/ephemeris/calculate for a target with no database fits, so the
    only points come from the manually entered transit centers under test."""
    return TestClient(app).post(
        "/api/ephemeris/calculate",
        json={
            "target": ["ZZZ_manual_only_target"],
            "planets_ephem": planets_ephem,
            "datasets": [],
            "manual_points": manual_points,
            **({"fit_method": fit_method} if fit_method else {}),
        },
    )


@pytest.fixture
def _isolate_ephemeris_jobs(monkeypatch):
    """Keep /api/ephemeris/calculate off the real filesystem so a manual-only
    request is driven purely by the posted manual_points."""
    monkeypatch.setattr("muscat_db.web.fit.sync_jobs", lambda: None)
    monkeypatch.setattr("muscat_db.web.fit._discover_orphan_fits", lambda keys: [])


def test_manual_transit_centers_are_fitted_and_placed_on_epoch_grid(
    mock_db, _isolate_ephemeris_jobs
):
    """A clean set of manual transit centers is merged as points, assigned the
    right epochs, fitted, and never flagged as 5-sigma outliers."""
    planets_ephem = {"b": {"t0": 2458000.0, "period": 2.5}}
    manual_points = [
        {"id": "m0", "planet": "b", "tc": 2458000.0, "tc_unc": 0.001, "instrument": "tess", "note": "Patel+2022", "checked": True},
        {"id": "m1", "planet": "b", "tc": 2458010.0, "tc_unc": 0.001, "checked": True},
        {"id": "m2", "planet": "b", "tc": 2458020.0, "tc_unc": 0.001, "checked": True},
    ]

    res = _post_manual_calculate(planets_ephem, manual_points)
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True

    points = body["results"]["b"]["points"]
    assert len(points) == 3
    by_id = {p["manual_id"]: p for p in points}

    # Every point is flagged as manual and lands on the nearest integer epoch
    # of the reference ephemeris. Free-text instrument and note are preserved;
    # a blank instrument falls back to "manual".
    assert all(p["manual"] is True for p in points)
    assert by_id["m0"]["instrument"] == "tess"
    assert by_id["m0"]["note"] == "Patel+2022"
    assert by_id["m1"]["instrument"] == "manual"
    assert by_id["m0"]["epoch"] == 0
    assert by_id["m1"]["epoch"] == 4
    assert by_id["m2"]["epoch"] == 8
    # Manual points get a derived YYMMDD obsdate (project convention).
    assert len(by_id["m0"]["date"]) == 6 and by_id["m0"]["date"].isdigit()

    # A perfectly linear series is fitted with no 5-sigma flags.
    assert body["results"]["b"]["fit_method"] == "weighted"
    assert body["results"]["b"]["was_fit"] is True
    assert all(p["flagged"] is False for p in points)


def test_ephemeris_calculate_exposes_dof_for_two_point_fit(
    mock_db, _isolate_ephemeris_jobs
):
    """Exactly 2 checked points is a degenerate fit (2 free params, 2 data
    points, 0 residual degrees of freedom): the API must surface n_fit/dof
    so the frontend can flag the reported uncertainties as unverified
    instead of presenting the unweighted-mode hard 0.0 at face value."""
    planets_ephem = {"b": {"t0": 2458000.0, "period": 2.5}}
    manual_points = [
        {"id": "m0", "planet": "b", "tc": 2458000.0, "tc_unc": 0.001, "checked": True},
        {"id": "m1", "planet": "b", "tc": 2458010.0, "tc_unc": 0.001, "checked": True},
    ]

    body = _post_manual_calculate(planets_ephem, manual_points, fit_method="unweighted").json()
    result = body["results"]["b"]

    assert result["was_fit"] is True
    assert result["n_fit"] == 2
    assert result["dof"] == 0
    assert result["t0_fit_unc"] == 0.0
    assert result["period_fit_unc"] == 0.0


def test_imported_source_epoch_is_preserved_but_page_epoch_drives_fit(
    mock_db, _isolate_ephemeris_jobs
):
    planets_ephem = {"b": {"t0": 2458000.0, "period": 2.5}}
    manual_points = [
        {
            "id": "csv0", "planet": "b", "tc": 2458010.0, "tc_unc": 0.001,
            "source_epoch": -96, "source_file": "ttv.csv",
            "time_system": "BJD_TDB", "checked": True,
        }
    ]

    body = _post_manual_calculate(planets_ephem, manual_points).json()
    point = body["results"]["b"]["points"][0]

    assert point["epoch"] == 4
    assert point["source_epoch"] == -96
    assert point["epoch_offset"] == 100
    assert point["source_file"] == "ttv.csv"
    assert point["time_system"] == "BJD_TDB"


def test_ephemeris_view_round_trips_imported_csv_points(mock_db):
    state = {
        "targets": ["HIP67522"],
        "checked_datasets": {},
        "manual_points": [
            {
                "id": "csv-1", "instrument": "tess", "planet": "b",
                "tc": "2458604.024028", "tc_unc": "0.000811",
                "source_epoch": -183, "source_file": "ttv.csv",
                "time_system": "BJD_TDB", "checked": True,
            }
        ],
    }
    client = TestClient(app)

    saved = client.post("/api/ephemeris/view", json={"state": state})
    assert saved.status_code == 200
    restored = client.get(f"/api/ephemeris/view/{saved.json()['slug']}")

    assert restored.status_code == 200
    assert restored.json()["state"]["manual_points"] == state["manual_points"]


def test_manual_transit_center_target_and_date_optional_overrides(
    mock_db, _isolate_ephemeris_jobs
):
    """Target and date are optional: when supplied they are echoed back; when
    blank they fall back to the loaded target and the BJD-derived UTC date."""
    planets_ephem = {"b": {"t0": 2458000.0, "period": 2.5}}
    manual_points = [
        {"id": "override", "planet": "b", "tc": 2458000.0, "tc_unc": 0.001,
         "target": "TOI-1234", "date": "2018 season", "checked": True},
        {"id": "default", "planet": "b", "tc": 2458010.0, "tc_unc": 0.001, "checked": True},
    ]

    body = _post_manual_calculate(planets_ephem, manual_points).json()
    by_id = {p["manual_id"]: p for p in body["results"]["b"]["points"]}

    # Supplied values win verbatim (date may be a free-text label).
    assert by_id["override"]["target"] == "TOI-1234"
    assert by_id["override"]["date"] == "2018 season"
    # Blank -> loaded target and a derived YYMMDD obsdate.
    assert by_id["default"]["target"] == "ZZZ_manual_only_target"
    assert len(by_id["default"]["date"]) == 6 and by_id["default"]["date"].isdigit()


def test_manual_transit_center_outlier_is_flagged(mock_db, _isolate_ephemeris_jobs):
    """A transit center far off the fitted line (e.g. a typo) is flagged, while
    still participating in the fit (warn-only)."""
    planets_ephem = {"b": {"t0": 2458000.0, "period": 2.5}}
    manual_points = [
        {"id": "good0", "planet": "b", "tc": 2458000.0, "tc_unc": 0.001, "checked": True},
        {"id": "good1", "planet": "b", "tc": 2458010.0, "tc_unc": 0.001, "checked": True},
        # Half a day off its epoch with a 0.001 d uncertainty -> ~500 sigma.
        {"id": "bad", "planet": "b", "tc": 2458020.5, "tc_unc": 0.001, "checked": True},
    ]

    body = _post_manual_calculate(planets_ephem, manual_points).json()
    by_id = {p["manual_id"]: p for p in body["results"]["b"]["points"]}
    assert body["results"]["b"]["was_fit"] is True
    assert by_id["bad"]["flagged"] is True


def test_manual_transit_centers_require_positive_uncertainty(
    mock_db, _isolate_ephemeris_jobs
):
    """Weighting requires a real uncertainty: manual points with a missing,
    zero, negative, or non-numeric unc are dropped before the fit."""
    planets_ephem = {"b": {"t0": 2458000.0, "period": 2.5}}
    manual_points = [
        {"id": "ok", "planet": "b", "tc": 2458000.0, "tc_unc": 0.001, "checked": True},
        {"id": "zero", "planet": "b", "tc": 2458010.0, "tc_unc": 0.0, "checked": True},
        {"id": "neg", "planet": "b", "tc": 2458015.0, "tc_unc": -0.5, "checked": True},
        {"id": "nan", "planet": "b", "tc": 2458020.0, "tc_unc": "abc", "checked": True},
        {"id": "notc", "planet": "b", "tc": None, "tc_unc": 0.001, "checked": True},
    ]

    body = _post_manual_calculate(planets_ephem, manual_points).json()
    ids = {p["manual_id"] for p in body["results"]["b"]["points"]}
    assert ids == {"ok"}


def test_manual_unchecked_point_is_shown_but_excluded_from_fit(
    mock_db, _isolate_ephemeris_jobs
):
    """An unchecked manual point is returned for plotting but does not count
    toward the >=2-point fit threshold."""
    planets_ephem = {"b": {"t0": 2458000.0, "period": 2.5}}
    manual_points = [
        {"id": "on", "planet": "b", "tc": 2458000.0, "tc_unc": 0.001, "checked": True},
        {"id": "off", "planet": "b", "tc": 2458010.0, "tc_unc": 0.001, "checked": False},
    ]

    body = _post_manual_calculate(planets_ephem, manual_points).json()
    points = body["results"]["b"]["points"]
    assert {p["manual_id"] for p in points} == {"on", "off"}
    # Only one checked point -> below the 2-point minimum, so no fit.
    assert body["results"]["b"]["was_fit"] is False


def test_jobs_rerun_restores_persisted_run_identity(mock_db, monkeypatch):
    import json

    save_job(
        type_="photometry",
        inst="muscat3",
        date="260101",
        target="WASP-12b",
        state="done",
        returncode=0,
        elapsed=100,
        started_at=1700000200.0,
        run_type="full",
        params=json.dumps({"test_run": False, "options": {"bands": ["gp"]}}),
        run_id="science_run",
        run_name="Science Run",
    )
    key = get_persisted_jobs()[0]["key"]
    captured = {}

    def fake_start_run(inst, date, target, options, test_run, user_name=None, **kw):
        captured.update(
            inst=inst,
            date=date,
            target=target,
            options=options,
            test_run=test_run,
            user_name=user_name,
        )
        return {"ok": True, "key": "rerun-key"}

    monkeypatch.setattr("muscat_db.web.phot.start_run", fake_start_run)

    response = TestClient(app).post("/api/jobs/rerun", json={"key": key})

    assert response.status_code == 200
    assert captured["options"]["bands"] == ["gp"]
    assert captured["options"]["run_name"] == "Science Run"
    assert captured["test_run"] is False


def test_jobs_rerun_of_unnamed_run_keeps_its_run_id(mock_db, monkeypatch):
    """A run with no explicit name has ``run_name == run_id`` only as a display
    fallback in the job rows. Feeding that back as the run name re-prefixed the
    site/telescope/mode and forked a second row on every re-run."""
    import json

    from muscat_db.jobs import build_run_id

    run_id = build_run_id("tfn", "full_frame", "", telescope="1m0-14")
    assert run_id == "tfn-tel14-full_frame-default"
    save_job(
        type_="photometry",
        inst="sinistro",
        date="230618",
        target="TOI-1404.01",
        state="done",
        returncode=0,
        elapsed=100,
        started_at=1700000300.0,
        run_type="full",
        params=json.dumps(
            {
                "test_run": False,
                "options": {"bands": ["zs"]},
                "run_id": run_id,
                "site": "tfn",
                "telescope": "1m0-14",
                "mode": "full_frame",
                "run_name": "",
            }
        ),
        run_id=run_id,
        run_name="",
    )
    row = get_persisted_jobs()[0]
    assert row["run_name"] == run_id  # the display fallback the bug fed back in
    captured = {}

    def fake_start_run(inst, date, target, options, test_run, user_name=None, **kw):
        captured["options"] = options
        return {"ok": True, "key": "rerun-key"}

    monkeypatch.setattr("muscat_db.web.phot.start_run", fake_start_run)

    response = TestClient(app).post("/api/jobs/rerun", json={"key": row["key"]})

    assert response.status_code == 200
    opts = captured["options"]
    assert build_run_id(
        opts.get("site"), opts.get("mode"), opts.get("run_name"), telescope=opts.get("telescope")
    ) == run_id


def test_validate_no_duplicate_datasets():
    import pathlib
    from muscat_db.transit_fit import validate_no_duplicate_datasets
    
    # 1. Non-sinistro (Muscat3): different bands -> OK
    csvs1 = [
        pathlib.Path("WASP-12b_muscat3_g_260101.csv"),
        pathlib.Path("WASP-12b_muscat3_r_260101.csv"),
    ]
    assert validate_no_duplicate_datasets("muscat3", "260101", csvs1) is None
    
    # 2. Non-sinistro (Muscat3): duplicate bands -> Error
    csvs2 = [
        pathlib.Path("WASP-12b_muscat3_g_260101.csv"),
        pathlib.Path("WASP-12b_muscat3_g_260101_run2.csv"),
    ]
    err = validate_no_duplicate_datasets("muscat3", "260101", csvs2)
    assert err is not None
    assert "Multiple lightcurves selected for the same band 'g'" in err

    # 3. Sinistro: same band but different sites -> OK
    csvs3 = [
        pathlib.Path("WASP-12b_sinistro_cpt_g_260101.csv"),
        pathlib.Path("WASP-12b_sinistro_lsc_g_260101.csv"),
    ]
    assert validate_no_duplicate_datasets("sinistro", "260101", csvs3) is None

    # 4. Sinistro: same band, same site -> Error
    csvs4 = [
        pathlib.Path("WASP-12b_sinistro_cpt_g_260101.csv"),
        pathlib.Path("WASP-12b_sinistro_cpt_g_260101_run2.csv"),
    ]
    err2 = validate_no_duplicate_datasets("sinistro", "260101", csvs4)
    assert err2 is not None
    assert "Multiple lightcurves selected for the same dataset: band 'g' (site: cpt)" in err2


def _insert_frame(conn, filename, obsdate="260101", target="TOI-1", read_mode="central_2k_2x2"):
    conn.execute(
        "INSERT INTO frames (instrument, obsdate, ccd, filename, object, jd_start, ut_start, "
        "exptime, read_mode, filter, ra, declination, airmass, focus, pa) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sinistro", obsdate, 0, filename, target, 0.0, "00:00:00", 30.0, read_mode, "gp", "", "", 1.0, 0.0, 0.0),
    )


def test_sinistro_obslog_choices_derives_sites_and_telescopes(mock_db):
    from muscat_db.web import _sinistro_obslog_choices

    conn = sqlite3.connect(mock_db)
    _insert_frame(conn, "lsc1m005-fa15-20260101-0001-e91")
    _insert_frame(conn, "lsc1m009-fa15-20260101-0002-e91")
    _insert_frame(conn, "cpt1m010-fa16-20260101-0003-e91")
    conn.commit()
    conn.close()

    sites, telescopes, modes = _sinistro_obslog_choices(mock_db, "sinistro", "260101", "TOI-1")
    assert sites == ["cpt", "lsc"]
    assert telescopes == ["1m0-05", "1m0-09", "1m0-10"]
    assert modes == ["central_2k_2x2"]

    # Scoped to site="lsc": only lsc's own two telescopes, not cpt's.
    _sites, lsc_telescopes, _modes = _sinistro_obslog_choices(mock_db, "sinistro", "260101", "TOI-1", site="lsc")
    assert lsc_telescopes == ["1m0-05", "1m0-09"]


def test_telescope_required_error_blocks_ambiguous_selection(mock_db):
    from muscat_db.web import _telescope_required_error

    conn = sqlite3.connect(mock_db)
    _insert_frame(conn, "lsc1m005-fa15-20260101-0001-e91")
    _insert_frame(conn, "lsc1m009-fa15-20260101-0002-e91")
    conn.commit()
    conn.close()

    err = _telescope_required_error(mock_db, "sinistro", "260101", "TOI-1", {"site": "lsc"})
    assert err is not None
    assert "telescope" in err and "1m0-05" in err and "1m0-09" in err

    ok = _telescope_required_error(mock_db, "sinistro", "260101", "TOI-1", {"site": "lsc", "telescope": "1m0-05"})
    assert ok is None

    # Non-sinistro instruments are never blocked.
    assert _telescope_required_error(mock_db, "muscat4", "260101", "TOI-1", {}) is None


# --------------------------------------------------------------------------- #
# LCO scheduling & archive endpoints (HTTP mocked — no live LCO calls)
# --------------------------------------------------------------------------- #


def test_lco_pages_render_and_nav_links_it(mock_db):
    client = TestClient(app)
    page = client.get("/lco")
    assert page.status_code == 200
    assert "Schedule Observations" in page.text
    archive = client.get("/lco/archive")
    assert archive.status_code == 200
    assert "Search LCO Archive" in archive.text and "Download selected" in archive.text
    assert "Submitted Request Monitoring" in page.text
    assert "/api/lco/monitored-requests" in page.text
    # Target, windows, imaging settings, requests (science/test), monitoring.
    assert page.text.count('class="lco-section section-fold"') == 4
    assert archive.text.count('class="lco-section section-fold"') == 3
    assert "<summary><h3>Target &amp; Transit Windows</h3></summary>" in page.text
    assert "<summary><h3>Results</h3></summary>" in archive.text
    # The ExoFOP obslog moved to the target page.
    assert "exofop-tbody" not in archive.text
    assert 'id="link-target-page"' in archive.text
    # Nav (from base.html) links to /lco/schedule on every page.
    assert 'href="/lco/schedule"' in client.get("/obs").text


def test_lco_config_reports_booleans_and_hides_token(monkeypatch):
    monkeypatch.setenv("LCO_API_TOKEN", "super-secret-token")
    monkeypatch.delenv("MUSCAT_LCO_DIR", raising=False)
    monkeypatch.delenv("MUSCAT_DATA_DIR", raising=False)
    client = TestClient(app)
    r = client.get("/api/lco/config")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["token_configured"] is True
    assert body["global_token_configured"] is True
    assert body["user_token_configured"] is False
    assert body["token_source"] == "global"
    assert body["download_root_configured"] is False
    assert body["download_root"] is None
    assert body["submit_allowed"] is False
    assert "super-secret-token" not in r.text


def test_lco_settings_save_and_status_are_per_nginx_user(mock_db, monkeypatch):
    monkeypatch.setenv("MUSCAT_DB_SECRET", "settings-secret")
    monkeypatch.delenv("LCO_API_TOKEN", raising=False)
    # TestClient's default peer is ("testclient", 50000); the auth middleware
    # only honors X-Forwarded-User from a loopback peer, so simulate nginx.
    client = TestClient(app, client=("127.0.0.1", 12345))
    headers = {"X-Forwarded-User": "alice"}
    # POST requires a same-origin Origin/Referer header (CSRF defense); GETs don't.
    post_headers = {**headers, "Origin": "http://testserver"}

    missing = client.get("/api/settings/lco-token-status")
    assert missing.status_code == 401

    saved = client.post("/api/settings/lco-token", headers=post_headers, json={"token": "alice-token"})
    assert saved.status_code == 200
    assert saved.json()["user_token_configured"] is True
    assert "alice-token" not in saved.text

    status = client.get("/api/settings/lco-token-status", headers=headers).json()
    assert status["ok"] is True
    assert status["user"] == "alice"
    assert status["user_token_configured"] is True
    assert status["global_token_configured"] is False

    config = client.get("/api/lco/config", headers=headers).json()
    assert config["token_configured"] is True
    assert config["token_source"] == "user"
    assert "alice-token" not in str(config)


def test_whoami_returns_nginx_authenticated_user():
    # Loopback peer + X-Forwarded-User simulates an nginx-authenticated request.
    # The chat widget uses /whoami to label messages on every page (including the
    # globally-cached index/target pages that cannot embed a per-user identity).
    client = TestClient(app, client=("127.0.0.1", 12345))
    r = client.get("/whoami", headers={"X-Forwarded-User": "alice"})
    assert r.status_code == 200
    assert r.json() == {"user": "alice"}


def test_whoami_is_null_without_trusted_user():
    # No trusted forwarded user → whoami reports no user, so the chat falls back
    # to "Anonymous" client-side rather than mislabeling messages.
    client = TestClient(app)
    r = client.get("/whoami")
    assert r.status_code == 200
    assert r.json() == {"user": None}


def test_whoami_ignores_untrusted_forwarded_user():
    # A non-loopback peer must not be able to impersonate a user via the header.
    client = TestClient(app)  # default peer is ("testclient", 50000)
    r = client.get("/whoami", headers={"X-Forwarded-User": "mallory"})
    assert r.status_code == 200
    assert r.json() == {"user": None}


def test_ads_settings_save_status_and_config_are_per_nginx_user(mock_db, monkeypatch):
    monkeypatch.setenv("MUSCAT_DB_SECRET", "settings-secret")
    monkeypatch.delenv("ADS_API_TOKEN", raising=False)
    monkeypatch.delenv("ADS_DEV_KEY", raising=False)
    monkeypatch.delenv("ADS_TOKEN", raising=False)
    client = TestClient(app, client=("127.0.0.1", 12345))
    headers = {"X-Forwarded-User": "alice"}
    post_headers = {**headers, "Origin": "http://testserver"}

    page = client.get("/settings")
    assert page.status_code == 200
    assert 'id="ads-token"' in page.text
    assert 'id="save-ads-token"' in page.text
    assert "setupTokenSettings('ads', 'ADS')" in page.text

    missing = client.get("/api/settings/ads-token-status")
    assert missing.status_code == 401

    saved = client.post("/api/settings/ads-token", headers=post_headers, json={"token": "alice-ads-token"})
    assert saved.status_code == 200
    assert saved.json()["user_token_configured"] is True
    assert "alice-ads-token" not in saved.text

    status = client.get("/api/settings/ads-token-status", headers=headers).json()
    assert status["ok"] is True
    assert status["user"] == "alice"
    assert status["user_token_configured"] is True
    assert status["global_token_configured"] is False

    config = client.get("/api/ads/config", headers=headers).json()
    assert config["token_configured"] is True
    assert config["token_source"] == "user"
    assert "alice-ads-token" not in str(config)


def test_lco_token_save_rejects_cross_origin_request(mock_db, monkeypatch):
    """A POST with a foreign Origin (or none at all) must not save the token.

    Regression test for the CSRF gap: relying on CORS preflight isn't enough
    since FastAPI parses the body as JSON regardless of declared Content-Type.
    """
    monkeypatch.setenv("MUSCAT_DB_SECRET", "settings-secret")
    client = TestClient(app, client=("127.0.0.1", 12345))
    headers = {"X-Forwarded-User": "alice"}

    no_origin = client.post(
        "/api/settings/lco-token",
        headers={**headers, "X-Test-No-Origin": "1"},
        json={"token": "x"},
    )
    assert no_origin.status_code == 403

    foreign_origin = client.post(
        "/api/settings/lco-token",
        headers={**headers, "Origin": "http://evil.example"},
        json={"token": "x"},
    )
    assert foreign_origin.status_code == 403

    status = client.get("/api/settings/lco-token-status", headers=headers).json()
    assert status["user_token_configured"] is False


def test_lco_proposals_receive_nginx_user(mock_db, monkeypatch):
    captured = {}

    def fake_proposals(user_name=None, token=None):
        captured["user_name"] = user_name
        captured["token"] = token
        return {"results": [{"id": "TEST2026A"}], "count": 1}

    monkeypatch.setattr("muscat_db.lco.get_proposals", fake_proposals)
    r = TestClient(app, client=("127.0.0.1", 12345)).get(
        "/api/lco/proposals", headers={"X-Forwarded-User": "alice"}
    )
    assert r.status_code == 200
    assert captured == {"user_name": "alice", "token": None}


def test_lco_proposals_refuses_operator_token_for_nginx_user(mock_db, monkeypatch):
    """An nginx-authenticated user with no saved LCO token must not fall back to
    the operator's global LCO_API_TOKEN for a portal call: the endpoint returns
    403 and the request never reaches the LCO network."""
    monkeypatch.setenv("MUSCAT_DB_SECRET", "settings-secret")
    monkeypatch.setenv("LCO_API_TOKEN", "operator-global-token")

    def must_not_call(*args, **kwargs):
        raise AssertionError("LCO network must not be reached without the user's own token")

    monkeypatch.setattr("urllib.request.urlopen", must_not_call)
    r = TestClient(app, client=("127.0.0.1", 12345)).get(
        "/api/lco/proposals", headers={"X-Forwarded-User": "alice"}
    )
    assert r.status_code == 403
    body = r.json()
    assert body["ok"] is False
    assert "operator-global-token" not in r.text


def test_x_forwarded_user_ignored_from_non_loopback_peer(monkeypatch):
    """A spoofed header from a non-loopback peer must not authenticate the user.

    This is the regression test for the auth-bypass this middleware fixes:
    previously any client reaching uvicorn directly (e.g. --nginx forgotten,
    or default 0.0.0.0 bind) could set X-Forwarded-User and impersonate.
    """
    captured = {}

    def fake_proposals(user_name=None, token=None):
        captured["user_name"] = user_name
        captured["token"] = token
        return {"results": [], "count": 0}

    monkeypatch.setattr("muscat_db.lco.get_proposals", fake_proposals)
    # Default TestClient peer ("testclient", 50000) is not loopback.
    r = TestClient(app).get("/api/lco/proposals", headers={"X-Forwarded-User": "mallory"})
    assert r.status_code == 200
    assert captured == {"user_name": None, "token": None}


def test_lco_config_exposes_download_root_path(monkeypatch):
    monkeypatch.setenv("MUSCAT_LCO_DIR", "/data")
    body = TestClient(app).get("/api/lco/config").json()
    assert body["download_root_configured"] is True
    assert body["download_root"] == "/data"


def test_lco_clone_local_first(monkeypatch):
    """A locally-known id clones from the stored params without touching LCO."""
    stored = {
        "kind": "muscat", "target_name": "TOI-1", "ra": 1.0, "dec": 2.0,
        "exposure_times": {"g": 30, "r": 60},
        "windows": [{"start": "2020-01-01T00:00:00Z", "end": "2020-01-01T01:00:00Z"}],
    }
    monkeypatch.setattr("muscat_db.lco_monitor.get_request_payload", lambda ident: dict(stored))

    def must_not_call(*args, **kwargs):
        raise AssertionError("LCO must not be contacted when the id is known locally")

    monkeypatch.setattr("muscat_db.lco.get_requestgroup", must_not_call)
    body = TestClient(app).get("/api/lco/clone/101").json()
    assert body["ok"] is True
    assert body["source"] == "local"
    assert body["params"]["target_name"] == "TOI-1"
    # Windows are date-specific and dropped so the observer regenerates them.
    assert "windows" not in body["params"]


def test_lco_clone_falls_back_to_lco(monkeypatch):
    rg = {
        "name": "n", "proposal": "P", "ipp_value": 1.0, "observation_type": "NORMAL",
        "requests": [{
            "target": {"name": "TOI-9", "ra": 5.0, "dec": 6.0},
            "location": {"telescope_class": "2m0", "site": "ogg"},
            "instrument_type": "2M0-SCICAM-MUSCAT",
            "windows": [{"start": "2020-01-01T00:00:00Z", "end": "2020-01-01T01:00:00Z"}],
            "configurations": [{
                "type": "REPEAT_EXPOSE",
                "guiding_config": {"mode": "OFF"},
                "constraints": {"max_airmass": 2, "min_lunar_distance": 30},
                "instrument_configs": [{
                    "mode": "MUSCAT_FAST", "exposure_count": 1,
                    "optical_elements": {f"narrowband_{b}_position": "out" for b in "griz"},
                    "extra_params": {"exposure_mode": "ASYNCHRONOUS",
                                     "exposure_time_g": 20, "exposure_time_r": 25,
                                     "exposure_time_i": 30, "exposure_time_z": 35},
                }],
            }],
        }],
    }
    monkeypatch.setattr("muscat_db.lco_monitor.get_request_payload", lambda ident: None)
    monkeypatch.setattr("muscat_db.lco.get_requestgroup", lambda ident, user=None: rg)
    body = TestClient(app).get("/api/lco/clone/555").json()
    assert body["ok"] is True
    assert body["source"] == "lco"
    assert body["params"]["kind"] == "muscat"
    assert body["params"]["site"] == "ogg"
    assert body["params"]["exposure_times"] == {"g": 20, "r": 25, "i": 30, "z": 35}
    assert "windows" not in body["params"]


def test_lco_clone_resolves_request_id_to_group(monkeypatch):
    """A 404 from the requestgroups endpoint falls back to the request endpoint,
    which carries the parent group id."""
    from muscat_db import lco

    monkeypatch.setattr("muscat_db.lco_monitor.get_request_payload", lambda ident: None)

    def fake_group(ident, user=None):
        if int(ident) == 700:  # the request id is not a group id
            raise lco.LcoError("not found", status=404)
        assert int(ident) == 42  # resolved parent group
        return {"requests": [{"instrument_type": "1M0-SCICAM-SINISTRO", "target": {"name": "T"},
                              "configurations": [{"instrument_configs": [{"optical_elements": {"filter": "rp"}}]}]}]}

    monkeypatch.setattr("muscat_db.lco.get_requestgroup", fake_group)
    monkeypatch.setattr("muscat_db.lco.get_request", lambda ident, user=None: {"request_group": 42})
    body = TestClient(app).get("/api/lco/clone/700").json()
    assert body["ok"] is True and body["source"] == "lco"
    assert body["params"]["kind"] == "sinistro"


def test_lco_clone_rejects_non_numeric():
    r = TestClient(app).get("/api/lco/clone/not-a-number")
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_lco_proposals_proxied(monkeypatch):
    monkeypatch.setattr("muscat_db.lco.get_proposals",
                        lambda token=None: {"results": [{"id": "TEST2026A"}], "count": 1})
    r = TestClient(app).get("/api/lco/proposals")
    assert r.status_code == 200
    assert r.json()["results"][0]["id"] == "TEST2026A"


def test_lco_windows_from_catalog_lookup(monkeypatch):
    monkeypatch.setattr(
        "muscat_db.web._query_target_planets_catalog",
        lambda target: {"b": {"t0": 2459000.5, "period": 2.0, "duration": 2.0}},
    )
    r = TestClient(app).post("/api/lco/windows", json={
        "target": "WASP-12", "planet": "b",
        "range_start": "2026-01-01", "range_end": "2026-01-10",
        "pad_before_min": 30, "pad_after_min": 30,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and len(body["windows"]) >= 1
    assert body["duration"] == 2.0 and body["period"] == 2.0


def test_lco_windows_requires_duration_when_catalog_lacks_it(monkeypatch):
    monkeypatch.setattr(
        "muscat_db.web._query_target_planets_catalog",
        lambda target: {"b": {"t0": 2459000.5, "period": 2.0}},  # no duration
    )
    r = TestClient(app).post("/api/lco/windows", json={
        "target": "X", "planet": "b", "range_start": "2026-01-01", "range_end": "2026-01-10",
    })
    assert r.status_code == 400
    assert "duration" in r.json()["error"].lower()


def _ipp_params():
    return {
        "kind": "sinistro", "name": "s", "proposal": "TEST2026A",
        "target_name": "WASP-12 b", "ra": 97.64, "dec": 29.67,
        "filter": "rp", "exposure_time": 60,
        "windows": [{"start": "2026-01-01T00:00:00", "end": "2026-01-01T06:00:00"}],
    }


def test_lco_ipp_dry_run_returns_payload_and_hash(monkeypatch):
    monkeypatch.setattr("muscat_db.lco.max_allowable_ipp",
                        lambda payload, token=None: {"max_allowable_ipp_value": 1.5})
    r = TestClient(app).post("/api/lco/ipp", json=_ipp_params())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["payload_hash"]
    assert body["payload"]["requests"][0]["configurations"][0]["instrument_type"] == "1M0-SCICAM-SINISTRO"
    assert body["ipp"]["max_allowable_ipp_value"] == 1.5


def test_lco_submit_requires_confirm():
    r = TestClient(app).post("/api/lco/submit", json={**_ipp_params()})
    assert r.status_code == 400
    assert "confirm" in r.json()["error"].lower()


def test_lco_submit_rejected_without_matching_dry_run(monkeypatch):
    # submit_requestgroup must never be reached without a matching hash.
    monkeypatch.setattr("muscat_db.lco.submit_requestgroup",
                        lambda payload, token=None: (_ for _ in ()).throw(AssertionError("must not submit")))
    r = TestClient(app).post("/api/lco/submit",
                             json={**_ipp_params(), "confirm": True, "dry_run_hash": "deadbeef"})
    assert r.status_code == 409
    assert "dry-run" in r.json()["error"].lower()


def test_lco_submit_succeeds_with_matching_hash(mock_db, monkeypatch):
    import muscat_db.lco as _lco
    params = _ipp_params()
    good_hash = _lco.payload_hash(_lco.build_requestgroup(params["kind"], params))
    monkeypatch.setattr(
        "muscat_db.lco.submit_requestgroup",
        lambda payload, token=None: {
            "id": 12345,
            "name": params["name"],
            "proposal": params["proposal"],
            "state": "PENDING",
            "requests": [{"id": 67890, "state": "PENDING", "windows": params["windows"]}],
        },
    )
    r = TestClient(app).post("/api/lco/submit",
                             json={**params, "confirm": True, "dry_run_hash": good_hash})
    assert r.status_code == 200
    assert r.json()["result"]["id"] == 12345
    assert r.json()["monitoring"] == {"ok": True, "request_ids": [67890]}
    with sqlite3.connect(mock_db) as conn:
        row = conn.execute(
            "SELECT requestgroup_id,target,instrument,request_state FROM lco_observation_requests "
            "WHERE request_id=67890"
        ).fetchone()
    assert row == (12345, "WASP-12 b", "sinistro", "PENDING")

    monitored = TestClient(app).get("/api/lco/monitored-requests").json()
    assert monitored["ok"] is True
    assert monitored["requests"][0]["request_id"] == 67890
    assert "payload_json" not in monitored["requests"][0]
    assert "result_json" not in monitored["requests"][0]


def test_lco_build_returns_editable_payload_without_lco_call(monkeypatch):
    # "Create draft" builds the payload only — it must never contact LCO.
    monkeypatch.setattr(
        "muscat_db.lco.max_allowable_ipp",
        lambda payload, token=None: (_ for _ in ()).throw(AssertionError("no LCO call from /build")),
    )
    r = TestClient(app).post("/api/lco/build", json=_ipp_params())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["payload_hash"]
    assert body["payload"]["requests"][0]["configurations"][0]["instrument_type"] == "1M0-SCICAM-SINISTRO"


def test_lco_ipp_dry_runs_edited_requestgroup(monkeypatch):
    import muscat_db.lco as _lco

    captured = {}

    def fake_ipp(payload, token=None):
        captured["rg"] = payload
        return {"max_allowable_ipp_value": 2.0}

    monkeypatch.setattr("muscat_db.lco.max_allowable_ipp", fake_ipp)
    rg = _lco.build_requestgroup("sinistro", _ipp_params())
    rg["name"] = "EDITED DRAFT"  # a small edit to the draft payload
    r = TestClient(app).post("/api/lco/ipp", json={"requestgroup": rg})
    assert r.status_code == 200
    body = r.json()
    # The edited requestgroup is dry-run verbatim and its hash returned.
    assert body["payload"]["name"] == "EDITED DRAFT"
    assert body["payload_hash"] == _lco.payload_hash(rg)
    assert captured["rg"]["name"] == "EDITED DRAFT"


def test_lco_submit_books_edited_requestgroup(mock_db, monkeypatch):
    import muscat_db.lco as _lco

    params = _ipp_params()
    rg = _lco.build_requestgroup(params["kind"], params)
    rg["name"] = "EDITED SUBMIT"  # what gets booked, not a params rebuild ("s")
    good_hash = _lco.payload_hash(rg)
    captured = {}

    def fake_submit(payload, token=None):
        captured["rg"] = payload
        return {
            "id": 111, "name": payload["name"], "proposal": params["proposal"], "state": "PENDING",
            "requests": [{"id": 222, "state": "PENDING", "windows": params["windows"]}],
        }

    monkeypatch.setattr("muscat_db.lco.submit_requestgroup", fake_submit)
    r = TestClient(app).post(
        "/api/lco/submit",
        json={**params, "requestgroup": rg, "confirm": True, "dry_run_hash": good_hash},
    )
    assert r.status_code == 200
    assert captured["rg"]["name"] == "EDITED SUBMIT"
    assert r.json()["result"]["id"] == 111


def test_lco_submit_edited_requestgroup_rejects_stale_hash(monkeypatch):
    # Editing the draft after Check settings must invalidate the hash lock.
    import muscat_db.lco as _lco

    params = _ipp_params()
    rg = _lco.build_requestgroup(params["kind"], params)
    stale = _lco.payload_hash(rg)  # hash of the un-edited draft
    rg["name"] = "EDITED AFTER CHECK"  # now the payload no longer matches the hash
    monkeypatch.setattr(
        "muscat_db.lco.submit_requestgroup",
        lambda payload, token=None: (_ for _ in ()).throw(AssertionError("must not submit")),
    )
    r = TestClient(app).post(
        "/api/lco/submit",
        json={**params, "requestgroup": rg, "confirm": True, "dry_run_hash": stale},
    )
    assert r.status_code == 409
    assert "dry-run" in r.json()["error"].lower()


def test_test_request_overlays_plan_override(monkeypatch):
    # The editable test draft (displayed plan subset) overlays the stored plan.
    import muscat_db.web as _web

    captured = {}

    def fake_request_configurations(plan, base):
        captured["plan"] = plan
        return [{"cfg": 1}]

    monkeypatch.setattr(_web.test_observations, "request_configurations", fake_request_configurations)
    monkeypatch.setattr(_web.lco, "build_requestgroup",
                        lambda kind, base, configurations=None: {"kind": kind, "configs": configurations})
    window = {"start": "2999-01-01T00:00:00Z", "end": "2999-01-02T00:00:00Z"}
    record = {"id": "t1", "plan": {
        "version": _web.test_observations.ANALYSIS_VERSION, "kind": "sinistro", "target": "X", "window": window,
        "configurations": [], "exposure_budget_s": 600, "readout_overhead_s": 9.0, "warnings": [],
    }}

    _rg, plan = _web._test_request(record, {"name": "TEST X"})
    assert captured["plan"]["warnings"] == [] and plan is captured["plan"]  # stored plan used as-is

    _web._test_request(record, {"name": "TEST X"}, {"warnings": ["edited"]})
    assert captured["plan"]["warnings"] == ["edited"]  # override applied
    assert captured["plan"]["target"] == "X"           # untouched keys preserved
    assert record["plan"]["warnings"] == []            # stored record left intact


def test_lco_split_partial_booking_still_registers_successful_leg(mock_db, monkeypatch):
    import muscat_db.lco as _lco

    leg_a = {**_ipp_params(), "name": "relay A", "site": "lsc", "type": "EXPOSE"}
    leg_b = {**_ipp_params(), "name": "relay B", "site": "cpt", "type": "EXPOSE"}
    rg_a = _lco.build_requestgroup(leg_a["kind"], leg_a)
    rg_b = _lco.build_requestgroup(leg_b["kind"], leg_b)
    calls = 0

    def fake_submit(payload, token=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "id": 2001,
                "name": "relay A",
                "proposal": leg_a["proposal"],
                "state": "PENDING",
                "requests": [{"id": 2002, "state": "PENDING", "windows": leg_a["windows"]}],
            }
        raise _lco.LcoError("leg B rejected", status=503)

    monkeypatch.setattr("muscat_db.lco.submit_requestgroup", fake_submit)
    response = TestClient(app).post(
        "/api/lco/split-submit",
        json={
            "leg_a": leg_a,
            "leg_b": leg_b,
            "confirm": True,
            "dry_run_hash_a": _lco.payload_hash(rg_a),
            "dry_run_hash_b": _lco.payload_hash(rg_b),
        },
    )

    assert response.status_code == 503
    body = response.json()
    assert body["partial"] is True
    assert body["leg_a"]["monitoring"] == {"ok": True, "request_ids": [2002]}
    with sqlite3.connect(mock_db) as conn:
        rows = conn.execute(
            "SELECT request_id,requestgroup_id,name FROM lco_observation_requests"
        ).fetchall()
    assert rows == [(2002, 2001, "relay A")]


def test_lco_archive_frames_search(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_search_all",
        lambda filters, *a, **kw: {"count": 1, "results": [{"filename": "ogg2m001-ep05-20260102-0001-e91.fits.fz", "SITEID": "ogg", "TELID": "2m0a"}]},
    )
    r = TestClient(app).get("/api/lco/archive/frames", params={"OBJECT": "WASP-12", "limit": "10", "fuzzy_name": "1"})
    assert r.status_code == 200
    assert r.json()["match_mode"] == "name"
    assert r.json()["results"][0]["SITEID"] == "ogg"
    assert r.json()["results"][0]["archive_instrument"] == "muscat3"


def test_lco_archive_frames_by_request_id(mock_db, monkeypatch):
    captured = {}

    def _fake_search_all(filters, max_frames=5000):
        captured.update(filters)
        return {
            "count": 2,
            "truncated": False,
            "results": [
                {"filename": "coj2m002-ep07-20260703-0874-e91.fits.fz", "SITEID": "coj", "TELID": "2m0a", "INSTRUME": "ep07", "OBJECT": "TOI-4381", "DATE_OBS": "2026-07-03T10:00:00"},
                {"filename": "coj2m002-ep08-20260703-0874-e91.fits.fz", "SITEID": "coj", "TELID": "2m0a", "INSTRUME": "ep08", "OBJECT": "TOI-4381", "DATE_OBS": "2026-07-03T10:00:00"},
            ],
        }

    # Should not touch the coordinate resolver at all on the request-id path.
    def _boom(name):
        raise AssertionError("coordinate resolution must be skipped for request_id")

    monkeypatch.setattr("muscat_db.lco.archive_search_all", _fake_search_all)
    monkeypatch.setattr("muscat_db.web._resolve_archive_coords", _boom)

    r = TestClient(app).get("/api/lco/archive/frames", params={"request_id": "4236675", "reduction_level": "91"})
    assert r.status_code == 200
    data = r.json()
    assert data["match_mode"] == "request_id"
    assert data["request_id"] == "4236675"
    assert data["count"] == 2
    assert captured == {"request_id": "4236675", "reduction_level": "91", "limit": "1000"}
    assert data["results"][0]["archive_instrument"] == "muscat4"


def test_lco_archive_frames_request_id_must_be_numeric(mock_db):
    r = TestClient(app).get("/api/lco/archive/frames", params={"request_id": "4236675abc"})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_lco_archive_frames_coordinate_primary_by_default(mock_db, monkeypatch):
    captured = {}

    def _fake_search(filters, *a, **kw):
        captured.update(filters)
        return {"count": 1, "results": [{"filename": "ogg2m001-ep05-20260102-0001-e91.fits.fz", "SITEID": "ogg", "TELID": "2m0a"}]}

    monkeypatch.setattr("muscat_db.lco.archive_search_all", _fake_search)
    monkeypatch.setattr("muscat_db.web._resolve_archive_coords", lambda name: (97.6367, 29.6725, "catalog"))

    r = TestClient(app).get("/api/lco/archive/frames", params={"OBJECT": "WASP-12", "limit": "10"})
    assert r.status_code == 200
    data = r.json()
    # Coordinate-primary: query by footprint coverage, not OBJECT header text.
    assert captured.get("covers") == "POINT(97.6367 29.6725)"
    assert "OBJECT" not in captured
    assert data["match_mode"] == "coord"
    assert data["resolved_ra"] == 97.6367
    assert data["resolved_source"] == "catalog"


def test_lco_archive_frames_excludes_non_expose_obstype(mock_db, monkeypatch):
    """Real case: searching TOI-1807 turned up "auto_focus"/EXPERIMENTAL
    frames at the same reduction_level as the real science data -- RLEVEL
    doesn't distinguish an engineering frame from a real exposure, but
    OBSTYPE does, and the archive filters on it server-side."""
    captured = {}

    def _fake_search(filters, *a, **kw):
        captured.update(filters)
        return {"count": 0, "results": []}

    monkeypatch.setattr("muscat_db.lco.archive_search_all", _fake_search)
    monkeypatch.setattr("muscat_db.web._resolve_archive_coords", lambda name: (97.6367, 29.6725, "catalog"))

    r = TestClient(app).get("/api/lco/archive/frames", params={"OBJECT": "TOI-1807", "limit": "10"})
    assert r.status_code == 200
    assert captured.get("OBSTYPE") == "EXPOSE"


def test_lco_archive_frames_excludes_engineering_object_names(mock_db, monkeypatch):
    """Real case: an auto-focus frame tagged OBSTYPE=EXPOSE with a real
    "e91" filename slips past the server-side OBSTYPE filter and must be
    excluded client-side by OBJECT name instead."""
    monkeypatch.setattr("muscat_db.lco.archive_search_all", lambda filters, *a, **kw: {
        "count": 2,
        "results": [
            {"filename": "tfn1m001-fa20-20260317-0087-e91.fits.fz", "OBJECT": "auto_focus", "SITEID": "tfn", "TELID": "1m0a"},
            {"filename": "ogg2m001-ep05-20260102-0001-e91.fits.fz", "OBJECT": "TOI-1807", "SITEID": "ogg", "TELID": "2m0a"},
        ],
    })
    monkeypatch.setattr("muscat_db.web._resolve_archive_coords", lambda name: (97.6367, 29.6725, "catalog"))

    r = TestClient(app).get("/api/lco/archive/frames", params={"OBJECT": "TOI-1807", "limit": "10"})
    assert r.status_code == 200
    data = r.json()
    # `count` stays the archive's raw total; the engineering-object filter
    # dropping a frame client-side must not shrink it.
    assert data["count"] == 2
    assert len(data["results"]) == 1
    assert data["results"][0]["OBJECT"] == "TOI-1807"


def test_lco_archive_frames_all_filtered_still_reports_archive_total(mock_db, monkeypatch):
    """Regression: when every frame the archive returns is filtered out
    client-side (engineering object here), `count` must still carry the
    archive's real total so the frontend's "No frames returned (archive
    reports N match)" branch fires instead of the indistinguishable
    "No frames found" -- and so a truncated multi-page search doesn't read
    as fully shown just because the local filter emptied the page."""
    monkeypatch.setattr("muscat_db.lco.archive_search_all", lambda filters, *a, **kw: {
        "count": 5000,
        "truncated": True,
        "results": [
            {"filename": "tfn1m001-fa20-20260317-0087-e91.fits.fz", "OBJECT": "auto_focus", "SITEID": "tfn", "TELID": "1m0a"},
        ],
    })
    monkeypatch.setattr("muscat_db.web._resolve_archive_coords", lambda name: (97.6367, 29.6725, "catalog"))

    r = TestClient(app).get("/api/lco/archive/frames", params={"OBJECT": "TOI-1807", "limit": "10"})
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 5000
    assert data["results"] == []


def test_lco_archive_frames_by_request_id_does_not_filter_obstype(mock_db, monkeypatch):
    """The request-id path fetches every frame for a specific, already-known
    request -- including calibration frames -- so it must not apply the
    coordinate/name search's OBSTYPE=EXPOSE filter."""
    captured = {}

    def _fake_search_all(filters, token=None):
        captured.update(filters)
        return {"count": 0, "results": []}

    monkeypatch.setattr("muscat_db.lco.archive_search_all", _fake_search_all)
    r = TestClient(app).get("/api/lco/archive/frames", params={"request_id": "4236675"})
    assert r.status_code == 200
    assert "OBSTYPE" not in captured


def test_lco_archive_frames_coordinate_unresolved_returns_422(mock_db, monkeypatch):
    monkeypatch.setattr("muscat_db.lco.archive_search_all", lambda filters, *a, **kw: {"count": 0, "results": []})
    monkeypatch.setattr("muscat_db.web._resolve_archive_coords", lambda name: None)

    r = TestClient(app).get("/api/lco/archive/frames", params={"OBJECT": "NoSuchTarget"})
    assert r.status_code == 422
    assert r.json()["ok"] is False


def test_lco_archive_frames_coordinate_requires_name(mock_db, monkeypatch):
    monkeypatch.setattr("muscat_db.lco.archive_search_all", lambda filters, *a, **kw: {"count": 0, "results": []})
    r = TestClient(app).get("/api/lco/archive/frames", params={"limit": "10"})
    assert r.status_code == 400


def test_lco_archive_frames_telescope_class_filters_locally(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_search_all",
        lambda filters, *a, **kw: {
            "count": 2,
            "results": [
                {"filename": "a.fits.fz", "SITEID": "ogg", "TELID": "2m0a"},
                {"filename": "b.fits.fz", "SITEID": "ogg", "TELID": "1m0a"},
            ],
        },
    )
    r = TestClient(app).get("/api/lco/archive/frames", params={"TELID": "2m0", "fuzzy_name": "1"})
    assert r.status_code == 200
    data = r.json()
    # `count` stays the archive's raw total; the local TELID filter dropping
    # a frame must not shrink it.
    assert data["count"] == 2
    assert len(data["results"]) == 1
    assert data["results"][0]["TELID"] == "2m0a"


def test_lco_archive_frames_groups_overnight_dataset_and_marks_existing(mock_db, monkeypatch):
    conn = sqlite3.connect(mock_db)
    conn.execute(
        "INSERT INTO frames (instrument, obsdate, ccd, filename, object) VALUES (?, ?, ?, ?, ?)",
        ("muscat3", "260101", 0, "ogg2m001-ep05-20260102-0001-e91.fits.fz", "WASP-12"),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        "muscat_db.lco.archive_search_all",
        lambda filters, *a, **kw: {
            "count": 2,
            "results": [
                {
                    "filename": "ogg2m001-ep05-20260102-0001-e91.fits.fz",
                    "OBJECT": "WASP-12",
                    "SITEID": "ogg",
                    "TELID": "2m0a",
                    "INSTRUME": "ep05",
                    "DATE_OBS": "2026-01-02T08:00:00Z",
                },
                {
                    "filename": "ogg2m001-ep05-20260102-0002-e91.fits.fz",
                    "OBJECT": "WASP-12",
                    "SITEID": "ogg",
                    "TELID": "2m0a",
                    "INSTRUME": "ep05",
                    "DATE_OBS": "2026-01-02T10:00:00Z",
                },
            ],
        },
    )

    r = TestClient(app).get(
        "/api/lco/archive/frames",
        params={"instrument": "muscat3", "OBJECT": "WASP-12", "limit": "10", "fuzzy_name": "1"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["dataset_count"] == 1
    assert data["results"][0]["dataset_date"] == "2026-01-01"
    assert data["results"][0]["dataset_id"] == data["results"][1]["dataset_id"]
    assert data["results"][0]["dataset_exists"] is True
    assert data["results"][0]["dataset_existing_count"] == 1
    assert data["results"][0]["dataset_frame_count"] == 2


def test_lco_archive_frames_same_date_same_target_same_site_stay_one_dataset(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_search_all",
        lambda filters, *a, **kw: {
            "count": 3,
            "results": [
                {
                    "filename": "lsc1m001-fa01-20260102-0001-e91.fits.fz",
                    "OBJECT": "WASP-12",
                    "SITEID": "lsc",
                    "TELID": "1m0a",
                    "INSTRUME": "fa01",
                    "DATE_OBS": "2026-01-02T01:00:00Z",
                },
                {
                    "filename": "lsc1m002-fa02-20260102-0002-e91.fits.fz",
                    "OBJECT": "WASP-12",
                    "SITEID": "lsc",
                    "TELID": "1m0b",
                    "INSTRUME": "fa02",
                    "DATE_OBS": "2026-01-02T02:00:00Z",
                },
                {
                    "filename": "lsc1m001-fa01-20260102-0003-e91.fits.fz",
                    "OBJECT": "WASP-12",
                    "SITEID": "lsc",
                    "TELID": "1m0a",
                    "INSTRUME": "fa01",
                    "DATE_OBS": "2026-01-02T09:00:00Z",
                },
            ],
        },
    )

    r = TestClient(app).get(
        "/api/lco/archive/frames",
        params={"instrument": "sinistro", "OBJECT": "WASP-12", "limit": "10", "fuzzy_name": "1"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["dataset_count"] == 1
    ids = {row["dataset_id"] for row in data["results"]}
    assert len(ids) == 1


def test_lco_archive_dataset_exists_matches_by_coordinates_not_name(mock_db):
    conn = sqlite3.connect(mock_db)
    conn.execute(
        "INSERT INTO frames (instrument, obsdate, ccd, filename, object, ra, declination) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("muscat3", "260101", 0, "ogg2m001-ep05-20260101-0009-e91.fits.fz", "Alias Target", "06:30:00", "+29:40:00"),
    )
    conn.commit()
    conn.close()

    out, n = _annotate_lco_archive_results(
        "muscat3",
        [
            {
                "filename": "ogg2m001-ep05-20260102-0001-e91.fits.fz",
                "OBJECT": "WASP-12",
                "SITEID": "ogg",
                "TELID": "2m0a",
                "INSTRUME": "ep05",
                "DATE_OBS": "2026-01-02T08:00:00Z",
                "RA": 97.5,
                "DEC": 29.6666667,
            }
        ],
    )
    assert n == 1
    assert out[0]["dataset_exists"] is True
    assert out[0]["dataset_existing_count"] == 1
    assert out[0]["dataset_matched_object"] == "Alias Target"


def test_lco_archive_download_per_file_results(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.download_frames",
        lambda frames, overwrite=False: [{"filename": "f.fits", "instrument": "muscat3", "status": "downloaded", "bytes": 1024}],
    )
    r = TestClient(app).post("/api/lco/archive/download", json={
        "frames": [{"filename": "ogg2m001-ep05-20260102-0001-e91.fits.fz", "SITEID": "ogg", "TELID": "2m0a", "url": "https://x/y", "DAY_OBS": "2026-01-01"}],
    })
    assert r.status_code == 200
    assert r.json()["results"][0]["status"] == "downloaded"
    assert r.json()["results"][0]["instrument"] == "muscat3"


def test_lco_archive_download_can_start_background_job(mock_db, monkeypatch):
    def fake_start(frames, overwrite=False, auto_ingest=False, user_name=None):
        assert overwrite is True
        assert auto_ingest is True
        assert user_name is None
        assert frames[0]["filename"] == "ogg2m001-ep05-20260102-0001-e91.fits.fz"
        return {
            "job_id": "job123",
            "state": "pending",
            "frames_total": 1,
            "frames_done": 0,
            "results": [],
            "started_at": 123.0,
            "finished_at": None,
            "error": None,
        }

    monkeypatch.setattr("muscat_db.lco.start_archive_download", fake_start)
    monkeypatch.setattr("muscat_db.web._persist_lco_archive_download_row", lambda _row: None)
    r = TestClient(app).post("/api/lco/archive/download", json={
        "background": True,
        "overwrite": True,
        "frames": [{"filename": "ogg2m001-ep05-20260102-0001-e91.fits.fz", "SITEID": "ogg", "TELID": "2m0a"}],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["job_id"] == "job123"
    assert body["state"] == "pending"
    assert body["frames_done"] == 0


def test_lco_archive_download_status_endpoint(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_download_status",
        lambda job_id: {
            "job_id": job_id,
            "state": "done",
            "frames_total": 1,
            "frames_done": 1,
            "results": [{"filename": "f.fits", "status": "downloaded"}],
            "started_at": 123.0,
            "finished_at": 124.0,
            "error": None,
        },
    )
    r = TestClient(app).get("/api/lco/archive/download/job123")
    assert r.status_code == 200
    assert r.json()["state"] == "done"
    assert r.json()["results"][0]["filename"] == "f.fits"


def test_lco_archive_download_status_endpoint_persists_done_job(mock_db, monkeypatch):
    monkeypatch.setattr(
        "muscat_db.lco.archive_download_status",
        lambda job_id: {
            "job_id": job_id,
            "state": "done",
            "frames_total": 2,
            "frames_done": 2,
            "phase": "done",
            "funpack_total": 2,
            "funpack_done": 2,
            "results": [],
            "funpack_results": [{"status": "unpacked"}, {"status": "exists"}],
            "instruments": ["muscat3"],
            "obsdates": ["260102"],
            "objects": ["WASP-12"],
            "dest_dirs": ["/data/MuSCAT3/260102"],
            "started_at": 1700000000.0,
            "finished_at": 1700000010.0,
            "error": None,
            "photometry_url": "/photometry?inst=muscat3&date=260102&target=WASP-12",
        },
    )

    r = TestClient(app).get("/api/lco/archive/download/abc123")

    assert r.status_code == 200
    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [])
    refreshed = TestClient(app).get("/jobs")
    assert "🔭" in refreshed.text
    assert "/photometry?inst=muscat3" in refreshed.text
    assert 'data-key="lco_archive_download:abc123"' in refreshed.text


def test_lco_schedule_page_has_obs_column_constraints_plotly_and_persistence():
    page = TestClient(app).get("/lco/schedule").text
    # Observability column + filter.
    assert re.search(r"<th>Transit obs\s*<", page)
    assert "<th>Visibility</th>" in page
    assert 'id="win-filter"' in page
    # Configurable constraints and coordinates.
    assert 'id="sch-obs-airmass"' in page and 'id="sch-twilight"' in page and 'id="sch-moon-sep"' in page
    assert 'id="sch-coords"' in page
    # Inline astropy figure drawn with Plotly.
    assert "plotly-2.24.1" in page and 'id="vis-plot"' in page and "/api/lco/visibility" in page
    # Dynamic cross-check link to the LCO-generated visibility PNG (target/date-specific).
    assert "visibility.lco.global/visibility.png" in page
    assert 'id="lco-vis-link"' in page and 'target="_blank"' in page
    # Schedule state persists across reloads.
    assert "lco:schedule:options" in page and "lco:schedule:state" in page


def test_lco_archive_page_has_archive_persistence():
    page = TestClient(app).get("/lco/archive").text
    assert "Search LCO Archive" in page and "Download selected" in page
    assert "lco:archive:options" in page and "lco:archive:state" in page
    assert "Save under instrument" not in page


def test_lco_archive_download_rejects_unknown_inferred_instrument(mock_db):
    r = TestClient(app).post("/api/lco/archive/download",
                             json={"frames": [{"filename": "mystery.fits", "url": "https://x/y", "DAY_OBS": "2026-01-01"}]})
    assert r.status_code == 200
    assert r.json()["results"][0]["status"] == "error"
    assert "infer destination instrument" in r.json()["results"][0]["error"]


def test_lco_windows_source_nasa_uses_nasa_catalog(monkeypatch):
    called = {}
    def fake_nasa(target):
        called["nasa"] = True
        return {"b": {"t0": 2459000.5, "period": 1.09, "duration": 3.0}}
    monkeypatch.setattr("muscat_db.web._query_target_planets_nasa", fake_nasa)
    monkeypatch.setattr("muscat_db.web._query_target_planets_toi",
                        lambda t: pytest.fail("TOI must not be queried for source=nasa"))
    r = TestClient(app).post("/api/lco/windows", json={
        "target": "X", "planet": "b", "source": "nasa",
        "range_start": "2026-01-01", "range_end": "2026-01-05",
    })
    assert r.status_code == 200 and r.json()["ok"]
    assert called.get("nasa") and r.json()["duration"] == 3.0


@pytest.mark.parametrize("source", ["linear", "dataset_0"])
def test_lco_windows_fit_sources_require_prefetched_ephemeris(source):
    # The linear fit and individual datasets are resolved client-side; without
    # t0/period the endpoint must guide the user to Fetch first rather than
    # silently falling back to a catalog.
    r = TestClient(app).post("/api/lco/windows", json={
        "target": "X", "planet": "b", "source": source,
        "range_start": "2026-01-01", "range_end": "2026-01-05",
    })
    assert r.status_code == 400
    assert "fetch ephemeris" in r.json()["error"].lower()


def test_lco_windows_explicit_t0_period_bypasses_source(monkeypatch):
    monkeypatch.setattr("muscat_db.web._query_target_planets_catalog",
                        lambda t: pytest.fail("catalog must not be queried when t0/period given"))
    r = TestClient(app).post("/api/lco/windows", json={
        "t0": 2459000.5, "period": 2.0, "duration": 2.0, "source": "linear",
        "range_start": "2026-01-01", "range_end": "2026-01-10",
    })
    assert r.status_code == 200 and r.json()["ok"]
    assert len(r.json()["windows"]) >= 1


# --------------------------------------------------------------------------- #
# Transit observability (astropy) + visibility plot endpoint
# --------------------------------------------------------------------------- #


def test_lco_windows_attaches_observability(monkeypatch):
    monkeypatch.setattr(
        "muscat_db.web._query_target_planets_catalog",
        lambda target: {"b": {"t0": 2461080.0, "period": 1.0, "duration": 2.5}},
    )
    r = TestClient(app).post("/api/lco/windows", json={
        "target": "X", "planet": "b", "source": "catalog", "kind": "muscat",
        "ra": 97.64, "dec": 29.67, "range_start": "2026-03-15", "range_end": "2026-03-18",
        "obs_airmass": 2.0, "twilight": "nautical", "moon_sep_min": 30,
    })
    assert r.status_code == 200
    wins = r.json()["windows"]
    assert wins and all("observability" in w for w in wins)
    for w in wins:
        assert w["observability"]["rating"] in ("full", "partial", "none")
        # Every transit carries its booking plans (possibly none).
        assert isinstance(w["observability"]["plans"], list)
        for plan in w["observability"]["plans"]:
            assert plan["type"] in ("single", "either", "relay")


def test_lco_windows_omits_observability_without_radec(monkeypatch):
    monkeypatch.setattr(
        "muscat_db.web._query_target_planets_catalog",
        lambda target: {"b": {"t0": 2461080.0, "period": 1.0, "duration": 2.5}},
    )
    r = TestClient(app).post("/api/lco/windows", json={
        "target": "X", "planet": "b", "source": "catalog",
        "range_start": "2026-03-15", "range_end": "2026-03-17",
    })
    assert r.status_code == 200
    assert all("observability" not in w for w in r.json()["windows"])


def test_lco_windows_degrades_gracefully_on_obs_error(monkeypatch):
    monkeypatch.setattr(
        "muscat_db.web._query_target_planets_catalog",
        lambda target: {"b": {"t0": 2461080.0, "period": 1.0, "duration": 2.5}},
    )

    def boom(*a, **k):
        raise RuntimeError("astropy exploded")

    monkeypatch.setattr("muscat_db.transit_obs.classify_transits", boom)
    r = TestClient(app).post("/api/lco/windows", json={
        "target": "X", "planet": "b", "source": "catalog", "kind": "muscat",
        "ra": 97.64, "dec": 29.67, "range_start": "2026-03-15", "range_end": "2026-03-17",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["windows"] and "obs_error" in body  # windows still returned


def test_lco_visibility_endpoint_returns_series():
    r = TestClient(app).get("/api/lco/visibility", params={
        "ra": 97.64, "dec": 29.67, "mid": "2026-03-15T10:00:00",
        "duration": 2.5, "site": "ogg", "obs_airmass": 2.0,
        "twilight": "nautical", "moon_sep_min": 30,
    })
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] and d["site"] == "ogg"
    n = len(d["times"])
    assert n > 100 and len(d["target_alt"]) == n and len(d["moon_alt"]) == n
    assert d["ingress"] < d["egress"] and d["alt_limit"] == 30.0


def test_lco_visibility_endpoint_rejects_unknown_site():
    r = TestClient(app).get("/api/lco/visibility", params={
        "ra": 97.64, "dec": 29.67, "mid": "2026-03-15T10:00:00",
        "duration": 2.5, "site": "jwst",
    })
    assert r.status_code == 400
    assert "site" in r.json()["error"].lower()


# --------------------------- TOI page: Boyle2026 merge ------------------------

def _boyle_cat_data(tics):
    """Minimal TOI cat_data with just the tic column (all _merge_boyle_columns needs)."""
    return {"tic": tics}


def test_merge_boyle_columns_joins_by_tic_id(monkeypatch):
    from muscat_db import catalog, web
    cols = {k: [] for k, _ in web._BOYLE_COLUMNS}
    cols["ruwe"] = [1.5, 2.5]
    cols["non_single_star"] = [0, 1]
    cols["adopted_period"] = [3.25, None]
    cols["adopted_period_unc"] = [0.04, None]
    cols["flag_multiple_periods"] = [0, 1]
    cols["flag_possible_binary"] = [1, 0]
    cols["final_n_contams"] = [0.0, 2.0]
    cols["flag_doubled_period"] = [0, 0]
    cols["n_secs"] = [2, 5]
    cols["n_sec_ratio"] = [1.0, 0.5]
    cols["median_amplitude"] = [0.94, 1.7]
    cols["sectors"] = ["38,65", "1,2"]
    cols["sector_periods"] = ["3.25,3.28", "9.9,9.8"]
    # _merge_boyle_columns now lives in muscat_db.catalog and reads
    # _load_boyle_catalog from that module's own globals, so the monkeypatch
    # must target catalog, not the web.py alias.
    monkeypatch.setattr(catalog, "_load_boyle_catalog", lambda: (cols, {358: 0, 529: 1}))

    merged, n = web._merge_boyle_columns(_boyle_cat_data(["358", "999", "TIC 529"]))
    assert n == 2
    assert merged["ruwe"] == [1.5, None, 2.5]           # row 1 unmatched -> None
    assert merged["flag_possible_binary"] == [1, None, 0]
    assert merged["sectors"] == ["38,65", "", "1,2"]    # string columns default ""
    assert merged["adopted_period"] == [3.25, None, None]


def test_merge_boyle_columns_degrades_without_catalog(monkeypatch, tmp_path):
    from muscat_db import catalog, web
    monkeypatch.setattr(catalog, "_BOYLE_PATH", tmp_path / "missing.feather")
    web._boyle_cache.clear()
    merged, n = web._merge_boyle_columns(_boyle_cat_data(["358", ""]))
    assert n == 0
    assert merged["ruwe"] == [None, None]
    assert merged["sectors"] == ["", ""]


def test_harps_coord_membership_matches_by_coordinate(monkeypatch):
    from muscat_db import catalog, web
    monkeypatch.setattr(catalog, "_HARPS_MATCH_ARCSEC", 5.0)
    monkeypatch.setattr(catalog, "_load_harps_coords", lambda: ([(10.0, -20.0)], "2026-07-08"))
    flags, n = web._harps_coord_membership({
        "ra": [10.0, 10.01, None],
        "dec": [-20.0, -20.0, -20.0],
    })
    assert flags == [1, 0, 0]
    assert n == 1


def test_harps_rvbank_rows_read_from_local_zip(monkeypatch, tmp_path):
    from muscat_db import catalog, web
    csv_text = (
        "target,ra,dec,BJD,RV_mlc_nzp\n"
        "HD209458,330.794883,18.884319,2451000.123456789,-2.5000001\n"
        "Other,10.0,-20.0,2451001.0,7.0\n"
    )
    zip_path = tmp_path / "HARPS_RVBank_ver02.csv.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("HARPS_RVBank_ver02.csv", csv_text)

    monkeypatch.setattr(catalog, "_HARPS_RVBANK_PATH", tmp_path / "missing.csv")
    monkeypatch.setattr(catalog, "_HARPS_RVBANK_ZIP_PATH", zip_path)
    monkeypatch.setattr(catalog, "_HARPS_TARGETS_PATH", tmp_path / "missing_targets.csv")
    web._harps_cache.clear()

    res = catalog._query_harps_rvbank_rows(
        coords=[],
        matching_targets=[{"target": "HD209458", "ra": 330.794883, "dec": 18.884319, "n_rv": 1}],
        max_rows=10,
    )
    assert res["source_kind"] == "local"
    assert res["total_rows"] == 1
    assert res["columns"] == ["target", "ra", "dec", "BJD", "RV_mlc_nzp"]
    assert res["rows"][0]["BJD"] == "2451000.123457"
    assert res["rows"][0]["RV_mlc_nzp"] == "-2.5"


def test_harps_rvbank_rows_fall_back_to_online_stream(monkeypatch, tmp_path):
    import httpx
    from muscat_db import catalog, web

    csv_text = (
        "target,ra,dec,BJD,RV_mlc_nzp\n"
        "HD209458,330.794883,18.884319,2451000.5,-3.25\n"
    )
    monkeypatch.setattr(catalog, "_HARPS_RVBANK_PATH", tmp_path / "missing.csv")
    monkeypatch.setattr(catalog, "_HARPS_RVBANK_ZIP_PATH", tmp_path / "missing.csv.zip")
    monkeypatch.setattr(catalog, "_HARPS_TARGETS_PATH", tmp_path / "missing_targets.csv")
    monkeypatch.setattr(catalog, "_HARPS_RVBANK_URL", "https://example.invalid/HARPS_RVBank_ver02.csv")
    monkeypatch.setattr(
        catalog,
        "_sync_get",
        lambda url, **kw: httpx.Response(200, text=csv_text, request=httpx.Request("GET", url)),
    )
    web._harps_cache.clear()

    res = catalog._query_harps_rvbank_rows(
        coords=[(330.794883, 18.884319)],
        matching_targets=[],
        max_rows=10,
    )
    assert res["source_kind"] == "online"
    assert res["source"] == "https://example.invalid/HARPS_RVBank_ver02.csv"
    assert res["total_rows"] == 1
    assert res["rows"][0]["target"] == "HD209458"
    assert res["rows"][0]["RV_mlc_nzp"] == "-3.25"


def test_harps_target_lookup_uses_toi_catalog_coords(monkeypatch):
    from muscat_db import catalog, web

    monkeypatch.setattr(catalog, "_HARPS_MATCH_ARCSEC", 5.0)
    monkeypatch.setattr(
        catalog,
        "_load_harps_targets",
        lambda: ([{"target": "GJ3473", "ra": 120.592808, "dec": 3.33695, "n_rv": 32}], "2026-07-08"),
    )
    monkeypatch.setattr(
        catalog,
        "_load_toi_catalog",
        lambda: {
            "data": {
                "toi": ["488.01"],
                "tic": ["452866790"],
                "name": ["TOI-488.01"],
                "ra": [120.593607],
                "dec": [3.337163],
            },
            "n": 1,
            "updated": "2026-07-01",
        },
    )
    monkeypatch.setattr(
        catalog,
        "_load_nexsci_catalog",
        lambda: {"data": _nexsci_cat_data([], [], []), "n": 0, "updated": "2026-07-01"},
    )
    captured = {}

    def fake_query(coords, matches, max_rows=None):
        captured["coords"] = coords
        captured["matches"] = matches
        return {
            "columns": ["target"],
            "rows": [{"target": "GJ3473"}],
            "total_rows": 1,
            "display_rows": 1,
            "truncated": False,
            "matched_targets": matches,
            "source_kind": "local",
            "source": "fake",
            "error": "",
        }

    monkeypatch.setattr(catalog, "_query_harps_rvbank_rows", fake_query)

    # Header pointing centre (8:03:21 = 120.8375 deg) is supplied but should be
    # ignored: the catalog coord is a higher-priority tier and resolves the match.
    result = web._harps_data_for_target(
        "TOI00488",
        [{"ra": "8:03:21", "dec": "+3:20:46"}],
    )

    assert result["total_rows"] == 1
    assert captured["matches"][0]["target"] == "GJ3473"
    assert (120.593607, 3.337163) in captured["coords"]
    # Header centre is a last resort, so it is not consulted once the catalog hits.
    assert all(abs(ra - 120.8375) > 1e-6 for ra, _ in captured["coords"])


def test_harps_target_lookup_falls_back_to_header_center(monkeypatch):
    """Catalog miss + SIMBAD miss → the header pointing centre is used."""
    from muscat_db import catalog, web

    monkeypatch.setattr(catalog, "_HARPS_MATCH_ARCSEC", 5.0)
    monkeypatch.setattr(
        catalog,
        "_load_harps_targets",
        lambda: ([{"target": "GJ3473", "ra": 120.592808, "dec": 3.33695, "n_rv": 32}], "2026-07-08"),
    )
    # Target resolves in neither catalog nor SIMBAD.
    monkeypatch.setattr(catalog, "_target_catalog_coord_candidates", lambda name: [])
    monkeypatch.setattr(catalog, "_resolve_archive_coords", lambda name: None)

    captured = {}

    def fake_query(coords, matches, max_rows=None):
        captured["coords"] = coords
        captured["matches"] = matches
        return {
            "columns": ["target"],
            "rows": [{"target": "GJ3473"}],
            "total_rows": 1,
            "display_rows": 1,
            "truncated": False,
            "matched_targets": matches,
            "source_kind": "local",
            "source": "fake",
            "error": "",
        }

    monkeypatch.setattr(catalog, "_query_harps_rvbank_rows", fake_query)

    # Header centre sits on GJ3473 → matched only because it is the last resort.
    result = web._harps_data_for_target(
        "GJ3473",
        [{"ra": 120.592808, "dec": 3.33695}],
    )

    assert result["total_rows"] == 1
    assert captured["matches"][0]["target"] == "GJ3473"
    assert (120.592808, 3.33695) in captured["coords"]


def test_nasa_confirmed_toi_membership_matches_tic_and_period(monkeypatch):
    from muscat_db import catalog, web

    monkeypatch.setattr(catalog, "_TOI_CONFIRMED_PERIOD_REL_TOL", 0.01)
    monkeypatch.setattr(catalog, "_TOI_CONFIRMED_PERIOD_ABS_TOL_D", 0.001)
    monkeypatch.setattr(
        catalog,
        "_load_nexsci_catalog",
        lambda: {
            "data": {
                "name": ["TOI-100 b", "TOI-200 b"],
                "tic": ["TIC 12345", "TIC 12345"],
                "period": [10.001, 30.0],
            },
            "n": 2,
            "updated": "2026-07-01",
        },
    )

    confirmed, planet_names, n = web._nasa_confirmed_toi_membership({
        "toi": ["100.01", "101.01"],
        "tic": ["12345", "12345"],
        "name": ["TOI-100.01", "TOI-101.01"],
        "period": [10.0, 20.0],
    })

    assert confirmed == [1, 0]
    assert planet_names == ["TOI-100 b", ""]
    assert n == 1


def test_toi_page_includes_boyle_payload(monkeypatch):
    from muscat_db import catalog, web
    cols = {k: [None] for k, _ in web._BOYLE_COLUMNS}
    cols["ruwe"] = [1.01]
    cols["sectors"] = ["38,65"]
    cols["sector_periods"] = ["2.19,2.19"]
    monkeypatch.setattr(catalog, "_load_boyle_catalog", lambda: (cols, {50365310: 0}))
    monkeypatch.setattr(catalog, "_load_harps_coords", lambda: ([(10.0, -20.0)], "2026-07-08"))
    monkeypatch.setattr(
        catalog,
        "_load_nexsci_catalog",
        lambda: {
            "data": {
                "name": ["TOI-100 b"],
                "tic": ["TIC 50365310"],
                "period": [1.0001],
            },
            "n": 1,
            "updated": "2026-07-01",
        },
    )
    monkeypatch.setattr(web, "_load_toi_catalog", lambda: {
        "data": {
            "toi": ["100.01"], "tic": ["50365310"], "name": [""], "disp": ["PC"],
            "period": [1.0], "duration": [2.0], "depth": [500.0], "radius": [1.2],
            "teq": [900.0], "insol": [10.0], "tmag": [9.5], "steff": [5000.0],
            "srad": [0.9], "dist": [50.0], "ra": [10.0], "dec": [-20.0],
            "period_err": [None], "duration_err": [None], "depth_err": [None],
            "radius_err": [None], "tmag_err": [None], "steff_err": [None],
            "srad_err": [None], "dist_err": [None],
        },
        "n": 1, "updated": "2026-07-01",
    })
    r = TestClient(app).get("/toi")
    assert r.status_code == 200
    assert '"ruwe":[1.01]' in r.text
    assert '"sector_periods":["2.19,2.19"]' in r.text
    assert "Boyle2026" in r.text
    # Fast-rotator (P_rot < 10 d) filter chip and its Boyle+2026 provenance note.
    # The filter itself runs client-side, but the chip markup, the note element,
    # and the arXiv citation link are rendered server-side and must be present.
    assert 'data-group="rot"' in r.text
    assert 'data-key="fast"' in r.text
    assert 'id="toi-rot-note"' in r.text
    assert "arxiv.org/abs/2603.05586" in r.text
    # "In muscat-db" membership filter chip.
    assert 'data-group="indb"' in r.text
    # HARPS RVBank coordinate match payload and filter chip.
    assert '"has_harps_rv":[1]' in r.text
    assert 'data-group="harps"' in r.text
    assert 'has HARPS RV' in r.text
    # NASA confirmed-planet overlay from the local PSCompPars/NExScI catalog.
    assert '"nasa_confirmed":[1]' in r.text
    assert '"nasa_planet_name":["TOI-100 b"]' in r.text
    assert 'data-group="nasa"' in r.text
    assert 'NASA confirmed' in r.text


def test_toi_decorated_db_target_uses_canonical_link_and_dataset(mock_db, monkeypatch):
    from muscat_db import web

    raw_object = "TOI-179b_231015 J025710-560913"
    with sqlite3.connect(mock_db) as conn:
        conn.execute(
            """INSERT INTO targets
               (object, n_dates, n_frames, instruments, dates, inst_dates,
                filters, total_exptime, is_identified, phot_status, fit_status)
               VALUES (?, 1, 5609, 'muscat4', '231015', 'muscat4:231015',
                       'gp,rp,ip,zs', 36216, 1, 'none', 'none')""",
            (raw_object,),
        )
        conn.execute(
            """INSERT INTO summaries
               (instrument, obsdate, ccd, object, nframes, filter)
               VALUES ('muscat4', '231015', 1, ?, 5609, 'gp')""",
            (raw_object,),
        )

    web._toi_db_cache.clear()
    cat_data = {
        "toi": ["179.01"],
        "tic": ["207141131"],
        "name": ["TOI-179.01"],
    }
    indb, target_names = web._toi_db_membership(cat_data, mock_db)
    assert indb == [1]
    assert target_names == ["TOI179"]

    datasets, _last_updated = web._get_datasets_for_normalized_target(mock_db, "TOI179")
    assert [(d["object"], d["date"], d["instrument"]) for d in datasets] == [
        (raw_object, "231015", "muscat4")
    ]

    # The homepage uses the same normalizer for its target link.
    web._index_cache.clear()
    homepage = TestClient(app).get("/targets")
    assert homepage.status_code == 200
    assert 'data-norm-name="TOI179"' in homepage.text
    assert 'href="/target?name=TOI179"' in homepage.text


def test_get_datasets_includes_proposal_id(mock_db):
    """Issue #144: the per-dataset row on /target must surface which LCO
    proposal a night was observed under, for admin visibility ahead of any
    access gating."""
    from muscat_db import web

    with sqlite3.connect(mock_db) as conn:
        conn.execute(
            """INSERT INTO targets
               (object, n_dates, n_frames, instruments, dates, inst_dates,
                filters, total_exptime, is_identified, phot_status, fit_status)
               VALUES ('WASP-10', 1, 100, 'muscat3', '260101', 'muscat3:260101',
                       'gp', 1000, 1, 'none', 'none')"""
        )
        conn.execute(
            """INSERT INTO summaries
               (instrument, obsdate, ccd, object, nframes, filter, proposal_id)
               VALUES ('muscat3', '260101', 0, 'WASP-10', 50, 'gp', 'KEY2026B-001')"""
        )
        conn.execute(
            """INSERT INTO summaries
               (instrument, obsdate, ccd, object, nframes, filter, proposal_id)
               VALUES ('muscat3', '260101', 1, 'WASP-10', 50, 'gp', 'KEY2026B-001')"""
        )

    datasets, _ = web._get_datasets_for_normalized_target(mock_db, "WASP10")
    assert len(datasets) == 1
    assert datasets[0]["proposal_id"] == "KEY2026B-001"


def test_target_page_renders_propid_column(mock_db, monkeypatch):
    """The rendered /target page must show the PROPID column header and a
    dataset's proposal_id, and fall back to an em dash when absent (e.g.
    muscat/muscat2, which carry no PROPID)."""
    from muscat_db import web
    web._index_cache.clear()
    monkeypatch.setattr(
        web,
        "_get_datasets_for_normalized_target",
        lambda _db, norm_name, _denied=frozenset(): ([
            {
                "object": "WASP-10", "date": "260101", "instrument": "muscat3",
                "filters": ["gp"],
                "filter_chips": [{"label": "gp", "color": "g", "narrow": False}],
                "airmass_min": 1.1, "airmass_max": 1.3, "n_frames": 100,
                "ra": "23:03:10", "dec": "+31:07:32",
                "phot": "none", "fit": "none", "note": "",
                "proposal_id": "KEY2026B-001",
            },
            {
                "object": "WASP-10", "date": "260102", "instrument": "muscat",
                "filters": ["g"],
                "filter_chips": [{"label": "g", "color": "g", "narrow": False}],
                "airmass_min": 1.1, "airmass_max": 1.3, "n_frames": 50,
                "ra": "23:03:10", "dec": "+31:07:32",
                "phot": "none", "fit": "none", "note": "",
                "proposal_id": "",
            },
        ], "2026-07-01"),
    )

    r = TestClient(app).get("/target?name=WASP10")

    assert r.status_code == 200
    html = r.text
    assert re.search(r'<th data-sort-attr="propid">PROPID\b', html)
    assert 'data-col="propid"' in html
    assert 'data-propid="KEY2026B-001"' in html
    assert '<td class="mono">KEY2026B-001</td>' in html
    assert 'data-propid=""' in html
    assert '<td class="mono">—</td>' in html


def _nexsci_cat_data(names, hosts, tics):
    """Build a full nexsci column dict (all keys the loader produces) with the
    given string columns and null numerics, for monkeypatching the loader."""
    from muscat_db.web import _NEXSCI_COLUMNS
    n = len(names)
    data = {}
    for _, key, kind in _NEXSCI_COLUMNS:
        if kind == "f":
            data[key] = [None] * n
        else:
            data[key] = [""] * n
    data["name"] = list(names)
    data["host"] = list(hosts)
    data["tic"] = list(tics)
    return data


def test_nexsci_page_renders_with_payload_and_archive_link(mock_db, monkeypatch):
    from muscat_db import catalog, web
    web._toi_db_cache.clear()
    data = _nexsci_cat_data(
        ["TOI-2000 b", "Kepler-999 b"],
        ["TOI-2000", "Kepler-999"],
        ["TIC 273875149", "TIC 999999999"],
    )
    data["method"] = ["Transit", "Radial Velocity"]
    data["radius"] = [2.5, 11.0]
    data["period"] = [3.1, 400.0]
    data["ra"] = [20.0, 30.0]
    data["dec"] = [-10.0, -5.0]
    # nexsci_page() calls _harps_coord_membership() directly (which now lives
    # in muscat_db.catalog and reads _load_harps_coords from that module's own
    # globals), so this monkeypatch must target catalog, not the web.py alias.
    monkeypatch.setattr(catalog, "_load_harps_coords", lambda: ([(20.0, -10.0)], "2026-07-08"))
    monkeypatch.setattr(web, "_load_spectra_targets", lambda: {"TOI-2000 b"})
    monkeypatch.setattr(
        web, "_load_nexsci_catalog", lambda: {"data": data, "n": 2, "updated": "2026-07-05"}
    )
    r = TestClient(app).get("/nexsci")
    assert r.status_code == 200
    # Column-oriented JSON payload is embedded verbatim.
    assert '"name":["TOI-2000 b","Kepler-999 b"]' in r.text
    # Empty targets table -> nothing is in muscat-db.
    assert '"indb":[0,0]' in r.text
    assert '"has_harps_rv":[1,0]' in r.text
    assert '"has_spectra":[1,0]' in r.text
    assert 'data-key="harps"' in r.text
    assert 'has HARPS RV' in r.text
    assert 'data-key="spectra"' in r.text
    assert 'has time-series spectra' in r.text
    # Archive-overview fallback URL prefix is present in the page JS.
    assert "exoplanetarchive.ipac.caltech.edu/overview/" in r.text
    # Nav link renders beside TOI.
    assert 'href="/nexsci"' in r.text


def test_nexsci_nav_link_present_on_other_pages(mock_db):
    body = TestClient(app).get("/obs").text
    assert 'href="/nexsci"' in body
    assert "NExScI" in body


def test_nexsci_db_membership_matches_tic_and_host(mock_db):
    from muscat_db import web
    web._toi_db_cache.clear()
    conn = sqlite3.connect(mock_db)
    conn.executemany(
        "INSERT INTO targets (object, n_dates, n_frames, is_identified, phot_status, fit_status)"
        " VALUES (?, 0, 0, 1, 'none', 'none')",
        [("TIC 12345",), ("TOI-2000",)],
    )
    conn.commit()
    conn.close()
    data = _nexsci_cat_data(
        ["Foo b", "TOI-2000 b", "Bar c"],
        ["Foo", "TOI-2000", "Bar"],
        ["TIC 12345", "", "TIC 777"],
    )
    indb, tname = web._nexsci_db_membership(data, mock_db)
    # row0 matched by TIC, row1 by normalized host name, row2 not in DB.
    assert indb == [1, 1, 0]
    assert tname == ["TIC12345", "TOI2000", ""]


def test_photometry_page_links_to_fov_after_obslog(mock_db, monkeypatch, tmp_path):
    from muscat_db import web

    empty_outputs = {
        "has_any": False,
        "summary": {},
        "summary_items": [],
        "bands": {},
        "sites": [],
        "modes": [],
        "masters": [],
        "npz": None,
        "log": None,
        "ref_header": None,
        "ref_selection": None,
        "site": "",
        "mode": "",
    }
    monkeypatch.setattr(web.phot, "list_photometry_runs", lambda inst, date, target: ([], {}))
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: empty_outputs)
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)

    r = TestClient(app).get("/photometry?inst=muscat3&date=260101&target=TOI-488.01")

    assert r.status_code == 200
    html = r.text
    obslog_i = html.index("Show Obslog")
    fov_i = html.index("Show FOV")
    assert obslog_i < fov_i
    assert (
        'href="/fov?inst=muscat3&target=TOI-488.01" '
        'target="_blank" rel="noopener"'
    ) in html


def _stub_empty_photometry(monkeypatch, tmp_path):
    from muscat_db import web

    monkeypatch.setattr(web.phot, "list_photometry_runs", lambda inst, date, target: ([], {}))
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: web.phot.empty_outputs())
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)


def _insert_frames(db_path, rows):
    conn = sqlite3.connect(db_path)
    conn.executemany(
        "INSERT INTO frames (instrument, obsdate, ccd, filename, object, jd_start, request_id)"
        " VALUES (?, ?, 0, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_photometry_page_links_each_lco_request(mock_db, monkeypatch, tmp_path):
    """Issue #521: a reduction spanning two LCO requests links both, in order,
    after Show FOV."""
    _stub_empty_photometry(monkeypatch, tmp_path)
    _insert_frames(mock_db, [
        ("muscat3", "261201", "f1", "TOI-6109", 1.0, 4236675),
        ("muscat3", "261201", "f2", "TOI-6109", 2.0, 4236702),
    ])

    r = TestClient(app).get("/photometry?inst=muscat3&date=261201&target=TOI-6109")

    assert r.status_code == 200
    html = r.text
    first = html.index('href="https://observe.lco.global/requests/4236675" target="_blank" rel="noopener"')
    second = html.index('href="https://observe.lco.global/requests/4236702" target="_blank" rel="noopener"')
    assert html.index("Show FOV") < first < second
    assert ">LCO request #4236675</a>" in html
    assert ">#4236702</a>" in html


def test_photometry_page_has_no_lco_request_link_without_request_id(mock_db, monkeypatch, tmp_path):
    _stub_empty_photometry(monkeypatch, tmp_path)
    _insert_frames(mock_db, [("muscat2", "261201", "f1", "TOI-6109", 1.0, None)])

    r = TestClient(app).get("/photometry?inst=muscat2&date=261201&target=TOI-6109")

    assert r.status_code == 200
    assert "observe.lco.global/requests" not in r.text
    assert "LCO request" not in r.text


def test_jd_to_utc_minute_rounds_and_formats():
    from muscat_db.web import _jd_to_utc_minute

    # 2461263.54 JD = 2026-08-11 00:57:36 UTC -> rounds up to :58
    assert _jd_to_utc_minute(2461263.54) == "2026-08-11 00:58 UTC"
    # 2461263.539 JD = 2026-08-11 00:56:10 UTC -> rounds down (stays :56)
    assert _jd_to_utc_minute(2461263.539) == "2026-08-11 00:56 UTC"
    # exact Unix epoch
    assert _jd_to_utc_minute(2440587.5) == "1970-01-01 00:00 UTC"


def test_photometry_page_jd_slider_reflects_data_span(mock_db, monkeypatch, tmp_path):
    """The exclude_after_jd/exclude_before_jd range sliders must be bounded by
    the target's actual frame JD span, converted from frames.jd_start's
    truncated-JD storage ("JD - 2450000", see scanner.py) back to the full JD
    --exclude_after_jd/--exclude_before_jd (and prose2's header_jd()) expect."""
    from muscat_db import web

    conn = sqlite3.connect(mock_db)
    for i, jd_trunc in enumerate([781.123456, 781.400000, 781.654321]):
        conn.execute(
            "INSERT INTO frames (instrument, obsdate, ccd, filename, object, jd_start, ut_start, "
            "exptime, read_mode, filter, ra, declination, airmass, focus, pa) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("muscat3", "260101", 0, f"frame{i}", "TOI-1", jd_trunc, "00:00:00",
             30.0, "high", "gp", "", "", 1.0, 0.0, 0.0),
        )
    conn.commit()
    conn.close()

    empty_outputs = {
        "has_any": False, "summary": {}, "summary_items": [], "bands": {},
        "sites": [], "modes": [], "masters": [], "npz": None, "log": None,
        "ref_header": None, "ref_selection": None, "site": "", "mode": "",
    }
    monkeypatch.setattr(web.phot, "list_photometry_runs", lambda inst, date, target: ([], {}))
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: empty_outputs)
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)

    r = TestClient(app).get("/photometry?inst=muscat3&date=260101&target=TOI-1")

    assert r.status_code == 200
    html = r.text
    assert 'id="jdslider-exclude_after_jd" min="2450781.123456" max="2450781.654321"' in html
    assert 'id="jdslider-exclude_before_jd" min="2450781.123456" max="2450781.654321"' in html
    # after-slider defaults to the span's max (excludes nothing until dragged
    # inward); before-slider defaults to the span's min, symmetrically
    assert 'id="jdslider-exclude_after_jd"' in html and 'value="2450781.654321"' in html
    assert 'id="jdslider-exclude_before_jd"' in html and 'value="2450781.123456"' in html
    # labels and the 'data spans' hint are UTC (to the nearest minute), not
    # a second raw-JD readout duplicating the slider's own min/max attributes
    assert 'id="jdslider-exclude_after_jd-label" style="white-space:nowrap;">1997-11-29 03:42 UTC<' in html
    assert 'id="jdslider-exclude_before_jd-label" style="white-space:nowrap;">1997-11-28 14:58 UTC<' in html
    assert "data spans 1997-11-28 14:58 UTC–1997-11-29 03:42 UTC" in html


def test_photometry_page_no_jd_slider_without_frame_data(mock_db, monkeypatch, tmp_path):
    """No frames scanned yet (or a degenerate single-JD span) -> no slider,
    plain text inputs only -- must not render a broken/zero-width control."""
    from muscat_db import web

    empty_outputs = {
        "has_any": False, "summary": {}, "summary_items": [], "bands": {},
        "sites": [], "modes": [], "masters": [], "npz": None, "log": None,
        "ref_header": None, "ref_selection": None, "site": "", "mode": "",
    }
    monkeypatch.setattr(web.phot, "list_photometry_runs", lambda inst, date, target: ([], {}))
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: empty_outputs)
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)

    r = TestClient(app).get("/photometry?inst=muscat3&date=260101&target=TOI-1")

    assert r.status_code == 200
    assert "jdslider-exclude_after_jd" not in r.text
    assert 'id="opt-exclude_after_jd"' in r.text


def test_photometry_page_no_jd_slider_for_single_jd_span(mock_db, monkeypatch, tmp_path):
    """Frames exist but all share one jd_start, so min == max. The slider
    would have zero width and both cutoffs would pin to the same instant, so
    the page falls back to the plain text inputs exactly as it does with no
    frames at all. This is the has-rows half of the degenerate-span guard."""
    from muscat_db import web

    conn = sqlite3.connect(mock_db)
    for i in range(3):
        conn.execute(
            "INSERT INTO frames (instrument, obsdate, ccd, filename, object, jd_start, ut_start, "
            "exptime, read_mode, filter, ra, declination, airmass, focus, pa) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("muscat3", "260101", 0, f"frame{i}", "TOI-1", 781.400000, "00:00:00",
             30.0, "high", "gp", "", "", 1.0, 0.0, 0.0),
        )
    conn.commit()
    conn.close()

    empty_outputs = {
        "has_any": False, "summary": {}, "summary_items": [], "bands": {},
        "sites": [], "modes": [], "masters": [], "npz": None, "log": None,
        "ref_header": None, "ref_selection": None, "site": "", "mode": "",
    }
    monkeypatch.setattr(web.phot, "list_photometry_runs", lambda inst, date, target: ([], {}))
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: empty_outputs)
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)

    r = TestClient(app).get("/photometry?inst=muscat3&date=260101&target=TOI-1")

    assert r.status_code == 200
    assert "jdslider-exclude_after_jd" not in r.text
    assert "jdslider-exclude_before_jd" not in r.text
    assert "; data spans " not in r.text
    assert 'id="opt-exclude_after_jd"' in r.text


def _outputs_with_band_csvs(files: dict[str, str]) -> dict:
    return {
        "has_any": True, "summary": {}, "summary_items": [],
        "bands": {band: {"csv": {"file": name}} for band, name in files.items()},
        "sites": [], "modes": [], "masters": [], "npz": None, "log": None,
        "ref_header": None, "ref_selection": None, "site": "", "mode": "",
    }


def test_photometry_page_post_jd_slider_uses_lightcurve_bjd(mock_db, monkeypatch, tmp_path):
    """The post-processing Exclude JD Range sliders are bounded by the band
    CSVs' own BJD_TDB span (what prose2's cut compares against), spanning
    every band -- not the raw header JD that bounds the run-time sliders."""
    from muscat_db import web

    (tmp_path / "T_muscat3_gp_260101.csv").write_text("BJD_TDB,Flux\n2461000.10,1\n2461000.30,1\n")
    (tmp_path / "T_muscat3_rp_260101.csv").write_text("BJD_TDB,Flux\n2461000.05,1\n2461000.25,1\n")
    outputs = _outputs_with_band_csvs({"gp": "T_muscat3_gp_260101.csv", "rp": "T_muscat3_rp_260101.csv"})
    monkeypatch.setattr(web.phot, "list_photometry_runs", lambda inst, date, target: ([], {}))
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: outputs)
    monkeypatch.setattr(web.phot, "run_output_dir", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)

    r = TestClient(app).get("/photometry?inst=muscat3&date=260101&target=TOI-1")

    assert r.status_code == 200
    html = r.text
    assert 'id="jdslider-post_exclude_before_jd" min="2461000.05" max="2461000.3" step="0.0001" value="2461000.05"' in html
    assert 'id="jdslider-post_exclude_after_jd" min="2461000.05" max="2461000.3" step="0.0001" value="2461000.3"' in html
    # BJD_TDB is not UTC, so the calendar readout is marked approximate
    assert 'id="jdslider-post_exclude_before_jd-label" style="white-space:nowrap;">≈ 2025-11-20 13:12 UTC<' in html
    assert 'id="jdslider-post_exclude_after_jd-label" style="white-space:nowrap;">≈ 2025-11-20 19:12 UTC<' in html


def test_photometry_page_no_post_jd_slider_without_bjd(mock_db, monkeypatch, tmp_path):
    from muscat_db import web

    (tmp_path / "T_muscat3_gp_260101.csv").write_text("Flux,Err\n1,0.1\n")
    outputs = _outputs_with_band_csvs({"gp": "T_muscat3_gp_260101.csv"})
    monkeypatch.setattr(web.phot, "list_photometry_runs", lambda inst, date, target: ([], {}))
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: outputs)
    monkeypatch.setattr(web.phot, "run_output_dir", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)

    r = TestClient(app).get("/photometry?inst=muscat3&date=260101&target=TOI-1")

    assert r.status_code == 200
    assert "jdslider-post_exclude_before_jd" not in r.text
    assert 'id="opt-post_exclude_before_jd"' in r.text


def test_photometry_page_keeps_selected_run_with_no_outputs(mock_db, monkeypatch, tmp_path):
    """A run that failed (or is still running) before writing any output file
    is scanned into run_outputs by list_photometry_runs() but, since has_any
    is False, excluded from runs/run_ids. Requesting that run id must keep it
    selected rather than silently falling back to a different run -- otherwise
    the page polls/displays the wrong job's status and log after an error."""
    from muscat_db import web

    empty_outputs = {
        "has_any": False,
        "summary": {},
        "summary_items": [],
        "bands": {},
        "sites": [],
        "modes": [],
        "masters": [],
        "npz": None,
        "log": None,
        "ref_header": None,
        "ref_selection": None,
        "site": "",
        "mode": "",
    }
    done_outputs = {**empty_outputs, "has_any": True}

    good_run = web.phot.RunDescriptor(
        run_id="good_run", run_name="good_run", mtime=200.0, run_type="full",
    )
    run_outputs = {"good_run": done_outputs, "failed_run": empty_outputs}

    monkeypatch.setattr(
        web.phot, "list_photometry_runs",
        lambda inst, date, target: ([good_run], run_outputs),
    )
    monkeypatch.setattr(web.phot, "list_outputs", lambda *args, **kwargs: empty_outputs)
    monkeypatch.setattr(web.phot, "command_str", lambda inst, date, target, test_run=False: "run photometry")
    monkeypatch.setattr(web.phot, "raw_data_dir", lambda inst, date: tmp_path)

    r = TestClient(app).get(
        "/photometry?inst=muscat3&date=260101&target=TOI-488.01&run=failed_run"
    )

    assert r.status_code == 200
    html = r.text
    # sel_run must stay "failed_run", not fall back to newest ("good_run").
    assert re.search(r'var\s+runId\s*=\s*"failed_run"\s*;', html)
    assert not re.search(r'var\s+runId\s*=\s*"good_run"\s*;', html)


def test_photometry_download_all_endpoints(mock_db, monkeypatch, tmp_path):
    # Mock MUSCAT_PROSE_DIR environment variable
    monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path))

    # Create output directories for legacy and named run
    inst, date, target = "muscat3", "260101", "WASP12"

    # Legacy output files
    legacy_dir = tmp_path / inst / date
    legacy_dir.mkdir(parents=True)

    csv_file = legacy_dir / "WASP12_muscat3_gp_260101.csv"
    csv_file.write_text("BJD,flux\n1,1")

    log_file = legacy_dir / "WASP12_muscat3_260101.log"
    log_file.write_text("INFO: log content")

    npz_file = legacy_dir / "WASP12_muscat3_260101.npz"
    npz_file.write_text("dummy npz")

    # Other target's file in legacy dir (should NOT be zipped)
    other_csv = legacy_dir / "HAT-P-1_muscat3_gp_260101.csv"
    other_csv.write_text("BJD,flux\n1,1")

    # Named run output files
    run_id = "test-run"
    run_dir = legacy_dir / "_runs" / "WASP12" / "test-run"
    run_dir.mkdir(parents=True)

    run_csv = run_dir / "WASP12_muscat3_gp_260101.csv"
    run_csv.write_text("BJD,flux\n2,2")

    # Test client
    client = TestClient(app)

    # 1. Test legacy download-all
    r = client.get(f"/api/photometry/download-all/{inst}/{date}/{target}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"

    import zipfile
    import io
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        namelist = z.namelist()
        assert "WASP12_muscat3_gp_260101.csv" in namelist
        assert "WASP12_muscat3_260101.log" in namelist
        assert "WASP12_muscat3_260101.npz" in namelist
        assert "HAT-P-1_muscat3_gp_260101.csv" not in namelist

    # 2. Test named run download-all
    r = client.get(f"/api/photometry/download-all/{inst}/{date}/{target}/run/{run_id}")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        namelist = z.namelist()
        assert "WASP12_muscat3_gp_260101.csv" in namelist


def test_transit_fit_download_all_endpoints(mock_db, monkeypatch, tmp_path):
    # Mock MUSCAT_TIMER_DIR environment variable
    monkeypatch.setenv("MUSCAT_TIMER_DIR", str(tmp_path))

    inst, date, target = "muscat3", "260101", "WASP12"

    # Legacy fit output files
    legacy_dir = tmp_path / inst / date / "WASP12"
    legacy_dir.mkdir(parents=True)

    fit_yaml = legacy_dir / "fit.yaml"
    fit_yaml.write_text("fit settings")
    sys_yaml = legacy_dir / "sys.yaml"
    sys_yaml.write_text("sys settings")

    # Legacy fit plots in out/
    out_dir = legacy_dir / "out"
    out_dir.mkdir()
    plot_file = out_dir / "fit.png"
    plot_file.write_text("dummy png")

    # Subdirectory of a named run inside the legacy directory (should NOT be zipped in legacy download)
    named_run_dir = legacy_dir / "run-abc"
    named_run_dir.mkdir()
    named_run_fit = named_run_dir / "fit.yaml"
    named_run_fit.write_text("named run fit settings")

    # Test client
    client = TestClient(app)

    # 1. Test legacy transit-fit download-all
    r = client.get(f"/api/transit-fit/download-all/{inst}/{date}/{target}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"

    import zipfile
    import io
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        namelist = z.namelist()
        assert "fit.yaml" in namelist
        assert "sys.yaml" in namelist
        assert "out/fit.png" in namelist
        # Make sure it did not recurse into run-abc
        assert "run-abc/fit.yaml" not in namelist

    # 2. Test named run transit-fit download-all
    r = client.get(f"/api/transit-fit/download-all/{inst}/{date}/{target}/run/run-abc")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        namelist = z.namelist()
        assert "fit.yaml" in namelist


def test_api_target_publications_token_missing(monkeypatch):
    monkeypatch.delenv("ADS_API_TOKEN", raising=False)
    monkeypatch.delenv("ADS_DEV_KEY", raising=False)
    monkeypatch.delenv("ADS_TOKEN", raising=False)
    
    r = TestClient(app).get("/api/targets/publications", params={"q": "WASP-12"})
    assert r.status_code == 400
    assert r.json()["token_missing"] is True
    assert "not configured" in r.json()["error"]


def test_api_target_publications_success(monkeypatch, mocker):
    import httpx

    monkeypatch.setenv("ADS_API_TOKEN", "fake_token")

    mock_content = b'{"response": {"docs": [{"bibcode": "2020ApJ...123..456A", "title": ["A Great Paper"], "author": ["Astronomer, A."], "pubdate": "2020-01-00", "pub": "ApJ", "citation_count": 10}]}}'
    mock_response = httpx.Response(200, content=mock_content, request=httpx.Request("GET", "https://example.invalid"))
    mock_async_get = mocker.patch("muscat_db.web._async_get", return_value=mock_response)

    r = TestClient(app).get("/api/targets/publications", params={"q": "WASP-12"})
    assert r.status_code == 200

    called_url = mock_async_get.call_args[0][0]
    assert "fq=collection%3Aastronomy" in called_url
    assert "q=WASP-12" in called_url

    data = r.json()
    assert data["ok"] is True
    assert len(data["papers"]) == 1
    assert data["papers"][0]["bibcode"] == "2020ApJ...123..456A"
    assert data["papers"][0]["title"] == ["A Great Paper"]
    assert data["papers"][0]["author"] == ["Astronomer, A."]


def test_api_target_publications_uses_saved_ads_token(mock_db, monkeypatch, mocker):
    monkeypatch.setenv("MUSCAT_DB_SECRET", "settings-secret")
    monkeypatch.delenv("ADS_API_TOKEN", raising=False)
    monkeypatch.delenv("ADS_DEV_KEY", raising=False)
    monkeypatch.delenv("ADS_TOKEN", raising=False)
    client = TestClient(app, client=("127.0.0.1", 12345))
    headers = {"X-Forwarded-User": "alice"}
    post_headers = {**headers, "Origin": "http://testserver"}

    saved = client.post("/api/settings/ads-token", headers=post_headers, json={"token": "alice-ads-token"})
    assert saved.status_code == 200

    import httpx

    mock_response = httpx.Response(200, content=b'{"response": {"docs": []}}', request=httpx.Request("GET", "https://example.invalid"))
    mock_async_get = mocker.patch("muscat_db.web._async_get", return_value=mock_response)

    r = client.get("/api/targets/publications", headers=headers, params={"q": "WASP-12"})

    assert r.status_code == 200
    called_headers = mock_async_get.call_args.kwargs["headers"]
    assert called_headers["Authorization"] == "Bearer alice-ads-token"
    assert "alice-ads-token" not in r.text


def test_api_target_publications_empty_query():
    r = TestClient(app).get("/api/targets/publications", params={"q": ""})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_api_ads_config_configured(monkeypatch):
    monkeypatch.setenv("ADS_API_TOKEN", "fake_token")
    r = TestClient(app).get("/api/ads/config")
    assert r.status_code == 200
    assert r.json()["token_configured"] is True


def test_api_ads_config_not_configured(monkeypatch):
    monkeypatch.delenv("ADS_API_TOKEN", raising=False)
    monkeypatch.delenv("ADS_DEV_KEY", raising=False)
    monkeypatch.delenv("ADS_TOKEN", raising=False)
    r = TestClient(app).get("/api/ads/config")
    assert r.status_code == 200
    assert r.json()["token_configured"] is False


def test_api_target_jwst(mocker):
    import httpx

    mock_csv = (
        b"program,observation_num,instrument,observingmode,gratinggrism,event,status,starttime,observation_dur\n"
        b'"COM 2734",2,"NIRISS","SOSS","N/A","Transit","Archived","Jun 21, 2022 02:41:18",7.51\n'
    )
    mock_response = httpx.Response(200, content=mock_csv, request=httpx.Request("GET", "https://example.invalid"))
    mocker.patch("muscat_db.web._async_get", return_value=mock_response)

    mocker.patch("muscat_db.web._matched_jwst_targets", return_value=["WASP-96 b"])

    r = TestClient(app).get("/api/targets/jwst?name=WASP-96%20b")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["target"] == "WASP96"
    assert "jwst" in data
    assert data["jwst"]["columns"] == ["Program", "Obs #", "Instrument", "Observing Mode", "Grating/Grism", "Event", "Status", "Start Time (UTC)", "Duration (h)"]
    assert len(data["jwst"]["rows"]) == 1
    assert data["jwst"]["rows"][0]["Program"] == "COM 2734"
    assert data["jwst"]["rows"][0]["Obs #"] == "2"
    assert data["jwst"]["rows"][0]["Duration (h)"] == "7.51"


def test_api_target_spectra(mocker):
    import httpx

    mock_csv = (
        b"spec_type,facility,instrument,minwavelng,maxwavelng,num_datapoints,authors,bibcode\n"
        b'Transmission,"Spitzer Space Telescope satellite","Infrared Array Camera (IRAC)",4.5000,4.5000,1,"Desert et al. 2015",2015ApJ...804...59D\n'
    )
    mock_response = httpx.Response(200, content=mock_csv, request=httpx.Request("GET", "https://example.invalid"))
    mocker.patch("muscat_db.web._async_get", return_value=mock_response)

    mocker.patch("muscat_db.web._matched_spectra_targets", return_value=["Kepler-20 c"])

    r = TestClient(app).get("/api/targets/spectra?name=Kepler-20%20c")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["target"] == "KEPLER20"
    assert "spectra" in data
    assert data["spectra"]["columns"] == ["Type", "Facility", "Instrument", "Min Wavelng (μm)", "Max Wavelng (μm)", "# Points", "Authors", "Bibcode"]
    assert len(data["spectra"]["rows"]) == 1
    assert data["spectra"]["rows"][0]["Type"] == "Transmission"
    assert data["spectra"]["rows"][0]["Facility"] == "Spitzer Space Telescope satellite"
    assert data["spectra"]["rows"][0]["Min Wavelng (μm)"] == "4.5000"
    assert data["spectra"]["rows"][0]["Bibcode"] == "2015ApJ...804...59D"


def test_api_exofop_check_confirmed(monkeypatch, tmp_path):
    import httpx
    from muscat_db import web

    # Use a temporary database path to avoid polluting the actual db
    db_file = tmp_path / "test_muscat.db"
    monkeypatch.setenv("MUSCAT_DB_PATH", str(db_file))

    # Mock web._async_get to simulate ExoFOP responses
    url_calls = []

    async def mock_async_get(url, **kwargs):
        url_calls.append(url)
        if "79748331" in url:
            # Confirmed target
            content = b'{"basic_info": {"confirmed_planets": "TOI-1064 b, TOI-1064 c"}}'
        elif "25155310" in url:
            # Unconfirmed target
            content = b'{"basic_info": {"confirmed_planets": ""}}'
        else:
            content = b'{"basic_info": {}}'
        return httpx.Response(200, content=content, request=httpx.Request("GET", url))

    monkeypatch.setattr(web, "_async_get", mock_async_get)

    from fastapi.testclient import TestClient
    from muscat_db.web import app

    client = TestClient(app)

    # First call: should query ExoFOP
    r = client.get("/api/exofop/check_confirmed?tics=79748331,25155310")
    assert r.status_code == 200
    assert r.json() == {"79748331": True, "25155310": False}
    assert len(url_calls) == 2

    # Second call: should use database cache and NOT query ExoFOP
    url_calls.clear()
    r2 = client.get("/api/exofop/check_confirmed?tics=79748331,25155310")
    assert r2.status_code == 200
    assert r2.json() == {"79748331": True, "25155310": False}
    assert len(url_calls) == 0


def test_ttv_fit_command_endpoint(monkeypatch):
    payload = {
        "instrument": "muscat3",
        "date": "260101",
        "target": "WASP-12",
        "options": {
            "run_name": "test_run",
            "walkers": 100,
            "steps": 2000,
            "burn": 1000,
            "thin": 10,
            "nproc": 10,
            "seed": 42,
            "planet_letters": "bc",
            "non_transiting_outer": True,
            "phase_offsets": True,
            "clobber": True
        }
    }
    r = TestClient(app).post("/api/ttv-fit/command", json=payload)
    assert r.status_code == 200
    res = r.json()
    assert res["ok"] is True
    assert "harmonic" in res["command"]
    assert "-i" in res["command"]
    assert "-c" in res["command"]
    assert "-o" in res["command"]
    assert "-w 100" in res["command"]
    assert "--steps 2000" in res["command"]
    assert "-b 1000" in res["command"]
    assert "--thin 10" in res["command"]
    assert "--nproc 10" in res["command"]
    assert "--seed 42" in res["command"]
    assert "-l bc" in res["command"]
    assert "-n" in res["command"]
    assert "--phase-offsets" in res["command"]
    assert "--clobber" in res["command"]
    assert "/WASP-12/_runs/test_run" in res["command"]


def test_ttv_fit_start_uses_authenticated_user(monkeypatch):
    captured = {}

    def fake_start(target, options, user_name, **kw):
        captured.update(target=target, options=options, user_name=user_name)
        return {"ok": True}

    monkeypatch.setattr("muscat_db.web.ttv.start_ttv_fit", fake_start)
    response = TestClient(app, client=("127.0.0.1", 12345)).post(
        "/api/ttv-fit/start",
        headers={"X-Forwarded-User": "trusted-user"},
        json={"target": "WASP-12", "user_name": "forged-user", "options": {}},
    )

    assert response.status_code == 200
    assert captured["user_name"] == "trusted-user"


def test_ttv_output_dir_layout(tmp_path, monkeypatch):
    """TTV results live at <base>/<target>/_runs/<slug>, mirroring photometry."""
    from muscat_db import ttv_fit as ttv

    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    base = tmp_path.resolve()

    def rel(run_name):
        p = ttv.ttv_output_dir("HIP67522", run_name)
        return p.relative_to(base).as_posix()

    # Blank run name slugs to "default" (never the bare target dir).
    assert rel("") == "HIP67522/_runs/default"
    assert rel("test") == "HIP67522/_runs/test"
    # Run names are slugified, not passed through verbatim.
    assert rel("My Run 1") == "HIP67522/_runs/my_run_1"
    # The job key uses the same slug as the directory segment.
    assert ttv.ttv_job_key("HIP67522", "My Run 1").endswith("/my_run_1")


def test_ttv_output_dir_rejects_traversal(tmp_path, monkeypatch):
    from muscat_db import ttv_fit as ttv

    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        ttv.ttv_output_dir("../etc", "run")
    # A traversal-looking run name is slugified into a single safe segment.
    p = ttv.ttv_output_dir("HIP67522", "../../etc")
    assert p.relative_to(tmp_path.resolve()).as_posix() == "HIP67522/_runs/etc"


def _make_ttv_run(tmp_path, target, run_name, plot="corner.png"):
    d = tmp_path / target / "_runs" / run_name
    d.mkdir(parents=True)
    if plot:
        (d / plot).write_bytes(b"\x89PNG\r\n\x1a\n")
    return d


def test_list_ttv_runs_skips_empty_and_sorts_newest_first(tmp_path, monkeypatch):
    """Only runs holding results are listed, freshest first (drives the chips)."""
    from muscat_db import ttv_fit as ttv

    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    older = _make_ttv_run(tmp_path, "HIP67522", "default")
    newer = _make_ttv_run(tmp_path, "HIP67522", "test")
    _make_ttv_run(tmp_path, "HIP67522", "empty", plot=None)

    os.utime(older, (1_000_000, 1_000_000))
    os.utime(newer, (2_000_000, 2_000_000))

    runs = ttv.list_ttv_runs("HIP67522")
    assert [r["run_name"] for r in runs] == ["test", "default"]


def test_list_ttv_runs_empty_for_unknown_or_unsafe_target(tmp_path, monkeypatch):
    from muscat_db import ttv_fit as ttv

    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    assert ttv.list_ttv_runs("NoSuchTarget") == []
    assert ttv.list_ttv_runs("../etc") == []


def test_ttv_fit_runs_endpoint(tmp_path, monkeypatch, mock_db):
    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    _make_ttv_run(tmp_path, "HIP67522", "default")

    client = TestClient(app)
    r = client.get("/api/ttv-fit/runs", params={"target": "HIP67522"})
    assert r.status_code == 200
    assert [x["run_name"] for x in r.json()["runs"]] == ["default"]

    # Guardrails: target is required.
    assert client.get("/api/ttv-fit/runs", params={"target": ""}).status_code == 400


def test_ttv_fit_model_endpoint_uses_selected_run_and_end_date(monkeypatch, mock_db):
    captured = {}

    def fake_model(target, run_name, end_date):
        captured.update(target=target, run_name=run_name, end_date=end_date)
        return {
            "ok": True,
            "run_name": run_name,
            "points": {"b": [{"epoch": 2, "tc": 2460001.25}]},
            "chi2": 3.5,
            "sample_count": 100,
        }

    monkeypatch.setattr("muscat_db.web.ttv.get_ttv_model", fake_model)
    from muscat_db.web import ttv_fit_model

    response = ttv_fit_model("HIP67522", "joint_tess", "2030-01-02")

    assert response.status_code == 200
    assert captured == {
        "target": "HIP67522",
        "run_name": "joint_tess",
        "end_date": "2030-01-02",
    }
    assert json.loads(response.body)["points"]["b"][0]["epoch"] == 2


def _fake_ttv_model_at(tc_bjd):
    def fake_model(target, run_name, end_date):
        return {
            "ok": True,
            "run_name": run_name or "default",
            "points": {"b": [{"epoch": 5, "tc": tc_bjd}]},
        }
    return fake_model


def test_ttv_windows_corrects_bjd_tdb_to_utc_when_coords_given(monkeypatch):
    # Same defect as lco.generate_windows (#76): mid_bjd is BJD_TDB and must
    # not be treated as JD_UTC directly once target coordinates are known.
    import datetime

    monkeypatch.setattr("muscat_db.web.ttv.get_ttv_model", _fake_ttv_model_at(2461223.0))
    from muscat_db.web import _ttv_windows

    ra_deg = (15 + 13 / 60 + 47 / 3600) * 15
    dec_deg = -(45 + 0 / 60 + 42 / 3600)
    payload = {
        "target": "TOI-1404", "ttv_run": "default", "planet": "b",
        "range_start": "2026-06-30", "range_end": "2026-07-02",
        "pad_before_min": 0, "pad_after_min": 0,
        "ra": ra_deg, "dec": dec_deg,
    }

    result = _ttv_windows(payload, duration_h=1.0)

    assert result["ok"] is True
    assert len(result["windows"]) == 1
    w = result["windows"][0]
    assert w["mid_bjd"] == 2461223.0  # unchanged: still the raw BJD_TDB

    mid = datetime.datetime.fromisoformat(w["mid"].replace("Z", "+00:00"))
    naive = datetime.datetime(2026, 7, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    offset_min = (naive - mid).total_seconds() / 60.0
    assert 6.5 < offset_min < 7.5  # matches lco.generate_windows for the same target/time

    start = datetime.datetime.fromisoformat(w["start"].replace("Z", "+00:00"))
    end = datetime.datetime.fromisoformat(w["end"].replace("Z", "+00:00"))
    assert abs((mid - start).total_seconds() - 1800) < 1  # half of 1h duration
    assert abs((end - mid).total_seconds() - 1800) < 1


def test_ttv_windows_without_coords_keeps_bjd_treated_as_utc(monkeypatch):
    import datetime

    monkeypatch.setattr("muscat_db.web.ttv.get_ttv_model", _fake_ttv_model_at(2461223.0))
    from muscat_db.web import _ttv_windows

    payload = {
        "target": "TOI-1404", "ttv_run": "default", "planet": "b",
        "range_start": "2026-06-30", "range_end": "2026-07-02",
        "pad_before_min": 0, "pad_after_min": 0,
    }

    result = _ttv_windows(payload, duration_h=1.0)

    assert result["ok"] is True
    mid = datetime.datetime.fromisoformat(result["windows"][0]["mid"].replace("Z", "+00:00"))
    expected = datetime.datetime(2026, 7, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    assert abs((mid - expected).total_seconds()) < 0.001


def test_ttv_windows_coord_correction_does_not_drop_boundary_transit(monkeypatch):
    # Same shape as lco.generate_windows's boundary case (#99): a transit
    # whose raw BJD_TDB value reads a few minutes past the range's end
    # boundary, but whose true (BJD_TDB -> JD_UTC corrected) time falls back
    # inside it. Filtering on the raw BJD_TDB value before correcting --
    # as `_ttv_windows` did -- drops it.
    from muscat_db.web import _iso_date_to_jd, _ttv_windows

    ra_deg = (15 + 13 / 60 + 47 / 3600) * 15
    dec_deg = -(45 + 0 / 60 + 42 / 3600)
    end_jd = _iso_date_to_jd("2026-07-01", end_of_day=True)
    mid_bjd = end_jd + 3.0 / 1440.0  # 3 minutes past the boundary, read raw

    monkeypatch.setattr("muscat_db.web.ttv.get_ttv_model", _fake_ttv_model_at(mid_bjd))

    payload = {
        "target": "TOI-1404", "ttv_run": "default", "planet": "b",
        "range_start": "2026-06-30", "range_end": "2026-07-01",
        "pad_before_min": 0, "pad_after_min": 0,
        "ra": ra_deg, "dec": dec_deg,
    }

    result = _ttv_windows(payload, duration_h=1.0)

    assert result["ok"] is True
    assert len(result["windows"]) == 1


def test_ttv_model_rejects_invalid_date_before_starting_harmonic(tmp_path, monkeypatch):
    from muscat_db import ttv_fit as ttv

    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    result = ttv.get_ttv_model("HIP67522", "default", "2030-99-01")

    assert result == {"ok": False, "error": "end_date must be YYYY-MM-DD"}


def test_ttv_download_all_uses_disk_backed_archive(tmp_path, monkeypatch, mock_db):
    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    run_dir = _make_ttv_run(tmp_path, "HIP67522", "default")
    (run_dir / "samples.csv.gz").write_bytes(b"samples")
    captured = {}

    def fake_zip(files, archive_name):
        captured["files"] = files
        captured["archive_name"] = archive_name
        return Response("archive", media_type="application/zip")

    monkeypatch.setattr("muscat_db.web._create_zip_response", fake_zip)
    response = TestClient(app).get(
        "/api/ttv-fit/download-all",
        params={"target": "HIP67522"},
    )

    assert response.status_code == 200
    assert captured["archive_name"] == "HIP67522_ttv_outputs.zip"
    assert {arcname for _, arcname in captured["files"]} == {
        "corner.png",
        "samples.csv.gz",
    }


def test_ttv_fit_stuck_job_sync_and_cancel(monkeypatch, tmp_path):
    from muscat_db import jobs as job_lifecycle, ttv_fit as ttv
    from muscat_db.job_store import get_job_store

    monkeypatch.setenv("MUSCAT_TTV_DIR", str(tmp_path))
    monkeypatch.setenv("MUSCAT_DB_PATH", str(tmp_path / "muscat.db"))
    # This test checks the terminal outcome of orphan reconciliation, not
    # reclaim-with-attempt-limit itself (see tests/test_job_reconcile_retry.py)
    # -- pin the limit to 1 so a single sync_jobs() pass still reconciles
    # straight to "error", as it always has.
    monkeypatch.setattr(job_lifecycle, "_MAX_RECONCILE_ATTEMPTS", 1)

    store = get_job_store()
    # Save a running TTV fit job with sinistro prefix
    store.save(
        type_="ttv_fit",
        inst="sinistro",
        date="250710",
        target="HIP67522",
        state="running",
        returncode=None,
        elapsed=0,
        started_at=100.0,
        run_type="full",
        run_id="default",
        run_name="default",
        user_name="jerome",
    )

    # Verify it is stored and shows as running
    jobs_in_db = store.all()
    assert any(j["key"] == "ttv_fit:sinistro/250710/HIP67522/default" and j["state"] == "running" for j in jobs_in_db)

    # Call sync_jobs which should resolve it to error (Process lost) because the files don't exist
    ttv.sync_jobs()

    # Verify it got updated to error and not left running
    jobs_in_db = store.all()
    target_job = next(j for j in jobs_in_db if j["key"] == "ttv_fit:sinistro/250710/HIP67522/default")
    assert target_job["state"] == "error"
    assert target_job["error_desc"] == "Process lost (server restart); gave up after 1 attempts"

    # Now let's save another running job to test cancel
    store.save(
        type_="ttv_fit",
        inst="sinistro",
        date="250710",
        target="HIP67522",
        state="running",
        returncode=None,
        elapsed=0,
        started_at=200.0,
        run_type="full",
        run_id="default",
        run_name="default",
        user_name="jerome",
    )

    # Cancel it through cancel_ttv_fit API helper
    res = ttv.cancel_ttv_fit("HIP67522", "default")
    assert res["ok"] is True

    # Verify it was successfully cancelled in the DB
    jobs_in_db = store.all()
    target_job = next(j for j in jobs_in_db if j["key"] == "ttv_fit:sinistro/250710/HIP67522/default")
    assert target_job["state"] == "cancelled"


def test_transit_fit_target_params_populates_without_inst_date(mock_db):
    from muscat_db.web import app
    from fastapi.testclient import TestClient
    client = TestClient(app)
    r = client.get("/transit-fit?target=TOI-1234", follow_redirects=True)
    assert r.status_code == 200
    assert "DEFAULTS" in r.text
    assert '"teff": 5778.0' in r.text


def test_exofop_archive_endpoint_non_toi(mock_db):
    client = TestClient(app)
    with patch("muscat_db.web.exofop.build_time_series_report", return_value={
        "ok": False, "error": "Target does not resolve to a known TOI or TIC id",
    }):
        r = client.get("/api/lco/archive/exofop", params={"OBJECT": "WASP-12"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["error"]


def test_exofop_archive_endpoint_rows(mock_db):
    client = TestClient(app)
    rows = [
        {
            "tsid": "123", "tsurl": "https://exo.mk/123", "tsdate": "2024-05-13",
            "tsnum": "158", "tsfilt": "gp", "instrument": "sinistro", "site": "cpt",
            "exists": False, "exists_checked": True,
        },
        {
            "tsid": "999", "tsurl": "https://exo.mk/999", "tsdate": "2024-05-14",
            "tsnum": "159", "tsfilt": "ip", "instrument": "sinistro", "site": "cpt",
            "exists": True, "exists_checked": True,
        },
    ]
    with patch("muscat_db.web.exofop.build_time_series_report", return_value={
        "ok": True, "toi": "6715", "time_series": rows, "total": 2,
    }):
        r = client.get("/api/lco/archive/exofop", params={"OBJECT": "TIC 460950389"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["toi"] == "6715"
    assert body["total"] == 2
    assert len(body["time_series"]) == 2
    assert body["time_series"][0]["exists"] is False
    assert body["time_series"][1]["exists"] is True
    missing = [x for x in body["time_series"] if not x["exists"]]
    assert len(missing) == 1
    assert missing[0]["tsid"] == "123"


def test_exofop_archive_endpoint_passes_tic_for_non_toi(mock_db):
    client = TestClient(app)
    with patch("muscat_db.web.exofop.build_time_series_report", return_value={
        "ok": True, "toi": None, "tic": "434398831", "time_series": [], "total": 0,
    }):
        r = client.get("/api/lco/archive/exofop", params={"OBJECT": "TIC434398831"})
    body = r.json()
    assert body["toi"] is None
    assert body["tic"] == "434398831"


def test_exofop_archive_endpoint_rejects_blank_target(mock_db):
    client = TestClient(app)
    r = client.get("/api/lco/archive/exofop", params={"OBJECT": "   "})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_exofop_download_endpoint_invokes_archive_download(mock_db):
    """tstag is not sent to the archive at all -- it's ExoFOP's own internal
    Data Tag, not an LCO request id (confirmed against the live archive for
    both a 2020 and a 2024 report). The download searches by target+date."""
    client = TestClient(app)
    with patch("muscat_db.web.exofop.archive_search_by_target_date", return_value=[
        {"filename": "cpt1m010-fa03-20240513-0001-e91.fits"},
    ]) as search, \
         patch("muscat_db.web.lco.start_archive_download", return_value={
             "job_id": "exofop-dl", "state": "running",
         }) as start:
        r = client.post(
            "/api/lco/archive/exofop-download",
            json={"target": "TOI-6715", "tsdate": "2024-05-13", "instrument": "sinistro"},
        )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    search.assert_called_once()
    args, kwargs = search.call_args
    assert args[:2] == ("TOI-6715", "2024-05-13")
    start.assert_called_once()


def test_exofop_download_endpoint_missing_target_or_date(mock_db):
    client = TestClient(app)
    r = client.post("/api/lco/archive/exofop-download", json={"target": "TOI-6715"})
    assert r.status_code == 400
    assert r.json()["ok"] is False

    r = client.post("/api/lco/archive/exofop-download", json={"tsdate": "2024-05-13"})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_exofop_download_endpoint_reports_not_found_when_search_empty(mock_db):
    client = TestClient(app)
    with patch("muscat_db.web.exofop.archive_search_by_target_date", return_value=[]):
        r = client.post(
            "/api/lco/archive/exofop-download",
            json={"target": "TOI-1807", "tsdate": "2020-04-30"},
        )
    assert r.status_code == 404
    assert r.json()["ok"] is False
    assert r.json()["ok"] is False


def test_lco_archive_downloads_lists_live_jobs(mock_db, monkeypatch):
    job = {
        "job_id": "live1", "state": "running", "frames_total": 4, "frames_done": 1,
        "phase": "downloading", "results": [], "funpack_results": [],
        "instruments": ["sinistro"], "obsdates": ["230902"], "objects": ["WASP-12"],
        "dest_dirs": [], "started_at": 1700000000.0, "finished_at": None, "error": None,
    }
    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [job])
    body = TestClient(app).get("/api/lco/archive/downloads").json()
    assert body["ok"] is True
    (row,) = body["jobs"]
    assert row["run_id"] == "live1"
    assert row["state"] == "running"
    assert row["inst"] == "sinistro"
    assert row["date"] == "230902"
    assert "results" not in row


def test_lco_archive_download_cancel_endpoint(mock_db, monkeypatch):
    snap = {
        "job_id": "c1", "state": "cancelling", "frames_total": 2, "frames_done": 0,
        "phase": "downloading", "results": [], "funpack_results": [],
        "instruments": ["sinistro"], "obsdates": ["230902"], "objects": ["WASP-12"],
        "dest_dirs": [], "started_at": 1700000000.0, "finished_at": None, "error": None,
    }
    # The route looks the job up before cancelling it, to check who may (#533).
    monkeypatch.setattr("muscat_db.lco.archive_download_status", lambda job_id: dict(snap, job_id=job_id, state="running"))
    monkeypatch.setattr("muscat_db.lco.cancel_archive_download", lambda job_id: dict(snap, job_id=job_id))
    r = TestClient(app).post("/api/lco/archive/download/c1/cancel")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["state"] == "cancelling"


def test_lco_archive_download_cancel_unknown_job_is_404(mock_db):
    r = TestClient(app).post("/api/lco/archive/download/does-not-exist/cancel")
    assert r.status_code == 404


def test_orphaned_cancelling_lco_archive_row_resolves_to_cancelled(mock_db, monkeypatch):
    job = {
        "job_id": "orph2", "state": "running", "frames_total": 4, "frames_done": 2,
        "phase": "downloading", "results": [], "funpack_results": [],
        "instruments": ["sinistro"], "obsdates": ["230902"], "objects": ["WASP-12"],
        "dest_dirs": [], "started_at": 1700000000.0, "finished_at": None, "error": None,
    }
    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [dict(job, state="cancelling")])
    TestClient(app).get("/api/jobs/status")
    monkeypatch.setattr("muscat_db.lco.archive_download_jobs", lambda: [])
    after = TestClient(app).get("/api/jobs/status").json()
    assert after["running"] == []
    assert "lco_archive_download:orph2" in after["finished"]


def test_target_page_has_exofop_obslog_section(mock_db, monkeypatch):
    from muscat_db import web
    web._index_cache.clear()
    monkeypatch.setattr(
        web, "_get_datasets_for_normalized_target",
        lambda _db, norm_name, _denied=frozenset(): ([], "2026-07-01"),
    )
    html = TestClient(app).get("/target?name=WASP10").text
    assert 'id="exofop-obslog-details"' in html
    assert "/api/lco/archive/exofop?OBJECT=" in html
    assert "/api/lco/archive/exofop-download" in html
    assert 'id="exofop-obslog-tbody"' in html


def _vis_error_ipp(v, d):
    return {"errors": {"requests": [{"non_field_errors": [
        f"According to the constraints of the request, the target will only be visible for a maximum of {v} "
        f"hours within the time window. This is less than the duration of your request {d} hours."
    ]}]}}


def test_lco_ipp_fits_repeat_duration_to_lco_visibility(monkeypatch):
    """LCO's visibility error is answered by cutting repeat_duration to fit and
    checking once more; the fitted payload and its hash come back."""
    import muscat_db.lco as _lco
    calls = []

    def fake_ipp(payload, token=None):
        calls.append(payload["requests"][0]["configurations"][0]["repeat_duration"])
        return _vis_error_ipp("3.56", "4.03") if len(calls) == 1 else {"max_allowable_ipp_value": 1.0}

    monkeypatch.setattr("muscat_db.lco.max_allowable_ipp", fake_ipp)
    params = {**_ipp_params(), "type": "REPEAT_EXPOSE"}
    rg = _lco.build_requestgroup(params["kind"], params)
    r = TestClient(app).post("/api/lco/ipp", json={"requestgroup": rg})
    body = r.json()
    assert r.status_code == 200 and body["ok"]
    assert len(calls) == 2 and calls[1] < calls[0]
    fitted = body["payload"]["requests"][0]["configurations"][0]["repeat_duration"]
    assert fitted == calls[1]
    assert body["payload_hash"] == _lco.payload_hash(body["payload"])
    assert body["ipp"] == {"max_allowable_ipp_value": 1.0}
    assert body["adjusted"][0]["old"] == calls[0] and body["adjusted"][0]["new"] == fitted


def test_lco_ipp_leaves_other_errors_alone(monkeypatch):
    calls = []

    def fake_ipp(payload, token=None):
        calls.append(1)
        return {"errors": {"requests": [{"non_field_errors": ["Some other problem"]}]}}

    monkeypatch.setattr("muscat_db.lco.max_allowable_ipp", fake_ipp)
    body = TestClient(app).post("/api/lco/ipp", json=_ipp_params()).json()
    assert len(calls) == 1 and "adjusted" not in body


def test_lco_split_ipp_fits_a_leg_and_submit_rebuilds_it(mock_db, monkeypatch):
    """A split leg is rebuilt from params at submit, so the fitted value is
    returned as an explicit repeat_duration the client sends back; the rebuilt
    leg then matches the checked hash."""
    import muscat_db.lco as _lco
    seen = []

    def fake_ipp(payload, token=None):
        seen.append(payload["requests"][0]["location"].get("site"))
        if payload["requests"][0]["location"].get("site") == "elp" and seen.count("elp") == 1:
            return _vis_error_ipp("1.20", "1.40")
        return {"max_allowable_ipp_value": 1.0}

    monkeypatch.setattr("muscat_db.lco.max_allowable_ipp", fake_ipp)
    leg = {**_ipp_params(), "type": "REPEAT_EXPOSE",
           "windows": [{"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T01:30:00Z"}]}
    leg_a = {**leg, "site": "elp"}
    leg_b = {**leg, "site": "lsc"}
    monkeypatch.setattr("muscat_db.lco._clip_windows_to_observability", lambda *a, **k: None)
    body = TestClient(app).post("/api/lco/split-ipp", json={"leg_a": leg_a, "leg_b": leg_b}).json()
    assert body["ok"]
    override = body["leg_a"]["repeat_duration_override"]
    assert override == 5400 - 180 - 720 - _lco._LCO_DURATION_FIT_SLACK_S  # 0.20 h = 720 s
    assert body["leg_b"].get("repeat_duration_override") is None
    rebuilt = _lco.build_requestgroup("sinistro", {**leg_a, "repeat_duration": override})
    assert _lco.payload_hash(rebuilt) == body["leg_a"]["payload_hash"]


def test_transit_fit_outputs_endpoint_and_page_show_detection_snr(mock_db, monkeypatch, tmp_path):
    """The results page and ``/api/transit-fit/outputs`` both carry the detection SNR (#154)."""
    import math
    from muscat_db import transit_fit as fit

    monkeypatch.setenv("MUSCAT_TIMER_DIR", str(tmp_path / "timer"))
    monkeypatch.setenv("MUSCAT_PROSE_DIR", str(tmp_path / "prose"))
    # The results section only renders for a night that has a light curve.
    lc_dir = tmp_path / "prose" / "muscat3" / "260101"
    lc_dir.mkdir(parents=True)
    (lc_dir / "WASP12_muscat3_gp_260101.csv").write_text("BJD_TDB,Flux\n1,1\n")
    out_dir = tmp_path / "timer" / "muscat3" / "260101" / "WASP12" / "run-abc" / "out"
    out_dir.mkdir(parents=True)
    (out_dir / "summary.csv").write_text(
        "parameter,mean,sd\nt0[0],0.5,0.001\nror_g[0],0.1,0.004\nror_r[0],0.1,0.002\n"
    )
    fit._fit_outputs_cache.clear()
    client = TestClient(app)
    params = {"inst": "muscat3", "date": "260101", "target": "WASP12", "run": "run-abc"}

    r = client.get("/api/transit-fit/outputs", params=params)
    assert r.status_code == 200
    snr = r.json()["outputs"]["detection_snr"]
    assert [b["band"] for b in snr["bands"]] == ["g", "r"]
    assert snr["combined"] == pytest.approx(math.sqrt(12.5**2 + 25.0**2))

    page = client.get("/transit-fit", params=params)
    assert page.status_code == 200
    assert "Transit detection SNR" in page.text
    assert 'data-snr-band="r">25.0<' in page.text
    assert 'data-snr-combined>28.0<' in page.text

    # No ror row: shown as unavailable, never as 0.
    (out_dir / "summary.csv").write_text("parameter,mean,sd\nt0[0],0.5,0.001\n")
    fit._fit_outputs_cache.clear()
    assert client.get("/api/transit-fit/outputs", params=params).json()["outputs"]["detection_snr"] is None
    page = client.get("/transit-fit", params=params)
    assert "Transit detection SNR" in page.text and "unavailable" in page.text
    assert "data-snr-combined" not in page.text
