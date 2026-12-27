"""Who may change an LCO test observation or cancel an archive download (#533).

These routes used to check only that the viewer may see the data:

* the dry-run and submit of a test observation, which write the hash that
  gates submission and the submitted plan onto the creator's record;
* the cancel and status of an archive download.

Now a test observation may be changed by its creator or an admin. A download
may be cancelled by its owner, an admin, or a user who shares an explicit group
with the owner. A download with no owner is admin-only for a signed-in viewer
and stays cancellable with no identity at all (local unauthenticated use). A
download the viewer may not see answers like one that does not exist.

``alice`` is denied the restricted proposal, so she sees ``OPENTGT`` and not
``HIDDENTGT``. ``bob`` owns things, ``carol`` shares a group with him and
``root`` is an admin.
"""
# ruff: noqa: F811

from __future__ import annotations

from types import SimpleNamespace

import pytest

from muscat_db import lco, test_observations, web
from tests.test_access_control import (  # noqa: F401
    _headers,
    _isolate_dirs,
    _set_admin,
    _test_record,
    client,
    db,
)
from tests.test_run_owner_checks import _make_group

_NOT_FOUND = "LCO archive download job not found"


# -- test observations ---------------------------------------------------------


@pytest.fixture
def lco_calls(monkeypatch):
    """Stub the LCO calls and the request builder, and record each LCO call.

    The stubbed builder returns the caller's plan override as the plan, as the
    real one merges it, so a submit that wrote someone's edits would show.
    """
    calls = []
    monkeypatch.setattr(
        web, "_test_request",
        lambda record, params, override=None: ({"name": "TEST"}, override or record["plan"]),
    )
    monkeypatch.setattr(lco, "max_allowable_ipp", lambda rg, user: calls.append(("ipp", user)) or {})
    monkeypatch.setattr(
        lco, "submit_requestgroup",
        lambda rg, user: calls.append(("submit", user)) or {"id": 7, "requests": [{"id": 71}]},
    )
    monkeypatch.setattr(web, "_record_lco_submission", lambda *args: {})
    return calls


_EDITED_PLAN = {"kind": "muscat3", "target": "OPENTGT", "exposure_time": 99}


def _ipp(client, record, user):
    return client.post(f"/api/lco/test-observations/{record}/ipp", json={}, headers=_headers(user))


def _submit(client, record, user, digest):
    payload = {"confirm": True, "dry_run_hash": digest, "plan_override": _EDITED_PLAN}
    return client.post(f"/api/lco/test-observations/{record}/submit", json=payload, headers=_headers(user))


def test_only_the_creator_or_an_admin_may_dry_run_a_test(client, db, lco_calls):
    record = _test_record(db, "OPENTGT", created_by="bob")
    _set_admin(db, "root")
    # Sharing a group with the creator is not enough here, unlike for a run.
    _make_group(db, "tess", "bob", "carol")

    for user in ("alice", "carol"):
        assert _ipp(client, record, user).status_code == 403, user
    assert lco_calls == []
    stored = test_observations.get_record(record)
    assert (stored["state"], stored["payload_hash"]) == ("draft", "")

    for user in ("bob", "root"):
        assert _ipp(client, record, user).status_code == 200, user
    assert [who for _, who in lco_calls] == ["bob", "root"]


def test_only_the_creator_or_an_admin_may_submit_a_test(client, db, lco_calls):
    record = _test_record(db, "OPENTGT", created_by="bob")
    _set_admin(db, "root")
    _make_group(db, "tess", "bob", "carol")
    digest = _ipp(client, record, "bob").json()["payload_hash"]
    plan = test_observations.get_record(record)["plan"]
    lco_calls.clear()

    for user in ("alice", "carol"):
        assert _submit(client, record, user, digest).status_code == 403, user
    assert lco_calls == []
    stored = test_observations.get_record(record)
    assert (stored["state"], stored["request_ids"]) == ("validated", [])
    # The refused submit carried plan edits; none reached the creator's record.
    assert stored["plan"] == plan != _EDITED_PLAN

    assert _submit(client, record, "bob", digest).status_code == 200
    assert lco_calls == [("submit", "bob")]
    stored = test_observations.get_record(record)
    assert (stored["state"], stored["plan"]) == ("submitted", _EDITED_PLAN)


def test_a_test_on_a_hidden_target_cannot_be_dry_run_or_submitted(client, db, lco_calls):
    record = _test_record(db, "HIDDENTGT", created_by="alice")
    _set_admin(db, "root")
    digest = _ipp(client, record, "root").json()["payload_hash"]
    before = test_observations.get_record(record)
    lco_calls.clear()

    # alice is denied the proposal: the record answers like one that does not exist.
    for response in (_ipp(client, record, "alice"), _submit(client, record, "alice", digest)):
        assert response.status_code == 404
    assert lco_calls == []
    assert test_observations.get_record(record) == before


def test_an_admin_may_submit_another_users_test(client, db, lco_calls):
    record = _test_record(db, "OPENTGT", created_by="bob")
    _set_admin(db, "root")
    digest = _ipp(client, record, "root").json()["payload_hash"]

    assert _submit(client, record, "root", digest).status_code == 200


# -- archive downloads ---------------------------------------------------------


def _job(job_id, user_name, *, objects=("OPENTGT",), obsdates=("260202",)):
    return {
        "job_id": job_id, "state": "running", "frames_total": 2, "frames_done": 0,
        "phase": "downloading", "results": [], "funpack_results": [],
        "instruments": ["muscat3"], "obsdates": list(obsdates), "objects": list(objects),
        "dest_dirs": [], "started_at": 1700000000.0, "finished_at": None, "error": None,
        "user_name": user_name,
    }


@pytest.fixture
def downloads(monkeypatch):
    """A fake download registry behind the three ``lco`` lookups the routes use."""
    jobs: dict[str, dict] = {}

    def status(job_id):
        if job_id not in jobs:
            raise lco.LcoError(_NOT_FOUND, status=404)
        return dict(jobs[job_id])

    def cancel(job_id):
        status(job_id)
        jobs[job_id]["state"] = "cancelling"
        return dict(jobs[job_id])

    monkeypatch.setattr(lco, "archive_download_status", status)
    monkeypatch.setattr(lco, "cancel_archive_download", cancel)
    monkeypatch.setattr(lco, "archive_download_jobs", lambda: [dict(j) for j in jobs.values()])
    persisted = []
    monkeypatch.setattr(web, "_persist_lco_archive_download_row", lambda row: persisted.append(row["key"]))
    return SimpleNamespace(jobs=jobs, persisted=persisted)


def _add(downloads, job):
    downloads.jobs[job["job_id"]] = job
    return job["job_id"]


def _cancel(client, job_id, user=None):
    headers = _headers(user) if user else {}
    return client.post(f"/api/lco/archive/download/{job_id}/cancel", headers=headers)


def _status(client, job_id, user):
    return client.get(f"/api/lco/archive/download/{job_id}", headers=_headers(user))


@pytest.mark.parametrize("user", ["bob", "root", "carol"])
def test_owner_admin_and_group_mate_may_cancel_a_download(client, db, downloads, user):
    _set_admin(db, "root")
    _make_group(db, "tess", "bob", "carol")
    job_id = _add(downloads, _job("j1", "bob"))

    assert _cancel(client, job_id, user).status_code == 200
    assert downloads.jobs[job_id]["state"] == "cancelling"


def test_unrelated_viewer_may_see_but_not_cancel_a_download(client, db, downloads):
    _make_group(db, "tess", "bob", "carol")
    _make_group(db, "k2", "alice")
    job_id = _add(downloads, _job("j1", "bob"))

    assert _status(client, job_id, "alice").status_code == 200
    refused = _cancel(client, job_id, "alice")
    assert refused.status_code == 403
    assert downloads.jobs[job_id]["state"] == "running"


def test_hidden_download_answers_like_an_unknown_one(client, db, downloads):
    job_id = _add(downloads, _job("j1", "bob", objects=("HIDDENTGT",), obsdates=("260201",)))
    downloads.jobs[job_id]["state"] = "done"

    for call in (_status, _cancel):
        hidden = call(client, job_id, "alice")
        unknown = call(client, "no-such-job", "alice")
        assert hidden.status_code == unknown.status_code == 404, call.__name__
        assert hidden.json() == unknown.json()
    assert downloads.persisted == []


def test_download_spanning_a_hidden_dataset_is_hidden_from_list_and_detail(client, db, downloads):
    job_id = _add(downloads, _job(
        "j1", "bob", objects=("OPENTGT", "HIDDENTGT"), obsdates=("260202", "260201"),
    ))

    listed = client.get("/api/lco/archive/downloads", headers=_headers("alice")).json()["jobs"]
    assert listed == []
    assert _status(client, job_id, "alice").status_code == 404
    assert _cancel(client, job_id, "alice").status_code == 404
    assert downloads.jobs[job_id]["state"] == "running"


@pytest.mark.parametrize("owner", ["", "anonymous"])
def test_ownerless_download_is_admin_only_when_signed_in(client, db, downloads, owner):
    _set_admin(db, "root")
    _make_group(db, "k2", "alice")
    job_id = _add(downloads, _job("j1", owner))

    assert _cancel(client, job_id, "alice").status_code == 403
    assert downloads.jobs[job_id]["state"] == "running"
    assert _cancel(client, job_id, "root").status_code == 200


def test_ownerless_download_may_be_cancelled_with_no_identity(client, db, downloads, monkeypatch):
    # Local single-user use: no authenticating proxy, so no identity at all.
    monkeypatch.delenv("MUSCAT_PROXY_SECRET")
    job_id = _add(downloads, _job("j1", ""))
    owned = _add(downloads, _job("j2", "bob"))

    assert _cancel(client, job_id).status_code == 200
    assert _cancel(client, owned).status_code == 403


def test_jobs_page_disables_cancel_for_a_viewer_who_may_not_cancel(client, db, downloads):
    _add(downloads, _job("j1", "bob"))

    def cancel_button(user):
        html = client.get("/jobs", headers=_headers(user)).text
        start = html.index('data-type="lco_archive_download" data-run="j1" data-job-action="cancel"')
        return html[start:html.index("</button>", start)]

    assert "disabled" in cancel_button("alice")
    assert "disabled" not in cancel_button("bob")
