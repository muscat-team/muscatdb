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
