"""The /targets list: search, filters, sorting, persistence, inline edits."""

from __future__ import annotations

from playwright.sync_api import expect

ROWS = "#targets-table tbody tr"


def _visible(page) -> list[str]:
    return page.eval_on_selector_all(
        ROWS, "rows => rows.filter(r => r.style.display !== 'none').map(r => r.dataset.name)"
    )


def _status(page) -> str:
    return page.inner_text("#search-status")


def test_search_filters_rows_and_counts(page):
    page.goto("/targets")
    assert sorted(_visible(page)) == ["HAT-P-1", "TOI-1000"]
    assert _status(page) == "2 targets"

    page.fill("#target-search", "hat")
    assert _visible(page) == ["HAT-P-1"]
    assert _status(page) == "1 / 2 matching"

    page.check("#case-toggle")
    assert _visible(page) == []
    page.uncheck("#case-toggle")

    page.check("#regex-toggle")
    page.fill("#target-search", r"TOI-1\d{3}\b")
    assert _visible(page) == ["TOI-1000"]
    page.fill("#target-search", "(")
    assert _status(page).startswith("Invalid regex")


def test_instrument_badge_and_column_filter(page):
    page.goto("/targets")
    page.click('.instrument-badge[data-instrument="muscat2"]')
    assert _visible(page) == ["HAT-P-1"]
    page.click('.instrument-badge[data-instrument="muscat2"]')
    assert sorted(_visible(page)) == ["HAT-P-1", "TOI-1000"]

    page.fill('tr.filter-row input[data-col="date"]', "261003")
    assert _visible(page) == ["TOI-1000"]


def test_nframes_threshold_hides_small_nights(page):
    page.goto("/targets")
    toi = page.locator(f'{ROWS}[data-name="TOI-1000"] .date-entry')
    assert toi.count() == 2
    page.fill("#nframe-filter", "2")
    visible = [e for e in toi.all() if e.is_visible()]
    assert [e.inner_text().split()[0] for e in visible] == ["261001"]


def test_filters_and_sort_survive_reload(page):
    page.goto("/targets")
    page.fill("#target-search", "toi")
    page.click('.instrument-badge[data-instrument="muscat3"]')
    page.click('#targets-table th[data-sort-attr="name"]', position={"x": 4, "y": 4})  # the label, not the help mark
    # index.html saves the sort on the next animation frame, after base.html's
    # sort handler has run; a reload issued before that frame loses it.
    page.wait_for_function("localStorage.getItem('home:sort:targets-table') !== null")
    page.reload()
    assert page.input_value("#target-search") == "toi"
    assert "active" in page.get_attribute('.instrument-badge[data-instrument="muscat3"]', "class")
    assert _visible(page) == ["TOI-1000"]
    assert page.evaluate("JSON.parse(localStorage.getItem('home:sort:targets-table')).col") == 0


def test_rename_normalized_name_inline(page, live_server):
    page.goto("/targets")
    cell = page.locator(f'{ROWS}[data-name="HAT-P-1"] .norm-name-cell')
    cell.locator(".norm-name-edit-hint").click()
    cell.locator("input").fill("HATP1-renamed")
    with page.expect_response(lambda r: "/norm-name" in r.url) as resp:
        cell.locator("button.save").click()
    assert resp.value.ok
    assert cell.locator("a").inner_text() == "HATP1-renamed"

    page.reload()
    assert "HATP1-renamed" in page.locator(f'{ROWS}[data-name="HAT-P-1"] .norm-name-cell').inner_text()


def test_add_project_tag(page):
    page.goto("/targets")
    cell = page.locator(f'{ROWS}[data-name="TOI-1000"] .tags-cell')
    assert cell.locator(".badge-tag").all_inner_texts() == ["demo"]
    cell.locator(".tag-add-hint").click()
    cell.locator("input.tag-add-input").fill("demo")
    with page.expect_navigation():
        cell.locator("button.save").click()
    # Adding a project the target already has is a no-op, not an error.
    assert page.locator(f'{ROWS}[data-name="TOI-1000"] .tags-cell .badge-tag').all_inner_texts() == ["demo"]
    page.locator(f'{ROWS}[data-name="TOI-1000"] .tags-cell .badge-tag').click()
    assert page.url.endswith("/tag?name=demo")


def test_sort_reorders_multiple_targets_and_restores_the_order(page):
    page.goto("/targets")
    header = page.locator('#targets-table th[data-sort-attr="name"]')
    header.click(position={"x": 4, "y": 4})  # the label, not the help mark
    first = _visible(page)
    assert len(first) == 2
    header.click(position={"x": 4, "y": 4})
    assert _visible(page) == list(reversed(first))
    order = _visible(page)
    page.wait_for_function("""() => {
      const state = JSON.parse(localStorage.getItem('home:sort:targets-table') || '{}');
      return state.dir === document.querySelector('#targets-table th[data-sort-attr="name"]').dataset.sortDir;
    }""")
    page.reload()
    page.wait_for_load_state("networkidle")
    assert _visible(page) == order


def test_cancel_rename_with_escape_leaves_the_database_unchanged(page, live_server):
    page.goto("/targets")
    cell = page.locator(f'{ROWS}[data-name="TOI-1000"] .norm-name-cell')
    before = cell.locator('a').inner_text()
    cell.locator('.norm-name-edit-hint').click()
    cell.locator('input').fill('discarded')
    cell.locator('input').press('Escape')
    expect(cell.locator('a')).to_have_text(before)
    page.reload()
    expect(cell.locator('a')).to_have_text(before)


def test_add_a_new_project_tag_persists_after_reload(page, live_server):
    page.goto('/projects')
    page.click('#create-project-btn')
    page.fill('#create-project-name', 'new-browser-project')
    with page.expect_navigation():
        page.click('#create-project-save')
    page.goto('/targets')
    cell = page.locator(f'{ROWS}[data-name="TOI-1000"] .tags-cell')
    cell.locator('.tag-add-hint').click()
    cell.locator('input.tag-add-input').fill('new-browser-project')
    with page.expect_navigation():
        cell.locator('button.save').click()
    expect(cell.locator('.badge-tag')).to_have_text(['demo', 'new-browser-project'])
    page.reload()
    assert live_server.sql("SELECT tag FROM target_tags WHERE tag = 'new-browser-project'") == [('new-browser-project',)]
    cell.locator('.badge-tag', has_text='new-browser-project').click()
    page.wait_for_url('**/tag?name=new-browser-project')


def test_failed_rename_keeps_the_original_name_and_can_be_retried(page):
    page.problems.allowed += ['HTTP 503: PUT /api/targets/', 'status of 503']
    page.route('**/api/targets/*/norm-name', lambda r: r.fulfill(status=503, json={'detail': 'database busy'}))
    page.goto('/targets')
    cell = page.locator(f'{ROWS}[data-name="TOI-1000"] .norm-name-cell')
    before = cell.locator('a').inner_text()
    cell.locator('.norm-name-edit-hint').click()
    cell.locator('input').fill('new-name')
    cell.locator('button.save').click()
    expect(page.locator('#message-modal-text')).to_contain_text('HTTP 503')
    page.click('#message-modal-ok')
    # A failed save keeps the edit buffer, so the user can retry or cancel.
    expect(cell.locator('input')).to_have_value('new-name')
    cell.locator('input').press('Escape')
    expect(cell.locator('a')).to_have_text(before)
    cell.locator('.norm-name-edit-hint').click()
    expect(cell.locator('input')).to_have_value(before)


def test_targets_headers_explain_each_column_without_sorting(page):
    page.add_init_script("localStorage.setItem('colw:targets-table:2', '110')")
    page.goto("/targets")
    headers = page.locator("#targets-table thead tr:first-child th")
    assert headers.count() == headers.locator(".help-tooltip").count() == 6
    order = _visible(page)
    dates_help = page.locator('#targets-table th[data-sort-attr="dates"] .help-tooltip')
    dates_help.hover()
    expect(page.locator("#th-tip")).to_contain_text("M1-M4: MuSCAT 1-4")
    dates_help.click()
    assert _visible(page) == order
    assert page.locator('#targets-table th[data-sort-attr="dates"]').get_attribute("data-sort-dir") is None


def test_dates_list_observed_telescopes_and_keep_nightly_frame_counts(page, live_server):
    import sqlite3

    with sqlite3.connect(live_server.db) as conn:
        for camera, telescope in [('sinistro', 'lsc1m009'), ('sbig', 'elp0m414'), ('qhy600', 'ogg0m406')]:
            conn.execute(
                "INSERT INTO summaries (object, obsdate, instrument, telescope, nframes, filter, ccd) "
                "VALUES ('TOI-1000', '261003', ?, ?, 3, 'ip', 0)",
                (camera, telescope),
            )

    page.goto('/targets')
    row = page.locator(f'{ROWS}[data-name="TOI-1000"]')
    night = row.locator('.date-entry').filter(has_text='261003')
    for camera, ids in [('sinistro', ['lsc1m005', 'lsc1m009']), ('sbig', ['elp0m414']), ('qhy600', ['ogg0m406'])]:
        expect(night.locator(f'a[href="/{camera}/261003"]')).to_have_count(1)
        for telescope in ids:
            expect(night).to_contain_text(telescope)
    expect(night).to_have_attribute('data-frames', '10')
    page.fill('#target-search', 'ogg0m406')
    assert _visible(page) == ['TOI-1000']
