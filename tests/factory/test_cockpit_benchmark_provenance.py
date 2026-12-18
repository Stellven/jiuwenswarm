"""Offline Cockpit fixtures exercising the #300 benchmark receipt and chart paths."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import test_cockpit_ux_e2e as ux
from deploy.factory.cockpit_tailnet_server import create_cockpit_app
from jiuwenswarm.factory.cockpit_adapters import LabBridgeAdapter, _extract_metrics_from_report
from jiuwenswarm.factory.cockpit_schema import build_live_benchmark_series
from test_cockpit_ux_e2e import browser  # noqa: F401

ORIGIN = 'http://127.0.0.1:5175'
SNAPSHOT = '/api/factory/cockpit/snapshot'
CANDIDATE = 'candidate-01__Q2_K_f16kv__cuda_graph'
CLIENT = {'unit': 'ms', 'timing_source': 'client_stream_first_token', 'boundary': 'client_request_to_first_token'}
REPORT = 'a' * 64


def _board_row(arm, quant, decode, ttft, gpu=0, **extra):
    return {
        'id': f'{arm}__{quant}_f16kv__cuda_graph', 'gpu': gpu, 'quant': quant, 'runtime': 'cuda_graph',
        'fresh_decode_mean': decode, 'fresh_ttft_mean_ms': ttft, 'vram_peak_mib': None,
        'speedup_vs_same_gpu_stock': 1, 'speedup_vs_q4_stock': None, 'stage1_ok': True,
        'parity_vs_quant_stock': True, 'choices': {'C_compute': arm}, **extra,
    }


def _streamed(arm, decode, timing, gpu=0, workload='code_gen'):
    return {
        'arm': arm, 'runtime': 'cuda_graph', 'gpu': gpu, 'tok_s': decode,
        'workloads': {workload: {'ttft_ms': timing}},
        'samples': {workload: [{'ttft_ms': timing, 'tokens': [1, 2], 'itl_ms': [2.0]}]},
    }


@pytest.fixture
def receipt_client(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith(('FACTORY_', 'RSI_')):
            monkeypatch.delenv(key)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')
    waves = tmp_path / 'receipt-fixtures'
    waves.mkdir()

    def write(number, leaderboard, samples, *, handoff=None, raw=None):
        wave_id = f'run5-{number}-evolver'
        root = waves / wave_id
        root.mkdir()
        documents = {
            f'{wave_id}-leaderboard.json': {'results': leaderboard},
            'wave-handoff.json': {'campaign_id': wave_id, **(handoff if handoff is not None else {
                'target_profile': 'bluezone-sm89', 'model': 'Granite-4.0-H-Tiny',
            })},
            'results.json': {'evaluation': {'tier1': samples}, 'completed_at': '2026-12-12T07:18:59Z', **(raw or {})},
        }
        for name, doc in documents.items():
            path = root / name
            path.write_text(json.dumps(doc))
            os.utime(path, (number, number))
        os.utime(root, (number, number))

    write(30, [_board_row('other-device', 'Q2_K', 820, 52)], [],
          handoff={'target_profile': 'spark-gb10', 'model': 'MiMo'})
    write(31, [_board_row('other-model', 'Q2_K', 910, 52)], [],
          handoff={'target_profile': 'bluezone-sm89', 'model': 'Different Granite Model'})
    write(32, [_board_row('unknown-scope', 'Q2_K', 950, 52)], [], handoff={})
    write(33, [_board_row('simulated-receipt', 'Q2_K', 710, 52, vram_peak_mib=3300)],
          [_streamed('simulated-receipt', 710, 52)], raw={'measurement_status': 'simulated'})
    sample = _streamed('simulated-sample', 720, 52)
    sample['samples']['code_gen'][0]['measurement_status'] = 'simulated'
    write(34, [
        _board_row('simulated-row', 'Q2_K', 700, 50, vram_peak_mib=3300, speedup_vs_q4_stock=1.2),
        _board_row('nonstream-row', 'Q2_K', 370, 49),
        _board_row('simulated-sample', 'Q2_K', 720, 52),
        _board_row('wrong-timing-unit', 'Q2_K', 360, 52),
        _board_row('conflicting-stream', 'Q2_K', 368, 52, client_ttft_ms=52, ttft_provenance=CLIENT),
        _board_row('conflicting-source', 'Q2_K', 367, 52, client_ttft_ms=52, ttft_provenance=CLIENT),
        _board_row('unmatched-server-row', 'Q2_K', 366, 52, client_ttft_ms=52, ttft_provenance=CLIENT),
        _board_row('wrong-decode-unit', 'Q2_K', 730, 52, decode_unit='tok/min'),
        _board_row('modeled', 'Q2_K', 740, 52, benchmark_provenance={'kind': 'modeled'}),
    ], [
        dict(_streamed('simulated-row', 700, 50), measurement_status='simulated', vram_peak_mib=3300),
        dict(_streamed('nonstream-row', 370, 49), stream=False, timing_source='server_timings.prompt_ms'),
        sample, dict(_streamed('wrong-timing-unit', 360, 52), unit='s'),
        dict(_streamed('conflicting-stream', 368, 52), stream=False, peak_vram_mib=3312),
        dict(_streamed('conflicting-source', 367, 52), timing_source='server_timings.prompt_ms',
             boundary='server_prompt_eval_ms', peak_vram_mib=3312),
        dict(_streamed('unmatched-server-row', 205, 52), stream=False),
    ])
    write(45, [
        _board_row('stock', 'Q2_K', 307.98, 98.45, vram_peak_mib=3100),
        _board_row('stock', 'Q2_K', 301.12, 110, gpu=1),
        _board_row('candidate-01', 'Q2_K', 492.42, 95.87, vram_peak_mib=3800),
        *[_board_row(f'fixture-history-{i:02d}', 'Q2_K', 350 + i * 0.33, 105 + i * 0.4,
                     client_ttft_ms=105 + i * 0.4, vram_peak_mib=4100 + i) for i in range(66)],
    ], [_streamed('stock', 307.98, 98.45), _streamed('candidate-01', 492.42, 95.867)])
    write(46, [
        _board_row('legacy-substitution', 'Q4_K_M', 420, 52, vram_peak_mib=4990, speedup_vs_q4_stock=1.2),
        _board_row('server-prompt-row', 'Q4_K_M', 405, 52.4, client_ttft_ms=52.4,
                   ttft_provenance={'unit': 'ms', 'timing_source': 'server_timings.prompt_ms'},
                   parity_vs_quant_stock=False),
    ], [{'arm': 'legacy-substitution', 'runtime': 'cuda_graph', 'gpu': 0, 'tok_s': 420}])
    write(48, [
        _board_row('fixture-exact-client-52', 'Q2_K', 491.6, 52),
        _board_row('fixture-below-model-floor', 'Q2_K', 400, 12, client_ttft_ms=12),
    ], [_streamed('fixture-exact-client-52', 491.6, 52.0)])
    (waves / 'run5-48-evolver' / 'fixture-kernel-profile.json').write_text(json.dumps({
        'schema': 'factory.kernel-profile/1', 'profiler_tier': 'tier3a_nsys', 'achieved_gbps': 412,
        'bottleneck_class': 'memory_bw', 'provenance': {'target_profile': 'bluezone-sm89'},
        'top_kernels': [{'name': 'mul_mat', 'op_type': 'MUL_MAT', 'calls_per_tok': 1,
                         'total_us': 100, 'pct_of_decode': 60, 'est_dram_bytes': None}],
        'recommended_cc_targets': [],
    }))
    with TestClient(create_cockpit_app(
        dist_dir=ux.DIST, extra_stores=[waves], lab_url='', rsi_url='', rsi_ops_dir=tmp_path / 'rsi', read_only=True,
    ), base_url=ORIGIN) as client:
        yield client


def test_wave_row_receipt_keeps_metric_and_hardware_sources_separate(receipt_client):
    payload = receipt_client.get(SNAPSHOT).json()['cdr_waves']
    assert payload['active_profile']['source'] == 'wave:run5-48-evolver'
    waves = {wave['wave_id']: wave for wave in payload['waves']}
    winner = waves['run5-45-evolver']['candidates'][0]
    assert (winner['id'], winner['decode_tok_s'], winner['ttft_ms'], winner['speedup_x']) == (
        CANDIDATE, 492.42, 95.87, 1.5989,
    )
    assert winner['benchmark_provenance']['kind'] == 'historical_measured'
    assert winner['ttft_provenance'] | CLIENT == winner['ttft_provenance']
    assert winner['ttft_provenance']['report_pointer'] == '/evaluation/tier1/1'
    assert winner['ttft_provenance']['workload'] == 'code_gen'
    assert winner['stock_comparison']['decode_tok_s'] == 307.98
    assert waves['run5-45-evolver']['candidates'][64]['id'].startswith('stock__')
    row_url = '/api/factory/cockpit/waves/run5-45-evolver/artifact/run5-45-evolver-leaderboard.json'
    selected = receipt_client.get(row_url, params={'row': 2}).json()
    assert selected == {'row': 2, 'wave_id': 'run5-45-evolver',
                        'receipt': 'run5-45-evolver-leaderboard.json', 'result': winner}
    assert receipt_client.get(row_url, params={'row': 0}).json()['result']['decode_tok_s'] == 307.98
    assert receipt_client.get(row_url, params={'row': 128}).status_code == 404
    for candidate in waves['run5-46-evolver']['candidates']:
        assert candidate['ttft_ms'] is None
        assert candidate['vram_peak_mib'] is None
        assert candidate['ttft_provenance']['kind'] == 'unavailable'
    assert waves['run5-48-evolver']['candidates'][0]['ttft_ms'] == 52.0



def test_wave_receipts_preserve_scope_and_reject_simulated_observations(receipt_client):
    waves = {wave['wave_id']: wave for wave in receipt_client.get(SNAPSHOT).json()['cdr_waves']['waves']}
    assert [(waves[f'run5-{n}-evolver']['target_profile'], waves[f'run5-{n}-evolver']['model']) for n in (30, 31, 32)] == [
        ('spark-gb10', 'MiMo'), ('bluezone-sm89', 'Different Granite Model'), ('unknown', 'unknown'),
    ]
    assert all(waves[f'run5-{n}-evolver']['best_speedup_x'] is None for n in (30, 31, 32, 33, 34))
    rows = {row['id'].split('__')[0]: row for n in (33, 34) for row in waves[f'run5-{n}-evolver']['candidates']}
    for name in ('simulated-receipt', 'simulated-row', 'simulated-sample', 'wrong-decode-unit', 'modeled'):
        assert rows[name]['decode_tok_s'] is None
        assert rows[name]['ttft_ms'] is None
        assert rows[name]['vram_peak_mib'] is None
    assert rows['nonstream-row']['decode_tok_s'] == 370
    assert rows['wrong-timing-unit']['decode_tok_s'] == 360
    assert rows['nonstream-row']['ttft_ms'] is None
    assert rows['wrong-timing-unit']['ttft_ms'] is None
    for name, decode in [('conflicting-stream', 368), ('conflicting-source', 367)]:
        assert rows[name]['decode_tok_s'] == decode
        assert rows[name]['vram_peak_mib'] == 3312
        assert rows[name]['ttft_ms'] is None
        assert rows[name]['ttft_provenance']['kind'] == 'unavailable'
    assert rows['unmatched-server-row']['ttft_ms'] == 52


@pytest.mark.parametrize(('candidate_gpu', 'stock_gpu', 'stock_scope', 'raw_stock', 'has_comparison'), [
    pytest.param(None, None, {}, None, False, id='missing-gpus'),
    pytest.param('unknown', 'unknown', {}, None, False, id='unknown-gpus'),
    pytest.param(0, None, {}, None, False, id='missing-stock-gpu'),
    pytest.param(0, 1, {}, None, False, id='different-gpu'),
    pytest.param(0, 0, {'request_id': 'different-request'}, None, False, id='different-request'),
    pytest.param(0, 0, {'benchmark_provenance': {'request': 'different-workload'}}, None, False, id='nested-request'),
    pytest.param(0, 0, {}, dict(_streamed('stock', 180, 52), request_id='different-request'), False, id='raw-request'),
    pytest.param(0, 0, {'model': 'Different Granite Model'}, None, False, id='different-model'),
    pytest.param(0, 0, {'quant': 'Q4_K_M'}, None, False, id='different-quant'),
    pytest.param(0, 0, {'kv_type': 'q8_0'}, None, False, id='different-kv-precision'),
    pytest.param(0, 0, {}, None, True, id='known-gpu-and-scope'),
    pytest.param(0, 0, {}, _streamed('stock', 180, 52, workload='long_ctx_rag'), True, id='different-timing-rollup'),
])
def test_same_gpu_stock_requires_matching_device_and_scope(
    tmp_path, monkeypatch, candidate_gpu, stock_gpu, stock_scope, raw_stock, has_comparison,
):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')
    wave = tmp_path / 'run5-781-evolver'
    wave.mkdir()
    (wave / 'wave-handoff.json').write_text(json.dumps({
        'schema': 'factory.wave-handoff/1', 'campaign_id': wave.name,
        'target_profile': 'bluezone-sm89', 'model': 'Granite-4.0-H-Tiny',
    }))
    board = {
        'request_id': 'paired-decode',
        'results': [
            _board_row('candidate', 'Q2_K', 315, None, gpu=candidate_gpu),
            dict(_board_row('stock', 'Q2_K', 180, None, gpu=stock_gpu), **stock_scope),
        ],
    }
    (wave / f'{wave.name}-leaderboard.json').write_text(json.dumps(board))
    if raw_stock:
        (wave / 'results.json').write_text(json.dumps({'evaluation': {'tier1': [
            _streamed('candidate', 315, 52, gpu=candidate_gpu), raw_stock,
        ]}}))
    with TestClient(create_cockpit_app(
        dist_dir=ux.DIST, extra_stores=[tmp_path], lab_url='', rsi_url='',
        rsi_ops_dir=tmp_path / 'rsi', read_only=True,
    ), base_url=ORIGIN) as client:
        payload = client.get(SNAPSHOT).json()['cdr_waves']
    candidate = payload['waves'][0]['candidates'][0]
    progression = payload['carryover_progression'][0]
    assert candidate['decode_tok_s'] == 315
    assert progression['best_decode_tok_s'] == 315
    if has_comparison:
        assert candidate['stock_comparison']['gpu'] == 0
        assert candidate['stock_comparison']['decode_tok_s'] == 180
        assert candidate['speedup_x'] == progression['best_speedup_x'] == 1.75
    else:
        assert candidate['stock_comparison'] is progression['stock_comparison'] is None
        assert candidate['speedup_x'] is progression['best_speedup_x'] is None

def _lab_ttft(rows, *, delivery_metrics=None, index_rows=(), selected_workload=None):
    metrics = _extract_metrics_from_report({'results': rows})
    observations = metrics.setdefault('benchmark_observations', [])
    observations.extend(index_rows)
    point, = build_live_benchmark_series(
        deliveries=[{'lab_request_id': 'fixture', 'lab_state': 'reported', 'report_sha256': REPORT,
                     'metrics': delivery_metrics or {}, 'benchmark_workload': selected_workload}],
        lab_requests=[{'request_id': 'fixture', 'report_sha256': REPORT, 'metrics': metrics}],
        measurement_index_available=bool(index_rows),
    )['series']
    return point['dimensions']['ttft']


def _metric(**extra):
    return {'metric': 'client_ttft_ms', 'arm': 'candidate', 'value': 52.0, **CLIENT, **extra}


@pytest.mark.parametrize('row', [
    _metric(metric='ttft_ms', timing_source='server_timings.prompt_ms', boundary='server_prompt_eval_ms'),
    _metric(metric='total_request_duration_ms', timing_source='client_request_wall_clock'),
    _metric(metric='decode_ms_per_token'),
    _metric(metric='prefill_sweep_max_ttft_ms'),
    _metric(unit='s', value=0.052),
    _metric(arm='stock'),
    _metric(measurement_status='simulated'),
    _metric(value=0),
    _metric(boundary='client_request_start_to_response_complete'),
])
def test_missing_or_inconsistent_lab_timing_stays_unavailable(row):
    dimension = _lab_ttft([row], delivery_metrics={'client_ttft_ms': 52})
    assert (dimension['raw_value'], dimension['pct'], dimension['measured']) == (None, None, False)
    assert dimension['provenance']['kind'] == 'unavailable'


def test_report_and_index_precedence_keeps_unit_scope_and_receipt():
    report_row = _metric(value=142, request='decode', statistic='median')
    index_row = {
        **report_row, 'receipt': 'lab_measurement_index', 'report_sha256': REPORT,
        'report_pointer': '/body/results/0', 'recorded_at': '2026-12-13T11:00:00Z', 'workload': 'decode',
    }
    old_alias = _metric(metric='ttft_ms', timing_source='server_timings.prompt_ms')
    retained = _lab_ttft([report_row, old_alias], delivery_metrics={'candidate:client_ttft_ms': 52})
    assert retained['raw_value'] == 142
    assert retained['provenance']['receipt'] == 'lab_report'
    latest = _lab_ttft([report_row, old_alias], index_rows=[index_row])
    assert latest['raw_value'] == 142
    assert latest['provenance']['receipt'] == 'lab_measurement_index'
    assert latest['provenance']['kind'] == 'historical_measured'
    assert latest['provenance']['statistic'] == 'median'
    assert latest['provenance']['recorded_at'] == '2026-12-13T11:00:00Z'
    assert _lab_ttft([report_row], index_rows=[dict(index_row, value=52)])['raw_value'] is None
    assert _lab_ttft([report_row, _metric(request='prefill')])['raw_value'] is None
    assert _lab_ttft([report_row, _metric(request='prefill')], selected_workload='decode')['raw_value'] == 142



def test_paired_report_uses_bound_candidate_and_extended_request():
    stock, engine = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
    contract = {
        'extensions': {'factory.activation-parity-prefix': {'baseline_image_id': stock}},
        'arms': [{'id': 'stock', 'role': 'baseline'}, {'id': 'variant', 'role': 'candidate'}],
        'workload': {'tool': 'llama-server', 'requests': [{'id': 'uncached'}, {'id': 'extended'}]},
    }
    package = {
        'contract': {'document': contract, 'sha256': REPORT},
        'lab_task': {'arms': {'stock': {'subject': 'base'}, 'variant': {'subject': 'build'}}},
        'subjects': {'base': {'kind': 'stock', 'identity': {'id': stock}},
                     'build': {'kind': 'container_image', 'identity': {'id': engine}}},
        'release': {'document': {'engine': {'config': {'digest': engine}}}},
    }
    warm = {'arm': 'variant', 'request': 'extended', 'metric': 'warm_decode_tok_s', 'unit': 'tokens/s', 'value': 291.23}
    rows = [dict(warm, arm='stock', value=280), warm,
            _metric(arm='variant', request='uncached', value=83), _metric(arm='variant', request='extended', value=58.67),
            {'arm': 'variant', 'request': 'extended', 'metric': 'bit_exact_parity', 'unit': 'ratio', 'value': 1}]
    report = {'contract': {'sha256': REPORT}, 'outcome': 'completed', 'results': rows}
    thread = {'state': 'reported', 'ignored': [],
              'messages': [{'id': 'm', 'sender': 'lab', 'type': 'report', 'body': report}]}

    def dimensions(index=None):
        request = LabBridgeAdapter()._summarize_thread('r', package, thread, [], source='lab_http')
        if index:
            request['metrics']['benchmark_observations'].append(index)
        point, = build_live_benchmark_series(deliveries=[{'lab_request_id': 'r'}], lab_requests=[request])['series']
        return point['dimensions']

    dims = dimensions()
    assert [dims[k]['raw_value'] for k in ('decode', 'ttft', 'quality', 'mem', 'p99')] == [291.23, 58.67, 1, None, None]
    source = dims['decode']['provenance']
    assert (source['arm'], source['report_pointer']) == ('variant', '/body/results/1')
    assert (source['timing_source'], source['boundary']) == ('client_stream_token_arrivals', 'first_to_last_token')
    assert 'timing_source' not in warm
    index = dict(warm, receipt='lab_measurement_index', workload='llama-server:extended', report_pointer='/body/results/1')
    del index['request']
    assert dimensions(index)['decode']['provenance']['receipt'] == 'lab_measurement_index'
    warm['timing_source'] = 'server_timings'
    assert not dimensions()['decode']['measured']
    del warm['timing_source']
    package['lab_task']['arms']['variant']['subject'] = 'base'
    assert not any(d['measured'] for d in dimensions().values())


def test_completed_without_observations_is_terminal():
    simulated = {'measurement_status': 'simulated', 'metrics': {'decode_tok_s': 600, 'client_ttft_ms': 52}}
    nonstream = {'stream': False, 'results': [dict(_metric(), samples=[{'value': 52, 'stream': True}])]}
    nested_simulated = {'results': [{'metric': 'decode_tok_s', 'unit': 'tok/s', 'value': 600,
                                    'samples': [{'measurement_status': 'simulated'}]}]}
    reports = [simulated, nonstream, nested_simulated]
    bench = build_live_benchmark_series(
        deliveries=[{'lab_request_id': str(i), 'lab_state': 'reported', 'report_sha256': REPORT}
                    for i in range(len(reports))] + [{'lab_request_id': 'queued', 'lab_state': 'queued', 'report_sha256': REPORT}],
        lab_requests=[{'request_id': str(i), 'state': 'reported', 'report_sha256': REPORT,
                       'metrics': _extract_metrics_from_report(report)}
                      for i, report in enumerate(reports)],
    )
    assert [point['status'] for point in bench['series']] == ['completed', 'completed', 'completed', 'running']
    assert not any(point['measured'] for point in bench['series'])
    assert bench['in_flight_count'] == 1

def _capture(page, locator, filename):
    if path := os.environ.get('COCKPIT_300_CAPTURE_DIR'):
        root = Path(path)
        root.mkdir(parents=True, exist_ok=True)
        locator.evaluate("element => element.scrollIntoView({block: 'start'})")
        page.screenshot(path=root / filename, animations='disabled')


@pytest.mark.parametrize('size', ux.VIEWPORTS)
def test_built_cockpit_benchmark_source_filters_tooltip_and_stale_state(browser, receipt_client, size):
    from playwright.sync_api import expect

    width, height = ux.VIEWPORTS[size]
    context = browser.new_context(viewport={'width': width, 'height': height})
    context.route_web_socket('**/*', lambda ws: ws.close())
    mode = 'fixture'
    captured = []
    last_good_at = None
    page = context.new_page()
    page.on('pageerror', lambda error: captured.append(str(error)))

    def serve(route):
        nonlocal last_good_at
        url = urlsplit(route.request.url)
        if url.netloc != urlsplit(ORIGIN).netloc:
            route.fulfill(json={'runs': []}, headers={'access-control-allow-origin': ORIGIN})
        elif route.request.method != 'GET':
            route.abort()
        elif url.path == SNAPSHOT and mode == 'malformed':
            route.fulfill(json={'schema': 'factory.cockpit-snapshot/1', 'live_benchmark': {'series': {}}})
        elif url.path == SNAPSHOT and mode == 'outage':
            route.fulfill(status=503, json={'detail': 'fixture telemetry unavailable'})
        else:
            response = receipt_client.get(url.path + (f'?{url.query}' if url.query else ''))
            if url.path == SNAPSHOT and mode.startswith('bad-'):
                snapshot = response.json()
                winner = next(
                    row for wave in snapshot['cdr_waves']['waves'] for row in wave['candidates']
                    if row['id'] == CANDIDATE and row['gpu'] == 0
                )
                if mode == 'bad-comparison':
                    winner['stock_comparison']['decode_tok_s'] = 'invalid'
                elif mode == 'bad-provenance':
                    winner['ttft_provenance']['workload'] = {'text': 'invalid'}
                elif mode == 'bad-carryover':
                    snapshot['cdr_waves']['carryover_progression'][0]['best_decode_tok_s'] = []
                elif mode == 'bad-kernel-source':
                    snapshot['kernel_profile']['source'] = {'label': 'unexpected nested source'}
                elif mode == 'bad-kernel-timestamp':
                    snapshot['kernel_profile']['recorded_at'] = {'iso': '2026-12-12T07:18:59Z'}
                snapshot['generated_at'] = 0
                route.fulfill(status=200, json=snapshot)
            else:
                if url.path == SNAPSHOT and response.is_success:
                    seconds = int(response.json()['generated_at'] * 1000) / 1000
                    last_good_at = datetime.fromtimestamp(seconds, timezone.utc).isoformat(
                        timespec='milliseconds',
                    ).replace('+00:00', 'Z')
                route.fulfill(status=response.status_code, body=response.content,
                              content_type=response.headers.get('content-type'))

    context.route('**/*', serve)
    try:
        page.goto(f'{ORIGIN}/?view=cockpit')
        overview = page.get_by_test_id('kpi-card-roofline')
        expect(overview).to_contain_text('492.42 tok/s')
        expect(overview).to_contain_text('Client TTFT 95.87 ms')
        expect(overview).to_contain_text('1.599× stock')
        overview_source = page.get_by_test_id('factory-runs-overview-benchmark-source')
        expect(overview_source).to_contain_text('Run 5.45')
        expect(overview_source).to_have_attribute('href', re.compile(r'run5-45-evolver-leaderboard.json\?row=2$'))
        page.get_by_test_id('cockpit-nav-benchmark').click()
        chart = page.get_by_test_id('live-roofline-chart-card')
        source = page.get_by_test_id('factory-runs-benchmark-source-row')
        profile = page.get_by_test_id('factory-runs-hardware-profile-source')
        expect(source).to_have_text(re.compile(r'Historical measured · Run 5\.45.*candidate-01.*row 3'))
        expect(profile).to_have_text('Hardware profile source · Run 5.48')
        profile_href = profile.get_attribute('href')
        expect(page.get_by_test_id('scorecard-decode')).to_contain_text('492.42 tok/s (1.599× vs stock)')
        expect(page.get_by_test_id('scorecard-ttft')).to_contain_text('95.87 ms')
        expect(page.get_by_test_id('factory-runs-benchmark-stock-source')).to_have_text('Same-GPU stock · 307.98 tok/s')
        href = source.get_attribute('href')
        with page.expect_popup() as popup:
            source.click()
        expect(popup.value.locator('body')).to_contain_text(CANDIDATE)
        popup.value.close()
        _capture(page, page.get_by_test_id('hardware-profile-bar'), f'fixture-{size}-source.png')
        for name in ('throughput', 'ttft'):
            pane = page.get_by_test_id(f'{name}-roofline-pane')
            geometry = pane.locator('svg').evaluate("""svg => {
                const box = svg.getBoundingClientRect();
                const scale = svg.getScreenCTM().a;
                const text = [...svg.querySelectorAll('text')].filter(el => el.getBoundingClientRect().width > 0);
                return {
                    minSize: Math.min(...text.map(el => parseFloat(getComputedStyle(el).fontSize) * scale)),
                    clipped: text.filter(el => {
                        const b = el.getBoundingClientRect();
                        return b.left < box.left - 1 || b.right > box.right + 1 ||
                          b.top < box.top - 1 || b.bottom > box.bottom + 1;
                    }).map(el => el.textContent),
                    markers: svg.querySelectorAll('[data-roofline-marker]').length,
                };
            }""")
            assert geometry['minSize'] >= 11
            assert geometry['clipped'] == []
            assert 1 < geometry['markers'] < 64
            expect(pane.get_by_role('group')).to_have_accessible_name(re.compile('Roofline'))
        expect(chart.get_by_test_id('factory-runs-roofline-legend')).to_contain_text('Modeled bound')
        expect(chart.get_by_test_id('factory-runs-roofline-legend')).to_contain_text('Failed check')
        expect(chart.get_by_test_id('thr-matched-arrow-Q2_K')).to_be_visible()
        expect(chart.get_by_test_id('ttft-matched-arrow-Q2_K')).to_be_visible()
        _capture(page, chart, f'fixture-{size}-rooflines.png')
        winner = page.get_by_test_id('ttft-latest-point')
        winner.focus()
        tip = chart.get_by_test_id('benchmark-chart-tooltip')
        expect(tip).to_contain_text('95.87 ms')
        expect(tip).to_contain_text('Historical measured')
        expect(tip).to_contain_text('client request → first token')
        assert tip.bounding_box()['y'] >= page.get_by_test_id('ttft-roofline-svg').bounding_box()['y'] + page.get_by_test_id('ttft-roofline-svg').bounding_box()['height'] - 1
        _capture(page, chart, f'fixture-{size}-tooltip.png')
        winner.press('Escape')
        expect(tip).to_have_count(0)
        winner.locator('circle').last.hover(force=True)
        expect(tip).to_contain_text('95.87 ms')
        page.mouse.move(0, 0)
        winner.press('ArrowLeft')
        expect(tip).to_be_visible()
        page.mouse.move(0, 0)
        page.locator(':focus').press('Escape')
        kernel = page.get_by_test_id('factory-runs-kernel-profile')
        expect(kernel).to_contain_text('Modeled bytes × measured decode')
        kernel_text = kernel.inner_text()
        expect(kernel).to_contain_text('fixture-kernel-profile.json')
        _capture(page, kernel, f'fixture-{size}-kernel-profile.png')
        trajectory = page.get_by_test_id('hill-climb-trajectory-panel')
        expect(trajectory).to_contain_text('Peak memory (MiB)')
        expect(trajectory).to_contain_text('Gaps indicate unavailable values')
        _capture(page, trajectory, f'fixture-{size}-trajectory.png')

        page.get_by_role('button', name='Q2_K', exact=True).click()
        expect(source).to_have_attribute('href', href)
        page.get_by_role('button', name='Q4_K_M', exact=True).click()
        expect(source).to_have_text(re.compile(r'Historical measured · Run 5\.46.*legacy-substitution'))
        expect(profile).to_have_text('Hardware profile source · Run 5.48')
        expect(page.get_by_test_id('scorecard-ttft')).to_contain_text('Unavailable')
        expect(page.get_by_test_id('ttft-roofline-svg').locator('[data-roofline-marker]')).to_have_count(0)
        expect(page.get_by_test_id('factory-runs-latency-memory-gate')).to_contain_text('UNMEASURED')
        _capture(page, chart, f'fixture-{size}-missing-ttft.png')

        page.get_by_role('button', name='All Strata', exact=True).click()
        expect(source).to_contain_text('Run 5.45')
        page.get_by_test_id('cockpit-poll-toggle').click()
        for corrupt in ('bad-kernel-source', 'bad-kernel-timestamp', 'bad-comparison', 'bad-provenance',
                        'bad-carryover', 'malformed'):
            mode = corrupt
            page.get_by_test_id('cockpit-refresh-btn').click()
            stale = page.get_by_text(re.compile('Stale snapshot from'))
            expect(stale).to_be_visible()
            expect(stale).to_contain_text(f'Stale snapshot from {last_good_at}')
            expect(chart).to_be_visible()
            expect(source).to_have_attribute('href', href)
            expect(profile).to_have_attribute('href', profile_href)
            assert kernel.inner_text() == kernel_text
            if corrupt == 'bad-comparison':
                _capture(page, page.get_by_test_id('unified-cockpit-shell'), f'fixture-{size}-nested-stale.png')
            elif corrupt == 'bad-kernel-source':
                _capture(page, page.get_by_test_id('unified-cockpit-shell'), f'fixture-{size}-kernel-source-stale.png')
            mode = 'fixture'
            page.get_by_role('button', name='Retry', exact=True).click()
            expect(stale).to_have_count(0)
            expect(source).to_contain_text('Run 5.45')
            assert kernel.inner_text() == kernel_text
        mode = 'outage'
        page.reload()
        expect(page.get_by_text(re.compile('Benchmark observations unavailable'))).to_be_visible()
        expect(page.get_by_test_id('throughput-roofline-svg').locator('[data-roofline-marker]')).to_have_count(0)
        expect(page.get_by_test_id('ttft-roofline-svg').locator('[data-roofline-marker]')).to_have_count(0)
        _capture(page, chart, f'fixture-{size}-outage.png')
        assert captured == []
    finally:
        context.close()
