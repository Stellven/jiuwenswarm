"""Exercise the poller's real subprocess boundary with offline Cockpit results."""

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from deploy.factory import m2_release_poller as poller
from deploy.factory.release_gate import local_adapter as adapter
from jiuwenswarm.factory.release_gate.contract import RELEASE, RELEASE_LOOPBACK_ORIGIN, RUNS, GateError, workload
from jiuwenswarm.factory.release_gate.deployment import BUILD_COMMAND, BUILD_SCHEMA, INSTALL_COMMAND

SHA = "a" * 40
NEXT = "b" * 40
ORIGIN = "https://cockpit.example.test"
SOURCE = {"executor_sha": SHA, "source_tree": "c" * 40}
PIN = {
    **SOURCE,
    "frontend_sha256": "d" * 64,
    "frontend_build": {
        "schema": BUILD_SCHEMA, "approved_sha": SHA, "source_before": SOURCE, "source_after": SOURCE,
        "package_lock_sha256": "e" * 64, "frontend_sha256": "d" * 64,
        "node_version": "v24.13.0", "npm_version": "11.6.2",
        "install_command": list(INSTALL_COMMAND), "build_command": list(BUILD_COMMAND),
    },
}
INSTALL = adapter.Install(ORIGIN, PIN, "credential-fixture-do-not-retain")


# Both dispatch and manual replay execute this fixture with the poller's seven inputs.
# It uses the installed adapter's journal, deadline and receipt logic. No endpoint is called.
FIXTURE = """
from deploy.factory.release_gate import local_adapter as adapter
from jiuwenswarm.factory.release_gate.contract import GateError, workload
import os
from pathlib import Path
import sys

assert len(sys.argv) == 1
assert {part.split(b'=', 1)[0] for part in Path('/proc/self/environ').read_bytes().split(b'\\0') if part} == {
    b'PATH', b'HOME', b'M2_RELEASE_REPOSITORY', b'M2_RELEASE_REF', b'M2_RELEASE_SHA',
    b'M2_RELEASE_CAMPAIGN_ID', b'M2_RELEASE_RECEIPT',
}
attempt = adapter.Attempt(os.environ, Path.cwd())
mode = MODE
now = 100.0
adapter.time = lambda: now
adapter.monotonic = lambda: now
def advance(seconds):
    global now
    now += seconds
adapter.sleep = advance
adapter.READINESS_SECONDS = adapter.EXECUTION_SECONDS = adapter.EVIDENCE_SECONDS = 1
pin = PIN_FIXTURE
assert pin['executor_sha'] == attempt.sha
if mode == 'uncertain' and (attempt.root / 'settled-fixture').exists():
    # The deployment config was updated after this POST was fenced.
    pin = {**pin, 'frontend_sha256': 'c' * 64,
           'frontend_build': {**pin['frontend_build'], 'frontend_sha256': 'c' * 64}}
install = adapter.Install('https://cockpit.example.test', pin, 'credential-fixture-do-not-retain')

def journey(attempt, install, before_post):
    assert install.pin['frontend_sha256'] == 'd' * 64
    if mode == 'busy':
        if not (attempt.root / 'settled-fixture').exists():
            attempt.bind(install, busy=True)
            raise GateError('pending', 'campaign_busy')
        attempt.clear_busy()
    if attempt.state is None:
        if mode == 'no_window':
            raise GateError('pending', 'gpu_clearance_required')
        attempt.authorize_post(install, before_post)
        with (attempt.root / 'post-count').open('a') as stream:
            stream.write('POST\\n')
    else:
        try:
            attempt.authorize_post(install, before_post)
        except GateError as error:
            assert error.reason == 'submission_not_authorized'
        else:
            raise AssertionError('replay authorized a second request')
    if mode == 'uncertain' and not (attempt.root / 'settled-fixture').exists():
        raise GateError('pending', 'browser_or_cockpit_unavailable')
    attempt.settled(install)
    result = dict(campaign_id=attempt.cockpit_id)
    if mode in {'failed', 'uncertain'}:
        return dict(result, state='failed', reason='wave_failed')
    identity = {**workload(), **pin, 'm2_sha': attempt.sha}
    if mode == 'partial':
        return dict(result, state='failed', reason='candidate_admission_incomplete', identity=identity,
                    counts={'planned': 64, 'admitted': 63, 'distinct': 1},
                    coverage={'planned': list(range(1, 65)), 'admitted': list(range(1, 64)),
                              'distinct': [1], 'paired': [1]})
    if mode == 'flat':
        return dict(result, state='pending', reason='rsi_decision_missing',
                    identity=identity, rsi_handoff_sha256='f' * 64)
    return dict(result, state='passed', reason='improved', identity=identity,
                artifacts={'wave_handoff': 'e' * 64})

head_checks = 0
def observe():
    global head_checks
    head_checks += 1
    if (mode == 'superseded' and head_checks > 1
            or mode == 'uncertain' and attempt.state
            or mode == 'busy' and (attempt.root / 'settled-fixture').exists()):
        return 'b' * 40
    return attempt.sha

raise SystemExit(adapter.run_attempt(attempt, observe=observe, load=lambda: install, journey=journey))
"""


def run_fixture(tmp_path, mode, monkeypatch):
    state = tmp_path / "state"
    poller.initialize(state)
    executable = tmp_path / "offline-adapter"
    root = Path(adapter.__file__).resolve().parents[3]
    executable.write_text(
        f"#!{sys.executable} -I\nimport sys\nsys.path.insert(0, {str(root)!r})\n"
        + FIXTURE.replace("MODE", repr(mode)).replace("PIN_FIXTURE", repr(PIN)),
    )
    executable.chmod(0o700)
    monkeypatch.setenv("GH_TOKEN", "fixture-should-not-be-inherited")
    return state, executable


@pytest.mark.parametrize(
    "mode,status,reason,posts",
    [
        ("passed", "passed", "improved", True),
        ("failed", "failed", "wave_failed", True),
        ("partial", "failed", "candidate_admission_incomplete", True),
        ("flat", "missing_evidence", "rsi_decision_missing", True),
        ("no_window", "missing_evidence", "gpu_clearance_required", False),
        ("superseded", "cancelled", "superseded_before_submission", False),
    ],
)
def test_terminal_handoff(tmp_path, mode, status, reason, posts, monkeypatch):
    state, executable = run_fixture(tmp_path, mode, monkeypatch)
    with poller.open_state(state) as db:
        service = poller.Poller(state, db, browser_command=executable, observe=lambda: SHA)
        service.tick()
        assert service.child.wait(timeout=15) == (0 if status == "passed" else 1)
        service.tick()
        row = db.execute("SELECT * FROM observations").fetchone()
    receipt = poller.receipt_path(state, row["campaign_id"])
    body = json.loads(receipt.read_bytes())
    assert row["result"] == body["status"] == status
    assert body["reason"] == reason
    assert body["campaign_id"] == row["campaign_id"]
    assert body["sha"] == SHA
    assert (receipt.parent / "post-count").exists() == posts
    if posts:
        assert body["cockpit_campaign_id"] == f"crun-{SHA[:12]}"
        assert body["deployment"] == PIN
        assert (receipt.parent / "post-count").read_text() == "POST\n"
    if mode == "partial":
        assert body["counts"] == {"planned": 64, "admitted": 63, "distinct": 1}
        assert body["coverage"]["paired"] == [1]
    if mode == "flat":
        assert body["rsi_handoff_sha256"] == "f" * 64
    disk = b"".join(path.read_bytes() for path in receipt.parent.iterdir() if path.is_file())
    assert INSTALL.token.encode() not in disk


@pytest.mark.parametrize("mode,status", [("uncertain", "failed"), ("busy", "cancelled")])
def test_unsettled_cockpit_holds_poller_and_resumes_without_request(tmp_path, monkeypatch, mode, status):
    state, executable = run_fixture(tmp_path, mode, monkeypatch)
    with poller.open_state(state) as db:
        service = poller.Poller(state, db, browser_command=executable, observe=lambda: SHA)
        service.tick()
        assert service.child.wait(timeout=15) == adapter.PENDING
        service.observe = lambda: NEXT
        service.tick()
        active, newest = db.execute("SELECT * FROM observations ORDER BY id").fetchall()
        assert (active["status"], newest["status"]) == ("active", "pending")
        receipt = poller.receipt_path(state, active["campaign_id"])
        assert not receipt.exists()
        (receipt.parent / "settled-fixture").touch()
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(state),
            "M2_RELEASE_REPOSITORY": poller.REPOSITORY,
            "M2_RELEASE_REF": poller.REF,
            "M2_RELEASE_SHA": SHA,
            "M2_RELEASE_CAMPAIGN_ID": active["campaign_id"],
            "M2_RELEASE_RECEIPT": str(receipt),
        }
        for _ in range(2):
            assert subprocess.run([executable], env=env, cwd=receipt.parent, timeout=15).returncode == 1
        if mode == "uncertain":
            assert (receipt.parent / "post-count").read_text() == "POST\n"
        else:
            assert not (receipt.parent / "post-count").exists()
        assert service.reconcile() is False
        assert db.execute("SELECT result FROM observations WHERE id = ?", (active["id"],)).fetchone()[0] == status


@pytest.mark.parametrize("url", [
    "http://localhost:19444", "http://127.0.0.1:5175", "http://127.0.0.1:80",
    "http://127.0.0.1:19444/", "https://cockpit.example.test/",
    "https://cockpit.example.test:443", "https://cockpit.example.test:5175",
    "https://cockpit.example.test@foreign.example",
])
def test_origin_must_be_exact(url):
    with pytest.raises(ValueError):
        adapter.exact_origin(url)


@pytest.mark.parametrize("origin", [ORIGIN, RELEASE_LOOPBACK_ORIGIN])
def test_release_credential_stays_on_admitted_origin_and_routes(origin):
    from deploy.factory.release_gate.browser import configure_live_routes

    context, authorize = Mock(), Mock()
    assert adapter.exact_origin(origin) == origin
    configure_live_routes(context, origin, SHA, INSTALL.token, authorize_post=authorize,
                          allow_stop=lambda: False)
    route_callback = context.route.call_args.args[1]
    for method, url in (
        ("GET", origin + ".foreign.example/"),
        ("GET", "http://127.0.0.1:5175/"),
        ("GET", origin + f"{RELEASE}/{NEXT}"),
        ("GET", origin + "/api/factory/cockpit/rsi/status"),
        ("GET", origin + "/openapi.json"),
        ("GET", origin + "/assets/%2e%2e/api/ignored"),
        ("POST", origin + f"{RUNS}/crun-{SHA[:12]}/stop-after-current"),
    ):
        route = Mock()
        route.request.method = method
        route.request.url = url
        route_callback(route)
        route.abort.assert_called_once()
        route.fetch.assert_not_called()

    route = Mock()
    route.request.method = "GET"
    route.request.url = origin + f"{RELEASE}/{SHA}/preflight?for_submission=true"
    route.request.all_headers.return_value = {}
    route.fetch.return_value.status = 302
    route_callback(route)
    route.abort.assert_called_once()
    route.fulfill.assert_not_called()
    assert route.fetch.call_args.kwargs["headers"]["x-bluezone-release-token"] == INSTALL.token
    assert route.fetch.call_args.kwargs["max_redirects"] == 0
    assert route.fetch.call_args.kwargs["max_retries"] == 0
    authorize.assert_not_called()


@pytest.mark.parametrize("key,wrong", [("executor_sha", NEXT), ("source_tree", NEXT), ("frontend_sha256", "f" * 64)])
def test_preflight_requires_exact_installed_identity(key, wrong):
    from deploy.factory.release_gate.browser import _verify_identity

    identity = {**PIN, "m2_sha": SHA, **workload()}
    _verify_identity(identity, SHA, PIN)
    with pytest.raises(GateError):
        _verify_identity(dict(identity, **{key: wrong}), SHA, PIN)


def test_submission_preflight_requires_gpu_clearance(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI

    from jiuwenswarm.factory.release_gate import http
    from jiuwenswarm.factory.release_gate.contract import RELEASE

    monkeypatch.delenv("FACTORY_BLUEZONE_RELEASE_WINDOW", raising=False)
    monkeypatch.setattr(http, "deployment", lambda _: PIN)
    app = FastAPI()
    http.attach_release(app, controller=SimpleNamespace(), wave_root=tmp_path, dist=tmp_path,
                        token=INSTALL.token.encode(), rsi_ops_dir=None)
    preflight = next(route.endpoint for route in app.routes if route.path == RELEASE + "/{sha}/preflight")
    assert preflight(SHA)["state"] == "ready"
    result = preflight(SHA, for_submission=True)
    assert result.status_code == 409
    assert json.loads(result.body) == {"state": "pending", "reason": "gpu_clearance_required"}
