"""Authenticated fresh launch through real ASGI and Chromium, with a stopped worker boundary."""
from base64 import b64encode
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest
from fastapi.testclient import TestClient

from deploy.factory.cockpit_tailnet_server import create_cockpit_app, default_dist_dir

ORIGIN = 'http://127.0.0.1:5175'
RUNS = '/api/factory/cockpit/continuous-runs'
FRESH = RUNS + '/fresh-bluezone'
AUTH = ('operator', 'local-test-password')
REQUEST = {'prompt': 'Find independent parity-preserving CUDA decode changes.',
           'dimension_shape': {'C': 8, 'D': 1, 'R': 8}, 'iterations_k': 1,
           'deliveries_per_run': 64, 'weight_quant': 'Q4_K_M', 'kv_cache': 'f16'}


@pytest.fixture
def cockpit_fixture(monkeypatch, tmp_path):
    from jiuwenswarm.factory.cockpit_adapters import LabBridgeAdapter, RsiBridgeAdapter

    root = tmp_path / 'waves'
    (tmp_path / 'index.html').write_text('<html><head></head><body></body></html>', encoding='utf-8')
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', AUTH[1])
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(root))
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', 'builtin')
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK', raising=False)
    monkeypatch.setattr(LabBridgeAdapter, 'collect', lambda *_a, **_kw: {
        'status': 'offline', 'summary': {}, 'requests': [],
    })
    monkeypatch.setattr(RsiBridgeAdapter, 'get_status', lambda *_a: {
        'status': 'offline', 'summary': {}, 'diagnoses': [], 'report_handoffs': [],
    })
    return root


@pytest.fixture
def stopped_worker(monkeypatch, cockpit_fixture):
    from jiuwenswarm.factory import fresh_bluezone, gui_wave_executor

    pins = {'model': fresh_bluezone.MODEL, 'stock': {'commit': '1' * 40}, 'seed': {'commit': '2' * 40}}
    checked, launched = [], []
    spawned = threading.Event()
    stop = threading.Event()

    def preflight(root):
        checked.append(root)
        return fresh_bluezone.Inputs({}, root, root, pins)

    class Worker:
        def wait(self, timeout=None):
            assert stop.wait(25)
            return 7

    original = subprocess.Popen

    def spawn(argv, *args, **kwargs):
        if list(argv[:3]) != [sys.executable, '-m', gui_wave_executor.__name__]:
            return original(argv, *args, **kwargs)
        env = kwargs['env']
        assert 'COCKPIT_OPERATOR_TOKEN' not in env
        launched.append(json.loads(Path(argv[-2]).read_bytes()))
        spawned.set()
        return Worker()

    monkeypatch.setattr(fresh_bluezone, 'preflight', preflight)
    monkeypatch.setattr(gui_wave_executor.subprocess, 'Popen', spawn)
    monkeypatch.setattr(gui_wave_executor.WaveExecutor, '_terminate', staticmethod(lambda _: stop.set()))
    yield checked, launched, spawned, pins
    stop.set()


def client_for(root, *, read_only=False, dist=None):
    app = create_cockpit_app(dist_dir=dist or root.parent, read_only=read_only, lab_url='', rsi_url='')
    return TestClient(app, base_url=ORIGIN, client=('127.0.0.1', 5175),
                      backend_options={'use_uvloop': find_spec('uvloop') is not None})


def test_unauthenticated_cross_origin_and_read_only_fail_before_preflight(cockpit_fixture, stopped_worker, monkeypatch):
    checked, launched, _, _ = stopped_worker
    with client_for(cockpit_fixture) as client:
        assert client.post(FRESH, json=REQUEST).status_code == 401
        assert client.post(FRESH, json=REQUEST, auth=('operator', 'invalid')).status_code == 401
        for origin in ('https://127.0.0.1:5175', 'http://elsewhere.invalid', ORIGIN + '/'):
            assert client.post(FRESH, json=REQUEST, auth=AUTH, headers={'Origin': origin}).status_code == 403
    with client_for(cockpit_fixture, read_only=True) as client:
        assert client.post(FRESH, json=REQUEST, auth=AUTH).status_code == 403
    monkeypatch.delenv('COCKPIT_OPERATOR_TOKEN')
    with client_for(cockpit_fixture) as client:
        assert client.post(FRESH, json=REQUEST, auth=AUTH).status_code == 403
    assert not checked and not launched and not cockpit_fixture.exists()


def test_invalid_inputs_fail_before_worker_and_legacy_dispatch_survives(cockpit_fixture, stopped_worker, monkeypatch):
    from jiuwenswarm.factory import fresh_bluezone

    checked, launched, _, _ = stopped_worker
    with client_for(cockpit_fixture) as client:
        for update in ({'iterations_k': 2}, {'target_profile': 'spark-gb10'}, {'weight_quant': 'Q2_K'}):
            assert client.post(FRESH, json=REQUEST | update, auth=AUTH).status_code == 400
        assert not checked
        monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_MOCK', '1')
        assert client.post(FRESH, json=REQUEST, auth=AUTH).status_code == 400
        legacy = client.post(RUNS, json={'requirement': 'Existing request', 'dimension_shape': '4x2x4'}, auth=AUTH)
        assert legacy.status_code == 200 and legacy.json()['execution_mode'] == 'declarative'
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK')
    monkeypatch.setattr(fresh_bluezone, 'preflight',
                        lambda _: (_ for _ in ()).throw(ValueError('Invalid stock and seed build evidence')))
    with client_for(cockpit_fixture) as client:
        denied = client.post(FRESH, json=REQUEST, auth=AUTH)
        assert denied.status_code == 400 and 'build evidence' in denied.text
        assert client.get(RUNS, auth=AUTH).json()['campaigns'] == []
    assert not launched and not cockpit_fixture.exists()


@pytest.mark.parametrize('route', [FRESH, RUNS])
def test_exact_fresh_request_reaches_one_builtin_worker(cockpit_fixture, stopped_worker, route):
    checked, launched, spawned, pins = stopped_worker
    with client_for(cockpit_fixture) as client:
        result = client.post(route, auth=AUTH, json=REQUEST, headers={'Origin': ORIGIN})
        assert result.status_code == 200, result.text
        campaign = result.json()
        assert campaign['execution_mode'] == 'live' and campaign['completed_iterations'] == 0
        assert campaign['total_deliveries_budget'] == 64
        assert spawned.wait(5)
        assert client.post(route, auth=AUTH, json=REQUEST).status_code == 400
        assert checked == [cockpit_fixture] and len(launched) == 1
        sent, = launched
        assert all(sent[key] == value for key, value in REQUEST.items())
        assert sent['fresh_bluezone_q4'] == pins and sent['parent'] is None
        assert sent['wave_id'] == f'gui-wave-{campaign["campaign_id"]}-iter1'


def test_failed_fresh_artifacts_require_auth_and_stay_in_the_wave(cockpit_fixture):
    from jiuwenswarm.factory import fresh_bluezone
    from jiuwenswarm.factory.gui_wave_executor import wave_id, write_json

    campaign = 'crun-0123456789ab'
    wave = wave_id(campaign, 1)
    sibling = wave_id('crun-0123456789ac', 1)
    root = cockpit_fixture / wave
    write_json(root / 'wave-request.json', {'wave_id': wave, 'campaign_id': campaign, 'iteration': 1,
                                           fresh_bluezone.MODE: {}})
    write_json(root / 'wave-result.json', {'wave_id': wave, 'status': 'failed'})
    write_json(root / 'batch-1.json', {'task_id': 'fixture-task', 'admitted': ['delivery-1']})
    write_json(root / f'lab/{wave}-1-tier1.json', {'cell': [1, 1, 1]})
    write_json(root / f'lab/{sibling}-1-tier1.json', {'cell': [1, 1, 1]})
    (cockpit_fixture / 'other-report.md').write_text('foreign report')
    prefix = f'/api/factory/cockpit/waves/{wave}/artifact/'
    with client_for(cockpit_fixture) as client:
        assert client.get(prefix + 'batch-1.json').status_code == 401
        assert client.get(prefix + 'batch-1.json', auth=AUTH).json()['task_id'] == 'fixture-task'
        assert client.get(prefix + f'lab/{wave}-1-tier1.json', auth=AUTH).json()['cell'] == [1, 1, 1]
        assert client.get(prefix + f'lab/{sibling}-1-tier1.json', auth=AUTH).status_code == 404
        assert client.get(prefix + 'other-report.md', auth=AUTH).status_code == 404


@pytest.mark.skipif(os.getenv('COCKPIT_TEST_BUILT_SPA') != '1', reason='Build the SPA and enable browser coverage')
def test_real_browser_starts_fresh_wave_and_rejects_cross_origin(cockpit_fixture, stopped_worker):
    from playwright.sync_api import expect, sync_playwright

    assert (default_dist_dir() / 'index.html').is_file()
    with client_for(cockpit_fixture, dist=default_dist_dir()) as client, sync_playwright() as playwright:
        with playwright.chromium.launch(args=[
            '--disable-background-networking', '--no-proxy-server', '--host-resolver-rules=MAP * ~NOTFOUND',
        ]) as browser:
            page = browser.new_page(service_workers='block', http_credentials={'username': AUTH[0], 'password': AUTH[1]})
            credential = b64encode(':'.join(AUTH).encode()).decode()
            page.set_extra_http_headers({'Authorization': f'Basic {credential}'})

            def forward(route):
                request = route.request
                if request.url == 'http://origin-fixture.invalid/':
                    route.fulfill(content_type='text/html', body='<html><title>Origin fixture</title></html>')
                elif request.url.startswith(ORIGIN + '/'):
                    reply = client.request(request.method, request.url, headers=request.all_headers(),
                                           content=request.post_data_buffer)
                    route.fulfill(status=reply.status_code, headers=dict(reply.headers), body=reply.content)
                else:
                    route.abort()

            page.route('**/*', forward)
            page.goto('http://origin-fixture.invalid/')
            with page.expect_response(lambda response: response.url.endswith(FRESH)) as rejected:
                # A cross-origin form produces a real browser Origin header without CORS preflight.
                page.evaluate("""url => {
                    const form = document.createElement('form');
                    form.method = 'POST';
                    form.action = url;
                    document.body.append(form);
                    form.submit();
                }""", ORIGIN + FRESH)
            assert rejected.value.status == 403
            assert not stopped_worker[0]
            page.wait_for_url(ORIGIN + FRESH, wait_until='load')
            page.goto(ORIGIN + '/')
            expect(page.get_by_test_id('unified-cockpit-shell')).to_be_visible()
            page.get_by_test_id('cockpit-nav-factory').click()
            page.get_by_role('button', name='1. Intent (Contract)', exact=True).click()
            page.get_by_test_id('wave-intake-profile').select_option('bluezone-sm89')
            page.get_by_test_id('factory-runs-wave-intake-prompt').fill(REQUEST['prompt'])
            with page.expect_response(lambda response: response.url.endswith(FRESH)) as accepted:
                page.get_by_test_id('factory-runs-fresh-bluezone-submit').click()
            result = accepted.value
            assert result.ok, result.text()
            assert all(result.request.post_data_json[key] == value for key, value in REQUEST.items())
            assert stopped_worker[2].wait(5) and len(stopped_worker[1]) == 1
