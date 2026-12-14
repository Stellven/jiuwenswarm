"""Four-layer Cockpit UX audit for a built SPA or the observed Bluezone deployment.

Set UX_AUDIT_DIR to keep offline artifacts outside pytest's temporary directory.
BLUEZONE_LIVE=1 writes its evidence to the sprint's live audit directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from time import monotonic
from urllib.parse import urlsplit

import pytest

from ux_harness import UxAudit, Human, above_fold

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "jiuwenswarm/channels/web/frontend/dist"
OFFLINE_ORIGIN = "http://cockpit.test"
OFFLINE_TRACK_B = "http://cockpit.test:18400"
LIVE_ORIGIN = "http://100.95.174.50:19210"
LIVE_OUTPUT = Path("/home/tcpuser01/studio-runs/tdd-sprint-2026-12-14/ux-audit-live")
RUNS = "/api/factory/cockpit/continuous-runs"
PROMPT = "Improve text generation speed while keeping the same answers."
VIEWPORTS = {"desktop": (1440, 900), "laptop": (1280, 800)}
READ_METHODS = {"GET", "HEAD", "OPTIONS"}


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    if not hasattr(playwright.BrowserContext, "route_web_socket"):
        pytest.skip("Cockpit UX audits require Playwright 1.48+ for WebSocket interception")
    with playwright.sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Install the Playwright Chromium browser to run the Cockpit UX audit")
        with runtime.chromium.launch() as browser:
            yield browser


@pytest.fixture
def cockpit_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from deploy.factory.cockpit_tailnet_server import create_cockpit_app
    from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController, LabBridgeAdapter, RsiBridgeAdapter

    wave = tmp_path / "fixture-wave"
    wave.mkdir()
    (wave / "wave-handoff.json").write_text(json.dumps({
        "campaign_id": wave.name, "target_profile": "bluezone-sm89", "deliveries": [{}],
    }))
    (wave / "fixture-leaderboard.json").write_text(json.dumps({
        "results": [{
            "id": "fixture-candidate", "quant": "Q2_K", "fresh_decode_mean": 314.1,
            "stage1_ok": True, "parity_vs_quant_stock": True, "ttft_ms": 93.0,
        }],
    }))
    for key in tuple(os.environ):
        if key.startswith(("FACTORY_", "RSI_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(LabBridgeAdapter, "collect", lambda *args, **kwargs: {
        "status": "live", "source": "UX fixture", "summary": {}, "requests": [],
    })
    monkeypatch.setattr(RsiBridgeAdapter, "get_status", lambda _: {
        "status": "live", "source": "UX fixture", "summary": {}, "diagnoses": [],
        "report_handoffs": [],
    })
    monkeypatch.setattr(ContinuousRunController, "status", lambda _: {
        "active_campaign_id": None,
        "campaigns": [{
            "campaign_id": "ux-previous-run", "status": "completed",
            "current_iteration": 1, "iterations_k": 1, "deliveries_per_run": 1,
            "completed_iterations": 1, "stop_after_current": False, "iterations": [], "updated_at": 1,
        }],
    })
    app = create_cockpit_app(dist_dir=DIST, extra_stores=[tmp_path])
    with TestClient(app, base_url=OFFLINE_ORIGIN) as client:
        yield client


class OfflineCockpit:
    def __init__(self, client):
        self.client = client
        self.submissions = []
        self.rejection = None
        self.pending_run = None

    def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        if request.url == f"{OFFLINE_ORIGIN}{RUNS}" and request.method == "POST":
            data = request.post_data_json
            self.submissions.append(data)
            if self.rejection:
                status, detail = self.rejection
                route.fulfill(status=status, json={"detail": detail})
            else:
                self.pending_run = route
        elif request.method == "GET" and request.url == f"{OFFLINE_TRACK_B}/api/v1/runs":
            route.fulfill(json={"runs": []}, headers={"access-control-allow-origin": OFFLINE_ORIGIN})
        elif request.method == "GET" and request.url == f"{OFFLINE_TRACK_B}/api/v1/target/preflight":
            route.fulfill(json={
                "reachable": True, "target_id": "ux-fixture", "display_name": "UX fixture", "staged_models": [],
            }, headers={"access-control-allow-origin": OFFLINE_ORIGIN})
        elif request.url.startswith(f"{OFFLINE_ORIGIN}/") and request.method in READ_METHODS:
            response = self.client.request(request.method, url.path + (f"?{url.query}" if url.query else ""))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)
        else:
            route.abort()

    def accept_run(self):
        assert self.pending_run is not None, "The launcher showed progress without submitting"
        self.pending_run.fulfill(status=200, json={
            **self.submissions[-1], "campaign_id": "ux-fixture-run", "current_iteration": 1,
            "status": "running", "stop_after_current": False,
            "completed_iterations": 0, "iterations": [], "updated_at": 2,
        })
        self.pending_run = None


def test_cockpit_ux(request, browser, tmp_path):
    from playwright.sync_api import expect

    live = os.environ.get("BLUEZONE_LIVE") == "1"
    if not live and not (DIST / "index.html").is_file():
        pytest.skip("Build the Cockpit SPA in jiuwenswarm/channels/web/frontend first")

    origin = LIVE_ORIGIN if live else OFFLINE_ORIGIN
    output = LIVE_OUTPUT if live else Path(os.environ.get("UX_AUDIT_DIR", str(tmp_path / "ux-audit")))
    client = None if live else request.getfixturevalue("cockpit_client")
    audit = UxAudit(output, origin, live=live)
    started = monotonic()
    try:
        for viewport, (width, height) in VIEWPORTS.items():
            with browser.new_context(
                viewport={"width": width, "height": height}, service_workers="block",
            ) as context:
                backend = OfflineCockpit(client) if client else None

                def guard(route):
                    if route.request.method in READ_METHODS:
                        route.continue_()
                    else:
                        audit.blocked_writes.append(f"{route.request.method} {route.request.url}")
                        route.abort()

                context.route("**/*", guard if live else backend.route)
                context.route_web_socket("**/*", audit.blocked_websocket)
                page = context.new_page()
                page.set_default_timeout(3000)
                human = Human(page)
                nav = Human(human.role("navigation", "3-Loop Cockpit Navigation"))
                audit.attach(page, viewport)
                landing_cta = human.role("button", "Start a run")
                factory = nav.role("button", "Software Factory")

                def land():
                    launch = monotonic()
                    page.goto(f"{origin}/", wait_until="domcontentloaded", timeout=4500)
                    brand = human.text("Software Factory Lab RSI Cockpit")
                    velocity = human.role("button", re.compile(r"^VERIFIED VELOCITY", re.I))
                    waves = human.role("button", re.compile(r"^ROOFLINE.*\b[1-9]\d* C.?D.?R waves?", re.I))
                    guardrail = human.role("button", re.compile(r"^HARDWARE GUARD", re.I))
                    for item in (brand, velocity, waves, guardrail, factory):
                        expect(item).to_be_visible(timeout=3000)
                        assert above_fold(item, width, height), f"Landing content must fit above the fold: {item}"
                    assert re.search(r"\d+(?:\.\d+)? tok/s", waves.inner_text())
                    if not live:
                        assert above_fold(landing_cta, width, height), "Run launcher must fit above the fold"
                    elapsed = monotonic() - launch
                    audit.timings[f"{viewport}/landing"] = round(elapsed, 3)
                    assert elapsed < 5, f"Landing ready in {elapsed:.2f}s (limit 5s)"

                audit.run(page, viewport, "landing", land, cta=landing_cta)

                def inspect():
                    nav.role("button", re.compile(r"^Live Benchmarking")).click()
                    expect(human.text(re.compile(r"^Roofline Coordinates"))).to_be_visible(timeout=3000)
                    expect(human.text(re.compile(r"^\d+(?:\.\d+)? tok/s \(")).first).to_be_visible(timeout=2500)
                    expect(human.text(re.compile(r"lower is better · floor \d+ ms"))).to_be_visible(timeout=2500)

                audit.run(page, viewport, "benchmark", inspect, reject_raw_json=True)

                def wave_detail():
                    detail = human.text(re.compile(r"^Wave Detail:"))
                    detail.scroll_into_view_if_needed()
                    throughput = human.role("columnheader", "Fresh Decode")
                    expect(throughput).to_be_visible(timeout=2500)
                    expect(human.role("columnheader", "Stage 1 & Parity")).to_be_visible(timeout=2500)

                audit.run(page, viewport, "wave-detail", wave_detail, reject_raw_json=True)
                if viewport == "desktop":
                    audit.notes.append("Kernel profiles have no dedicated Cockpit view in this build.")

                prompt = human.role("textbox", "Plain-English Optimization Prompt")
                launch_run = human.role("button", re.compile(r"^Start Continuous Run"))
                stop_run = human.role("button", "Stop After Current Run")

                def prepare():
                    nav.role("button", "Overview").click()
                    if landing_cta.count():
                        landing_cta.click()
                    else:
                        factory.click()
                        human.role("button", "1. Intent (Contract)").click()
                    prompt.fill(PROMPT)
                    expect(prompt).to_have_value(PROMPT)
                    if live and launch_run.is_disabled():
                        expect(stop_run).to_be_visible()
                    else:
                        expect(launch_run).to_be_enabled()

                audit.run(page, viewport, "launcher", prepare, cta=launch_run, reject_raw_json=not live)

                def recover():
                    if live and launch_run.is_disabled():
                        pytest.skip("An active live campaign disables validation")
                    prompt.fill("")
                    launch_run.click()
                    expect(human.text("Enter a plain-English optimization prompt first.")).to_be_visible()
                    if backend:
                        assert not backend.submissions, "Empty input reached the mock backend"

                audit.run(page, viewport, "validation", recover, cta=launch_run)

                if backend:
                    for state, status, detail, guidance in (
                        ("authorization", 401, "Cockpit operator authentication required.", r"operator access.*sign in"),
                        ("read-only", 403, "This Cockpit is running in read-only mode.", r"read-only.*copy run request"),
                        ("busy", 400, "Continuous run ux-active is already running; stop it before starting another.",
                         r"active.*try again"),
                    ):
                        def rejected():
                            backend.rejection = (status, detail)
                            prompt.fill(PROMPT)
                            with audit.expected_rejection(page, f"{origin}{RUNS}", status):
                                launch_run.click()
                                expect(human.text(re.compile(guidance, re.I))).to_be_visible()
                            assert backend.submissions[-1]["prompt"] == PROMPT

                        audit.run(page, viewport, state, rejected, cta=launch_run)

                    def submit():
                        backend.rejection = None
                        prompt.fill(PROMPT)
                        launch_run.click()
                        expect(human.role("status").filter(has_text="Submitting")).to_be_visible(timeout=1500)
                        expect(launch_run).to_be_disabled(timeout=1500)

                    audit.run(page, viewport, "submitting", submit, cta=launch_run, pending=True)

                    def act():
                        backend.accept_run()
                        expect(human.text(re.compile(r"^Continuous Run ux-fixture-run started:.*running"))).to_be_visible(timeout=1500)
                        expect(stop_run).to_be_enabled(timeout=1500)
                        stop_run.scroll_into_view_if_needed()
                        assert backend.submissions[-1]["prompt"] == PROMPT

                    audit.run(page, viewport, "running", act, cta=stop_run)
                else:
                    audit.notes.append(
                        f"{viewport}: verified prompt entry and launcher/active-run controls. "
                        "Valid submission and server rejection exercised only with the offline mock."
                    )
    finally:
        audit.timings["total"] = round(monotonic() - started, 3)
        if audit.timings["total"] >= 30:
            audit.failures.append("The audit exceeded its 30 second budget")
        if audit.blocked_writes:
            audit.failures.append("The live page attempted writes blocked by the audit")
        audit.write()

    assert not audit.failures, f"See {output / 'ux-audit-report.md'}\n" + "\n".join(audit.failures)


def test_harness_detects_browser_and_layout_regressions(browser, tmp_path):
    """Sentinels exercise the gate without depending on a broken Cockpit build."""
    audit = UxAudit(tmp_path, OFFLINE_ORIGIN, live=False)
    with browser.new_context(viewport={"width": 320, "height": 240}, service_workers="block") as context:
        context.route("**/*", lambda route: route.fulfill(status=503))
        context.route_web_socket("**/*", audit.blocked_websocket)
        page = context.new_page()
        audit.attach(page, "sentinel")

        def defects():
            page.set_content("""
                <main style="width: 500px">
                  <p role="alert">Unable to connect</p>
                  <p role="alert">Something went wrong</p>
                  <pre>{"internal_key": 1}</pre>
                  <div role="progressbar" style="width: 20px; height: 20px"></div>
                  <button style="position: absolute; left: 20px; width: 80px; height: 30px"></button>
                  <button style="position: absolute; left: 25px; width: 80px; height: 30px">Retry</button>
                </main>
                <script>setTimeout(() => { throw new Error('sentinel exception'); }, 0);</script>
            """, timeout=1500)
            page.evaluate("""() => {
                console.error('sentinel console error');
                new WebSocket('ws://cockpit.test/events');
            }""")
            with page.expect_response(f"{OFFLINE_ORIGIN}/probe", timeout=1500):
                page.evaluate("(url) => { void fetch(url).catch(() => {}); }", f"{OFFLINE_ORIGIN}/probe")

        audit.run(page, "sentinel", "regressions", defects, reject_raw_json=True)
        state = audit.states[0]
        assert state.journey == "pass", audit.failures
        assert state.layout["unnamed_controls"] == 1
        assert state.layout["horizontal_overflow"]
        assert state.layout["overlapping_controls"]
        assert "Raw JSON is visible without opening an artifact" in state.findings
        assert "2 simultaneous alert banners" in state.findings
        for expected in ("sentinel exception", "sentinel console error", "HTTP 503",
                         "Unexpected WebSocket", "Unable to connect", "persisted for over three seconds"):
            assert any(expected in issue for issue in state.health), state.health
