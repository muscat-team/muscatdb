"""The /target page: datasets table, per-night notes, and the archive sections."""

from __future__ import annotations

import csv
import json
import re
import shutil

from PIL import Image
from playwright.sync_api import expect
import pytest


URL = "/target?name=TOI-1000"
ROWS = "#datasets-table tbody tr"

# Sections that query an outside service (or an absent local catalog) when
# opened, and what each says offline: a readable reason, never a hang or a JS
# error. ESO and LAMOST answer 502 when their archive is unreachable.
ARCHIVE_SECTIONS = {
    "ads-details": ("save your token in Settings", False),
    "harps-rv-details": ("HARPS RVBank lookup failed", False),
    "eso-archive-details": ("ESO archive lookup failed", True),
    "lamost-archive-details": ("LAMOST archive lookup failed", True),
    "lamost-rv-details": ("LAMA_stars catalog not found", False),
}
STILL_LOADING = ("Querying", "Loading", "Searching")


def _visible_dates(page) -> list[str]:
    return page.eval_on_selector_all(
        ROWS, "rows => rows.filter(r => r.style.display !== 'none').map(r => r.dataset.date)"
    )


def test_datasets_show_pipeline_status_and_filter(page):
    page.goto(URL)
    assert sorted(_visible_dates(page)) == ["261001", "261003"]
    muscat3 = page.locator(f'{ROWS}[data-date="261001"]')
    assert muscat3.get_attribute("data-phot") == "Y" and muscat3.get_attribute("data-fit") == "Y"
    assert page.locator(f'{ROWS}[data-date="261003"]').get_attribute("data-phot") == "N"

    page.fill('#datasets-table tr.filter-row input[data-col="phot"]', "Y")
    assert _visible_dates(page) == ["261001"]
    page.fill('#datasets-table tr.filter-row input[data-col="phot"]', "")
    page.fill("#dataset-search", "sinistro")
    assert _visible_dates(page) == ["261003"]


def test_download_target_observations_csv(page):
    page.goto(URL)
    page.fill("#dataset-search", "sinistro")
    with page.expect_download() as download:
        page.get_by_role("link", name="CSV").click()
    assert download.value.suggested_filename == "TOI1000-observations.csv"
    with download.value.path().open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert {r["instrument"]: r["telescopes"] for r in rows} == {"muscat3": "", "sinistro": "lsc1m005"}
    assert sorted((r["date"], r["instrument"], r["photometry_run_status"]) for r in rows) == [
        ("261001", "muscat3", "full"), ("261003", "sinistro", "none"),
    ]


def test_dataset_links_open_photometry_and_fit(page):
    page.goto(URL)
    row = page.locator(f'{ROWS}[data-date="261001"]')
    row.locator('a[title="transit fit"]').click()
    page.wait_for_url("**/transit-fit?**")
    assert "inst=muscat3" in page.url and "date=261001" in page.url


@pytest.mark.parametrize("usable", [4, 3, 0])
def test_open_band_summary_from_observation(page, live_server, usable):
    run = live_server.root / "prose" / "muscat3" / "261001" / "_runs" / "TOI-1000" / "summary"
    run.mkdir()
    bands = {
        name: {"outcome": "usable", "target_index": 0, "identification_method": "wcs_match",
               "comparison_stars": [1, 3], "aperture_radius_px": 4.75}
        if i < usable else {"outcome": "failed", "failure_reason": "target not located"}
        for i, name in enumerate(("gp", "rp", "ip", "zs"))
    }
    try:
        (run / "band_outcomes.json").write_text(json.dumps(
            {"version": 1, "target": "TOI-1000", "bands": bands}
        ))
        page.goto(URL)
        label = f"{usable}/4 usable bands"
        page.get_by_role("link", name=label).click()
        page.wait_for_url("**/photometry?**run=summary")
        expect(page.get_by_role("heading", name=label)).to_be_visible()
        summary = page.locator("#output-area section").filter(has_text=label)
        expect(summary.locator("tbody tr")).to_have_count(4)
        if usable:
            expect(summary.locator("tr").filter(has_text="gp")).to_contain_text("wcs match")
        if usable < 4:
            expect(summary.locator("tr").filter(has_text="zs")).to_contain_text("target not located")
    finally:
        shutil.rmtree(run)


def test_note_add_edit_delete(page, live_server):
    page.goto(URL)
    cell = page.locator(f'{ROWS}[data-date="261003"] .note-cell')
    cell.click()
    cell.locator("textarea").fill("clouds <b>after</b> egress")
    with page.expect_response(lambda r: r.url.endswith("/note") and r.request.method == "PUT"):
        cell.locator("button.save").click()
    assert cell.locator(".note-text").inner_text() == "clouds <b>after</b> egress"
    assert cell.locator(".note-text b").count() == 0  # stored and shown as text
    assert live_server.sql(
        "SELECT note FROM target_notes WHERE obsdate = '261003' AND instrument = 'sinistro'"
    ) == [("clouds <b>after</b> egress",)]

    page.reload()
    cell = page.locator(f'{ROWS}[data-date="261003"] .note-cell')
    assert cell.locator(".note-text").inner_text() == "clouds <b>after</b> egress"

    cell.click()
    with page.expect_response(lambda r: r.url.endswith("/note") and r.request.method == "DELETE"):
        cell.locator("button.del").click()
    assert cell.locator(".note-placeholder").is_visible()
    assert live_server.sql("SELECT note FROM target_notes WHERE obsdate = '261003'") == []


def _open_section(page, section: str) -> str:
    page.goto(URL)
    page.locator(f"#{section} > summary").click()
    page.wait_for_load_state("networkidle")
    page.wait_for_function(
        """([id, words]) => {
             const t = document.getElementById(id).innerText;
             return !words.some(w => t.includes(w + '…') || t.includes(w + '...'));
           }""",
        arg=[section, list(STILL_LOADING)],
    )
    return page.locator(f"#{section}").inner_text()


@pytest.mark.parametrize("section", list(ARCHIVE_SECTIONS))
def test_archive_section_settles_offline_with_a_reason(page, section):
    message, answers_502 = ARCHIVE_SECTIONS[section]
    if answers_502:
        page.problems.allowed += ["HTTP 502", "status of 502"]
    assert message in _open_section(page, section)


def test_exofop_section_reports_an_unreachable_exofop(page):
    text = _open_section(page, "exofop-obslog-details")
    assert "No ExoFOP time-series entries reported" not in text
    assert "ExoFOP lookup failed" in text


def test_exofop_obslog_names_the_planet_of_each_row(page):
    # Field names as ExoFOP's target.php?json returns them. A non-TOI row has
    # only tsplname, so the column falls back to it.
    report = {
        "ok": True, "toi": "1000", "tic": None, "total": 2,
        "time_series": [
            {"tstoi": "TOI 1000.01", "tsplname": "TIC 50365310.01",
             "tstel": "ASTEP-ANTARCTICA (0.4 m)", "tsdate": "2025-05-16", "tsnum": "3200"},
            {"tstoi": "", "tsplname": "TIC 50365310.02",
             "tstel": "ASTEP-ANTARCTICA (0.4 m)", "tsdate": "2025-06-01", "tsnum": "100"},
        ],
    }
    page.route("**/api/lco/archive/exofop?*", lambda route: route.fulfill(json=report))
    _open_section(page, "exofop-obslog-details")
    headers = page.locator("#exofop-obslog-table thead th").all_inner_texts()
    assert re.sub(r"\s*\?$", "", headers[0]) == "Planet"
    first_cells = page.locator("#exofop-obslog-tbody tr td:first-child").all_inner_texts()
    assert first_cells == ["TOI 1000.01", "TIC 50365310.02"]


def test_observations_headers_explain_each_column_without_sorting(page):
    page.goto(URL)
    headers = page.locator("#datasets-table thead tr:first-child th")
    assert headers.count() == headers.locator(".help-tooltip").count() == 11
    dates = _visible_dates(page)
    frames_help = page.locator('#datasets-table th[data-sort-attr="frames"] .help-tooltip')
    frames_help.hover()
    bubble = page.locator("#th-tip")
    expect(bubble).to_be_visible()
    expect(bubble).to_contain_text("summed over all bands")
    box = bubble.bounding_box()
    assert box["y"] >= 0 and box["x"] >= 0 and box["x"] + box["width"] <= page.viewport_size["width"]
    frames_help.click()
    assert _visible_dates(page) == dates
    assert page.locator('#datasets-table th[data-sort-attr="frames"]').get_attribute("data-sort-dir") is None
    page.mouse.move(0, 0)
    expect(bubble).to_be_hidden()


def _row_texts(page, table: str) -> list[dict]:
    # Header labels without their help mark ("N?" -> "N").
    headers = [re.sub(r"\s*\?$", "", h) for h in page.locator(f"#{table} thead th").all_inner_texts()]
    return [dict(zip(headers, row.locator("td").all_inner_texts()))
            for row in page.locator(f"#{table} tbody tr").all()]


@pytest.fixture
def science_run(live_server):
    """A 120-frame sinistro run of TOI-1000 on 261003, next to the seeded
    60-frame muscat3 run, which then reads as a test sequence. Removed after
    the test, since the tree is shared by the whole module."""
    run = live_server.root / "prose" / "sinistro" / "261003" / "_runs" / "TOI-1000" / "s1"
    run.mkdir(parents=True)
    rows = "".join(f"{2461316.60 + i * 0.001:.5f},{1.0 + 0.001 * (-1) ** i:.5f},0.001\n" for i in range(120))
    (run / "TOI-1000_sinistro_ip_261003.csv").write_text("BJD_TDB,Flux,Flux_err\n" + rows)
    Image.new("RGB", (16, 16)).save(run / "TOI-1000_sinistro_ip_261003_ref.png")
    (run / "_webrun_meta.json").write_text('{"run_id": "s1", "run_name": "s1"}')
    yield run
    shutil.rmtree(run.parent)


def test_precision_fold_sits_collapsed_at_the_bottom_of_the_observations_card(page):
    page.goto(URL)
    fold = page.locator("#datasets-details > div > details#precision-details")
    expect(fold).to_have_count(1)
    assert fold.evaluate("e => !e.open && !e.nextElementSibling")
    expect(page.locator("#precision-settings-table")).to_have_count(0)  # loads only when opened


def test_precision_section_ranks_science_settings_and_lists_tests_per_night(page, science_run):
    text = _open_section(page, "precision-details")
    assert "2 test sequence light curves (under 100 frames" in text  # muscat3 g and r, 60 frames each
    settings = page.locator("#precision-settings-table tbody tr")
    expect(settings).to_have_count(1)
    (only,) = _row_texts(page, "precision-settings-table")
    assert (only["Instrument"], only["Mode"], only["Band"]) == ("sinistro", "central_2k_2x2", "i")
    assert only["Exp (s)"] == "—" and only["N"] == "1"
    assert only["Duty"] == "—"  # The seeded obslog uses a different read mode.
    assert "precision-single" in (settings.first.get_attribute("class") or "")
    assert only["Defocus (mm)"] == "—"

    rows_fold = page.locator("#precision-rows-details")
    assert not rows_fold.evaluate("e => e.open")
    rows_fold.locator("> summary").click()
    expect(page.locator("#precision-rows-table tbody tr")).to_have_count(3)
    rows = {(r["Instrument"], r["Band"]): r for r in _row_texts(page, "precision-rows-table")}
    assert rows[("sinistro", "i")]["Type"] == "science" and rows[("sinistro", "i")]["N"] == "120"
    test_row = rows[("muscat3", "g")]
    assert test_row["Type"] == "test" and test_row["Exp (s)"] == "varies" and test_row["Duty"] == "—"


def test_precision_rows_sort_and_link_each_night_to_its_run(page, science_run):
    _open_section(page, "precision-details")
    page.locator("#precision-rows-details > summary").click()
    nights = page.locator("#precision-rows-table tbody tr")
    expect(nights).to_have_count(3)
    type_cells = "#precision-rows-table tbody tr td:nth-child(5)"
    points = page.locator("#precision-rows-table th").filter(has_text=re.compile(r"^N$"))
    # Click the label, not the centre, where the help mark (which does not sort) may sit.
    points.click(position={"x": 4, "y": 4})
    assert page.locator(type_cells).all_inner_texts() == ["test", "test", "science"]
    points.click(position={"x": 4, "y": 4})
    assert page.locator(type_cells).all_inner_texts() == ["science", "test", "test"]

    nights.first.locator("a").click()
    page.wait_for_url("**/photometry?**")
    preview = page.get_by_role("img", name="ip ref", exact=True)
    preview.scroll_into_view_if_needed()
    expect(preview).to_have_attribute("src", re.compile("preview_width="))
    preview.evaluate("img => img.decode()")
    from urllib.parse import parse_qs, urlsplit
    query = parse_qs(urlsplit(page.url).query)
    assert query["inst"] == ["sinistro"] and query["date"] == ["261003"] and query["run"] == ["s1"]


def test_precision_folds_are_named_and_run_column_explains_the_adopted_run(page, science_run):
    _open_section(page, "precision-details")
    expect(page.locator("#precision-summary")).to_contain_text("Photometric Precision Summary (")
    rows_fold = page.locator("#precision-rows-details > summary")
    expect(rows_fold).to_contain_text("Photometric Precision per Night (3 light curves)")
    rows_fold.click()
    header = page.get_by_role("columnheader", name="Run", exact=True)
    expect(header).to_have_attribute("title", re.compile("Only the most recent full run"))


def test_photometry_link_opens_the_selected_night(page):
    page.goto(URL)
    page.locator(f'{ROWS}[data-date="261001"] a[title="photometry"]').click()
    page.wait_for_url('**/photometry?**')
    from urllib.parse import parse_qs, urlsplit
    query = parse_qs(urlsplit(page.url).query)
    assert query['inst'] == ['muscat3'] and query['date'] == ['261001']
    assert query['target'] == ['TOI-1000']


def test_dataset_sort_and_numeric_filters_combine(page):
    page.goto(URL)
    header = page.locator('#datasets-table th[data-sort-attr="date"]')
    header.click(position={"x": 4, "y": 4})  # the label, not the help mark
    first = _visible_dates(page)
    header.click(position={"x": 4, "y": 4})
    assert _visible_dates(page) == list(reversed(first))
    page.fill('#dataset-search', 'sinistro')
    assert _visible_dates(page) == ['261003']
    page.fill('tr.filter-row input[data-col="frames"]', '>1')
    assert _visible_dates(page) == []
    page.fill('#dataset-search', '')
    assert _visible_dates(page) == ['261001']


def test_note_can_be_edited_and_cancelled_without_losing_saved_text(page, live_server):
    page.goto(URL)
    cell = page.locator(f'{ROWS}[data-date="261001"] .note-cell')
    for text in ('first note', 'corrected note'):
        cell.click()
        cell.locator('textarea').fill(text)
        with page.expect_response(lambda r: r.url.endswith('/note') and r.request.method == 'PUT'):
            cell.locator('button.save').click()
        expect(cell.locator('.note-text')).to_have_text(text)
    cell.click()
    cell.locator('textarea').fill('discarded')
    cell.get_by_role('button', name='Cancel', exact=True).click()
    expect(cell.locator('.note-text')).to_have_text('corrected note')
    page.reload()
    expect(cell.locator('.note-text')).to_have_text('corrected note')


def test_ads_success_renders_papers_as_text_and_safe_links(page):
    page.route('**/api/ads/config', lambda r: r.fulfill(json={'token_configured': True}))
    page.route('**/api/targets/publications**', lambda r: r.fulfill(json={'ok': True, 'papers': [
        {'title': ['<b>A transit study</b>'], 'bibcode': '2026Test', 'author': ['A. Observer'], 'year': '2026'},
    ]}))
    page.goto(URL)
    page.locator('#ads-details > summary').click()
    page.click('#ads-search-btn')
    expect(page.locator('#ads-results-list')).to_contain_text('<b>A transit study</b>')
    assert page.locator('#ads-results-list b').count() == 0
    expect(page.locator('#ads-results-list a').first).to_have_attribute('href', 'https://ui.adsabs.harvard.edu/abs/2026Test/abstract')


def test_exofop_unchecked_rows_have_reasons_and_are_not_counted_as_present(page):
    reason = 'Target coordinates could not be resolved.'
    report = {
        'ok': True, 'toi': '1000', 'total': 3,
        'time_series': [
            {'tstel': 'LCO-SSO-1m0 (1.0 m)', 'tscam': 'Sinistro',
             'exists_checked': True, 'exists': True, 'dataset_local_frames': 12},
            {'tstel': 'LCO-CTIO (1.0 m)', 'tscam': 'Sinistro',
             'exists_checked': True, 'exists': False},
            {'tstel': 'LCO-SAAO (1.0 m)', 'tscam': 'Sinistro',
             'exists_checked': False, 'exists': False, 'exists_unchecked_reason': reason},
        ],
    }
    page.route('**/api/lco/archive/exofop?*', lambda route: route.fulfill(json=report))
    _open_section(page, 'exofop-obslog-details')
    rows = page.locator('#exofop-obslog-tbody tr')
    expect(rows.nth(0).locator('.exofop-status')).to_have_text('In muscat-db (12 fr)')
    expect(rows.nth(1).locator('.exofop-status')).to_have_text('Not in database')
    badge = rows.nth(2).locator('.exofop-status .badge')
    expect(badge).to_have_text('N/A')
    expect(badge).to_have_attribute('title', reason)
    expect(page.locator('#exofop-obslog-status')).to_have_text(
        '1/3 reported in muscat-db, 1 missing, 1 unchecked.'
    )


def test_observations_show_telescope_links_for_each_camera(page, live_server):
    import sqlite3

    with sqlite3.connect(live_server.db) as conn:
        for camera, telescope in [('sinistro', 'lsc1m009'), ('sbig', 'elp0m414'), ('qhy600', 'ogg0m406')]:
            conn.execute(
                "INSERT INTO summaries (object, obsdate, instrument, telescope, ccd, nframes) "
                "VALUES ('TOI-1000', '261003', ?, ?, 0, 3)", (camera, telescope)
            )
    page.goto(URL)
    table = page.locator('#datasets-table')
    expect(table.get_by_role('columnheader', name=re.compile(r'^Telescope\b'))).to_be_visible()
    for camera, ids in [('sinistro', ['lsc1m005', 'lsc1m009']), ('sbig', ['elp0m414']), ('qhy600', ['ogg0m406'])]:
        row = table.locator(f'tbody tr[data-inst="{camera}"]')
        cell = row.locator('td').filter(has=page.get_by_role('link', name=ids[0], exact=True))
        assert cell.inner_text().splitlines() == ids
        for telescope in ids:
            expect(row.get_by_role('link', name=telescope)).to_be_visible()
    table.locator('input[data-col="telescope"]').fill('ogg0m406')
    expect(table.locator('tbody tr:visible')).to_have_count(1)
    table.get_by_role('link', name='ogg0m406').click()
    page.wait_for_url('**/photometry?inst=qhy600&date=261003&target=TOI-1000&site=ogg&telescope=0m4-06')


def test_narrowband_filters_stack_below_broadband_filters(page, live_server):
    import sqlite3

    with sqlite3.connect(live_server.db) as conn:
        for band in ('Na_D', 'g_narrow'):
            conn.execute(
                "INSERT INTO summaries (object, obsdate, instrument, filter, ccd, nframes) "
                "VALUES ('TOI-1000', '261001', 'muscat3', ?, 0, 1)", (band,)
            )
    page.goto(URL)
    row = page.locator(f'{ROWS}[data-date="261001"]')
    cell = row.locator('td').filter(has=page.get_by_text('g_narrow', exact=True))
    lines = cell.inner_text().splitlines()
    assert lines[0].split() == ['g', 'r']
    assert sorted(lines[1:]) == ['Na_D', 'g_narrow']


def test_night_needs_full_photometry_from_each_observed_telescope(page, live_server, tmp_path, monkeypatch):
    import json
    import sqlite3

    from tests.browser.seed import LIGHTCURVE

    with sqlite3.connect(live_server.db) as conn:
        conn.execute(
            "INSERT INTO summaries (object, obsdate, instrument, telescope, ccd, nframes, filter) "
            "VALUES ('TOI-1000', '261003', 'sinistro', 'lsc1m009', 0, 50, 'ip')"
        )

    monkeypatch.setenv('MUSCAT_PROSE_DIR', str(tmp_path))
    parent = tmp_path / 'sinistro/261003'
    parent.mkdir(parents=True)
    first = parent / 'TOI-1000_sinistro_lsc_tel05_ip_261003.csv'
    first.write_text(LIGHTCURVE)
    page.goto(URL)
    phot = page.locator(f'{ROWS}[data-date="261003"] td').filter(has=page.locator('a[title="photometry"]'))
    expect(phot).to_contain_text('N')
    # Older site-only reductions cannot identify the second unit at lsc.
    ambiguous = parent / 'TOI-1000_sinistro_lsc_ip_261003.csv'
    ambiguous.write_text(LIGHTCURVE)
    page.reload()
    expect(phot).to_contain_text('N')
    run = parent / '_runs/TOI-1000/tel09-test'
    run.mkdir(parents=True)
    (run / '_webrun_meta.json').write_text(json.dumps({'run_id': run.name, 'run_type': 'test'}))
    (run / 'TOI-1000_sinistro_lsc_tel09_ip_261003.csv').write_text(LIGHTCURVE)
    page.reload()
    expect(phot).to_contain_text('N')
    # A second full CSV in the same legacy directory completes the row.
    second = parent / 'TOI-1000_sinistro_lsc_tel09_ip_261003.csv'
    second.write_text('BJD_TDB,Flux\n')
    page.reload()
    expect(phot).to_contain_text('N')
    second.write_text(LIGHTCURVE)
    page.reload()
    expect(phot).to_contain_text('Y')
    second.unlink()
    page.reload()
    expect(phot).to_contain_text('N')


def test_lamost_rows_link_to_their_own_survey_and_release(page):
    columns = ["sep_arcsec", "survey", "release", "obsid"]
    rows = [dict(zip(columns, values)) for values in (
        ("0.5", "MRS", "DR11", "901"), ("0.5", "LRS", "DR11", "100"), ("0.5", "LRS", "DR8", "101"))]
    page.route("**/api/targets/lamost-archive?**", lambda route: route.fulfill(json={
        "ok": True, "total": 3, "radius_arcsec": 5.0, "warning": "DR8 note", "columns": columns, "rows": rows}))
    text = _open_section(page, "lamost-archive-details")
    assert "Matched within 5 arcsec. DR8 note" in text
    links = page.locator("#lamost-archive-table tbody a")
    base = "https://www.lamost.org"
    assert [links.nth(i).get_attribute("href") for i in range(links.count())] == [
        f"{base}/dr11/v2.0/medspectrum/fits/901?token=",
        f"{base}/dr11/v2.0/spectrum/fits/100?token=",
        f"{base}/dr8/v2.0/spectrum/fits/101?token=",
    ]
