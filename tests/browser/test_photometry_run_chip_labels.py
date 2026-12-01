"""Run chips must tell apart runs that share a run name.

A sinistro night reduced once per telescope (run ids ``tel06-default`` and
``tel08-default``) stores ``run_name: "default"`` for both, and the Run chips
showed only the run name, so the page read "Run: default default".
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3

import pytest
from playwright.sync_api import expect

from tests.browser.seed import LIGHTCURVE, PNG, RUN_ID

URL = '/photometry?inst=muscat3&date=261001&target=TOI-1000'
# One night reduced per telescope, and one reduced per site.
BY_TELESCOPE = ('telescope', {'tel06-default': '1m0-06', 'tel08-default': '1m0-08'})
BY_SITE = ('site', {'lsc-default': 'lsc', 'cpt-default': 'cpt'})
SAME_NAME_RUNS = BY_TELESCOPE[1]


def _add_same_name_runs(live_server, scope_key='telescope', runs=None):
    runs = runs or SAME_NAME_RUNS
    parent = live_server.root / 'prose/muscat3/261001/_runs/TOI-1000'
    for run_id, scope in runs.items():
        shutil.copytree(parent / RUN_ID, parent / run_id)
        (parent / run_id / '_webrun_meta.json').write_text(json.dumps(
            {'run_id': run_id, 'run_name': 'default', scope_key: scope}
        ))
    return parent


@pytest.mark.parametrize(("scope_key", "runs"), [BY_TELESCOPE, BY_SITE], ids=["telescope", "site"])
def test_runs_sharing_a_name_get_distinct_chips(page, live_server, scope_key, runs):
    parent = _add_same_name_runs(live_server, scope_key, runs)
    try:
        page.goto(URL)
        chips = page.locator('.site-chips:has(.site-label:text("Run:")) a.site-chip')
        labels = chips.all_inner_texts()
        assert len(labels) == len(set(labels)), f'duplicate run chip labels: {labels}'
        for run_id, scope in runs.items():
            chip = chips.filter(has_text=f'default · {scope}')
            expect(chip).to_have_count(1)
            chip.click()
            page.wait_for_url(f'**run={run_id}')
            expect(page.locator('a.site-chip.active', has_text=f'default · {scope}')).to_have_count(1)
    finally:
        page.wait_for_load_state('networkidle')
        page.context.close()
        for run_id in runs:
            shutil.rmtree(parent / run_id)


def test_a_unique_run_name_is_shown_unchanged(page, live_server):
    parent = _add_same_name_runs(live_server)
    try:
        page.goto(URL)
        expect(page.locator('a.site-chip', has_text=RUN_ID)).to_have_text(RUN_ID)
    finally:
        page.wait_for_load_state('networkidle')
        page.context.close()
        for run_id in SAME_NAME_RUNS:
            shutil.rmtree(parent / run_id)


@pytest.fixture
def sinistro_night(live_server):
    parent = live_server.root / 'prose/sinistro/261003/_runs/TOI-1000'
    with sqlite3.connect(live_server.db) as conn:
        for unit in ('06', '08'):
            conn.execute(
                "INSERT INTO frames (instrument, obsdate, ccd, filename, object) "
                "VALUES ('sinistro', '261003', 0, ?, 'TOI-1000')",
                (f'elp1m0{unit}-fa01-20261003-0001.fits',),
            )
            directory = parent / f'tel{unit}-default'
            directory.mkdir(parents=True)
            stem = f'TOI-1000_sinistro_elp_tel{unit}'
            (directory / f'{stem}_ip_261003.csv').write_text(LIGHTCURVE)
            (directory / f'{stem}_261003_lightcurves.png').write_bytes(PNG)
    yield '/photometry?inst=sinistro&date=261003&target=TOI-1000'
    shutil.rmtree(parent)


@pytest.mark.parametrize(('unit', 'stale'), [('06', '08'), ('08', '06')])
def test_run_overrides_stale_telescope(page, sinistro_night, unit, stale):
    page.goto(f'{sinistro_night}&run=tel{unit}-default&telescope=1m0-{stale}')
    expect(page.get_by_role('link', name=f'elp · 1m0-{unit}', exact=True)).to_have_class(
        re.compile(r'\bactive\b')
    )
    expect(page.locator('#opt-telescope')).to_have_value(f'1m0-{unit}')
    expect(page.locator('a.csv-link').first).to_have_attribute('href', re.compile(f'tel{unit}_ip_261003.csv'))


def test_run_overrides_stale_mode(page, sinistro_night):
    # tel06-default is a central_2k_2x2 run, so a leftover full_frame mode
    # filter must not hide it behind a "run not found" message.
    page.add_init_script("""localStorage.setItem('phot:options:sinistro:261003:TOI-1000',
        JSON.stringify({_v: 3, mode: 'full_frame'}));""")
    page.goto(f'{sinistro_night}&run=tel06-default&mode=full_frame')
    expect(page.locator('#opt-mode')).to_have_value('central_2k_2x2')
    expect(page.locator('a.csv-link').first).to_have_attribute('href', re.compile('tel06_ip_261003.csv'))
    expect(page.get_by_role('link', name='elp · 1m0-06', exact=True)).to_have_class(re.compile(r'\bactive\b'))


def test_switch_telescope_and_visit_unreduced_frames(page, sinistro_night):
    page.goto(f'{sinistro_night}&run=tel06-default')
    page.select_option('#opt-telescope', '1m0-08')
    page.wait_for_url('**telescope=1m0-08*')
    assert 'run=' not in page.url
    expect(page.locator('a.csv-link').first).to_have_attribute('href', re.compile('tel08_ip_261003.csv'))
    page.get_by_role('link', name='lsc · 1m0-05', exact=True).click()
    expect(page.locator('#output-area')).to_contain_text('No reduction yet for lsc · 1m0-05')
    expect(page.locator('#output-area a.csv-link')).to_have_count(0)
    expect(page.locator('#opt-site')).to_have_value('lsc')


def test_unreduced_telescope_from_obslog(page, sinistro_night):
    page.goto(f'{sinistro_night}&telescope=1m0-05')
    chip = page.get_by_role('link', name='lsc · 1m0-05', exact=True)
    expect(chip).to_have_css('border-top-style', 'dashed')
    expect(page.locator('#output-area')).to_contain_text('No reduction yet for lsc · 1m0-05')
    expect(page.locator('#output-area a.csv-link')).to_have_count(0)
