"""Browser health, human locators, and deterministic screenshot rubrics for Playwright."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import reduce
import json
from pathlib import Path
import re
from time import monotonic

import pytest


class Human:
    """Expose only Playwright's user-facing queries to journey code."""

    def __init__(self, page):
        self._page = page

    def role(self, role, name=None):
        return self._page.get_by_role(role, name=name, exact=isinstance(name, str))

    def label(self, name):
        return self._page.get_by_label(name, exact=isinstance(name, str))

    def text(self, text):
        return self._page.get_by_text(text, exact=isinstance(text, str))


def above_fold(locator, width, height):
    if locator.count() != 1:
        return False
    box = locator.bounding_box(timeout=1000)
    if not (box and box["x"] >= 0 and box["y"] >= 0
            and box["x"] + box["width"] <= width and box["y"] + box["height"] <= height):
        return False
    return locator.evaluate("""element => {
        const rect = element.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
        return element.contains(hit);
    }""")


CONTROL_ROLES = (
    "button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio",
    "switch", "slider", "spinbutton", "tab", "menuitem", "menuitemcheckbox",
    "menuitemradio", "listbox", "option", "treeitem",
)
VISIBLE = """element => {
    const box = element.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && getComputedStyle(element).visibility === 'visible';
}"""
PENDING = r"""() => {
    const visible = %s;
    const semantic = [...document.querySelectorAll(
        '[aria-busy="true"], [role="progressbar"]:not([aria-valuenow]), .animate-spin'
    )].filter(visible);
    const text = document.body?.innerText ?? '';
    return !semantic.length && !/^\s*(?:Loading\b.*|Submitting\b.*|Please wait[. …]*)$/im.test(text);
}""" % VISIBLE
ERROR_TEXT = re.compile(
    r"unable to connect|cockpit bff notice|uncaught(?:\s|$)|traceback \(most recent call last\)"
    r"|^\s*at (?:\S+ \(.+:\d+:\d+\)|https?://.+:\d+:\d+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
JARGON = re.compile(r"\b(?:report_valid|parent_winner|planner_compatible|initial_parent_winner)\b")
JSON_LINE = re.compile(r'^\s*"(?:[^"\\]|\\.)+"\s*:', re.MULTILINE)

# Measure rendered controls together so Playwright does not make one browser round trip per box.
CONTROL_GEOMETRY = r"""elements => {
    const visible = %s;
    const label = el => (el.getAttribute('aria-label') || el.innerText || el.title ||
        el.labels?.[0]?.innerText || el.getAttribute('placeholder') || el.localName)
        .trim().replace(/\s+/g, ' ').slice(0, 96);
    const controls = elements.filter(visible);
    const boxes = controls.map(el => el.getBoundingClientRect());
    const viewport = document.documentElement.clientWidth;
    const clipped = [];
    const overlaps = [];
    const visibleBoxes = [];
    for (const [index, el] of controls.entries()) {
        const box = boxes[index];
        const shown = {left: box.left, right: box.right, top: box.top, bottom: box.bottom};
        let scrollableX = false;
        let scrollableY = false;
        for (let parent = el.parentElement; parent; parent = parent.parentElement) {
            const style = getComputedStyle(parent);
            const boundary = parent.getBoundingClientRect();
            const scrolls = value => value === 'auto' || value === 'scroll';
            if (style.overflowX !== 'visible') {
                shown.left = Math.max(shown.left, boundary.left);
                shown.right = Math.min(shown.right, boundary.right);
            }
            if (style.overflowY !== 'visible') {
                shown.top = Math.max(shown.top, boundary.top);
                shown.bottom = Math.min(shown.bottom, boundary.bottom);
            }
            scrollableX ||= scrolls(style.overflowX) && parent.scrollWidth > parent.clientWidth;
            scrollableY ||= scrolls(style.overflowY) && parent.scrollHeight > parent.clientHeight;
            if ((!scrollableX && ['hidden', 'clip'].includes(style.overflowX) &&
                 (box.left < boundary.left - 1 || box.right > boundary.right + 1)) ||
                (!scrollableY && ['hidden', 'clip'].includes(style.overflowY) &&
                 (box.top < boundary.top - 1 || box.bottom > boundary.bottom + 1))) {
                clipped.push(label(el));
            }
        }
        if (!scrollableX && (box.left < -1 || box.right > viewport + 1))
            clipped.push(label(el));
        visibleBoxes.push(shown);
    }
    for (const [index, el] of controls.entries()) {
        const box = visibleBoxes[index];
        for (let other = index + 1; other < controls.length; other++) {
            const peer = visibleBoxes[other];
            if (Math.min(box.right, peer.right) - Math.max(box.left, peer.left) <= 1 ||
                Math.min(box.bottom, peer.bottom) - Math.max(box.top, peer.top) <= 1)
                continue;
            const nested = el.contains(controls[other]) || controls[other].contains(el);
            overlaps.push({controls: [label(el), label(controls[other])], nested});
        }
    }
    return {count: controls.length, clipped: [...new Set(clipped)], overlaps};
}""" % VISIBLE


@dataclass
class State:
    viewport: str
    state: str
    journey: str = "pass"
    screenshot: str | None = None
    elapsed_seconds: float = 0.0
    health: list[str] = field(default_factory=list)
    layout: dict = field(default_factory=dict)
    rubric: dict = field(default_factory=dict)
    findings: list[str] = field(default_factory=list)


class UxAudit:
    def __init__(self, output: Path, origin: str, *, live: bool):
        self.output = output
        self.origin = origin
        self.live = live
        self.states = []
        self.events = []
        self.failures = []
        self.notes = []
        self.timings = {}
        self.blocked_writes = []
        self.rejections = []
        self._expected_rejection = None
        self.output.mkdir(parents=True, exist_ok=True)

    def attach(self, page, viewport):
        self.events = []
        self.viewport = viewport
        page.on("console", self._console)
        page.on("pageerror", lambda error: self.events.append(f"Uncaught page exception: {error}"))
        page.on("response", self._response)
        page.on("requestfailed", lambda req: self.events.append(
            f"Request failed: {req.method} {req.url} ({req.failure})"
        ))
        page.on("websocket", self._websocket)

    def _console(self, message):
        if message.type != "error":
            return
        # Chromium also reports intentional simulated rejections as console errors.
        if self._expected_rejection:
            url, status = self._expected_rejection
            if message.location.get("url") == url and message.text.startswith(
                f"Failed to load resource: the server responded with a status of {status} "
            ):
                return
        self.events.append(f"Console error: {message.text} ({message.location.get('url', '')})")

    def _response(self, response):
        if 400 <= response.status < 600:
            if response.request.method == "POST" and (response.url, response.status) == self._expected_rejection:
                return
            self.events.append(f"HTTP {response.status}: {response.request.method} {response.url}")

    def _websocket(self, websocket):
        websocket.on("socketerror", lambda error: self.events.append(f"WebSocket error: {websocket.url} ({error})"))

    def blocked_websocket(self, socket):
        self.events.append(f"Unexpected WebSocket in Cockpit: {socket.url}")
        socket.close()

    @contextmanager
    def expected_rejection(self, page, url, status):
        """Verify one deliberate mock rejection of this POST. Every other 4xx/5xx still fails."""
        self._expected_rejection = (url, status)
        try:
            with page.expect_response(
                lambda response: response.url == url and response.request.method == "POST",
                timeout=3000,
            ) as rejected:
                yield
            assert rejected.value.status == status
            self.rejections.append({"viewport": self.viewport, "url": url, "status": status})
        finally:
            self._expected_rejection = None

    def run(self, page, viewport, name, journey, *, cta=None, reject_raw_json=False, pending=False):
        start = monotonic()
        state = State(viewport, name)
        self.states.append(state)
        try:
            journey()
        except pytest.skip.Exception as skip:
            state.journey = "blocked"
            state.findings.append(str(skip))
        except Exception as error:
            state.journey = "fail"
            self.failures.append(f"{viewport}/{name}: {error}")
        try:
            self._review(page, state, cta, reject_raw_json, pending)
        except Exception as error:
            self.failures.append(f"{viewport}/{name}: audit could not measure the page: {error}")
        finally:
            state.health.extend(dict.fromkeys(self.events))
            self.events.clear()
            self.failures.extend(f"{viewport}/{name}: {event}" for event in state.health)
            state.elapsed_seconds = round(monotonic() - start, 3)

    def _review(self, page, state, cta, reject_raw_json, pending):
        from playwright.sync_api import TimeoutError

        if not pending:
            try:
                page.wait_for_function(PENDING, timeout=3000)
            except TimeoutError:
                state.health.append("Loading or submission indicator persisted for over three seconds")

        screenshot = f"{state.viewport}-{state.state}.png"
        page.screenshot(path=self.output / screenshot, animations="disabled", timeout=1800)
        state.screenshot = screenshot
        human = Human(page)
        main = human.role("main")
        text = main.first.inner_text(timeout=1000) if main.count() else page.evaluate("document.body.innerText")
        state.health.extend(f"Visible page error: {match.group().strip()}" for match in ERROR_TEXT.finditer(text))
        alerts = human.role("alert").all_text_contents()
        state.health.extend(f"Visible alert: {text.strip()}" for text in alerts if text.strip())
        layout = self._layout(page, human, cta)
        raw_json = len(JSON_LINE.findall(text)) >= 2 or bool(re.search(r'\{\s*"[^"]+"\s*:', text))
        jargon = sorted(set(JARGON.findall(text)))
        state.layout = layout
        state.rubric = {
            "clarity": state.journey == "pass" and layout["unnamed_controls"] == 0
                       and layout["primary_cta_above_fold"] is not False,
            "clutter_overlap": not (layout["horizontal_overflow"] or layout["clipped_controls"]
                                    or layout["overlapping_controls"] or len(alerts) > 1),
            "immediate_feedback": state.journey == "pass" and not state.health,
            "backend_honesty": not state.health and not self.events,
            "jargon_check": not raw_json and not jargon,
        }
        for present, detail in (
            (layout["unnamed_controls"], f'{layout["unnamed_controls"]} interactive controls have no accessible name'),
            (layout["horizontal_overflow"], "Document exceeds the horizontal viewport"),
            (layout["clipped_controls"], f'Clipped controls: {", ".join(layout["clipped_controls"])}'),
            (layout["overlapping_controls"], "Interactive controls overlap (see pairs in JSON)"),
            (layout["primary_cta_above_fold"] is False, "Primary action is missing or outside the first viewport"),
            (len(alerts) > 1, f"{len(alerts)} simultaneous alert banners"),
            (raw_json, "Raw JSON is visible without opening an artifact"),
            (jargon, f'Implementation terms in the default view: {", ".join(jargon)}'),
        ):
            if present:
                state.findings.append(detail)

        # The deployed build can expose known visual debt. Candidate regressions fail locally.
        gate = (layout["unnamed_controls"] or layout["horizontal_overflow"] or (raw_json and reject_raw_json)
                or (not self.live and (layout["clipped_controls"] or layout["overlapping_controls"])))
        if gate:
            self.failures.append(f"{state.viewport}/{state.state}: " + "; ".join(state.findings))

    @staticmethod
    def _layout(page, human, cta):
        controls = reduce(lambda left, right: left.or_(right), map(human.role, CONTROL_ROLES))
        unnamed = reduce(
            lambda left, right: left.or_(right),
            (human.role(role, re.compile(r"^\s*$")) for role in CONTROL_ROLES),
        )
        sizes = page.evaluate("""() => {
            const root = document.documentElement;
            return {client_width: root.clientWidth, scroll_width: root.scrollWidth, height: innerHeight};
        }""")
        geometry = controls.evaluate_all(CONTROL_GEOMETRY)
        unnamed_count = unnamed.evaluate_all(f"elements => elements.filter({VISIBLE}).length")
        return {
            **sizes,
            "horizontal_overflow": sizes["scroll_width"] > sizes["client_width"],
            "interactive_controls": geometry["count"],
            "unnamed_controls": unnamed_count,
            "clipped_controls": geometry["clipped"],
            "overlapping_controls": geometry["overlaps"],
            "primary_cta_above_fold": None if cta is None else cta.count() == 1
                and above_fold(cta, sizes["client_width"], sizes["height"]),
        }

    def write(self):
        report = {
            "schema": "cockpit.ux-audit/1",
            "mode": "live_read_only" if self.live else "offline_mock",
            "origin": self.origin,
            "timings_seconds": self.timings,
            "blocked_writes": self.blocked_writes,
            "expected_mock_rejections": self.rejections,
            "failures": self.failures,
            "notes": self.notes,
            "states": [asdict(state) for state in self.states],
        }
        (self.output / "ux-audit-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        lines = [
            "# Cockpit UX audit", "", f'{report["mode"]} · {self.origin}',
            "", "| Viewport / state | Journey | Health | Rubric | Screenshot |",
            "| --- | --- | --- | --- | --- |",
        ]
        for state in self.states:
            rubric = f"{sum(state.rubric.values())}/{len(state.rubric)}" if state.rubric else "unmeasured"
            shot = f"[PNG]({state.screenshot})" if state.screenshot else "unavailable"
            lines.append(f"| {state.viewport} / {state.state} | {state.journey} | {len(state.health)} issues | {rubric} | {shot} |")
        for state in self.states:
            if state.findings:
                lines.extend(["", f"## {state.viewport} / {state.state}", ""])
                lines.extend(f"- {item}" for item in state.findings)
        if self.failures:
            lines.extend(["", "## Gate failures", "", *(f"- {item}" for item in self.failures)])
        if self.notes:
            lines.extend(["", "## Coverage notes", "", *(f"- {item}" for item in self.notes)])
        lines.extend(["", "The JSON contains per-state rubric decisions and measured geometry for screenshot review.", ""])
        (self.output / "ux-audit-report.md").write_text("\n".join(lines), encoding="utf-8")
