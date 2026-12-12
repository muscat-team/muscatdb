"""The /fov optimizer: resolve a target, past pointings, optimize against Gaia."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import numpy as np
from playwright.sync_api import expect
import pytest

# TOI-1000 in the fixture TOI catalog (seed.TOI_ROWS).
RA, DEC = 117.929, 12.536
# The target (first) plus four comparison candidates a few arcmin away.
EAST_ARCSEC = np.array([0.0, 60.0, -90.0, 120.0, 30.0])
NORTH_ARCSEC = np.array([0.0, -45.0, 75.0, 30.0, -100.0])
GMAG = np.array([9.6, 10.1, 10.8, 11.5, 13.0])


@pytest.fixture
def gaia(monkeypatch):
    """A fixed Gaia field, recording each cone search instead of querying ESA/VizieR."""
    from muscat_db import fov

    queries = []

    def query_gaia_field(ra, dec, radius_arcsec, min_mag=0.0, max_mag=18.0, mag_limit=None):
        queries.append((ra, dec, radius_arcsec))
        return fov.StarField(
            ra=RA + EAST_ARCSEC / 3600 / np.cos(np.radians(DEC)),
            dec=DEC + NORTH_ARCSEC / 3600,
            gmag=GMAG,
            bp_rp=np.full(len(GMAG), 0.8),
            source="test",
        )

    monkeypatch.setattr(fov, "query_gaia_field", query_gaia_field)
    # A fresh memo, so neither another test's field nor this one leaks across tests.
    monkeypatch.setattr(fov, "_gaia_cache", type(fov._gaia_cache)(maxsize=8))
    return queries


def test_resolving_a_target_fills_coordinates_and_lists_past_pointings(page):
    page.goto("/fov")
    page.fill("#fov-target", "TOI-1000")
    page.click("#fov-resolve")
    expect(page.locator("#fov-msg")).to_have_text(f"Resolved to RA {RA}°, Dec {DEC}°")
    assert float(page.input_value("#fov-ra")) == RA
    assert float(page.input_value("#fov-dec")) == DEC
    expect(page.locator("#fov-observed-date option")).to_have_text(
        [
            "— none —",
            "sinistro · 261003 (TOI-1000, 1 frames)",
            "muscat3 · 261001 (TOI-1000, 3 frames)",
        ]
    )


def test_optimize_shows_the_pointing_comparisons_and_overlays(page, gaia):
    page.goto("/fov")
    page.fill("#fov-target", "TOI-1000")
    page.select_option("#fov-inst", "muscat3")
    with page.expect_response("**/api/fov/optimize") as resp:
        page.click("#fov-run")
    result = resp.value.json()
    assert result["ok"] and gaia

    n = result["n_comps"]
    assert n > 0
    expect(page.locator("#fov-msg")).to_have_text(f"Found {n} useful comparison stars.")
    expect(page.locator("#fov-results")).to_be_visible()
    expect(page.locator("#r-n")).to_have_text(str(n))
    expect(page.locator("#r-tg")).to_have_text("9.60")
    expect(page.locator("#fov-comps-body tr")).to_have_count(n)
    page.locator('#fov-comps-section th .help-tooltip[data-tip^="Comparison minus target"]').first.hover()
    expect(page.locator("#th-tip")).to_contain_text("Comparison minus target")

    plotted = page.evaluate("A.__calls.filter(c => c.fn === 'catalog.addSources').map(c => c.n)")
    assert plotted[:2] == [1, n]  # the target, then the comparisons

    query = parse_qs(urlparse(page.url).query)
    assert query["inst"] == ["muscat3"] and query["target"] == ["TOI-1000"]


def test_a_shared_link_restores_the_form(page):
    page.goto(f"/fov?inst=muscat3&target=TOI-1000&ra={RA}&dec={DEC}&magmode=relative")
    assert page.input_value("#fov-inst") == "muscat3"
    assert page.input_value("#fov-target") == "TOI-1000"
    assert float(page.input_value("#fov-ra")) == RA
    assert page.input_value("#fov-mag-mode") == "relative"


def test_optimize_needs_a_target_or_coordinates(page):
    page.goto("/fov")
    page.fill("#fov-target", "")
    page.fill("#fov-ra", "")
    page.fill("#fov-dec", "")
    page.click("#fov-run")
    expect(page.locator("#fov-msg")).to_have_text("Enter a target name or RA and Dec.")


@pytest.mark.parametrize("failure", ["blocked", "pending-script", "pending-init", "rejected-init"])
def test_cds_outage_keeps_resolve_and_run_working(page, gaia, failure):
    def unavailable(route):
        if failure == "blocked":
            route.abort("blockedbyclient")
        elif failure == "pending-script":
            return  # Leave the download pending beyond the viewer deadline.
        else:
            init = "new Promise(() => {})" if failure == "pending-init" else "Promise.reject(new Error('CDS unavailable'))"
            route.fulfill(body=f"window.A = {{init: {init}}};", content_type="application/javascript")

    page.route("https://aladin.cds.unistra.fr/**", unavailable)
    page.goto("/fov", wait_until="domcontentloaded")
    page.fill("#fov-target", "TOI-1000")
    page.click("#fov-resolve")
    expect(page.locator("#fov-msg")).to_have_text(f"Resolved to RA {RA}°, Dec {DEC}°")
    page.select_option("#fov-inst", "muscat3")
    with page.expect_response("**/api/fov/optimize") as response:
        page.click("#fov-run")
    assert response.value.json()["ok"]
    expect(page.locator("#fov-results")).to_be_visible()
    expect(page.locator("#fov-sky-status")).to_have_text(
        "Sky view unavailable. The viewer could not initialize.", timeout=12_000,
    )


def test_sky_view_uses_mirror_when_cds_asset_is_missing(page):
    from pathlib import Path

    stub = (Path(__file__).parent / "stubs" / "aladin.js").read_text()
    page.route("https://aladin.cds.unistra.fr/**", lambda r: r.abort("blockedbyclient"))
    page.route("https://cdn.jsdelivr.net/npm/aladin-lite@3.8.1/dist/aladin.js",
               lambda r: r.fulfill(body=stub + "\nexport default window.A;",
                                   content_type="application/javascript", headers={"Access-Control-Allow-Origin": "*"}))
    page.goto("/fov")
    expect(page.locator("#fov-sky-status")).to_have_text("")
    assert page.evaluate("A.__calls.some(call => call.fn === 'addCatalog')")


def test_late_viewer_initialization_plots_existing_results(page, gaia):
    from pathlib import Path

    stub = (Path(__file__).parent / "stubs" / "aladin.js").read_text()
    stub = stub.replace("init: Promise.resolve()", "init: new Promise(resolve => { window.finishSkyInit = resolve; })")
    page.route("**/aladin.js", lambda route: route.fulfill(body=stub, content_type="application/javascript"))
    page.goto("/fov")
    page.fill("#fov-target", "TOI-1000")
    page.select_option("#fov-inst", "muscat3")
    with page.expect_response("**/api/fov/optimize") as response:
        page.click("#fov-run")
    n = response.value.json()["n_comps"]
    expect(page.locator("#fov-results")).to_be_visible()
    assert page.evaluate("A.__calls.length") == 0
    page.evaluate("finishSkyInit()")
    expect(page.locator("#fov-sky-status")).to_have_text("")
    plotted = page.evaluate("A.__calls.filter(c => c.fn === 'catalog.addSources').map(c => c.n)")
    assert plotted[:2] == [1, n]


@pytest.mark.parametrize("resolve_first", [True, False])
def test_fov_uses_exofop_when_catalogs_and_cds_cannot_resolve(page, gaia, monkeypatch, resolve_first):
    from types import SimpleNamespace
    from muscat_db import catalog, exofop, exposure

    catalog._CATALOG_CACHE.clear()
    exofop._exofop_cache.clear()
    monkeypatch.setattr(catalog, "_query_target_coordinates", lambda name: None)
    monkeypatch.setattr(exposure, "resolve_target_coords", lambda name: None)
    calls = []

    def get(url, **kwargs):
        assert url.startswith("https://exofop.ipac.caltech.edu/")
        calls.append(url)
        return SimpleNamespace(json=lambda: {"basic_info": {"tic_id": "12345"},
                                           "coordinates": {"ra": RA, "dec": DEC}})

    monkeypatch.setattr(catalog, "_sync_get", get)
    page.route("https://aladin.cds.unistra.fr/**", lambda route: route.abort("blockedbyclient"))
    page.goto("/fov")
    page.fill("#fov-target", "TOI-12345")
    page.select_option("#fov-inst", "muscat3")
    if resolve_first:
        page.click("#fov-resolve")
        expect(page.locator("#fov-msg")).to_have_text(f"Resolved to RA {RA}°, Dec {DEC}°")
    with page.expect_response("**/api/fov/optimize") as resp:
        page.click("#fov-run")
    assert resp.value.json()["ok"]
    expect(page.locator("#fov-results")).to_be_visible()
    assert calls
    exofop._exofop_cache.clear()


def test_exposure_handoff_uses_only_checked_stars(page, gaia, monkeypatch):
    from muscat_db import exposure
    monkeypatch.setattr(exposure, 'lookup_magnitudes_with_fallback',
                        lambda *args: ({'gp': 12}, 'catalog', False))
    page.goto('/exposure')
    page.locator('#mags-section a[href="/fov"]').click()
    page.fill('#fov-target', 'TOI-1000')
    page.select_option('#fov-inst', 'muscat3')
    page.click('#fov-run')
    checks = page.locator('#fov-exp-options input')
    expect(checks).to_have_count(3)
    checks.first.uncheck()
    page.click('#fov-check-saturation')
    expect(page.locator('.comp-card strong')).to_have_text(['Comp 2', 'Comp 3'])
    page.go_back()
    page.click('#fov-run')
    expect(checks).to_have_count(3)
    for checkbox in checks.all():
        checkbox.uncheck()
    page.click('#fov-check-saturation')
    page.wait_for_url('**/exposure?**')
    expect(page.locator('#comps-section')).to_be_hidden()
    page.reload()
    expect(page.locator('#comps-section')).to_be_hidden()


def test_optimize_sends_zero_margin_and_zero_magnitude_delta(page, gaia):
    page.goto("/fov")
    page.fill("#fov-target", "TOI-1000")
    page.select_option("#fov-inst", "muscat3")
    page.select_option("#fov-mag-mode", "relative")
    page.fill("#fov-margin", "0")
    page.fill("#fov-mag-delta", "0")
    with page.expect_request("**/api/fov/optimize") as request:
        page.click("#fov-run")
    payload = request.value.post_data_json
    assert payload["margin_arcsec"] == 0
    assert payload["mag_delta"] == 0
