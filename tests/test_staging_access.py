import os
import sqlite3

import pytest

from muscat_db import access, database, staging_access


@pytest.fixture
def catalogs(tmp_path, monkeypatch):
    prod, stage = tmp_path / "source.sqlite", tmp_path / "stage.sqlite"
    with database.get_conn(str(prod)) as conn:
        database._apply_schema(conn)
        conn.commit()
    monkeypatch.setenv("MUSCAT_STAGING_SOURCE_DB", str(prod))
    monkeypatch.setenv("MUSCAT_DB_PATH", str(stage))
    staging_access.initialize()
    with database.get_conn(str(prod)) as conn:
        conn.execute("INSERT INTO groups (name, builtin) VALUES ('public', 1)")
        conn.execute("INSERT INTO users(username,email,settings) VALUES ('ann','ann@example.org','secret')")
        conn.execute("INSERT INTO group_grants(groupname, proposal_id) VALUES ('user:ann','')")
        conn.execute("INSERT INTO summaries(instrument,obsdate,ccd,proposal_id) VALUES ('muscat3','261130',1,'P')")
        conn.commit()
    return prod, stage


def test_mirror_revocation_and_one_hour_expiry(catalogs, monkeypatch):
    prod, stage = catalogs
    monkeypatch.setattr(staging_access.time, "time", lambda: 10000)
    assert not staging_access.remaining_access("ann")
    staging_access.mirror()
    assert staging_access.remaining_access("ann")
    assert not staging_access.remaining_access("nobody")
    with database.get_conn(str(stage)) as conn:
        assert conn.execute("SELECT email, settings FROM users WHERE username='ann'").fetchone() == (
            "ann@example.org", "{}"
        )
    assert access.is_denied("P", access.denied_proposal_ids_for(str(stage), "ann"))
    assert not access.is_denied("", access.denied_proposal_ids_for(str(stage), "ann"))
    with database.get_conn(str(prod)) as conn:
        conn.execute("DELETE FROM group_grants")
        conn.commit()
    staging_access.mirror()
    assert access.is_denied("", access.denied_proposal_ids_for(str(stage), "ann"))
    monkeypatch.setattr(staging_access.time, "time", lambda: 13599)
    assert staging_access.remaining_access("ann")
    monkeypatch.setattr(staging_access.time, "time", lambda: 13600)
    assert not staging_access.remaining_access("ann")

    with database.get_conn(str(prod)) as conn:
        conn.execute("DELETE FROM users WHERE username='ann'")
        conn.commit()
    staging_access.mirror()
    assert not staging_access.remaining_access("ann")


def test_failed_mirror_preserves_last_snapshot(catalogs):
    prod, stage = catalogs
    staging_access.mirror()
    with database.get_conn(str(prod)) as conn:
        conn.execute("UPDATE users SET email=NULL")
        conn.execute("DROP TABLE group_grants")
        conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        staging_access.mirror()
    with database.get_conn(str(stage)) as conn:
        assert conn.execute("SELECT email FROM users WHERE username='ann'").fetchone()[0] == "ann@example.org"


def test_mirror_refuses_hardlink_to_production(catalogs, monkeypatch, tmp_path):
    prod, _ = catalogs
    alias = tmp_path / "alias.sqlite"
    os.link(prod, alias)
    monkeypatch.setenv("MUSCAT_DB_PATH", str(alias))
    with pytest.raises(ValueError, match="separate"):
        staging_access.mirror()


def test_initialize_and_refresh_refuse_existing_production_catalog(catalogs, monkeypatch):
    prod, stage = catalogs
    monkeypatch.setenv("MUSCAT_STAGING_SOURCE_DB", str(stage))
    monkeypatch.setenv("MUSCAT_DB_PATH", str(prod))
    with pytest.raises(FileExistsError):
        staging_access.initialize()
    with pytest.raises(ValueError, match="initialized"):
        staging_access.mirror()
    with database.get_conn(str(prod), readonly=True) as conn:
        assert conn.execute("SELECT settings FROM users").fetchone() == ("secret",)


def test_http_preview_requires_authenticated_current_grants(catalogs, monkeypatch):
    from fastapi.testclient import TestClient
    from muscat_db import web

    monkeypatch.setenv("MUSCAT_PROXY_SECRET", "fixture-secret")
    client = TestClient(web.app, client=("127.0.0.1", 32111))
    headers = {"X-Forwarded-User": "ann", "X-MuSCAT-Proxy-Secret": "fixture-secret"}
    assert client.get("/whoami", headers=headers).status_code == 403
    staging_access.mirror()
    assert client.get("/whoami", headers=headers).status_code == 200
    assert client.get("/whoami").status_code == 403
    assert client.get("/healthz").status_code == 200
    with database.get_conn() as conn:
        conn.execute("UPDATE db_meta SET value='0' WHERE key='staging_access_refreshed_at'")
        conn.commit()
    assert client.get("/whoami", headers=headers).status_code == 403


def test_staging_observation_search_uses_live_production_grants(catalogs, monkeypatch):
    from fastapi.testclient import TestClient
    from muscat_db import web

    prod, _ = catalogs
    with database.get_conn(str(prod)) as conn:
        conn.execute("UPDATE summaries SET object='TOI-1'")
        conn.execute("INSERT INTO users(username) VALUES ('bob')")
        conn.execute("INSERT INTO group_grants(groupname, proposal_id) VALUES ('user:ann','P')")
        conn.commit()
    staging_access.mirror()
    monkeypatch.setenv("MUSCAT_PROXY_SECRET", "fixture-secret")
    client = TestClient(web.app, client=("127.0.0.1", 32111))
    def search(user):
        headers = {"X-Forwarded-User": user, "X-MuSCAT-Proxy-Secret": "fixture-secret"}
        return client.get("/api/staging/observations", params={"target": "toi-1"}, headers=headers)

    assert search("ann").json() == [{"instrument": "muscat3", "obsdate": "261130", "object": "TOI-1"}]
    assert search("bob").json() == []
    with database.get_conn(str(prod)) as conn:
        conn.execute("DELETE FROM group_grants WHERE proposal_id='P'")
        conn.commit()
    assert search("ann").json() == []
    monkeypatch.delenv("MUSCAT_STAGING_SOURCE_DB")
    assert search("ann").status_code == 404


def test_import_updated_fit_creates_new_copy_and_preserves_local_rerun(catalogs, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from urllib.parse import parse_qs, urlsplit
    from muscat_db import product_record, web

    prod, stage = catalogs
    timer = tmp_path / "production-timer"
    local = tmp_path / "stage-timer"
    local.mkdir()
    monkeypatch.setenv("MUSCAT_STAGING_SOURCE_TIMER_DIR", str(timer))
    monkeypatch.setenv("MUSCAT_TIMER_DIR", str(local))
    monkeypatch.setenv("MUSCAT_PROXY_SECRET", "fixture-secret")
    target_dir = timer / "muscat3/261130/TOI-1"
    source = target_dir / "first"
    out = source / "out"
    out.mkdir(parents=True)
    (source / "fit.yaml").write_text("data: {g: {file: curve.csv}}")
    (source / "sys.yaml").write_text("{}")
    (source / "curve.csv").write_text("time,flux\n1,1")
    (out / "summary.csv").write_text("parameter,mean\nk,0.1\n")
    product_record.write_record(source, product_record.build_record(
        "transit_fit", author="observer", inputs=[{"kind": "frames", "resolved": True,
        "instrument": "muscat3", "obsdate": "261130", "target": "TOI-1", "proposal_ids": ["P"]}],
    ))
    with database.get_conn(str(prod)) as conn:
        conn.execute("UPDATE summaries SET object='TOI-1', nframes=10")
        conn.execute("INSERT INTO users(username) VALUES ('bob')")
        conn.execute("INSERT INTO group_grants(groupname,proposal_id) VALUES ('user:ann','P')")
        conn.commit()
    staging_access.mirror()
    client = TestClient(web.app, client=("127.0.0.1", 32111))
    ann = {"X-Forwarded-User": "ann", "X-MuSCAT-Proxy-Secret": "fixture-secret"}
    bob = {**ann, "X-Forwarded-User": "bob"}
    params = {"inst": "muscat3", "date": "261130", "target": "TOI-1"}
    api = "/api/staging/transit-fits"
    assert client.get(api, params=params, headers=bob).json() == []
    assert client.get(api, params=params, headers=ann).json() == ["first"]
    assert client.post(api, json={**params, "run": "first"}, headers=bob).status_code == 404

    def sync():
        result = client.post(api, json={**params, "run": "first"}, headers=ann)
        assert result.status_code == 200, result.text
        url = result.json()["url"]
        return local / "muscat3/261130/TOI-1" / parse_qs(urlsplit(url).query)["run"][0]

    first = sync()
    assert sync() == first
    (first / "out/summary.csv").write_text("local rerun")
    (source / "curve.csv").write_text("time,flux\n1,0.98")
    second = sync()
    assert second != first
    assert (second / "curve.csv").read_bytes() == (source / "curve.csv").read_bytes()
    assert (first / "curve.csv").read_text() == "time,flux\n1,1"
    assert (first / "out/summary.csv").read_text() == "local rerun"
    assert (second / "out/summary.csv").read_bytes() == (out / "summary.csv").read_bytes()
    assert sync() == second
    with database.get_conn(str(stage), readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM summaries WHERE object='TOI-1'").fetchone() == (1,)
    from muscat_db import transit_fit
    selected = [str(second / "curve.csv")]
    assert second / "curve.csv" in transit_fit.fit_curve_candidates("muscat3", "261130", "TOI-1", selected)
    derived = local / "new-local-fit"
    derived.mkdir()
    transit_fit._write_fit_product(derived, "muscat3", "261130", "TOI-1", [second / "curve.csv"], {}, False, "ann")
    entry, = product_record.read_record(derived)["inputs"]
    assert (entry["level"], entry["run_id"]) == ("transit_fit", second.name)
    assert entry["pinned"]["inputs"][0]["proposal_ids"] == ["P"]
    file_url = f"/api/transit-fit/file/muscat3/261130/TOI-1/run/{second.name}/summary.csv"
    assert client.get(file_url, headers=bob).status_code == 404
    assert client.get(file_url, headers=ann).status_code == 200
    monkeypatch.setattr(transit_fit, "get_target_parameters", lambda target: {})
    page = client.get("/transit-fit", params={**params, "run": second.name}, headers=ann)
    assert page.status_code == 200
    assert str(second / "curve.csv") in page.text


def test_photometry_and_ephemeris_imports_use_production_provenance(catalogs, monkeypatch, tmp_path):
    from urllib.parse import parse_qs, urlsplit
    from fastapi.testclient import TestClient
    from muscat_db import photometry, product_record, staging_imports, web

    prod, stage = catalogs
    directories = {}
    for engine in ("PROSE", "TIMER", "TTV"):
        source, local = tmp_path / ("prod-" + engine), tmp_path / engine
        source.mkdir()
        local.mkdir()
        directories[engine] = source, local
        monkeypatch.setenv("MUSCAT_STAGING_SOURCE_" + engine + "_DIR", str(source))
        monkeypatch.setenv("MUSCAT_" + engine + "_DIR", str(local))
    monkeypatch.setenv("MUSCAT_PROXY_SECRET", "fixture-secret")
    with database.get_conn(str(prod)) as conn:
        conn.execute("UPDATE summaries SET object='TOI-1', nframes=1")
        conn.execute("INSERT INTO users(username) VALUES ('bob')")
        conn.execute("INSERT INTO group_grants(groupname,proposal_id) VALUES ('user:ann','P')")
        conn.execute("INSERT INTO frames(instrument,obsdate,ccd,filename,object,proposal_id) VALUES "
                     "('muscat3','261130',1,'one.fits','TOI-1','P')")
        conn.commit()
    staging_access.mirror()
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "one.fits").touch()
    monkeypatch.setattr(photometry, "raw_data_dir", lambda *args: raw)
    night = directories["PROSE"][0] / "muscat3/261130"
    night.mkdir(parents=True)
    csv = "TOI-1_muscat3_g_261130.csv"
    (night / csv).write_text("time,flux\n1,1\n")
    (night / "TOI-1_muscat3_g_261130_ref.png").write_bytes(b"ref")
    cube = "TOI-1_muscat3_261130_flux_datacube.npz"
    (night / cube).write_bytes(b"cube")
    (night / "OTHER_muscat3_g_261130.csv").touch()
    upstream = night / "_runs/TOI-1/up"
    upstream.mkdir(parents=True)
    product_record.write_record(upstream, product_record.build_record(
        "photometry", author="observer", inputs=[{"kind": "upload", "target": "TOI-1"}],
    ))
    fit = directories["TIMER"][0] / "muscat3/261130/TOI-1/a"
    (fit / "out").mkdir(parents=True)
    (fit / "fit.yaml").write_text("data: {g: {file: curve.csv}}")
    (fit / "sys.yaml").write_text("{}")
    (fit / "meta.yaml").write_text("run_type: full")
    (fit / "curve.csv").write_text("time,flux\n1,1")
    (fit / "out/summary.csv").write_text("parameter,mean,sd\nt0_b,2460123.5,0.001\n")
    (fit / "timer-fit.log").write_text("ref. time: 2460123\n")
    (fit / "out/summary.csv").write_text("parameter,mean,sd\nt0[0],0.5,0.001\n")
    unpinned = {"kind": "product", "level": "photometry", "instrument": "muscat3",
                "obsdate": "261130", "target": "TOI-1", "run_id": "up"}
    product_record.write_record(fit, product_record.build_record("transit_fit", author="observer", inputs=[unpinned]))
    harmonic = directories["TTV"][0] / "TOI-1/_runs/test"
    harmonic.mkdir(parents=True)
    (harmonic / "meta.yaml").write_text("options: {input_snapshot: {checked_datasets: {'TOI-1|muscat3|261130|a': false}}}")
    (harmonic / "samples.csv.gz").write_bytes(b"sample")
    (harmonic / "data.csv").write_text("epoch,tc\n0,2460123.5")
    product_record.write_record(harmonic, product_record.build_record("ttv_fit", author="observer", inputs=[
        {**unpinned, "level": "transit_fit", "run_id": "a"}]))
    kwargs = {"inst": "muscat3", "date": "261130", "target": "TOI-1"}
    client = TestClient(web.app, client=("127.0.0.1", 32111))
    ann = {"X-Forwarded-User": "ann", "X-MuSCAT-Proxy-Secret": "fixture-secret"}
    bob = {**ann, "X-Forwarded-User": "bob"}

    assert client.get("/api/staging/photometry", params=kwargs, headers=ann).json() == [""]
    assert client.post("/api/staging/photometry", json={**kwargs, "run": ""}, headers=bob).status_code == 404
    result = client.post("/api/staging/photometry", json={**kwargs, "run": ""}, headers=ann)
    assert result.status_code == 200, result.text
    run = parse_qs(urlsplit(result.json()["url"]).query)["run"][0]
    imported = directories["PROSE"][1] / "muscat3/261130/_runs/TOI-1" / run
    assert (imported / cube).read_bytes() == b"cube"
    assert (imported / csv).read_bytes() == (night / csv).read_bytes()
    assert (imported / "TOI-1_muscat3_g_261130_ref.png").read_bytes() == b"ref"
    assert not (imported / "OTHER_muscat3_g_261130.csv").exists()
    assert staging_imports.raw_inputs_available("muscat3", "261130", "TOI-1", run, "ann")
    (raw / "one.fits").unlink()
    assert not staging_imports.raw_inputs_available("muscat3", "261130", "TOI-1", run, "ann")
    with database.get_conn(str(stage), readonly=True) as conn:
        assert conn.execute("SELECT filename FROM frames").fetchall() == [("one.fits",)]

    endpoint = "/api/staging/ephemeris"
    assert client.get(endpoint, params={"target": "TOI-1"}, headers=ann).json() == {"timings": True, "runs": ["test"]}
    assert client.get(endpoint, params={"target": "TOI-1"}, headers=bob).json() == {"timings": False, "runs": []}
    payload = {"targets": ["TOI-1"], "run": "test"}
    assert client.post(endpoint, json=payload, headers=bob).status_code == 404
    synced = client.post(endpoint, json=payload, headers=ann)
    assert synced.status_code == 200, synced.text
    parsed = parse_qs(urlsplit(synced.json()["url"]).query)
    assert parsed["targets"] == ["TOI-1"]
    local_ttv = directories["TTV"][1] / "TOI-1/_runs" / parsed["run"][0]
    assert (local_ttv / "data.csv").read_bytes() == (harmonic / "data.csv").read_bytes()
    [local_fit] = (directories["TIMER"][1] / "muscat3/261130/TOI-1").iterdir()
    assert (local_fit / "out/summary.csv").read_bytes() == (fit / "out/summary.csv").read_bytes()
    import yaml
    restored = yaml.safe_load((local_ttv / "meta.yaml").read_text())["options"]["input_snapshot"]
    assert restored["checked_datasets"] == {f"TOI-1|muscat3|261130|{local_fit.name}": False}
    entry, = product_record.read_record(local_fit)["inputs"]
    assert entry["pinned"]["inputs"] == [{"kind": "upload", "target": "TOI-1", "staging_source": True}]
    assert client.post(endpoint, json=payload, headers=ann).json() == synced.json()

    from muscat_db import transit_fit
    assert any(r["run_id"] == local_fit.name for r in transit_fit.orphan_fits(set()))
    for name in ("_query_target_planets_nasa", "_query_target_planets_toi", "_query_target_planets_catalog"):
        monkeypatch.setattr(web, name, lambda target: {})
    monkeypatch.setattr(web, "_target_coordinates", lambda target: None)
    monkeypatch.setattr(web, "_user_ephem_sheet_cfg", lambda *a, **kw: None)
    info = client.get("/api/ephemeris/target-info", params={"target": "TOI-1"}, headers=ann)
    assert info.status_code == 200, info.text
    dataset, = info.json()["datasets"]
    assert dataset["run_id"] == local_fit.name
    assert web._get_run_fitted_params("muscat3", "261130", "TOI-1", local_fit.name)["b"]["tc"] == 2460123.5


def test_completed_optimize_only_import(tmp_path):
    from pathlib import Path
    from muscat_db import staging_imports
    from muscat_db._optimize_helper import DONE_MARKER

    (tmp_path / "out").mkdir()
    (tmp_path / "out/fit.png").touch()
    (tmp_path / "fit.yaml").write_text("data: {g: {file: curve.csv}}")
    (tmp_path / "sys.yaml").touch()
    (tmp_path / "curve.csv").touch()
    with pytest.raises(ValueError):
        staging_imports._snapshot_files(tmp_path)
    (tmp_path / "timer-fit.log").write_text(DONE_MARKER + " in 3 seconds")
    assert Path("out/fit.png") in staging_imports._snapshot_files(tmp_path)


def test_partial_proposal_rerun_refused(catalogs, monkeypatch, tmp_path):
    from muscat_db import photometry

    prod, stage = catalogs
    monkeypatch.setattr(photometry, "raw_data_dir", lambda *args: tmp_path)
    (tmp_path / "one.fits").touch()
    with database.get_conn(str(prod)) as conn:
        conn.execute("INSERT INTO group_grants(groupname,proposal_id) VALUES ('user:ann','P')")
        conn.executemany("INSERT INTO frames(instrument,obsdate,ccd,filename,object,proposal_id) "
                         "VALUES ('muscat3','261130',1,?,'TOI-1',?)", [("one","P"),("two","Q")])
        conn.commit()
    with database.get_conn(str(stage)) as conn:
        conn.execute("INSERT INTO frames(instrument,obsdate,ccd,filename,object,proposal_id) "
                     "VALUES ('muscat3','261130',1,'one','TOI-1','P')")
        conn.commit()
    monkeypatch.setattr(photometry, "_detect_process_running", lambda *a: pytest.fail("reached launch"))
    result = photometry.start_run("muscat3", "261130", "TOI-1", user_name="ann")
    assert not result["ok"] and "production frames" in result["error"]
