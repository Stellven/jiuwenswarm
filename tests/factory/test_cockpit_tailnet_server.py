"""Tests for tokenless :19220 Lab Loop Manager ingestion and isolated Cockpit tailnet server."""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jiuwenswarm.factory.cockpit_adapters import (
    CockpitAggregator,
    ContinuousRunController,
    FactoryLoopAdapter,
    LabBridgeAdapter,
    RsiBridgeAdapter,
)

DEPLOY_FACTORY = Path(__file__).resolve().parents[2] / 'deploy' / 'factory'
if str(DEPLOY_FACTORY) not in sys.path:
    sys.path.insert(0, str(DEPLOY_FACTORY))

from cockpit_tailnet_server import create_cockpit_app, default_dist_dir  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_extra_scheduler_homes(monkeypatch):
    """Prevent create_cockpit_app(extra_stores=...) from leaking env vars into sibling test modules."""
    prev = os.environ.get('FACTORY_EXTRA_SCHEDULER_HOMES')
    yield
    if prev is None:
        os.environ.pop('FACTORY_EXTRA_SCHEDULER_HOMES', None)
    else:
        os.environ['FACTORY_EXTRA_SCHEDULER_HOMES'] = prev


def test_spa_html_selects_tailnet_mode_without_modifying_the_build(tmp_path):
    html = '<html><head></head><body><div id="root"></div></body></html>'
    index = tmp_path / 'index.html'
    index.write_text(html, encoding='utf-8')
    assets = tmp_path / 'assets'
    assets.mkdir()
    (assets / 'app.js').write_text('export {};', encoding='utf-8')
    client = TestClient(create_cockpit_app(dist_dir=tmp_path, lab_url='', rsi_url=''))

    for path in ('/', '/software-factory', '/software-factory/planner', '/index.html'):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-cache'
        assert '<meta name="jiuwen-app-mode" content="tailnet-cockpit">' in response.text
    assert index.read_text(encoding='utf-8') == html
    assert client.get('/assets/app.js').text == 'export {};'
    assert client.get('/api/unknown').status_code == 404


@pytest.mark.skipif(os.getenv('COCKPIT_TEST_BUILT_SPA') != '1', reason='Requires npm build and Chromium')
def test_built_spa_lands_on_cockpit_without_gateway_and_submits_prompt(tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    dist = default_dist_dir()
    assert (dist / 'index.html').is_file(), 'Run npm run build in the frontend first'
    wave = tmp_path / 'wave-browser-fixture'
    wave.mkdir()
    (wave / 'wave-handoff.json').write_text(json.dumps({
        'campaign_id': wave.name, 'target_profile': 'bluezone-sm89', 'model': 'Granite-4.0-H-Tiny', 'deliveries': [{}],
    }))
    (wave / 'fixture-leaderboard.json').write_text(json.dumps({
        'results': [{
            'id': 'fixture-candidate', 'quant': 'Q2_K', 'fresh_decode_mean': 314.1,
            'stage1_ok': True, 'parity_vs_quant_stock': True,
        }],
    }))
    monkeypatch.delenv('COCKPIT_OPERATOR_TOKEN', raising=False)
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_MOCK', '1')
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path / 'runs'))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')
    monkeypatch.setenv('FACTORY_INTENT_ROOT', str(tmp_path / 'intents'))
    app = create_cockpit_app(
        dist_dir=dist, lab_url='', rsi_url='', rsi_ops_dir=tmp_path / 'rsi',
        extra_stores=[tmp_path], read_only=False,
    )
    origin = 'http://cockpit.test'
    with TestClient(app, base_url=origin) as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        sockets = []
        requests = []
        page.on('websocket', lambda websocket: sockets.append(websocket.url))
        page.on('request', lambda request: requests.append(request.url))

        def forward(route):
            request = route.request
            response = client.request(request.method, request.url,
                                      headers=request.headers, content=request.post_data_buffer)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route(f'{origin}/**', forward)
        with page.expect_response(lambda response: response.url.endswith('/cockpit/snapshot')) as snapshot:
            page.goto(f'{origin}/')
        expect(page.get_by_test_id('optimize-my-model-view')).to_be_visible()
        assert any(row['wave_id'] == wave.name for row in snapshot.value.json()['cdr_waves']['waves'])
        page.get_by_test_id('optimize-open-dev-cockpit').click()
        expect(page.get_by_test_id('unified-cockpit-shell')).to_be_visible()
        expect(page.get_by_test_id('cockpit-nav-benchmark')).to_contain_text('314.1 tok/s')
        page.get_by_test_id('cockpit-nav-benchmark').click()
        expect(page.get_by_test_id('live-roofline-chart-card')).to_be_visible()
        page.get_by_test_id('cockpit-nav-factory').click()
        page.get_by_role('button', name='1. Intent (Contract)', exact=True).click()
        prompt = 'Improve greedy decode throughput for this GPU pair'
        page.get_by_test_id('factory-runs-wave-intake-prompt').fill(prompt)

        page.get_by_test_id('intake-mode-single').click()
        with page.expect_response(lambda response: response.request.method == 'POST') as single:
            page.get_by_test_id('factory-runs-wave-intake-submit').click()
        assert single.value.ok
        assert single.value.url.endswith('/continuous-runs')
        assert single.value.request.post_data_json['iterations_k'] == 1
        assert single.value.request.post_data_json['deliveries_per_run'] == 32
        assert single.value.request.post_data_json['carry_over_best'] is False
        assert single.value.request.post_data_json['prompt'] == prompt

        completed_campaign = single.value.json()['campaign_id']
        page.wait_for_function(
            """async id => {
                const response = await fetch('/api/factory/cockpit/continuous-runs');
                return (await response.json()).campaigns.some(
                    campaign => campaign.campaign_id === id && campaign.status === 'completed'
                );
            }""",
            arg=completed_campaign,
        )
        page.get_by_test_id('intake-mode-continuous').click()
        with page.expect_response(lambda response: response.request.method == 'POST') as submitted:
            page.get_by_test_id('factory-runs-continuous-run-submit').click()
        assert submitted.value.ok
        assert submitted.value.url.endswith('/continuous-runs')
        assert submitted.value.request.post_data_json['prompt'] == prompt
        assert submitted.value.request.post_data_json['iterations_k'] > 1
        page.goto(f'{origin}/software-factory/cockpit?loop=benchmark')
        expect(page.get_by_test_id('live-roofline-chart-card')).to_be_visible()
        expect(page.get_by_test_id('app-connection-toast')).to_have_count(0)
        expect(page.get_by_text('Unable to connect', exact=False)).to_have_count(0)
        assert not sockets
        assert not any(url.startswith(f'{origin}/api/v1/') for url in requests)


def _start_mock_lab_gateway():
    """Simulate real Bluezone :19220 Lab Loop Manager where /v1/requests requires Bearer auth
    while /v1/health, /v1/targets, /v1/runs, and /v1/measurements are readable without a token.
    """
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _send(self, code: int, payload: dict):
            raw = json.dumps(payload).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path == '/v1/health':
                self._send(200, {'status': 'ok', 'enabled_targets': ['tpc-spark-001'], 'total_targets': 2})
            elif path == '/v1/requests':
                self._send(401, {'error': 'A valid bearer token is required'})
            elif path == '/v1/targets':
                self._send(200, {
                    'schema': 'lab-loop.targets/1',
                    'targets': [{'target_id': 'tpc-spark-001', 'profile': 'spark-gb10', 'enabled': True, 'readiness': {'ready': True}}],
                })
            elif path == '/v1/runs':
                self._send(200, {
                    'runs': [{
                        'run_id': 'labrun-001',
                        'task_id': 'toronto-headroom-mxfp4',
                        'factory_run_id': 'run-abc123',
                        'target_id': 'tpc-spark-001',
                        'proposal_id': 'prop-01',
                        'package_id': 'labpkg-001',
                        'request_id': 'labreq-bluezone-001',
                        'state': 'reported',
                        'created_at': '2026-12-09T06:00:00+00:00',
                        'report_sha256': 'a' * 64,
                        'report_valid': True,
                        'outcome': 'completed',
                    }],
                })
            elif path == '/v1/measurements':
                self._send(200, {
                    'schema': 'lab-loop.measurements/1',
                    'count': 3,
                    'measurements': [
                        {
                            'id': 'm1',
                            'unified_metric': 'decode_rate',
                            'original_metric': 'decode_tokens_per_second',
                            'value': 42.5,
                            'unit': 'tokens/s',
                            'measurement_status': 'measured',
                            'arm': 'candidate',
                            'hardware': 'tpc-spark-001/spark-gb10',
                            'target_id': 'tpc-spark-001',
                            'target_profile': 'spark-gb10',
                            'release_digest': 'b' * 64,
                            'outcome': 'completed',
                            'factory_run_id': 'run-abc123',
                            'task_id': 'toronto-headroom-mxfp4',
                            'request_id': 'labreq-bluezone-001',
                            'report_sha256': 'a' * 64,
                            'recorded_at': '2026-12-09T06:06:45+00:00',
                            'supporting_files': [{'name': 'measurement-record.json', 'sha256': 'c' * 64}],
                        },
                        {
                            'id': 'm2',
                            'unified_metric': 'ttft',
                            'original_metric': 'ttft_ms',
                            'timing_source': 'client_stream_first_token',
                            'boundary': 'client_request_to_first_token',
                            'value': 136.0,
                            'unit': 'ms',
                            'measurement_status': 'measured',
                            'arm': 'candidate',
                            'hardware': 'tpc-spark-001/spark-gb10',
                            'target_id': 'tpc-spark-001',
                            'target_profile': 'spark-gb10',
                            'release_digest': 'b' * 64,
                            'outcome': 'completed',
                            'factory_run_id': 'run-abc123',
                            'task_id': 'toronto-headroom-mxfp4',
                            'request_id': 'labreq-bluezone-001',
                            'report_sha256': 'a' * 64,
                            'recorded_at': '2026-12-09T06:06:45+00:00',
                        },
                        {
                            'id': 'm3',
                            'unified_metric': 'peak_memory',
                            'original_metric': 'peak_memory',
                            'value': 50115317760.0,
                            'unit': 'bytes',
                            'measurement_status': 'measured',
                            'arm': 'candidate',
                            'hardware': 'tpc-spark-001/spark-gb10',
                            'target_id': 'tpc-spark-001',
                            'target_profile': 'spark-gb10',
                            'release_digest': 'b' * 64,
                            'outcome': 'completed',
                            'factory_run_id': 'run-abc123',
                            'task_id': 'toronto-headroom-mxfp4',
                            'request_id': 'labreq-bluezone-001',
                            'report_sha256': 'a' * 64,
                            'recorded_at': '2026-12-09T06:06:45+00:00',
                        },
                    ],
                })
            else:
                self._send(404, {'error': 'Not found'})

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f'http://127.0.0.1:{server.server_address[1]}'


def test_managed_report_keeps_sealed_engine_and_aggregate_before_workloads():
    from jiuwenswarm.factory.cockpit_adapters import _extract_metrics_from_report, _managed_engine

    package = {
        'package_id': 'labpkg-a', 'release': {'digest': 'a' * 64},
        'contract': {'sha256': 'b' * 64, 'document': {'extensions': {
            'factory.engine-experiment': {'executable_sha256': 'c' * 64},
        }}},
    }
    common = dict(arm='candidate', metric='decode_tokens_per_second', unit='tokens/s', statistic='mean')
    report = dict(package_id='labpkg-a', release_digest='a' * 64, contract_sha256='b' * 64,
                  results=[dict(common, test_id='aggregate', value=240),
                           dict(common, test_id='short', value=370)])
    assert _managed_engine(package, report) == 'c' * 64
    for field in ('package_id', 'release_digest', 'contract_sha256'):
        assert _managed_engine(package, {**report, field: 'different'}) is None
    metrics = _extract_metrics_from_report(report)
    assert metrics['decode_tokens_per_second'] == metrics['candidate:decode_tokens_per_second'] == 240
    assert [row['value'] for row in metrics['benchmark_observations']] == [240, 370]


def test_lab_bridge_ingests_runs_and_measurements_when_requests_returns_401():
    server, base_url = _start_mock_lab_gateway()
    try:
        lab = LabBridgeAdapter(manager_url=base_url, token='')
        data = lab.collect()
        assert data['status'] == 'live'
        assert data['gateway_capabilities']['requests'] is False
        assert data['gateway_capabilities']['measurements'] is True
        assert data['gateway_capabilities']['runs'] is True
        assert data['gateway_capabilities']['targets'] is True
        assert len(data['requests']) == 1

        req = data['requests'][0]
        assert req['request_id'] == 'labreq-bluezone-001'
        assert req['target_id'] == 'tpc-spark-001'
        assert req['hardware'] == 'tpc-spark-001/spark-gb10'
        assert req['report_valid'] is True
        assert req['outcome'] == 'completed'
        assert req['metrics']['decode_tokens_per_second'] == 42.5
        assert req['metrics']['ttft_ms'] == 136.0
        assert req['metrics']['peak_memory'] == 50115317760.0

        # Aggregator must turn the synthesized Lab measurement into a real Roofline benchmark point
        agg = CockpitAggregator(
            factory_adapter=FactoryLoopAdapter(),
            lab_adapter=lab,
            rsi_adapter=RsiBridgeAdapter(cockpit_url='', operations_dir=Path('/nonexistent-rsi-dir')),
        )
        snap = agg.snapshot()
        bench = snap['live_benchmark']
        assert bench['measured_count'] == 1
        pt = bench['series'][0]
        assert pt['lab_request_id'] == 'labreq-bluezone-001'
        assert pt['dimensions']['decode']['measured'] is True
        assert pt['dimensions']['ttft']['measured'] is True
        assert pt['dimensions']['mem']['measured'] is True
        assert pt['dimensions']['mem']['raw_value'] == 46.67

        # Detail drawer fallback works without a bearer token
        detail = lab.get_request_detail('labreq-bluezone-001')
        assert detail is not None
        assert detail['request_id'] == 'labreq-bluezone-001'
        assert detail['report']['schema'] == 'factory.lab-report/1'
        assert len(detail['report']['results']) == 3
    finally:
        server.shutdown()
        server.server_close()


def test_cockpit_tailnet_server_serves_spa_and_enforces_read_only(tmp_path: Path):
    server, lab_url = _start_mock_lab_gateway()
    try:
        dist = tmp_path / 'dist'
        dist.mkdir()
        (dist / 'index.html').write_text('<!doctype html><html><body><div id="root">cockpit-spa</div></body></html>', encoding='utf-8')

        app = create_cockpit_app(
            dist_dir=dist,
            studio_socket=None,
            lab_url=lab_url,
            rsi_url='',
            rsi_ops_dir=tmp_path / 'missing-rsi',
            read_only=True,
        )
        client = TestClient(app)

        hz = client.get('/healthz')
        assert hz.status_code == 200
        assert hz.json()['read_only'] is True
        assert hz.json()['dist_available'] is True

        spa = client.get('/software-factory')
        assert spa.status_code == 200
        assert 'cockpit-spa' in spa.text

        ov = client.get('/api/factory/cockpit/snapshot')
        assert ov.status_code == 200
        payload = ov.json()
        assert payload['live_benchmark']['measured_count'] == 1
        assert payload['kpi']['lab']['status'] == 'live'

        blocked = client.post('/api/factory/cockpit/rsi/orchestration', json={'action': 'start'})
        assert blocked.status_code == 403
        assert 'read-only' in blocked.json()['detail']
    finally:
        server.shutdown()
        server.server_close()


def test_rsi_bridge_reads_journal_diagnoses_and_handoff_reasons_read_only(tmp_path: Path):
    import sqlite3

    ops = tmp_path / 'rsi-ops'
    (ops / 'orchestrator').mkdir(parents=True)
    (ops / 'controller').mkdir(parents=True)
    (ops / 'view').mkdir(parents=True)
    (ops / 'view' / 'status.json').write_text(json.dumps({'at': '2026-12-09T20:00:00Z'}), encoding='utf-8')

    handoff_db = ops / 'orchestrator' / 'report-handoff.sqlite'
    con = sqlite3.connect(handoff_db)
    con.execute('CREATE TABLE items (id TEXT, request_key TEXT, state TEXT, signature TEXT, details TEXT, changed INTEGER)')
    con.execute(
        'INSERT INTO items VALUES (?, ?, ?, ?, ?, ?)',
        (
            'report/aaa',
            'rk-1',
            'observed',
            'sig',
            json.dumps({
                'request_id': 'labreq-bluezone-001',
                'run_id': 'run-abc123',
                'task_id': 'toronto-headroom-mxfp4',
                'report_sha256': 'a' * 64,
                'receipt_id': 'm2-report/' + 'b' * 64,
                'receipt_sha256': 'c' * 64,
                'case_id': 'd' * 64,
                'improvement_status': 'proposed',
                'engine_id': 'engine-a',
                'improvement_proposal': {'change': 'Tune the decode batch size'},
                'reason': 'Verified engine evidence is ready for improvement investigation',
            }),
            1796796447734,
        ),
    )
    con.commit()
    con.close()

    journal_db = ops / 'controller' / 'journal.sqlite'
    jcon = sqlite3.connect(journal_db)
    jcon.execute('CREATE TABLE events (seq INTEGER, id TEXT, type TEXT, payload TEXT, previous_hash TEXT, event_hash TEXT)')
    jcon.execute(
        'INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)',
        (
            1,
            'ev-1',
            'lab_diagnosis_requested',
            json.dumps({
                'key': 'diag-key-01',
                'request_id': 'labreq-bluezone-001',
                'run_id': 'run-abc123',
                'report_sha256': 'a' * 64,
                'question': 'Smoke gate failure on Spark GB10',
            }),
            '0',
            '1',
        ),
    )
    jcon.execute(
        'INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)',
        (
            2,
            'ev-2',
            'orchestration_result',
            json.dumps({
                'key': 'diag-key-01',
                'at': '2026-12-09T20:01:00Z',
                'message': 'Root cause confirmed: candidate decode improved +45.8%',
            }),
            '1',
            '2',
        ),
    )
    jcon.commit()
    jcon.close()

    rsi = RsiBridgeAdapter(cockpit_url='', operations_dir=ops)
    st = rsi.get_status()
    assert len(st['report_handoffs']) == 1
    assert st['report_handoffs'][0]['state'] == 'observed'
    assert 'Verified engine evidence' in st['report_handoffs'][0]['reason']
    handoff = st['report_handoffs'][0]
    assert handoff['receipt_sha256'] == 'c' * 64
    assert handoff['receipt_id'] == 'm2-report/' + 'b' * 64
    assert handoff['case_id'] == 'd' * 64
    assert handoff['engine_id'] == 'engine-a'
    assert handoff['improvement_status'] == 'proposed'
    assert handoff['improvement_proposal']['change'] == 'Tune the decode batch size'
    assert handoff['updated_at'] == 1796796447.734
    assert len(st['diagnoses']) == 1
    assert st['diagnoses'][0]['request_id'] == 'labreq-bluezone-001'
    assert st['diagnoses'][0]['status'] == 'completed'
    assert '+45.8%' in st['diagnoses'][0]['summary']


def test_rsi_bridge_recovers_only_legacy_receipt_digests_from_sqlite_ids(tmp_path):
    import sqlite3

    (tmp_path / 'orchestrator').mkdir()
    rows = [
        ('report/' + 'a' * 64, {}, 'a' * 64),
        ('b' * 64, {}, 'b' * 64),
        ('report/' + 'c' * 64, {'receipt_sha256': 'd' * 64}, 'd' * 64),
        ('report/' + 'e' * 64, {'receiptSha256': 'f' * 64}, 'f' * 64),
        ('request/' + '1' * 64, {}, None),
        ('gap/' + '2' * 64 + '/7', {}, None),
        ('report/unverified', {}, None),
    ]
    with sqlite3.connect(tmp_path / 'orchestrator' / 'report-handoff.sqlite') as db:
        db.execute('CREATE TABLE items (id TEXT PRIMARY KEY, state TEXT, details TEXT, changed INTEGER)')
        db.executemany('INSERT INTO items VALUES (?, ?, ?, ?)', [
            (item_id, 'observed', json.dumps(details), 1796796447734) for item_id, details, _ in rows
        ])
    db.close()
    items = RsiBridgeAdapter(cockpit_url='', operations_dir=tmp_path)._read_handoff_items(tmp_path)
    assert {item['id']: item['receipt_sha256'] for item in items} == {key: digest for key, _, digest in rows}


def test_factory_adapter_scans_cdr_waves_and_detects_bluezone_sm89_profile(tmp_path: Path):
    """Scan the legacy wave and keep observations when stock GPU identity is missing."""
    runs_root = tmp_path / 'studio-runs'
    wave_dir = runs_root / 'run5-intent-bigjump-64'
    wave_dir.mkdir(parents=True)

    (wave_dir / 'intent.json').write_text(
        json.dumps({
            'target_profile': 'bluezone-sm89',
            'model': 'Granite-4.0-H-Tiny',
            'objective': 'Maximize fresh decode throughput on bluezone-sm89 (2x RTX 4080 SUPER)',
            'dimension_shape': '8x2x4',
            'parent_winner': 'run4_q4km_best',
        }),
        encoding='utf-8',
    )
    (wave_dir / 'wave-handoff.json').write_text(
        json.dumps({
            'label': 'Run 5 Big-Jump (8x2x4)',
            'target_profile': 'bluezone-sm89',
            'model': 'Granite-4.0-H-Tiny',
            'dimension_shape': '8x2x4',
            'parent_winner': 'run4_q4km_best',
            'disjoint': True,
            'tlc_passed': True,
        }),
        encoding='utf-8',
    )
    (wave_dir / 'bigjump-cert10-leaderboard.json').write_text(
        json.dumps({
            'results': [
                {
                    'id': 'stock',
                    'quant': 'Q4_K_M',
                    'fresh_decode_mean': 298.6,
                    'fresh_ttft_mean_ms': 44.6,
                    'vram_peak_mib': 7420,
                    'stage1_ok': True,
                    'parity_vs_quant_stock': True,
                    'speedup_fresh_vs_q4': 1.0,
                    'ci95_fresh_vs_q4': [0.99, 1.01],
                },
                {
                    'id': 'bigjump_q2k_winner',
                    'quant': 'Q2_K',
                    'fresh_decode_mean': 492.8,
                    'fresh_ttft_mean_ms': 46.2,
                    'vram_peak_mib': 6120,
                    'stage1_markers_ok': True,
                    'parity_vs_quant_stock': True,
                    'speedup_fresh_vs_q4': 1.6504,
                    'ci95_fresh_vs_q4': [1.621, 1.680],
                    'markers_found': {'sm89_mma: active': True},
                },
            ],
        }),
        encoding='utf-8',
    )
    (wave_dir / 'pruned-candidates.json').write_text(
        json.dumps([
            {'candidate_id': 'bad_int2_combo', 'reason': 'Failed parity gate (perplexity spike)'},
        ]),
        encoding='utf-8',
    )

    factory = FactoryLoopAdapter(extra_store_dirs=[runs_root])
    agg = CockpitAggregator(
        factory_adapter=factory,
        lab_adapter=LabBridgeAdapter(manager_url='', token=''),
        rsi_adapter=RsiBridgeAdapter(cockpit_url='', operations_dir=tmp_path / 'missing-rsi'),
    )
    snap = agg.snapshot()
    cdr = snap.get('cdr_waves')
    assert cdr is not None
    assert len(cdr['waves']) == 1
    assert cdr['active_profile']['target_profile'] == 'bluezone-sm89'
    assert cdr['active_profile']['model'] == 'Granite-4.0-H-Tiny'

    wave = cdr['waves'][0]
    assert wave['wave_id'] == 'run5-intent-bigjump-64'
    assert wave['target_profile'] == 'bluezone-sm89'
    assert wave['model'] == 'Granite-4.0-H-Tiny'
    assert wave['best_candidate_id'] == 'bigjump_q2k_winner'
    assert wave['best_decode_tok_s'] == 492.8
    assert wave['best_speedup_x'] is None
    assert wave['best_vram_mib'] == 6120.0
    assert wave['pruned_count'] >= 1
    winner = next(c for c in wave['candidates'] if c['id'] == 'bigjump_q2k_winner')
    assert winner['is_pareto']
    assert winner['stock_comparison'] is winner['ci95'] is None
    assert len(cdr['carryover_progression']) == 1
    assert cdr['carryover_progression'][0]['best_speedup_x'] is None


def test_continuous_run_controller_sequential_carryover_and_graceful_stop_after_current():
    """Issue #258: K=8 sequential iterations carry parent_winner='latest' on 2..8, and Stop After Current cleanly halts i+1 without corrupting i."""
    seen_specs: list[dict] = []

    def fast_runner(_camp: dict, idx: int, spec: dict) -> dict:
        seen_specs.append(dict(spec))
        return {
            'status': 'completed',
            'intent_id': f'intent-iter-{idx}',
            'best_candidate_id': f'winner_iter_{idx}',
            'best_decode_tok_s': 300.0 + idx * 25.0,
        }

    ctrl = ContinuousRunController(iteration_runner=fast_runner)
    started = ctrl.start_campaign({
        'prompt': 'Optimize Granite-4.0-H-Tiny on bluezone-sm89',
        'target_profile': 'bluezone-sm89',
        'iterations_k': 8,
        'deliveries_per_run': 32,
        'carry_over_best': True,
    })
    done = ctrl.wait_for_campaign(started['campaign_id'], timeout=5.0)
    assert done is not None
    assert done['status'] == 'completed'
    assert done['completed_iterations'] == 8
    assert len(seen_specs) == 8
    # Iteration 1 anchored to baseline; iterations 2..8 carry over latest best
    assert seen_specs[0]['parent_winner'] is None
    assert seen_specs[0]['resolved_parent_winner'] is None
    for i in range(1, 8):
        assert seen_specs[i]['parent_winner'] == 'latest'
        assert seen_specs[i]['resolved_parent_winner'] == f'winner_iter_{i}'

    # Graceful Stop After Current Run: halt during iteration 2, ensure iteration 2 finishes cleanly and 3..8 are skipped
    iter2_entered = threading.Event()
    allow_iter2_finish = threading.Event()
    executed_iters: list[int] = []

    def gated_runner(_camp: dict, idx: int, _spec: dict) -> dict:
        if idx == 2:
            iter2_entered.set()
            assert allow_iter2_finish.wait(timeout=3.0)
        executed_iters.append(idx)
        return {'status': 'completed', 'best_candidate_id': f'clean_iter_{idx}'}

    ctrl2 = ContinuousRunController(iteration_runner=gated_runner)
    c2 = ctrl2.start_campaign({
        'prompt': 'Stop test',
        'target_profile': 'bluezone-sm89',
        'iterations_k': 6,
        'deliveries_per_run': 32,
        'carry_over_best': True,
    })
    assert iter2_entered.wait(timeout=3.0)
    stopping = ctrl2.stop_after_current(c2['campaign_id'])
    assert stopping['stop_after_current'] is True
    assert stopping['status'] == 'stopping_after_current'
    allow_iter2_finish.set()
    halted = ctrl2.wait_for_campaign(c2['campaign_id'], timeout=5.0)
    assert halted is not None
    assert halted['status'] == 'stopped_gracefully'
    assert halted['completed_iterations'] == 2
    assert executed_iters == [1, 2]
    assert halted['iterations'][1]['status'] == 'completed'
    assert halted['iterations'][1]['best_candidate_id'] == 'clean_iter_2'
    assert all(it['status'] == 'skipped' for it in halted['iterations'][2:])


def test_wave_hillclimb_cc_actions_and_safe_artifact_serving(tmp_path: Path, monkeypatch):
    """Issue #258: extracts create/upgrade/replace CC actions + serves wave IR and campaign HTML report safely."""
    runs_root = tmp_path / 'studio-runs'
    camp_dir = runs_root / 'run5-hillclimb'
    w1 = camp_dir / 'run5-1-baseline-climb'
    w2 = camp_dir / 'run5-2-bigjump-blocks'
    w1.mkdir(parents=True)
    w2.mkdir(parents=True)

    (camp_dir / 'Run_5_1_to_5_4_Engineering_Report.html').write_text('<html><body>Report</body></html>', encoding='utf-8')
    (w1 / 'wave-handoff.json').write_text(json.dumps({'campaign_id': 'run5-1-baseline-climb', 'target_profile': 'bluezone-sm89', 'deliveries': [{}] * 32}), encoding='utf-8')
    (w1 / 'scheduler_dag_ir.json').write_text(json.dumps({
        'nodes': [{'node_id': 'n3', 'role': 'Build', 'bound_cc': 'backend.moe_v1', 'cc_version': '1.0.0'}],
    }), encoding='utf-8')
    (w2 / 'wave-handoff.json').write_text(json.dumps({'campaign_id': 'run5-2-bigjump-blocks', 'target_profile': 'bluezone-sm89', 'deliveries': [{}] * 32}), encoding='utf-8')
    (w2 / 'scheduler_dag_ir.json').write_text(json.dumps({
        'nodes': [{'node_id': 'n3', 'role': 'Build', 'bound_cc': 'backend.moe_v2', 'cc_version': '2.0.0'}],
    }), encoding='utf-8')

    dist = tmp_path / 'dist'
    dist.mkdir()
    (dist / 'index.html').write_text('<html><body>spa</body></html>', encoding='utf-8')

    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'fixture-token')
    app = create_cockpit_app(
        dist_dir=dist,
        studio_socket=None,
        lab_url='',
        rsi_url='',
        rsi_ops_dir=tmp_path / 'missing-rsi',
        extra_stores=[runs_root],
        read_only=False,
    )
    client = TestClient(app)
    assert client.get('/api/factory/cockpit/snapshot').status_code == 401
    client.auth = ('operator', 'fixture-token')
    snap = client.get('/api/factory/cockpit/snapshot').json()
    waves = {w['wave_id']: w for w in snap['cdr_waves']['waves']}
    assert waves['run5-1-baseline-climb']['cc_actions'][0]['action'] == 'create'
    assert waves['run5-2-bigjump-blocks']['cc_actions'][0]['action'] == 'replace'
    assert any(a['name'] == 'scheduler_dag_ir.json' for a in waves['run5-2-bigjump-blocks']['ir_artifacts'])
    assert any(r['name'] == 'Run_5_1_to_5_4_Engineering_Report.html' for r in waves['run5-2-bigjump-blocks']['report_artifacts'])

    # Safe artifact serving (wave IR JSON + parent campaign HTML report)
    ir_resp = client.get('/api/factory/cockpit/waves/run5-2-bigjump-blocks/artifact/scheduler_dag_ir.json')
    assert ir_resp.status_code == 200
    assert 'backend.moe_v2' in ir_resp.text

    rep_resp = client.get('/api/factory/cockpit/waves/run5-2-bigjump-blocks/artifact/Run_5_1_to_5_4_Engineering_Report.html')
    assert rep_resp.status_code == 200
    assert '<html>' in rep_resp.text
    assert rep_resp.headers['content-security-policy'].startswith('sandbox')
    (w2 / 'linked.json').symlink_to(w2 / 'scheduler_dag_ir.json')
    assert client.get('/api/factory/cockpit/waves/run5-2-bigjump-blocks/artifact/linked.json').status_code == 404

    # Path traversal must be rejected
    bad_resp = client.get('/api/factory/cockpit/waves/run5-2-bigjump-blocks/artifact/..%2Fsecret.json')
    assert bad_resp.status_code in {400, 404}





def test_writable_cockpit_dispatches_worker_and_indexes_certified_wave(tmp_path, monkeypatch):
    import sys
    import time

    wave_root = tmp_path / 'waves'
    script = tmp_path / 'fixture_executor.py'
    script.write_text("""
import json
import sys
from pathlib import Path

request, output = map(Path, sys.argv[1:])
spec = json.loads(request.read_text())
wave = spec['wave_id']
candidate = wave + '-test-candidate'
pair = [{'gpu': gpu, 'parity': True, 'decode_tok_s': 300} for gpu in ('fixture-0', 'fixture-1')]
row = {'id': candidate, 'decode_tok_s': 300, 'parity': True, 'stage1_ok': True,
       'gpu_results': {'tier1': pair, 'tier2': pair}}
(output.parent / f'{wave}-leaderboard.json').write_text(json.dumps({'campaign_id': wave, 'results': [row]}))
(output.parent / 'wave-handoff.json').write_text(json.dumps({
    'schema': 'factory.wave-handoff/1', 'campaign_id': wave, 'target_profile': spec['target_profile'],
    'deliveries': [{'combo_id': candidate}]}))
output.write_text(json.dumps({'status': 'completed', 'wave_id': wave, 'intent_id': 'intent-fixture',
                              'winner': {'id': candidate, 'decode_tok_s': 300}}))
""", encoding='utf-8')
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'fixture-token')
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', f'{sys.executable} {script}')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'gpt-6.2-sol')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'http://127.0.0.1:5175/v1')
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(wave_root))
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK', raising=False)
    prefix = '/api/factory/cockpit'
    with TestClient(create_cockpit_app(read_only=False, lab_url='', rsi_url='')) as client:
        assert client.post(f'{prefix}/continuous-runs', json={'prompt': 'Optimize Granite'}).status_code == 401
        client.auth = ('operator', 'fixture-token')
        response = client.post(f'{prefix}/continuous-runs', json={'prompt': 'Optimize Granite', 'iterations_k': 2})
        assert response.status_code == 200, response.text
        assert response.json()['execution_mode'] == 'live'
        campaign_id = response.json()['campaign_id']
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            campaigns = client.get(f'{prefix}/continuous-runs').json()['campaigns']
            campaign = next(row for row in campaigns if row['campaign_id'] == campaign_id)
            if campaign['status'] != 'running':
                break
            time.sleep(0.02)

        assert campaign['status'] == 'completed', campaign
        assert campaign['current_iteration'] == 2
        assert campaign['best_tok_s'] == 300
        assert campaign['error'] is None
        wave = campaign['wave_id']
        envelope = json.loads((wave_root / wave / 'wave-request.json').read_text())
        assert envelope['parent']['id'] == campaign['iterations'][0]['best_candidate_id']
        assert client.get(f'{prefix}/waves/{wave}/artifact/{wave}-leaderboard.json').status_code == 200
        snapshot = client.get(f'{prefix}/snapshot').json()
        assert wave in json.dumps(snapshot['continuous_runs'])
        assert any(row['wave_id'] == wave for row in snapshot['cdr_waves']['waves'])


def test_bluezone_target_override_and_cli_ground(tmp_path, monkeypatch):
    import shutil
    import subprocess
    import sys

    from jiuwenswarm.factory.gui_wave_executor import BLUEZONE, resolve_target_spec
    from jiuwenswarm.factory.intent_compiler import compiler_cli, ontology_root

    monkeypatch.delenv('FACTORY_TARGET_SPEC_ROOT', raising=False)
    ontology = ontology_root()
    default = resolve_target_spec(BLUEZONE, ontology)
    override = tmp_path / default.name
    shutil.copyfile(default, override)
    monkeypatch.setenv('FACTORY_TARGET_SPEC_ROOT', str(tmp_path))
    assert resolve_target_spec(BLUEZONE, ontology) == override
    proc = subprocess.run(
        [sys.executable, '-B', str(compiler_cli(ontology)), 'ground', '--ontology', str(ontology),
         '--target', BLUEZONE, '--text', 'Improve Granite greedy decode throughput on Bluezone.',
         '--out-dir', str(tmp_path / 'ground')],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / 'ground/ground.yaml').is_file()


@pytest.mark.parametrize('case, code, setting', [
    ('missing', 'planner_java_unavailable', 'FACTORY_JAVA'),
    ('old', 'planner_java_unavailable', 'FACTORY_JAVA'),
    ('no_jar', 'planner_tlc_unavailable', 'FACTORY_TLA2TOOLS'),
    ('failed', 'planner_tlc_unavailable', 'FACTORY_TLA2TOOLS'),
    ('silent', 'planner_tlc_unavailable', 'FACTORY_TLA2TOOLS'),
    ('stall', 'planner_tlc_unavailable', 'FACTORY_TLA2TOOLS'),
])
def test_builtin_launch_checks_planner_before_admission(tmp_path, monkeypatch, wave_java, case, code, setting):
    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor

    root = tmp_path / 'runs'
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(root))
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'fixture-token')
    monkeypatch.setenv('TEST_JAVA_MODE', case)
    if case == 'stall':
        monkeypatch.setattr('jiuwenswarm.factory.tla_check._PROBE_TIMEOUT_S', 0.5)
    elif case == 'missing':
        wave_java.unlink()
    elif case == 'no_jar':
        monkeypatch.setenv('FACTORY_TLA2TOOLS', str(tmp_path / 'missing.jar'))
    dispatched = []
    monkeypatch.setattr(WaveExecutor, 'run', lambda *args: dispatched.append(True))

    url = '/api/factory/cockpit/continuous-runs'
    with TestClient(create_cockpit_app(read_only=False, lab_url='', rsi_url='')) as client:
        client.auth = ('operator', 'fixture-token')
        response = client.post(url, json={'prompt': 'Optimize Granite'})
        assert response.status_code == 400, response.text
        detail = response.json()['detail']
        assert detail['code'] == code and setting in detail['message']
        assert 'private JVM' not in response.text and str(tmp_path) not in response.text
        assert not client.get(url).json()['campaigns']
    assert not dispatched and not root.exists()


def test_builtin_worker_rechecks_runtime_after_admission(tmp_path, monkeypatch, wave_java):
    from jiuwenswarm.factory.gui_wave_executor import BLUEZONE, WaveExecutor

    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'fixture-token')
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:5175/v1')
    monkeypatch.delenv('FACTORY_JAVA')
    monkeypatch.setenv('PATH', str(wave_java.parent))
    executor = WaveExecutor(tmp_path)
    command = executor.command_for(BLUEZONE)
    monkeypatch.setenv('TEST_JAVA_MODE', 'failed')
    with pytest.raises(RuntimeError, match='FACTORY_TLA2TOOLS'):
        executor.run({'campaign_id': 'crun-0123456789ab'}, 1, {'target_profile': BLUEZONE}, command)
    wave = tmp_path / 'gui-wave-crun-0123456789ab-iter1'
    assert not list(wave.glob('intent-*')) and not list(wave.glob('plan-*'))
    assert 'private JVM' not in (wave / 'wave-result.json').read_text()


def test_planner_preflight_handles_unwritable_scratch(monkeypatch):
    from jiuwenswarm.factory import tla_check

    def unavailable(**kwargs):
        raise PermissionError('/private/scratch')

    monkeypatch.setattr(tla_check.tempfile, 'TemporaryDirectory', unavailable)
    with pytest.raises(tla_check.PlannerRuntimeError) as caught:
        tla_check.preflight({})
    assert caught.value.code == 'planner_tlc_unavailable'
    assert '/private/' not in str(caught.value)


def test_mock_executor_does_not_require_planner_tools(tmp_path, monkeypatch):
    from jiuwenswarm.factory.gui_wave_executor import BLUEZONE, WaveExecutor

    monkeypatch.setenv('FACTORY_JAVA', str(tmp_path / 'no-java'))
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_MOCK', '1')
    assert WaveExecutor(tmp_path).command_for(BLUEZONE) is None


def test_builtin_worker_reports_missing_model_endpoint(tmp_path, monkeypatch, wave_java):
    import pytest

    from jiuwenswarm.factory.gui_wave_executor import BLUEZONE, WaveExecutor

    monkeypatch.delenv('FACTORY_AGENT_OPENAI_BASE_URL', raising=False)
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK', raising=False)
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', 'builtin')
    executor = WaveExecutor(tmp_path)
    command = executor.command_for(BLUEZONE)
    with pytest.raises(RuntimeError, match='FACTORY_AGENT_OPENAI_BASE_URL'):
        executor.run({'campaign_id': 'crun-0123456789ab'}, 1, {'target_profile': BLUEZONE}, command)


def test_managed_wave_does_not_carry_quality_winner_from_performance(tmp_path):
    import pytest

    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor, _winner

    wave = 'gui-wave-crun-0123456789ab-iter1'
    ordinary = f'{wave}-1'
    semantic = f'{wave}-2'
    explicit = f'{wave}-3'
    handoff = {'deliveries': [
        {'combo_id': ordinary},
        {'combo_id': semantic, 'cdr_traits': ['D:D8.history']},
        {'combo_id': explicit, 'gate_policy': 'quality_non_inferiority'},
    ]}

    def measured(candidate, speed):
        samples = [{'gpu': gpu, 'decode_tok_s': speed, 'parity': True} for gpu in ('gpu0', 'gpu1')]
        return {'id': candidate, 'decode_tok_s': speed, 'parity': True, 'stage1_ok': True,
                'gpu_results': {'tier1': samples, 'tier2': samples}, 'quality_receipt': {'verdict': 'pass'}}

    board = {'results': [measured(ordinary, 80), measured(semantic, 110), measured(explicit, 100)]}
    assert _winner(handoff, board)['id'] == ordinary
    directory = tmp_path / wave
    directory.mkdir()
    (directory / 'wave-handoff.json').write_text(json.dumps(handoff))
    outcome = directory / 'wave-result.json'
    executor = WaveExecutor(tmp_path)
    for candidate in (semantic, explicit):
        outcome.write_text(json.dumps({'status': 'completed', 'wave_id': wave, 'winner': {'id': candidate}}))
        with pytest.raises(ValueError, match='separate Lab quality certification'):
            executor._parent({'iterations': []}, {'resolved_parent_winner': candidate, 'iteration': 2})
    outcome.write_text(json.dumps({'status': 'completed', 'wave_id': wave, 'winner': {'id': ordinary}}))
    assert executor._parent({'iterations': []}, {'resolved_parent_winner': ordinary, 'iteration': 2})['id'] == ordinary


def test_gpu_locks_fail_closed_and_release_the_pair(tmp_path, monkeypatch):
    import pytest

    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    first = 'GPU-00000000-0000-0000-0000-000000000001'
    second = 'GPU-00000000-0000-0000-0000-000000000002'
    monkeypatch.delenv('FACTORY_GPU_LOCK_DIR', raising=False)
    with pytest.raises(RuntimeError, match='FACTORY_GPU_LOCK_DIR'), gpu_locks([first, second]):
        pytest.fail('Missing lock directory granted a GPU lease')

    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    (tmp_path / f'{first}.lock').touch()
    with pytest.raises(RuntimeError, match='provisioned lock'), gpu_locks([first, second]):
        pytest.fail('Missing lock file granted a GPU lease')

    (tmp_path / f'{second}.lock').touch()
    with gpu_locks([second]):
        with pytest.raises(RuntimeError, match='already reserved'), gpu_locks([first, second]):
            pytest.fail('Busy GPU granted a second lease')
        with gpu_locks([first]):
            pass
    with gpu_locks([first, second]):
        pass


def test_cockpit_wave_memory_receipt_formats(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    for number in range(39, 50):
        wave = tmp_path / f'run5-{number}'
        wave.mkdir()
        key = ('peak_vram_mb', 'vram_mib', 'memory_mib')[number % 3]
        row = {'id': 'winner', 'gpu': 0, 'quant': 'Q2_K', 'fresh_decode_mean': 450 + number,
               'ttft_ms': 95, 'parity': True}
        (wave / 'leaderboard.json').write_text(json.dumps({'results': [dict(row, vram_peak_mib=None)]}))
        (wave / 'results.json').write_text(json.dumps({'results': [
            {'id': 'winner', 'gpu': 0, key: 3100 + number},
            {'id': 'winner', 'gpu': 1, key: 9900},
        ]}))
    scanned = FactoryLoopAdapter(extra_store_dirs=[tmp_path]).collect()['cdr_waves']
    assert {row['wave_id']: row['best_vram_mib'] for row in scanned['carryover_progression']} == {
        f'run5-{number}': 3100 + number for number in range(39, 50)
    }


def test_cockpit_climb_reads_named_results_and_worst_card(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    wave = tmp_path / 'paired-baseline'
    wave.mkdir()
    (wave / 'results.json').write_text(json.dumps({'target_profile': 'bluezone-sm89', 'results': [
        {'id': 'stock', 'role': 'stock', 'quant': 'Q4_K_M', 'decode_tok_s': 300, 'memory_mib': 4800},
    ]}))
    (wave / 'seed-runtime-results.json').write_text(json.dumps([
        {'id': 'seed', 'quant': 'Q4_K_M', 'decode_tok_s': 552, 'parity': True, 'stage1_ok': True,
         'gpu_results': {'tier2': [
             {'peak_vram_mb': 5100, 'ttft_p95_ms': 110, 'timing_source': 'client_stream_first_token'},
             {'vram_mib': 5200, 'ttft_p95_ms': 147, 'timing_source': 'client_stream_first_token'},
         ]}},
    ]))
    measured = FactoryLoopAdapter(extra_store_dirs=[tmp_path]).collect()['cdr_waves']['waves'][0]
    assert measured['best_vram_mib'] == 5200
    assert measured['best_candidate_id'] == 'seed'
    assert measured['candidates'][0]['ttft_ms'] == 147


def test_cockpit_reads_latest_kernel_profile_and_external_campaign(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    campaign_root = tmp_path / 'climb'
    sprint = tmp_path / 'sprint'
    sprint.mkdir()
    campaign_id = 'crun-012345abcdef'
    wave_id = f'gui-wave-{campaign_id}-iter2'
    wave = campaign_root / wave_id
    wave.mkdir(parents=True)
    profile = {'schema': 'factory.kernel-profile/1', 'profiler_tier': 'tier3a_nsys',
               'achieved_gbps': 412, 'bottleneck_class': 'memory_bw',
               'provenance': {'target_profile': 'bluezone-sm89'}, 'launches_per_tok': None,
               'launch_overhead_ms': None, 'dram_bytes_per_tok': None, 'arithmetic_intensity': None,
               'cuda_graph_active': None, 'recommended_cc_targets': [],
               'top_kernels': [{'name': 'mul_mat', 'op_type': 'MUL_MAT', 'calls_per_tok': 1,
                                'total_us': 100, 'pct_of_decode': 60, 'est_dram_bytes': None}]}
    old = sprint / 'live-tier3a-kernel-profile.json'
    old.write_text(json.dumps(dict(profile, achieved_gbps=300)))
    os.utime(old, (1, 1))
    (wave / 'input-kernel-profile.json').write_text(json.dumps(profile))
    campaigns = campaign_root / '.campaigns'
    campaigns.mkdir()
    receipt = campaigns / f'{campaign_id}.json'
    status = {'schema': 'factory.continuous-run/1', 'campaign_id': campaign_id,
              'status': 'running', 'current_iteration': 2, 'iterations_k': 5, 'wave_id': wave_id,
              'updated_at': 10}
    receipt.write_text(json.dumps(status))
    intent = wave / 'intent-stage'
    intent.mkdir()
    (intent / 'status.json').write_text(json.dumps({'state': 'running', 'phase': 'model'}))
    with TestClient(create_cockpit_app(dist_dir=tmp_path, extra_stores=[tmp_path], lab_url='', rsi_url='',
                                      rsi_ops_dir=tmp_path / 'rsi')) as client:
        snap = client.get('/api/factory/cockpit/snapshot').json()
        assert snap['kernel_profile']['achieved_gbps'] == 412
        assert snap['kernel_profile']['source'] == f'{wave_id}/input-kernel-profile.json'
        campaign = snap['continuous_runs']['campaigns'][0]
        assert snap['continuous_runs']['active_campaign_id'] == campaign_id
        assert (campaign['current_iteration'], campaign['iterations_k'], campaign['phase']) == (2, 5, 'Intent · Model')
        assert client.get('/api/factory/cockpit/continuous-runs').json()['active_campaign_id'] == campaign_id
        receipt.write_text(json.dumps(dict(status, status='completed')))
        assert client.get('/api/factory/cockpit/snapshot').json()['continuous_runs']['active_campaign_id'] is None


def test_issue_453_and_471_active_graph_model_order_and_remote_lab_endpoints(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from jiuwenswarm.factory.model_catalog import build_model_catalog

    # 1) #453: real planner_handoff graph.json + task_input.yaml surfaced in snapshot.loops.factory
    store = tmp_path / 'campaign-1' / 'factory'
    handoff = store / 'planner_handoff' / 'gui-wave-crun-04db60dd2349-iter1-batch2-plan-20261216T102416Z-ea5af8'
    handoff.mkdir(parents=True)
    (store / 'factory.sqlite').touch()
    (handoff / 'graph.json').write_text(json.dumps({
        'schema': 'factory.taskgraph/1',
        'task_id': 'gui-wave-crun-04db60dd2349-iter1-batch2',
        'planner_run_id': 'plan-20261216T102416Z-ea5af8',
        'verification': {'passed': True},
        'nodes': [
            {'node_id': 'inspect_engine', 'kind': 'inspect', 'title': 'Inspect checkout', 'state': 'done', 'depends_on': []},
            {'node_id': 'deliver_1', 'kind': 'deliver', 'title': 'Deliver release', 'state': 'proposed', 'depends_on': ['inspect_engine']},
        ],
    }))
    (handoff / 'task_input.yaml').write_text('schema: intent.contract/2\ncontract: {id: gui-wave-crun-04db60dd2349-iter1-batch2}\n')

    # 2) #471: local HTTP stub Lab server testing healthy, bad token (401), and unreachable URLs
    class _LabStub(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            auth = self.headers.get('Authorization', '')
            if auth != 'Bearer secret-lab-tok-999':
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"detail":"unauthorized"}')
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({
                'targets': [{'target_id': 'bluezone-01', 'hardware': '2x RTX 4080 SUPER (sm_89)', 'profile': 'bluezone-sm89'}]
            }).encode())

        def log_message(self, format, *args):  # noqa: A002
            return

    httpd = HTTPServer(('127.0.0.1', 0), _LabStub)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    # Create a fake 350m GGUF next to Granite-4.0-H-Tiny to prove 350m never beats primary Tiny model
    models_dir = tmp_path / 'models'
    models_dir.mkdir()
    monkeypatch.setenv('FACTORY_MODELS_DIR', str(models_dir))
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path / 'waves'))
    monkeypatch.setenv('FACTORY_INTENT_ROOT', str(tmp_path / 'intent'))
    monkeypatch.setenv('FACTORY_PLANNER_ROOT', str(tmp_path / 'planner'))
    monkeypatch.setenv('FACTORY_SCHEDULER_ROOT', str(tmp_path / 'scheduler'))
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)

    try:
        catalog = build_model_catalog(registry_path=tmp_path / 'registry.json', search_dirs=[models_dir])
        ids = [m['model_id'] for m in catalog['models']]
        if 'model/granite-4.0-h-tiny' in ids and 'model/granite-4.0-h-350m' in ids:
            assert ids.index('model/granite-4.0-h-tiny') < ids.index('model/granite-4.0-h-350m')

        with TestClient(create_cockpit_app(dist_dir=tmp_path, extra_stores=[tmp_path], lab_url='', rsi_url='', read_only=False)) as client:
            snap = client.get('/api/factory/cockpit/snapshot').json()
            ag = snap['loops']['factory']['active_graph']
            ac = snap['loops']['factory']['active_contract']
            assert ag is not None and ag['node_count'] == 2 and ag['tlc_verified'] is True
            assert [n['node_id'] for n in ag['nodes']] == ['inspect_engine', 'deliver_1']
            assert ac is not None and ac['filename'] == 'task_input.yaml'
            assert 'gui-wave-crun-04db60dd2349-iter1-batch2' in ac['content']

            # Invalid URL -> 200 structured error
            bad_url = client.post('/api/factory/cockpit/remote-lab/test', json={'lab_url': 'ftp://bad'}).json()
            assert bad_url['ok'] is False and bad_url['status'] == 'invalid_url'

            # Bad token -> 200 auth_failed without leaking token
            bad_tok = client.post('/api/factory/cockpit/remote-lab/test', json={'lab_url': f'http://127.0.0.1:{port}', 'token': 'wrong-tok-xyz'}).json()
            assert bad_tok['ok'] is False and bad_tok['status'] == 'auth_failed'
            assert 'wrong-tok-xyz' not in json.dumps(bad_tok)

            # Healthy connection -> 200 connected with hardware summary
            good = client.post('/api/factory/cockpit/remote-lab/test', json={'lab_url': f'http://127.0.0.1:{port}', 'token': 'secret-lab-tok-999'}).json()
            assert good['ok'] is True and good['status'] == 'connected'
            assert '2x RTX 4080 SUPER' in good['summary']
            assert 'secret-lab-tok-999' not in json.dumps(good)

            # Save config -> updates config without echoing token
            saved = client.post('/api/factory/cockpit/remote-lab/config', json={'lab_url': f'http://127.0.0.1:{port}', 'token': 'secret-lab-tok-999'})
            assert saved.status_code == 200
            cfg = saved.json()['config']
            assert cfg['lab_url'] == f'http://127.0.0.1:{port}' and cfg['has_token'] is True
            assert 'secret-lab-tok-999' not in saved.text
    finally:
        httpd.shutdown()
        httpd.server_close()
