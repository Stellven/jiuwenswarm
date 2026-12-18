"""Read-only browser checks for an explicitly selected Cockpit deployment."""

import os
import re
import shlex
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest


AUDIT_URL = os.getenv("COCKPIT_UI_AUDIT_URL")
pytestmark = pytest.mark.skipif(not AUDIT_URL, reason="Set COCKPIT_UI_AUDIT_URL for Cockpit UX checks")

VIEWPORTS = [(1440, 900), (1280, 800)]
NAVIGATION = {
    "overview": "factory-runs-open-run-launcher",
    "benchmark": "cockpit-live-benchmarking",
    "factory": "cockpit-factory-summary",
    "lab": "cockpit-lab-workbench",
    "rsi": "cockpit-rsi-settings-btn",
    "cc_factory": "cockpit-cc-factory-panel",
    "track_b": "track-b-panel",
}


def operator_token(origin):
    token = os.getenv("COCKPIT_OPERATOR_TOKEN")
    if token or origin != "http://127.0.0.1:19219":
        return token

    env_file = Path.home() / ".config/factory-cockpit/operator.env"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name == "COCKPIT_OPERATOR_TOKEN":
                (token,) = shlex.split(value, comments=True)
                return token
    return None


@pytest.fixture(scope="module")
def cockpit_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime, runtime.chromium.launch(headless=True) as browser:
        yield browser


@pytest.fixture(params=VIEWPORTS, ids=["desktop", "laptop"])
def cockpit(request, cockpit_browser):
    origin = AUDIT_URL.rstrip("/")
    target = urlsplit(origin)
    assert target.scheme in {"http", "https"} and target.hostname and not (
        target.username or target.password or target.path or target.query or target.fragment
    ), "COCKPIT_UI_AUDIT_URL must be an HTTP(S) origin"
    assert target.port != 19210, "Use the isolated Cockpit instance for UX checks"
    token = operator_token(origin)
    credentials = {"username": "operator", "password": token, "origin": origin} if token else None
    width, height = request.param
    problems = []

    def allow_read_only(route):
        req = route.request
        url = urlsplit(req.url)
        same_origin = req.url.startswith(f"{origin}/")
        track_b_read = (
            url.hostname == target.hostname
            and url.port == 18400
            and url.path.startswith("/api/v1/")
        )
        if (
            (same_origin or track_b_read)
            and "e2e-live-2026-12-15" not in unquote(req.url)
            and req.method in {"GET", "HEAD", "OPTIONS"}
        ):
            route.continue_()
        else:
            problems.append(f"Blocked request {req.method} {url.path}")
            route.abort()

    def check_response(response):
        url = urlsplit(response.url)
        if response.status >= 400 and url.path.startswith("/api/"):
            problems.append(f"API {response.status} {response.request.method} {url.path}")

    with cockpit_browser.new_context(
        viewport={"width": width, "height": height},
        http_credentials=credentials,
        service_workers="block",
    ) as context:
        context.route("**/*", allow_read_only)
        context.route_web_socket("**/*", lambda socket: socket.close())
        page = context.new_page()
        page.on("console", lambda msg: problems.append(f"Console: {msg.text}") if msg.type == "error" else None)
        page.on("pageerror", lambda error: problems.append(f"Page error: {error}"))
        page.on("response", check_response)
        page.set_default_timeout(5000)
        snapshot_path = "/api/factory/cockpit/snapshot"
        with page.expect_response(lambda response: urlsplit(response.url).path == snapshot_path) as snapshot:
            page.goto(f"{origin}/?view=cockpit", wait_until="domcontentloaded")
        assert snapshot.value.ok, f"Cockpit snapshot returned HTTP {snapshot.value.status}"
        yield page
    assert not problems, "\n".join(problems)


def assert_fits_viewport(page):
    widths = page.evaluate("""() => {
        const shell = document.querySelector('[data-testid="unified-cockpit-shell"]');
        return {
            viewport: document.documentElement.clientWidth,
            document: document.documentElement.scrollWidth,
            cockpit: shell.scrollWidth,
            cockpitClient: shell.clientWidth,
        };
    }""")
    assert widths["document"] <= widths["viewport"] and widths["cockpit"] <= widths["cockpitClient"], widths


def test_cockpit_navigation(cockpit):
    from playwright.sync_api import expect

    for tab, panel in NAVIGATION.items():
        cockpit.get_by_test_id(f"cockpit-nav-{tab}").click()
        expect(cockpit.get_by_test_id(panel)).to_be_visible()
        assert_fits_viewport(cockpit)


def test_cockpit_roofline_filters(cockpit):
    from playwright.sync_api import expect

    cockpit.get_by_test_id("cockpit-nav-benchmark").click()
    for profile, filters in (
        ("bluezone-sm89", ["q4_k_m", "q2_k", "smoke", "all"]),
        ("spark-gb10", ["iq2_xs", "mxfp4", "smoke", "all"]),
    ):
        hardware = cockpit.get_by_test_id(f"factory-runs-benchmark-profile-{profile}")
        hardware.click()
        expect(hardware).to_have_attribute("aria-pressed", "true")
        for key in filters:
            filter_button = cockpit.get_by_test_id(f"factory-runs-stratum-{key}")
            filter_button.click()
            expect(filter_button).to_have_attribute("aria-pressed", "true")
            expect(cockpit.get_by_test_id("factory-runs-stratum-all")).to_have_attribute(
                "aria-pressed", str(key == "all").lower()
            )
            expect(cockpit.get_by_test_id("throughput-roofline-svg")).to_be_visible()
            expect(cockpit.get_by_test_id("ttft-roofline-svg")).to_be_visible()
            assert_fits_viewport(cockpit)

    cockpit.get_by_test_id("factory-runs-stratum-mxfp4").click()
    cockpit.get_by_test_id("factory-runs-benchmark-profile-bluezone-sm89").click()
    expect(cockpit.get_by_test_id("factory-runs-stratum-all")).to_have_attribute("aria-pressed", "true")
    expect(cockpit.get_by_test_id("factory-runs-stratum-mxfp4")).to_have_count(0)


def test_cockpit_new_wave_validation(cockpit):
    from playwright.sync_api import expect

    cockpit.get_by_test_id("factory-runs-open-run-launcher").click()
    form = cockpit.get_by_test_id("cdr-wave-intake-card")
    expect(form).to_be_visible()
    prompt = form.get_by_role("textbox", name="Plain-English Optimization Prompt")
    feedback = form.get_by_test_id("factory-runs-wave-intake-feedback")

    form.get_by_test_id("intake-mode-single").click()
    form.get_by_test_id("cdr-advanced-overrides-toggle").click()
    shape = form.get_by_role("textbox", name="Custom C x D x R shape")
    single_submit = form.get_by_test_id("factory-runs-wave-intake-submit")
    prompt.fill("Improve verified decode throughput.")
    for invalid_shape in ("invalid", "0x2x2", "128x128x1"):
        shape.fill(invalid_shape)
        single_submit.click()
        expect(feedback).to_contain_text("Enter a C×D×R shape with 1 to 4096 deliveries.")

    form.get_by_test_id("wave-shape-4x2x2").click()
    expect(shape).to_have_value("4x2x2")
    prompt.fill("   ")
    single_submit.click()
    expect(feedback).to_contain_text("Enter a plain-English optimization prompt first.")

    form.get_by_test_id("intake-mode-continuous").click()
    prompt.fill("")
    form.get_by_test_id("factory-runs-continuous-run-submit").click()
    expect(feedback).to_contain_text("Enter a plain-English optimization prompt first.")
    form.get_by_test_id("factory-runs-wave-request-preview").click()
    expect(form.locator("details pre").first).to_contain_text(re.compile(r'"objective":\s*""'))
    assert_fits_viewport(cockpit)
