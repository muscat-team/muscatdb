"""An expired Cloudflare Access session tells the user to reload (#510).

Behind Access, an expired session turns every request into a 302 to the
cross-origin login page. That page sends no CORS headers, so a background
``fetch()`` rejects with "Failed to fetch" and no status code. The routes below
reproduce exactly that: the app's paths answer with Access's redirect, and the
login page answers 200 without ``Access-Control-Allow-Origin``.
"""

from __future__ import annotations

from playwright.sync_api import expect

LOGIN = "https://team.cloudflareaccess.com/cdn-cgi/access/login/db.example.org"

# The CORS failure on the login page is the browser's own console output and
# the redirected request's failure; both are the scenario under test.
EXPECTED_NOISE = ["CORS", "Failed to load resource", "requestfailed", "ERR_FAILED"]


def _redirect_to_login(route):
    route.fulfill(status=302, headers={"Location": LOGIN})


def _expire_session(page):
    """From now on, answer like Access does once the session has expired."""
    page.problems.allowed.extend(EXPECTED_NOISE)
    page.route(f"{LOGIN}*", lambda route: route.fulfill(
        status=200, body="<html>sign in</html>", content_type="text/html"))
    page.route("**/api/**", _redirect_to_login)
    page.route("**/healthz", _redirect_to_login)


def _loaded(page, path="/targets"):
    page.goto(path)
    page.wait_for_load_state("networkidle")


def _fetch_error(page, url="/api/targets"):
    return page.evaluate("url => fetch(url).then(() => 'ok', e => e.message)", url)


def test_expired_session_shows_one_reload_banner(page):
    _loaded(page)
    expect(page.locator("#session-expired")).to_have_count(0)
    _expire_session(page)

    # The caller still sees the rejection, exactly as before.
    assert _fetch_error(page) != "ok"
    banner = page.locator("#session-expired")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("session has expired")

    # A polling page fails many times; the user gets one banner, not a stack.
    _fetch_error(page, "/api/targets?again=1")
    _fetch_error(page, "/api/jobs")
    expect(page.locator("#session-expired")).to_have_count(1)


def test_reload_button_reloads_the_page(page):
    _loaded(page)
    _expire_session(page)
    _fetch_error(page)
    page.unroute("**/api/**")
    page.unroute("**/healthz")

    with page.expect_navigation():
        page.locator("#session-expired button").click()
    page.wait_for_load_state("networkidle")
    expect(page.locator("#session-expired")).to_have_count(0)


def test_fetch_json_says_the_session_expired_not_the_connection(page):
    _loaded(page)
    _expire_session(page)
    message = page.evaluate(
        "() => MuscatFetch.fetchJson('/api/targets').then(() => 'ok', e => e.message)")
    assert "session has expired" in message
    assert "connection" not in message


def test_network_failure_with_a_live_session_shows_no_banner(page):
    """A dropped request while signed in is not an expired session."""
    _loaded(page)
    page.problems.allowed.extend(["requestfailed", "ERR_CONNECTION_RESET"])
    page.route("**/api/**", lambda route: route.abort("connectionreset"))

    message = page.evaluate(
        "() => MuscatFetch.fetchJson('/api/targets').then(() => 'ok', e => e.message)")
    assert "Could not reach the server" in message
    page.wait_for_load_state("networkidle")
    expect(page.locator("#session-expired")).to_have_count(0)


def test_network_down_entirely_shows_no_banner(page):
    """When the probe itself cannot connect, that is still not an expired session."""
    _loaded(page)
    page.problems.allowed.extend(["requestfailed", "ERR_INTERNET_DISCONNECTED"])
    page.route("**/api/**", lambda route: route.abort("internetdisconnected"))
    page.route("**/healthz", lambda route: route.abort("internetdisconnected"))

    message = page.evaluate(
        "() => MuscatFetch.fetchJson('/api/targets').then(() => 'ok', e => e.message)")
    assert "Could not reach the server" in message
    expect(page.locator("#session-expired")).to_have_count(0)


def test_repeated_failures_with_a_live_session_probe_once(page):
    """A poller failing every few seconds must not double its traffic with probes."""
    _loaded(page)
    page.problems.allowed.extend(["requestfailed", "ERR_CONNECTION_RESET"])
    page.route("**/api/**", lambda route: route.abort("connectionreset"))
    probes = []
    page.on("request", lambda req: probes.append(req.url) if req.url.endswith("/healthz") else None)

    for i in range(5):
        page.evaluate(
            "url => MuscatFetch.fetchJson(url).catch(() => null)", f"/api/targets?poll={i}")
    page.wait_for_load_state("networkidle")
    assert len(probes) == 1
