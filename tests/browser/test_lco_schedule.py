"""The /lco/schedule planner: transit windows, then draft, check and submit.

Windows are computed locally, so they are tested against the fixture
ephemeris with no LCO account. The booking flow stubs only the LCO HTTP layer;
the server keeps MUSCAT_LCO_ALLOW_SUBMIT unset, so a confirmed submit must be
refused before anything is sent to LCO.
"""

from __future__ import annotations

import datetime
import re

from playwright.sync_api import expect
import pytest

# TOI-1000.01 in the fixture TOI catalog (seed.TOI_ROWS).
T0, PERIOD = 2461314.86, 2.17
RA, DEC = 117.929, 12.536
RANGE = ("2026-11-01", "2026-11-10")
PROPOSAL = "LCO2026B-002"
NO_TOKEN = ("HTTP 403: GET /api/lco/proposals", "status of 403")


def _generate_windows(page) -> None:
    page.fill("#sch-target", "TOI-1000")
    page.locator("#sch-target").blur()
    expect(page.locator("#sch-period")).not_to_have_value("")
    page.fill("#sch-range-start", RANGE[0])
    page.fill("#sch-range-end", RANGE[1])
    with page.expect_response("**/api/lco/windows", timeout=60_000):
        page.click("#btn-gen-windows")


def _mid_times_utc(page) -> list[datetime.datetime]:
    heads = [
        h.strip().upper()
        for h in page.locator("#windows-body")
        .locator("xpath=ancestor::table//thead//th")
        .all_text_contents()
    ]
    col = heads.index("MID (UTC)")
    return [
        datetime.datetime.strptime(
            row.locator("td").nth(col).inner_text().strip(), "%Y-%m-%d %H:%M"
        )
        for row in page.locator("#windows-body tr").all()
    ]


def _expected_mid_utc(epoch: int) -> datetime.datetime:
    """T0 + n*P in BJD_TDB, moved to the geocenter and expressed in UTC."""
    from astropy import units as u
    from astropy.coordinates import EarthLocation, SkyCoord
    from astropy.time import Time

    bjd = Time(T0 + epoch * PERIOD, format="jd", scale="tdb")
    geocenter = EarthLocation.from_geocentric(0, 0, 0, unit=u.m)
    ltt = bjd.light_travel_time(SkyCoord(RA, DEC, unit="deg"), location=geocenter)
    return (bjd - ltt).utc.to_datetime()


def test_without_a_token_windows_still_follow_the_ephemeris(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto("/lco/schedule")
    expect(page.locator("#msg-proposals")).to_have_text("Your LCO API token is not configured")
    _generate_windows(page)
    # Rows, not #msg-windows: a late target lookup can rewrite that message.
    expect(page.locator("#windows-body tr")).to_have_count(4)

    page.locator('#windows-table th .help-tooltip[data-tip^="Choose how"]').hover()
    expect(page.locator("#th-tip")).to_contain_text("sites that can observe")
    mids = _mid_times_utc(page)
    assert len(mids) == 4
    for mid in mids:
        epoch = round((mid - _expected_mid_utc(0)).total_seconds() / 86400 / PERIOD)
        assert abs((mid - _expected_mid_utc(epoch)).total_seconds()) <= 60  # shown to the minute

    # The first transit is visible from no site, so it cannot be picked.
    first = page.locator("#windows-body tr").first.locator("input[type=checkbox]")
    expect(first).to_be_hidden()

    page.reload()
    expect(page.locator("#windows-body tr")).to_have_count(4)
    assert page.input_value("#sch-target") == "TOI-1000"


def test_end_before_start_is_rejected(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto("/lco/schedule")
    page.fill("#sch-coords", f"{RA}, {DEC}")  # by hand, so no target lookup races the check
    page.fill("#sch-range-start", RANGE[1])
    page.fill("#sch-range-end", RANGE[0])
    page.click("#btn-gen-windows")
    expect(page.locator("#msg-windows")).to_have_text("End date must be after start date.")


@pytest.fixture
def lco_account(monkeypatch):
    """A saved LCO token and a stand-in observation portal; records each call."""
    from muscat_db import lco

    calls = []

    def lco_api_request(
        url, method="GET", data=None, user_name=None, token=None, require_own_token=False
    ):
        calls.append((method, url.split("?")[0]))
        if url.startswith("https://observe.lco.global/api/proposals/"):
            return {"count": 1, "results": [{"id": PROPOSAL, "title": "TOI follow-up"}]}
        if url.startswith("https://observe.lco.global/api/instruments/"):
            return {"1M0-SCICAM-SINISTRO": {}, "0M4-SCICAM-QHY600": {}, "2M0-SCICAM-MUSCAT": {}}
        if url == "https://observe.lco.global/api/requestgroups/max_allowable_ipp/":
            return {PROPOSAL: {"1M0": {"semester": "2026B", "max_allowable_ipp_value": 1.5}}}
        if url == "https://observe.lco.global/api/requestgroups/" and method == "POST":
            # A booking: one child request per submitted request, IDs from 101.
            return {
                "id": 10,
                "name": data.get("name"),
                "proposal": PROPOSAL,
                "state": "PENDING",
                "requests": [
                    {"id": 101 + i, "state": "PENDING", "windows": child.get("windows") or []}
                    for i, child in enumerate(data.get("requests") or [])
                ],
            }
        raise AssertionError(f"unexpected LCO call: {method} {url}")

    monkeypatch.setattr(lco, "_lco_api_request", lco_api_request)
    monkeypatch.setattr(lco, "get_user_lco_token", lambda user: "test-token")
    monkeypatch.setattr(lco, "_site_instruments_cache", {})
    return calls


def test_draft_check_and_submit_never_books_while_submission_is_disabled(page, lco_account):
    page.problems.allowed.extend(("HTTP 403: POST /api/lco/submit", "status of 403"))
    page.goto("/lco/schedule")
    expect(page.locator("#msg-proposals")).to_have_text("Loaded 1 proposals")
    page.select_option("#sch-proposal", PROPOSAL)
    _generate_windows(page)

    page.locator("#windows-body tr", has_text="Full @ ELP").locator("input[type=checkbox]").check()
    request = page.locator("#requests-body tr").first
    expect(request).to_contain_text("not drafted")

    with page.expect_response("**/api/lco/build"):
        page.click("#btn-create-draft")
    expect(request).to_contain_text("draft")
    expect(page.locator("#btn-dry-run")).to_be_enabled()

    with page.expect_response("**/api/lco/ipp"):
        page.click("#btn-dry-run")
    expect(page.locator("#msg-ipp")).to_have_text(
        "1 of 1 request(s) passed. Submit is enabled for those."
    )
    expect(request).to_contain_text("checked")
    expect(page.locator("#btn-submit")).to_be_enabled()

    page.click("#btn-submit")
    expect(page.locator("#message-modal-ok")).to_have_text("Submit")
    with page.expect_response("**/api/lco/submit") as resp:
        page.click("#message-modal-ok")
    assert resp.value.status == 403
    expect(page.locator("#msg-ipp")).to_contain_text("0 booked, 1 failed")
    expect(request).to_contain_text("Live submission is disabled on the server")
    assert ("POST", "https://observe.lco.global/api/requestgroups/") not in lco_account


def test_shared_and_private_sheet_dropdown_selects_distinct_values(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.route('**/api/ephemeris/target-info?*', lambda route: route.fulfill(json={
        'ok': True, 'planets': ['b'], 'datasets': [], 'ttv_runs': [],
        'sheet_configured': True, 'shared_sheet_configured': True,
        'shared_sheet_owner': 'jerome', 'sheet_ephemeris': {'b': {'t0': 2461314.5, 'period': 4.0}},
        'shared_sheet_ephemeris': {'b': {'t0': 2461315.5, 'period': 3.0}},
        'sheet_fit_ephemeris': {'b': {'t0': 2461316.5, 'period': 4.1}},
        'shared_sheet_fit_ephemeris': {'b': {'t0': 2461317.5, 'period': 3.1}},
    }))
    page.goto('/lco/schedule')
    page.fill('#sch-target', 'TOI-1000')
    page.locator('#sch-target').blur()
    expect(page.locator('#sch-source option[value="shared_gsheet"]')).to_have_text('Shared Google Sheet (jerome)')
    expect(page.locator('#sch-source option[value="gsheet"]')).to_have_text('My Google Sheet (private)')
    for source, period in [('shared_gsheet', '3'), ('gsheet', '4'), ('shared_gsheet_tc', '3.1'), ('gsheet_tc', '4.1')]:
        page.select_option('#sch-source', source)
        expect(page.locator('#sch-period')).to_have_value(period)


@pytest.mark.parametrize("shared", [False, True])
def test_unconfigured_sheet_sources_remain_visible_with_settings_hint(page, shared):
    page.problems.allowed.extend(NO_TOKEN)
    page.route('**/api/ephemeris/target-info?*', lambda route: route.fulfill(json={
        'ok': True, 'planets': ['b'], 'datasets': [], 'ttv_runs': [],
        'sheet_configured': False, 'shared_sheet_configured': shared,
    }))
    page.goto('/lco/schedule')
    with page.expect_response('**/api/ephemeris/target-info?*'):
        page.fill('#sch-target', 'TOI-1000')
        page.locator('#sch-target').blur()
    expect(page.locator('#sch-source option[value="gsheet"]')).to_contain_text('not configured')
    for source in ('gsheet', 'gsheet_tc', 'shared_gsheet', 'shared_gsheet_tc'):
        option = page.locator('#sch-source option[value="' + source + '"]')
        if shared and source.startswith('shared_'):
            expect(option).to_be_enabled()
        else:
            expect(option).to_be_disabled()
    # The setup hint lives in the source field's help tooltip, not between fields.
    expect(page.locator('#sheet-source-hint')).to_have_count(0)
    tip = page.locator('label[for="sch-source"] .help-tooltip')
    expect(tip).to_have_attribute('data-tip', re.compile(r'personal Google Sheet source in Settings'))


# HIP 67522 from coj, April 2027, 3 h transit: one full, one partial and one
# unobservable transit (see tests/test_lco_windows_upload.py).
UPLOAD_COORDS = "199.3, -40.6"
UPLOADED = "tc,tc_err\n2027-04-10T14:00:00Z,0.001\n2027-04-10T19:00:00Z,\n2027-04-10T02:00:00Z,\n"


def _upload_and_generate(page, tmp_path) -> None:
    page.goto("/lco/schedule")
    page.select_option("#sch-source", "upload")
    expect(page.locator("#sch-midtimes")).to_be_visible()
    page.fill("#sch-coords", UPLOAD_COORDS)  # by hand: no target lookup
    page.fill("#sch-range-start", "2027-04-01")
    page.fill("#sch-range-end", "2027-04-30")
    page.fill("#sch-duration", "3")
    page.fill("#sch-pad-before", "0")
    page.fill("#sch-pad-after", "0")
    page.select_option("#sch-sites", "coj")
    path = tmp_path / "midtimes.csv"
    path.write_text(UPLOADED)
    page.set_input_files("#sch-midtimes-file", str(path))
    expect(page.locator("#sch-midtimes")).to_have_value(UPLOADED)
    with page.expect_response("**/api/lco/windows", timeout=60_000):
        page.click("#btn-gen-windows")


def _visible_ratings(page) -> list[str]:
    return page.eval_on_selector_all(
        "#windows-body tr",
        "rows => rows.filter(r => r.style.display !== 'none').map(r => r.dataset.rating)",
    )


def test_uploaded_midtimes_are_rated_and_filtered(page, tmp_path):
    page.problems.allowed.extend(NO_TOKEN)
    _upload_and_generate(page, tmp_path)
    expect(page.locator("#windows-body tr")).to_have_count(3)
    expect(page.locator("#msg-windows")).to_contain_text("uploaded: 3 times (3 as UTC)")
    expect(page.locator("#win-counts")).to_have_text("3 transits: 1 full, 1 partial, 0 split, 1 none")
    # the uploaded uncertainty fills Mid unc; the rows without one show '-'
    expect(page.locator("#windows-body")).to_contain_text("± 1.44 min")

    expected = {"all": ["none", "full", "partial"], "obs": ["full", "partial"],
                "full": ["full"], "none": ["none"], "split": []}
    for mode, ratings in expected.items():
        page.select_option("#win-filter", mode)
        assert _visible_ratings(page) == ratings, mode

    with page.expect_download() as dl:
        page.click("#btn-win-csv")
    lines = open(dl.value.path()).read().splitlines()
    assert lines[0].startswith("epoch,mid_utc,mid_bjd_tdb,mid_unc_min")
    assert [line.split(",")[6] for line in lines[1:]] == ["none", "full", "partial"]

    # the list and the source survive a reload (which keeps the URL slug) and
    # a fresh visit, like the rest of the form
    for revisit in (page.reload, lambda: page.goto("/lco/schedule")):
        revisit()
        assert page.input_value("#sch-source") == "upload"
        assert page.input_value("#sch-midtimes") == UPLOADED.strip()
        expect(page.locator("#windows-body tr")).to_have_count(3)


def test_a_bad_uploaded_line_is_reported_by_number(page):
    page.problems.allowed.extend(NO_TOKEN + ("HTTP 400: POST /api/lco/windows", "status of 400"))
    page.goto("/lco/schedule")
    page.select_option("#sch-source", "upload")
    page.fill("#sch-coords", UPLOAD_COORDS)
    page.fill("#sch-range-start", "2027-04-01")
    page.fill("#sch-range-end", "2027-04-30")
    page.fill("#sch-duration", "3")
    page.fill("#sch-midtimes", "2461505.5\n3000.5\n")
    page.click("#btn-gen-windows")
    expect(page.locator("#msg-windows")).to_contain_text("line 2: tc '3000.5' looks like a reduced BJD")


def test_other_sources_hide_the_upload_box(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto("/lco/schedule")
    expect(page.locator("#sch-midtimes")).to_be_hidden()
    page.select_option("#sch-source", "upload")
    expect(page.locator("#sch-midtimes")).to_be_visible()
    page.select_option("#sch-source", "nasa")
    expect(page.locator("#sch-midtimes")).to_be_hidden()


def test_reload_keeps_fields_outside_the_url_slug(page):
    """The slug carries only target/coords/range/...; a reload keeps it, so the
    stored form has to fill in everything else rather than be discarded."""
    page.problems.allowed.extend(NO_TOKEN)
    page.goto("/lco/schedule")
    page.fill("#sch-coords", f"{RA}, {DEC}")
    page.fill("#sch-pad-before", "17")
    page.select_option("#sch-twilight", "nautical")
    page.select_option("#win-filter", "none")
    assert "#" in page.url  # the slug is in place
    page.reload()
    assert page.input_value("#sch-pad-before") == "17"
    assert page.input_value("#sch-twilight") == "nautical"
    assert page.input_value("#win-filter") == "none"
    assert page.input_value("#sch-coords") == f"{RA}, {DEC}"


def test_a_link_to_another_target_drops_the_stored_targets_ephemeris(page):
    """Opening a shared #target= link must not pair that target with the t0,
    period, source or windows resolved for the target stored in this browser."""
    page.problems.allowed.extend(NO_TOKEN + ("HTTP 404", "status of 404"))
    page.goto("/lco/schedule")
    _generate_windows(page)
    expect(page.locator("#windows-body tr")).to_have_count(4)
    stored_t0 = page.input_value("#sch-t0")
    page.select_option("#sch-source", "upload")
    page.fill("#sch-midtimes", "2461505.5")
    page.fill("#sch-pad-before", "17")
    page.locator("#sch-pad-before").blur()

    page.goto("about:blank")  # a hash-only change would not reload the page
    page.goto("/lco/schedule#target=NOT-A-STORED-TARGET")
    assert page.input_value("#sch-target") == "NOT-A-STORED-TARGET"
    assert page.input_value("#sch-t0") != stored_t0
    assert page.input_value("#sch-source") != "upload"
    assert page.input_value("#sch-midtimes") == ""
    expect(page.locator("#windows-body tr")).to_have_count(0)
    # settings that are not about the target still carry over
    assert page.input_value("#sch-pad-before") == "17"


def test_airmass_ranked_plans_can_be_selected_and_restored(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto("/lco/schedule")
    page.select_option("#sch-source", "upload")
    page.select_option("#sch-kind", "qhy600")
    page.fill("#sch-obs-airmass", "2")
    page.fill("#sch-coords", "330, 5")
    page.fill("#sch-range-start", "2026-11-04")
    page.fill("#sch-range-end", "2026-11-05")
    page.fill("#sch-duration", "2")
    page.fill("#sch-pad-before", "0")
    page.fill("#sch-pad-after", "0")
    page.fill("#sch-moon-sep", "0")
    page.fill("#sch-midtimes", "2026-11-04T02:00:00Z")
    with page.expect_response("**/api/lco/windows", timeout=60_000):
        page.click("#btn-gen-windows")
    select = page.locator(".plan-select")
    expect(select).to_have_count(1)
    expect(select).to_have_value("site:elp")
    expect(select.locator('option[value="site:elp"]')).to_contain_text("mean X 1.12")
    expect(select.locator('option[value="site:lsc"]')).to_contain_text("mean X 1.50")
    relay_ids = select.locator('option[value^="relay:"]').evaluate_all("opts => opts.map(o => o.value)")
    assert "relay:lsc>elp" in relay_ids and "relay:elp>lsc" in relay_ids
    page.locator("#windows-body input[type=checkbox]").check()
    for relay_id in relay_ids:
        select.select_option(relay_id)
        expect(page.locator("#requests-body tr")).to_have_count(2)
        expect(select).to_have_value(relay_id)
    page.reload()
    expect(page.locator(".plan-select")).to_have_value(relay_ids[-1])


@pytest.mark.parametrize(('today', 'end'), [('2026-10-30', '2026-11-30'), ('2027-01-31', '2027-02-28'), ('2028-01-31', '2028-02-29')])
def test_default_range_is_one_calendar_month(page, today, end):
    page.problems.allowed.extend(NO_TOKEN)
    page.clock.set_fixed_time(datetime.datetime.fromisoformat(today + 'T12:00:00+00:00'))
    page.goto('/lco/schedule')
    expect(page.locator('#sch-range-start')).to_have_value(today)
    expect(page.locator('#sch-range-end')).to_have_value(end)


def test_upload_disables_ignored_controls_and_skips_their_validation(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    page.fill('#sch-t0', 'invalid')
    page.fill('#sch-period', 'invalid')
    page.select_option('#sch-source', 'upload')
    for field in ('sch-t0', 'sch-period', 'sch-rank'):
        expect(page.locator('#' + field)).to_be_disabled()
    page.fill('#sch-coords', UPLOAD_COORDS)
    page.fill('#sch-duration', '3')
    page.fill('#sch-range-start', '2027-04-01')
    page.fill('#sch-range-end', '2027-04-30')
    page.fill('#sch-midtimes', UPLOADED)
    with page.expect_response('**/api/lco/windows', timeout=60_000) as response:
        page.click('#btn-gen-windows')
    assert response.value.json()['ok']
    page.select_option('#sch-source', '')
    expect(page.locator('#sch-t0')).to_be_enabled()
    expect(page.locator('#sch-period')).to_be_enabled()


@pytest.mark.parametrize('strategy', ['overlapping', 'chunked'])
def test_strategy_preview_and_rescue_settings_persist(page, lco_account, strategy):
    page.goto('/lco/schedule')
    _generate_windows(page)
    page.locator('#windows-body tr', has_text='Full @ ELP').locator('input[type=checkbox]').check()
    expect(page.locator('#requests-body tr')).to_have_count(1)
    expect(page.locator('#sch-auto-resubmit')).not_to_be_checked()
    page.select_option('#sch-strategy', strategy)
    page.fill('#sch-strategy-count', '3')
    page.locator('#sch-strategy-count').blur()
    expect(page.locator('#requests-body tr')).to_have_count(3)
    expect(page.locator('#strategy-summary')).to_contain_text('3 requests')
    page.check('#sch-auto-resubmit')
    page.fill('#sch-rescue-min-minutes', '25')
    page.locator('#sch-rescue-min-minutes').blur()
    page.reload()
    expect(page.locator('#sch-strategy')).to_have_value(strategy)
    expect(page.locator('#sch-strategy-count')).to_have_value('3')
    expect(page.locator('#sch-rescue-min-minutes')).to_have_value('25')
    expect(page.locator('#sch-auto-resubmit')).to_be_checked()
    expect(page.locator('#requests-body tr')).to_have_count(3)

    # Capture form params, not the preview labels, so the test verifies the
    # actual windows and opt-in thresholds sent to the draft endpoint.
    sent = []
    def build(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'payload': {'requests': []}})
    page.route('**/api/lco/build', build)
    page.click('#btn-create-draft')
    expect(page.locator('#msg-ipp')).to_contain_text('3 draft(s) created')
    assert len(sent) == 3
    windows = [p['windows'][0] for p in sent]
    start = [datetime.datetime.fromisoformat(w['start'].replace('Z', '+00:00')) for w in windows]
    end = [datetime.datetime.fromisoformat(w['end'].replace('Z', '+00:00')) for w in windows]
    assert len({p['name'] for p in sent}) == 3
    assert all(p['auto_resubmit']['min_minutes'] == 25 for p in sent)
    if strategy == 'overlapping':
        assert (start[1] - start[0]).total_seconds() == 300
        assert (end[2] - end[1]).total_seconds() == 300
        assert end[0] - start[0] == end[2] - start[2]
    else:
        # Ten minutes of padding on both sides means 20 minutes of overlap.
        assert (end[0] - start[1]).total_seconds() == pytest.approx(1200, abs=0.002)
        assert (end[1] - start[2]).total_seconds() == pytest.approx(1200, abs=0.002)


def test_rescue_monitor_shows_links_reasons_and_proposal_count(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.route('**/api/lco/monitored-requests', lambda route: route.fulfill(json={
        'ok': True,
        'requests': [
            {'request_id': 101, 'target': 'TOI-123', 'rescue_reason': 'auto-resubmitted as #202'},
            {'request_id': 202, 'target': 'TOI-123', 'supersedes_request_id': 101},
            {'request_id': 303, 'target': 'TOI-456', 'rescue_reason': 'not resubmitted: proposal rescue budget exhausted'},
        ],
        'rescue_usage': [{'proposal': 'P1', 'submitted': 1, 'attempts': 1, 'reserved_minutes': 90}],
    }))
    page.goto('/lco/schedule')
    expect(page.locator('#monitor-body')).to_contain_text('auto-resubmitted from #101')
    expect(page.locator('#monitor-body a', has_text='#202')).to_have_attribute('href', 'https://observe.lco.global/requests/202')
    expect(page.locator('#monitor-body')).to_contain_text('not resubmitted: proposal rescue budget exhausted')
    expect(page.locator('#rescue-usage')).to_contain_text('P1: 1 automatic submissions, 1 reserved attempts, 90.00 min reserved')


def test_create_drafts_needs_a_ticked_window_and_a_valid_strategy(page, lco_account):
    page.goto('/lco/schedule')
    _generate_windows(page)
    expect(page.locator('#windows-body tr').first).to_be_attached()
    draft = page.locator('#btn-create-draft')
    expect(draft).to_be_disabled()
    page.select_option('#sch-strategy', 'overlapping')
    expect(draft).to_be_disabled()
    box = page.locator('#windows-body tr', has_text='Full @ ELP').locator('input[type=checkbox]')
    box.check()
    expect(draft).to_be_enabled()
    page.fill('#sch-strategy-count', '1')
    page.locator('#sch-strategy-count').blur()
    expect(draft).to_be_disabled()
    page.fill('#sch-strategy-count', '3')
    page.locator('#sch-strategy-count').blur()
    expect(draft).to_be_enabled()
    box.uncheck()
    expect(draft).to_be_disabled()
    expect(draft).to_have_attribute('title', 'Generate windows and tick a row in the windows table first')


def test_rescue_note_describes_submit_first_cleanup(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    note = page.locator('p.lco-note', has_text='At most one replacement')
    expect(note).to_contain_text('The replacement is submitted first')
    expect(note).to_contain_text('a scheduled or running original is kept')
    expect(note).not_to_contain_text('canceled before replacement')


def _observing_field(page):
    return page.locator("#requests-body .req-obs-duration")


def _plot_end_input(page):
    return page.locator('#vis-prop-legs input[data-edge="end"]')


def _check_full_elp_window(page):
    """Generate windows for TOI-1000 and check the Full @ ELP row, which adds a
    request whose first observing-duration fit is fetched. Returns the row."""
    page.goto("/lco/schedule")
    expect(page.locator("#msg-proposals")).to_have_text("Loaded 1 proposals")
    page.select_option("#sch-proposal", PROPOSAL)
    page.fill("#sch-target", "TOI-1000")
    page.locator("#sch-target").blur()
    expect(page.locator("#sch-period")).not_to_have_value("")
    page.fill("#sch-coords", f"{RA}, {DEC}")  # by hand, so the plot link needs no lookup
    page.fill("#sch-duration", "3")  # the plot link refuses to open without a transit duration
    page.fill("#sch-range-start", RANGE[0])
    page.fill("#sch-range-end", RANGE[1])
    with page.expect_response("**/api/lco/windows", timeout=60_000):
        page.click("#btn-gen-windows")

    row = page.locator("#windows-body tr", has_text="Full @ ELP")
    with page.expect_response("**/api/lco/observing-duration", timeout=60_000):
        row.locator("input[type=checkbox]").check()
    return row


def test_observing_duration_follows_the_window_until_set_by_hand(page, lco_account):
    """The field shows the window fit, tracks a resize, sends a shorter value as
    repeat_duration, refuses a longer one, and Reset returns it to the fit."""
    row = _check_full_elp_window(page)
    field = _observing_field(page)
    expect(field).to_be_enabled()
    note = page.locator("#requests-body .req-obs-note")
    expect(note).to_contain_text("follows the window")
    default_h = float(field.input_value())
    fit_s = int(note.inner_text().split(" s")[0])
    assert abs(fit_s / 3600 - default_h) < 0.006
    request = page.locator("#requests-body tr").first
    span_text = request.locator("td").nth(5).inner_text()
    hours, minutes = span_text.split("(")[1].rstrip(")").replace("m", "").split("h ")
    span_s = int(hours) * 3600 + int(minutes) * 60
    assert fit_s < span_s  # the fit is shy of the window span (setup overhead, edge margin)

    # Shorten the window by an hour from the plot's typed end time: the default follows.
    with page.expect_response("**/api/lco/visibility?*"):
        row.locator(".vis-link").click()
    end_input = _plot_end_input(page)
    expect(end_input).to_be_enabled()
    end = datetime.datetime.strptime(end_input.input_value(), "%Y-%m-%d %H:%M")
    new_end = (end - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    with page.expect_response("**/api/lco/observing-duration", timeout=60_000):
        end_input.fill(new_end)
        end_input.press("Tab")
    # Response headers can arrive before the promise renders the new fit. The
    # temporary blank field also differs from default_h, so wait for readiness.
    expect(field).to_be_enabled()
    expect(field).not_to_have_value("")
    expect(field).not_to_have_value(f"{default_h:.2f}")
    shorter_h = float(field.input_value())
    # The fit is clipped to what the target can be observed, so an hour off the
    # window may cost the fit less than an hour, never more.
    assert 0 < default_h - shorter_h <= 1.0 + 0.02
    expect(note).to_contain_text("follows the window")

    # A shorter manual value is what Create drafts sends as repeat_duration.
    field.fill("1")
    field.press("Tab")
    expect(note).to_contain_text("3600 s")
    expect(note).to_contain_text("set by hand")
    with page.expect_request("**/api/lco/build") as built:
        page.click("#btn-create-draft")
    assert built.value.post_data_json["repeat_duration"] == 3600
    expect(request).to_contain_text("draft")
    request.locator(".req-json").click()
    expect(page.locator("#requests-body .req-payload")).to_contain_text('"repeat_duration": 3600')

    # Longer than the window fits is refused on the row, not sent.
    field.fill(f"{shorter_h + 0.5:.2f}")
    field.press("Tab")
    expect(note).to_contain_text("longer than the")
    page.click("#btn-create-draft")
    expect(request).to_contain_text("Observing duration: longer than")
    expect(page.locator("#msg-ipp")).to_contain_text("1 of 1 draft(s) failed")

    # Reset restores the fit and the value survives a reload.
    page.locator("#requests-body .req-obs-reset").click()
    expect(field).to_have_value(f"{shorter_h:.2f}")
    expect(note).to_contain_text("follows the window")
    field.fill("1.5")
    field.press("Tab")
    page.reload()
    expect(_observing_field(page)).to_have_value("1.50")
    expect(page.locator("#requests-body .req-obs-note")).to_contain_text("set by hand")


def test_stale_observing_fit_response_leaves_a_manual_duration_alone(page, lco_account):
    """A delayed fit for an old, shorter window must not replace the cached fit
    or cut a duration the observer set after widening the window."""
    row = _check_full_elp_window(page)
    field = _observing_field(page)
    expect(field).to_be_enabled()
    with page.expect_response("**/api/lco/visibility?*"):
        row.locator(".vis-link").click()
    end_input = _plot_end_input(page)
    expect(end_input).to_be_enabled()
    end = datetime.datetime.strptime(end_input.input_value(), "%Y-%m-%d %H:%M")

    # Hold the fit for a window shortened by an hour.
    held = []

    def hold_first(route):
        if held:
            route.continue_()
        else:
            held.append(route)

    page.route("**/api/lco/observing-duration", hold_first)
    short_end = (end - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    end_input.fill(short_end)
    end_input.press("Tab")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert held, "the shortened window never requested its fit"

    # Widen the window again (past the held one) and let its fit arrive.
    wide_end = (end - datetime.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M")
    with page.expect_response("**/api/lco/observing-duration", timeout=60_000):
        end_input.fill(wide_end)
        end_input.press("Tab")
    note = page.locator("#requests-body .req-obs-note")
    expect(note).to_contain_text("follows the window")
    wide_fit_s = int(note.inner_text().split(" s")[0])
    assert wide_fit_s > 7200  # the manual value below must fit the wide window

    field.fill("2")
    field.press("Tab")
    expect(note).to_contain_text("7200 s")
    expect(note).to_contain_text("set by hand")

    # The old, shorter fit arrives last. The client takes a response from the
    # network only after this fulfill, so give it a moment to run its handler.
    with page.expect_response("**/api/lco/observing-duration", timeout=60_000):
        held[0].fulfill(json={"ok": True, "repeat_duration": 3600})
    page.wait_for_timeout(500)
    # Redraw the rows from the cache: they must still show the wide window's
    # fit and the manual value, not the stale response's.
    page.dispatch_event("#sch-effective-filter", "change")
    expect(field).to_be_enabled()
    expect(field).to_have_value("2.00")
    expect(field).to_have_attribute("max", f"{wide_fit_s / 3600:.2f}")
    expect(note).to_contain_text("7200 s")
    page.reload()
    expect(_observing_field(page)).to_have_value("2.00")


def test_create_drafts_redrafts_a_submitted_request_after_confirmation(
    page, lco_account, monkeypatch
):
    """A settings change after a submit yields a second request from the same
    row: Create drafts asks once, naming the booked request IDs, then builds
    from the new settings while the earlier booking stays in monitoring."""
    monkeypatch.setenv("MUSCAT_LCO_ALLOW_SUBMIT", "1")
    page.goto("/lco/schedule")
    expect(page.locator("#msg-proposals")).to_have_text("Loaded 1 proposals")
    page.select_option("#sch-proposal", PROPOSAL)
    _generate_windows(page)
    page.locator("#windows-body tr", has_text="Full @ ELP").locator("input[type=checkbox]").check()
    request = page.locator("#requests-body tr").first
    expect(request).to_contain_text("not drafted")

    page.fill("#sch-effective-exptime", "60")
    page.locator("#sch-effective-exptime").blur()
    with page.expect_request("**/api/lco/build") as build:
        page.click("#btn-create-draft")
    assert build.value.post_data_json["exposure_time"] == 60
    with page.expect_response("**/api/lco/ipp"):
        page.click("#btn-dry-run")
    expect(request).to_contain_text("checked")
    page.click("#btn-submit")
    expect(page.locator("#message-modal-ok")).to_have_text("Submit")
    with page.expect_response("**/api/lco/submit") as resp:
        page.click("#message-modal-ok")
    assert resp.value.status == 200
    expect(request).to_contain_text("submitted")
    expect(request.locator("a", has_text="101")).to_have_count(1)
    expect(page.locator("#monitor-body tr", has_text="101")).to_have_count(1)
    assert ("POST", "https://observe.lco.global/api/requestgroups/") in lco_account

    # The change leaves the booked row alone; drafting again is what redoes it.
    page.fill("#sch-effective-exptime", "90")
    page.locator("#sch-effective-exptime").blur()
    expect(request).to_contain_text("submitted")

    # Declining the confirmation keeps the booked row as it was.
    page.click("#btn-create-draft")
    expect(page.locator("#message-modal-text")).to_contain_text("already submitted")
    expect(page.locator("#message-modal-text")).to_contain_text("101")
    page.click("#message-modal-cancel")
    expect(request).to_contain_text("submitted")

    page.click("#btn-create-draft")
    expect(page.locator("#message-modal-ok")).to_have_text("Create drafts")
    with page.expect_request("**/api/lco/build") as build:
        page.click("#message-modal-ok")
    assert build.value.post_data_json["exposure_time"] == 90
    expect(request).to_contain_text("draft")
    expect(request).not_to_contain_text("submitted")
    expect(page.locator("#msg-ipp")).to_contain_text("1 draft(s) created")
    expect(page.locator("#monitor-body tr", has_text="101")).to_have_count(1)


# --- Ephemeris provenance (#383) ---------------------------------------------
LEONARDI = {"label": "Leonardi et al. 2024",
            "url": "https://ui.adsabs.harvard.edu/abs/2024A&A...686A..84L/abstract"}
IVSHINA = {"label": "Ivshina & Winn 2022",
           "url": "https://ui.adsabs.harvard.edu/abs/2022ApJS..259...62I/abstract"}
NASA_B = {"t0": T0, "period": PERIOD, "duration": 2.5, "source": "NASA",
          "refs": {"t0": LEONARDI, "period": IVSHINA, "duration": LEONARDI}}


def _provenance_info(ref, nasa=None, toi=None, datasets=(), seed=...):
    info = {
        'ok': True, 'target': 'TOI-1000', 'planets': ['b'], 'ttv_runs': [],
        'coordinates': {'ra': RA, 'dec': DEC, 'source': 'toi', 'epoch': 2015.5},
        'reference_ephemeris': {'b': ref}, 'nasa_ephemeris': {'b': nasa or {}},
        'toi_ephemeris': {'b': toi or {}},
        'linear_fit_seed': {'b': {'source': ref['source'], 't0': ref['t0'],
                                  'period': ref['period'], 'refs': ref.get('refs', {})}},
        'datasets': list(datasets), 'sheet_configured': False, 'shared_sheet_configured': False,
    }
    if seed is None:  # an older server that does not report linear_fit_seed
        del info['linear_fit_seed']
    elif seed is not ...:
        info['linear_fit_seed'] = {'b': seed}
    return info


def _load_target(page, info):
    page.problems.allowed.extend(NO_TOKEN)
    page.route('**/api/ephemeris/target-info?*', lambda route: route.fulfill(json=info))
    page.goto('/lco/schedule')
    with page.expect_response('**/api/ephemeris/target-info?*'):
        page.fill('#sch-target', 'TOI-1000')
        page.locator('#sch-target').blur()


def test_linear_fit_names_its_seed_and_links_to_it(page):
    dataset = {'instrument': 'muscat2', 'date': '260101', 'run_id': '', 'run_name': 'legacy',
               'target': 'TOI-1000', 'planets_fitted': 'b', 'planets_ephem': {'b': {}}}
    _load_target(page, _provenance_info(NASA_B, nasa=NASA_B, datasets=[dataset]))
    page.route('**/api/ephemeris/calculate', lambda route: route.fulfill(json={
        'ok': True, 'results': {'b': {'t0_fit': T0 + 0.001, 't0_fit_unc': 0.0002,
                                      'period_fit': PERIOD, 'period_fit_unc': 0.00001,
                                      'was_fit': True, 'points': [{'checked': True}] * 3}}}))
    option = page.locator('#sch-source option[value="linear"]')
    expect(option).to_have_text('linear fit (seeded from NASA: Leonardi et al. 2024)')

    page.select_option('#sch-source', 'linear')
    expect(page.locator('#src-t0')).to_have_text('LINEAR')
    expect(page.locator('#src-t0')).to_have_attribute(
        'aria-label', 'LINEAR: Linear fit seeded from NASA (Leonardi et al. 2024)')
    prov = page.locator('#ephem-provenance')
    expect(prov).to_contain_text('Linear fit seeded from NASA')
    expect(prov.get_by_role('link', name='Leonardi et al. 2024').first).to_have_attribute('href', LEONARDI['url'])
    expect(prov.get_by_role('link', name='Ivshina & Winn 2022')).to_have_attribute('href', IVSHINA['url'])
    # styles.css draws the ↗ for target=_blank links; the text must not repeat it.
    expect(prov.get_by_role('link', name='Ivshina & Winn 2022')).to_have_text('Ivshina & Winn 2022')
    expect(prov.get_by_role('link', name='check on the Ephemeris page')).to_have_attribute(
        'href', '/ephemeris?targets=TOI-1000')
    expect(prov).to_contain_text('Duration: NASA')
    expect(prov).to_contain_text('linear fit has no duration of its own')


DISTINCT_REF = {"t0": T0 + 1.0, "period": PERIOD + 0.1, "source": "local CSV"}
DISTINCT_NASA = {"t0": T0 + 2.0, "period": PERIOD + 0.2, "source": "NASA"}
DISTINCT_TOI = {"t0": T0 + 3.0, "period": PERIOD + 0.3, "source": "TOI"}
_LINEAR_DATASET = {'instrument': 'muscat2', 'date': '260101', 'run_id': '', 'run_name': 'legacy',
                   'target': 'TOI-1000', 'planets_fitted': 'b', 'planets_ephem': {'b': {}}}


def _calculate_body(page, info):
    _load_target(page, info)
    page.route('**/api/ephemeris/calculate', lambda route: route.fulfill(json={
        'ok': True, 'results': {'b': {'t0_fit': T0, 't0_fit_unc': 0.0002, 'period_fit': PERIOD,
                                      'period_fit_unc': 0.00001, 'was_fit': True,
                                      'points': [{'checked': True}] * 3}}}))
    with page.expect_request('**/api/ephemeris/calculate') as req:
        page.select_option('#sch-source', 'linear')
    return req.value.post_data_json['planets_ephem']['b']


def test_linear_fit_anchors_on_the_seed_the_server_reported(page):
    # Reference, NASA and TOI all differ, and the server chose TOI: the fit must
    # anchor on TOI even though the page would have picked the reference.
    seed = {'source': 'TOI', 't0': DISTINCT_TOI['t0'], 'period': DISTINCT_TOI['period'], 'refs': {}}
    info = _provenance_info(DISTINCT_REF, nasa=DISTINCT_NASA, toi=DISTINCT_TOI,
                            datasets=[_LINEAR_DATASET], seed=seed)
    body = _calculate_body(page, info)
    assert body == {'t0': DISTINCT_TOI['t0'], 'period': DISTINCT_TOI['period']}
    expect(page.locator('#ephem-provenance')).to_contain_text('Linear fit seeded from TOI')


def test_linear_fit_falls_back_to_the_page_pick_for_an_older_server(page):
    info = _provenance_info(DISTINCT_REF, nasa=DISTINCT_NASA, toi=DISTINCT_TOI,
                            datasets=[_LINEAR_DATASET], seed=None)
    body = _calculate_body(page, info)
    assert body == {'t0': DISTINCT_REF['t0'], 'period': DISTINCT_REF['period']}


def test_auto_names_the_catalog_it_resolved_to(page):
    _load_target(page, _provenance_info(NASA_B, nasa=NASA_B))
    expect(page.locator('#src-t0')).to_have_text('AUTO → NASA')
    prov = page.locator('#ephem-provenance')
    expect(prov).to_contain_text('t0 / period: NASA — t0: Leonardi et al. 2024')
    # The t0 / period and Duration lines share one row when there is room.
    lines = prov.locator('.prov-line')
    expect(lines).to_have_count(2)
    assert abs(lines.nth(0).bounding_box()['y'] - lines.nth(1).bounding_box()['y']) < 2
    # The fields already show the values; the status line only names the source.
    expect(page.locator('#msg-windows')).to_have_text('AUTO → NASA ephemeris loaded')


def test_a_catalog_without_references_adds_no_provenance_line(page):
    # The field badges already name the catalog, so a line that could only say
    # "NASA — reference not recorded" would repeat them.
    nasa = {"t0": T0, "period": PERIOD, "duration": 2.5, "source": "NASA"}
    _load_target(page, _provenance_info(nasa, nasa=nasa))
    expect(page.locator('#src-t0')).to_have_text('AUTO → NASA')
    expect(page.locator('#src-duration')).to_have_text('NASA')
    expect(page.locator('#ephem-provenance')).to_have_text('')


def test_borrowed_duration_is_explained_without_a_reference(page):
    local = {"t0": T0, "period": PERIOD, "source": "local CSV"}
    toi = {"t0": T0, "period": PERIOD, "duration": 2.0, "source": "TOI"}
    _load_target(page, _provenance_info(local, toi=toi))
    expect(page.locator('#src-t0')).to_have_text('AUTO → local CSV')
    prov = page.locator('#ephem-provenance')
    # Duration is borrowed from TOI, so the panel says so; the t0 / period line
    # has no reference to add and is left to the field badges.
    expect(prov.locator('.prov-line')).to_have_count(1)
    expect(prov).to_have_text('Duration: TOI (local CSV has no duration for b)')


def test_help_icons_are_keyboard_focusable_and_described(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    icon = page.locator('label[for="sch-source"] .help-tooltip')
    expect(icon).to_have_attribute('tabindex', '0')
    expect(icon).to_have_attribute('role', 'button')
    desc_id = icon.get_attribute('aria-describedby')
    assert desc_id
    assert 'linear fit' in page.locator('#' + desc_id).text_content()
    icon.focus()
    expect(icon).to_be_focused()
    # The help text stays out of the select's accessible name.
    expect(page.get_by_role('combobox', name='Ephemeris source Help')).to_be_visible()


def test_form_rows_keep_related_fields_together(page):
    """Ephemeris and padding share the grid; provenance and hints sit below,
    and the strategy fields form one row instead of full-width blocks."""
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')

    def box(sel):
        return page.locator(sel).bounding_box()

    def cell(sel):
        return page.locator(sel).locator('xpath=ancestor::div[contains(@class,"lco-field")][1]').bounding_box()

    def same_row(a, b):
        return abs(cell(a)['y'] - cell(b)['y']) < 2

    # No hint under the source select stretches its grid row: the neighbouring
    # input reaches the bottom of its cell instead of leaving a gap below it.
    assert same_row('#sch-source', '#sch-coords')
    coords, coords_cell = box('#sch-coords'), cell('#sch-coords')
    # The hint left a ~138 px gap; allow a few px for font metrics (CI: 2.1 px).
    assert coords_cell['y'] + coords_cell['height'] - (coords['y'] + coords['height']) < 8
    # The padding fields follow the ephemeris fields on the same row.
    assert same_row('#sch-pad-before', '#sch-t0')
    # Provenance comes after the padding fields, not before them.
    order = page.evaluate("""() => {
        const grid = document.getElementById('ephem-provenance').parentElement;
        const kids = Array.from(grid.children);
        return [kids.indexOf(document.getElementById('ephem-provenance')),
                kids.indexOf(document.getElementById('sch-include-padding').closest('.lco-field'))];
    }""")
    assert order[0] > order[1]
    # Strategy fields are laid out side by side at grid width, not full width.
    page.click('.lco-tab[data-tab="science"]')
    ids = ['#sch-strategy', '#sch-strategy-count', '#sch-strategy-offset',
           '#sch-strategy-before', '#sch-strategy-after']
    assert all(same_row(i, ids[0]) for i in ids)
    section = box('#single-submit-section')
    assert box('#sch-strategy-count')['width'] < section['width'] / 3


def _target_info_stub(page, seen, held=None):
    """Answer target-info lookups, recording each target asked for.

    A target listed in ``held`` gets no answer until the test fulfils it.
    """
    def handle(route):
        target = re.search(r"target=([^&]*)", route.request.url).group(1).replace("%20", " ")
        seen.append(target)
        if held is not None and target in held:
            held[target] = route
            return
        route.fulfill(json={
            'ok': True, 'target': target, 'planets': ['b'], 'datasets': [], 'ttv_runs': [],
            'coordinates': {'ra': 201.0, 'dec': -50.0, 'source': 'nasa'},
            'nasa_ephemeris': {'b': {'t0': 2461314.5, 'period': 6.96, 'source': 'NASA'}},
        })
    page.route('**/api/ephemeris/target-info?*', handle)


def test_target_is_looked_up_once_committed_not_per_keystroke(page):
    page.problems.allowed.extend(NO_TOKEN)
    seen = []
    _target_info_stub(page, seen)
    page.goto('/lco/schedule')
    # Slower than any debounce, so a per-keystroke lookup would fire mid-name.
    page.locator('#sch-target').press_sequentially('HIP 67522', delay=400)
    assert seen == []
    expect(page.locator('#ephem-provenance')).to_have_text('')
    with page.expect_response('**/api/ephemeris/target-info?*'):
        page.locator('#sch-target').press('Enter')
    expect(page.locator('#sch-period')).to_have_value('6.96')
    assert seen == ['HIP 67522']

    # Picking a datalist suggestion commits the name without a blur.
    with page.expect_response('**/api/ephemeris/target-info?*'):
        page.evaluate("""() => {
            const t = document.getElementById('sch-target');
            t.value = 'TOI-1000';
            t.dispatchEvent(new InputEvent('input', {inputType: 'insertReplacementText', bubbles: true}));
        }""")
    assert seen == ['HIP 67522', 'TOI-1000']


def test_late_answer_for_a_previous_target_is_ignored(page):
    page.problems.allowed.extend(NO_TOKEN)
    seen, held = [], {'HI': None}
    _target_info_stub(page, seen, held)
    page.goto('/lco/schedule')
    page.fill('#sch-target', 'HI')
    with page.expect_request('**/api/ephemeris/target-info?*'):
        page.locator('#sch-target').press('Enter')
    with page.expect_response('**/api/ephemeris/target-info?*'):
        page.fill('#sch-target', 'HIP 67522')
        page.locator('#sch-target').press('Enter')
    expect(page.locator('#sch-period')).to_have_value('6.96')
    assert held['HI'] is not None
    with page.expect_response('**/api/ephemeris/target-info?*'):
        held['HI'].fulfill(json={'ok': True, 'target': 'HI', 'planets': [], 'datasets': [], 'ttv_runs': []})
    page.wait_for_timeout(200)  # let the late answer's handler run
    expect(page.locator('#msg-windows')).not_to_contain_text('Coordinates not found')
    expect(page.locator('#sch-period')).to_have_value('6.96')
    expect(page.locator('#sch-coords')).to_have_value('201.00000, -50.00000')


def test_calculated_exposure_counts_and_type_help(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    for kind, count_id in [('sinistro', 'sch-sin-count'), ('qhy600', 'sch-sin-count'), ('muscat', 'sch-count')]:
        page.select_option('#sch-kind', kind)
        count = page.locator('#' + count_id)
        expect(count).to_be_visible()
        expect(count).to_have_attribute('readonly', '')
        tooltip = page.locator(f'label[for="{count_id}"] .help-tooltip')
        tooltip.focus()
        expect(tooltip).to_have_accessible_description(
            'Calculated from the observing window and exposure time. REPEAT_EXPOSE repeats one exposure block '
            'for the observing duration.' + (' Each exposure covers all 4 bands simultaneously.' if kind == 'muscat' else '')
        )
    type_help = page.locator('label[for="sch-type"] .help-tooltip')
    type_help.focus()
    expect(type_help).to_have_accessible_description(
        'REPEAT_EXPOSE repeats the sequence for the observing duration. EXPOSE runs the calculated exposure count once.'
    )


def test_instrument_defaults_and_saved_guiding(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    for kind, guiding, airmass, moon in [('sinistro', 'ON', '2', '30'), ('muscat', 'OFF', '2', '30'), ('qhy600', 'ON', '2', '30')]:
        page.select_option('#sch-kind', kind)
        assert page.input_value('#sch-guiding-config') == guiding
        assert page.input_value('#sch-obs-airmass') == airmass
        assert page.input_value('#sch-moon-sep') == moon
    page.select_option('#sch-kind', 'muscat')
    page.select_option('#sch-guiding-config', 'ON')
    page.fill('#sch-obs-airmass', '1.8')
    page.locator('#sch-obs-airmass').blur()
    page.reload()
    assert page.input_value('#sch-guiding-config') == 'ON'
    assert page.input_value('#sch-obs-airmass') == '1.8'


@pytest.mark.parametrize('site,instrument', [('ogg', 'muscat3'), ('coj', 'muscat4')])
@pytest.mark.parametrize('button,path', [('btn-exp', '/exposure'), ('btn-fov', '/fov')])
def test_preview_uses_site_camera(page, site, instrument, button, path):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    page.select_option('#sch-kind', 'muscat')
    page.select_option('#sch-sites', site)
    page.fill('#sch-target', 'TOI-1000')
    # Capture navigation without running external catalog queries on the destination.
    page.route('**' + path + '?**', lambda route: route.fulfill(body='preview'))
    page.click('#' + button)
    page.wait_for_url('**' + path + '?**')
    assert 'inst=' + instrument in page.url


def test_manual_instrument_change_preserves_constraints_and_windows(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    page.fill('#sch-obs-airmass', '1.9')
    page.fill('#sch-moon-sep', '25')
    _generate_windows(page)
    expect(page.locator('#windows-body tr')).to_have_count(4)

    for kind in ('qhy600', 'muscat', 'sinistro'):
        page.select_option('#sch-kind', kind)
        expect(page.locator('#sch-obs-airmass')).to_have_value('1.9')
        expect(page.locator('#sch-moon-sep')).to_have_value('25')
        expect(page.locator('#windows-body tr')).to_have_count(4)


def test_automatic_instrument_change_keeps_constraints_and_selection(page):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    # A stored kind that is no longer an option (older saved form) leaves the
    # Instrument blank, so checking a window picks the instrument automatically.
    page.evaluate("localStorage.setItem('lco:schedule:options', JSON.stringify({'sch-kind': 'muscat3'}))")
    page.goto('/lco/schedule')
    assert page.input_value('#sch-kind') == ''
    page.fill('#sch-obs-airmass', '2')
    page.fill('#sch-moon-sep', '25')
    _generate_windows(page)
    page.select_option('#sch-guiding-config', 'OFF')
    row = page.locator('#windows-body tr', has_text='Full @ ELP')
    row.locator('input[type=checkbox]').check()

    assert page.input_value('#sch-kind') == 'sinistro'
    assert page.input_value('#sch-guiding-config') == 'ON'
    assert page.input_value('#sch-obs-airmass') == '2'
    assert page.input_value('#sch-moon-sep') == '25'
    expect(page.locator('#windows-body tr')).to_have_count(4)
    expect(row.locator('input[type=checkbox]')).to_be_checked()


@pytest.mark.parametrize('kind,default', [('sinistro', 'ON'), ('qhy600', 'ON'), ('muscat', 'OFF')])
def test_legacy_guiding_migrates_once(page, kind, default):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    page.evaluate("""kind => localStorage.setItem('lco:schedule:options', JSON.stringify({
        'sch-kind': kind, 'sch-guiding-config': 'OFF',
        'sch-obs-airmass': '1.9', 'sch-moon-sep': '22',
        'sch-range-start': '2026-11-01', 'sch-range-end': '2026-11-10'
    }))""", kind)
    page.goto('/lco/schedule')
    expect(page.locator('#sch-kind')).to_have_value(kind)
    expect(page.locator('#sch-guiding-config')).to_have_value(default)
    expect(page.locator('#sch-obs-airmass')).to_have_value('1.9')
    expect(page.locator('#sch-moon-sep')).to_have_value('22')
    page.reload()
    expect(page.locator('#sch-guiding-config')).to_have_value(default)
    choice = 'ON' if kind == 'muscat' else 'OFF'
    page.select_option('#sch-guiding-config', choice)
    page.reload()
    expect(page.locator('#sch-guiding-config')).to_have_value(choice)


@pytest.mark.parametrize('tab,instrument', [('science', 'muscat4'), ('test', 'muscat3')])
@pytest.mark.parametrize('button,path', [('btn-exp', '/exposure'), ('btn-fov', '/fov')])
def test_preview_uses_active_tab_after_science_site_change(page, tab, instrument, button, path):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    page.select_option('#sch-kind', 'muscat')
    page.select_option('#sch-sites', 'ogg')
    _generate_windows(page)
    page.locator('#windows-body input[type=checkbox]:visible').first.check()
    expect(page.locator('#sch-muscat-site')).to_have_value('ogg')
    page.select_option('#sch-sites', 'coj')
    expect(page.locator('#windows-body tr')).to_have_count(0)
    if tab == 'test':
        page.click('[data-tab="test"]')
        page.select_option('#sch-muscat-site', 'ogg')
    page.route('**' + path + '?**', lambda route: route.fulfill(body='preview'))
    page.click('#' + button)
    page.wait_for_url('**' + path + '?**')
    assert 'inst=' + instrument in page.url


@pytest.mark.parametrize('tab', ['science', 'test'])
@pytest.mark.parametrize('button', ['btn-exp', 'btn-fov'])
def test_preview_requires_active_tab_muscat_site(page, tab, button):
    page.problems.allowed.extend(NO_TOKEN)
    page.goto('/lco/schedule')
    page.select_option('#sch-kind', 'muscat')
    page.fill('#sch-target', 'TOI-1000')
    page.click('[data-tab="test"]')
    page.select_option('#sch-muscat-site', 'ogg' if tab == 'science' else '')
    page.select_option('#sch-sites', '' if tab == 'science' else 'coj')
    page.click('[data-tab="' + tab + '"]')
    page.route('**/fov?**', lambda route: route.fulfill(body='unexpected preview'))
    page.route('**/exposure?**', lambda route: route.fulfill(body='unexpected preview'))
    page.click('#' + button)
    expect(page.locator('#message-modal-text')).to_contain_text('Please select an instrument and site')
    assert '/lco/schedule' in page.url
