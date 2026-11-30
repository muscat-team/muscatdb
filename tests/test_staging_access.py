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
