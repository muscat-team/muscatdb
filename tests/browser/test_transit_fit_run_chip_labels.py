"""Transit-fit Run chips must tell apart fit runs that share a run name.

Fits of a sinistro night made once per telescope store ``run_name: default``
for both runs, and the Run chips showed only the run name ("default default"),
the same bug the photometry page had.
"""

from __future__ import annotations

import shutil

import yaml
import pytest
from playwright.sync_api import expect

from tests.browser.seed import FIT_RUN_ID

URL = '/transit-fit?inst=muscat3&date=261001&target=TOI-1000'
# One night reduced per telescope, and one reduced per site.
BY_TELESCOPE = ('telescope', {'tel06-default': '1m0-06', 'tel08-default': '1m0-08'})
BY_SITE = ('site', {'lsc-default': 'lsc', 'cpt-default': 'cpt'})
SAME_NAME_RUNS = BY_TELESCOPE[1]


def _add_same_name_fit_runs(live_server, scope_key='telescope', runs=None):
    runs = runs or SAME_NAME_RUNS
    parent = live_server.root / 'timer/muscat3/261001/TOI-1000'
    for run_id, scope in runs.items():
        shutil.copytree(parent / FIT_RUN_ID, parent / run_id)
        (parent / run_id / 'meta.yaml').write_text(yaml.safe_dump(
            {'run_id': run_id, 'run_name': 'default', 'mode': 'full', scope_key: scope}
        ))
    return parent


@pytest.mark.parametrize(("scope_key", "runs"), [BY_TELESCOPE, BY_SITE], ids=["telescope", "site"])
def test_fit_runs_sharing_a_name_get_distinct_chips(page, live_server, scope_key, runs):
    parent = _add_same_name_fit_runs(live_server, scope_key, runs)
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

def test_divergent_fit_on_jobs_chip_and_results(page, live_server):
    parent = _add_same_name_fit_runs(live_server, runs={"divergent": "1m0-06"})
    try:
        log = parent / FIT_RUN_ID / "timer-fit.log"
        log.write_text("There was 1 divergence after tuning.")
        page.goto(URL)
        chip = page.locator("a.site-chip", has_text="1 divergence after tuning")
        chip.click()
        result = page.locator(".phot-section").filter(has=page.get_by_role("heading", name="Transit Fit Results"))
        expect(result).to_contain_text("Done with warnings")
        expect(result).to_contain_text("Max R-hat: Unknown")
        page.goto("/jobs")
        row = page.locator('tr.job-row[data-key$="/fit1"]')
        expect(row).to_contain_text("Done with warnings")
        expect(row).to_contain_text("1 divergence after tuning")
    finally:
        (parent / FIT_RUN_ID / "timer-fit.log").unlink(missing_ok=True)
        shutil.rmtree(parent / "divergent")


@pytest.fixture
def multisite_fit_night(live_server):
    from tests.browser.seed import LIGHTCURVE

    csv_dir = live_server.root / 'prose/sinistro/261003'
    csv_dir.mkdir(parents=True, exist_ok=True)
    run_dir = live_server.root / 'timer/sinistro/261003/TOI-1000'
    for unit in ('06', '08'):
        (csv_dir / f'TOI-1000_sinistro_elp_tel{unit}_ip_261003.csv').write_text(LIGHTCURVE)
        run_id = f'tel{unit}-default'
        dest = run_dir / run_id
        shutil.copytree(live_server.root / 'timer/muscat3/261001/TOI-1000' / FIT_RUN_ID, dest)
        (dest / 'meta.yaml').write_text(yaml.safe_dump({
            'run_id': run_id, 'run_name': 'default', 'site': 'elp', 'telescope': f'1m0-{unit}'
        }))
    yield '/transit-fit?inst=sinistro&date=261003&target=TOI-1000'
    shutil.rmtree(run_dir)
    for path in csv_dir.glob('TOI-1000_sinistro_elp_tel*_ip_261003.csv'):
        path.unlink()


@pytest.mark.parametrize(('unit', 'other'), [('06', '08'), ('08', '06')])
def test_stale_fit_link_selects_requested_results_and_lightcurve(page, multisite_fit_night, unit, other):
    page.goto(f'{multisite_fit_night}&run=tel{unit}-default&telescope=1m0-{other}')
    expect(page.get_by_role('heading', name=f'Transit Fit Results — tel{unit}-default')).to_be_visible()
    expect(page.locator('.csv-card')).to_have_count(1)
    expect(page.locator('.csv-card')).to_contain_text(f'tel{unit}_ip')
    page.get_by_role('link', name=f'1m0-{other}', exact=True).click()
    assert 'run=' not in page.url
    expect(page.locator('.csv-card')).to_contain_text(f'tel{other}_ip')


def test_fit_chips_survive_empty_selection_and_restore_joint_fit(page, multisite_fit_night):
    page.goto(multisite_fit_night)
    expect(page.locator('.csv-card')).to_have_count(2)
    page.get_by_role('link', name='1m0-05', exact=True).click()
    expect(page.locator('.csv-card')).to_have_count(0)
    expect(page.get_by_role('heading', name='No Photometry CSVs Found')).to_be_visible()
    page.locator('.site-chips').filter(has_text='Telescope:').get_by_role('link', name='all').click()
    expect(page.locator('.csv-card')).to_have_count(2)


def test_joint_fit_link_clears_stale_telescope(page, live_server, multisite_fit_night):
    parent = live_server.root / 'timer/sinistro/261003/TOI-1000'
    joint = parent / 'combined'
    shutil.copytree(parent / 'tel06-default', joint)
    (joint / 'meta.yaml').write_text(yaml.safe_dump({
        'run_id': 'combined', 'run_name': 'combined', 'site': 'elp', 'telescope': 'mixed',
    }))
    page.goto(f'{multisite_fit_night}&run=combined&telescope=1m0-08')
    expect(page.get_by_role('heading', name='Transit Fit Results — combined')).to_be_visible()
    expect(page.locator('.csv-card')).to_have_count(2)
    expect(page.get_by_role('link', name='mixed', exact=True)).to_have_count(0)


def test_saved_fit_survives_missing_input_curve(page, live_server, multisite_fit_night):
    csv_dir = live_server.root / 'prose/sinistro/261003'
    (csv_dir / 'TOI-1000_sinistro_elp_tel06_ip_261003.csv').unlink()
    page.goto(f'{multisite_fit_night}&run=tel06-default')
    expect(page.get_by_role('heading', name='No Photometry CSVs Found')).to_be_visible()
    expect(page.get_by_role('heading', name='Transit Fit Results — tel06-default')).to_be_visible()
    expect(page.locator('.run-panel')).to_have_count(0)
