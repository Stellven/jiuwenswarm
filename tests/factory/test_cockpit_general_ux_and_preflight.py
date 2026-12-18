"""Non-shortcut triplet tests for #454, #460, and #473:
- Cross-platform fresh-laptop preflight auto-discovery & actionable failure-bait remediation
- Dynamic GGUF quant & llama.cpp KV precision validation (plus 'auto' dimension_shape default)
- Honest ContinuousRunController._default_run_iteration (never fakes completed without wave_executor)
- Live FACTORY_CONTINUOUS_RUN_ROOT anchoring vs historical: true extra roots & ASCII display_title
- Full 4096 candidate & matrix pagination + fast mtime-cached /snapshot (5x+ speedup + invalidation)
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from urllib.error import HTTPError

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from jiuwenswarm.factory import preflight
from jiuwenswarm.factory.cockpit_adapters import (
    ContinuousRunController,
    FactoryLoopAdapter,
    LabBridgeAdapter,
    ORDERED_KV_CACHES,
    ORDERED_WEIGHT_QUANTS,
    RsiBridgeAdapter,
    format_display_title,
)
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import (
    FactoryCockpitService,
    attach_cockpit_routes,
)

DEPLOY_FACTORY = Path(__file__).resolve().parents[2] / 'deploy' / 'factory'
if str(DEPLOY_FACTORY) not in sys.path:
    sys.path.insert(0, str(DEPLOY_FACTORY))


class _LoopbackServer:
    def __init__(self, handler_cls):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler_cls)
        self.port = self.server.server_address[1]
        self.url = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _make_fake_java(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/bin/sh\necho "java.specification.version = 21"\n', encoding='utf-8')
    return path


def _make_fake_ontology(root: Path) -> Path:
    cli = root / 'system-ontology' / 'compiler' / 'intent_compile.py'
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text('# stub compiler\n', encoding='utf-8')
    return root / 'system-ontology'


def _make_fake_tla(path: Path, size: int = 128) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'PK\x03\x04' + b'\x00' * max(0, size - 4))
    return path


# ---------------------------------------------------------------------------
# 1. #473 Fresh-Laptop Preflight: Trigger + Valid + Deliberate Failure-Bait
# ---------------------------------------------------------------------------

def test_preflight_auto_discovers_all_prerequisites_across_platforms(tmp_path: Path) -> None:
    """Valid path: auto-discovers Java (DevEco/JVM root), tla2tools.jar, ontology, and live model endpoint."""
    repo = tmp_path / 'repo'
    _make_fake_ontology(repo)
    jar = _make_fake_tla(repo / 'third_party' / 'tlaplus' / 'tla2tools.jar')
    deveco_java = _make_fake_java(tmp_path / 'DevEco Studio' / 'jbr' / 'bin' / 'java.exe')

    class OkHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):  # noqa: N802
            body = json.dumps({'data': [{'id': 'gpt-test'}]}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _LoopbackServer(OkHandler) as srv:
        report = preflight.run_preflight(
            env={'FACTORY_MODEL_URL': f'{srv.url}/v1'},
            platform_name='win32',
            repo_root=repo,
            java_search_roots=[tmp_path / 'DevEco Studio'],
            tla_search_roots=[repo],
            java_version_probe=lambda _p, _e, _t: (True, 21, None),
            timeout_s=1.5,
        )

    assert report['schema'] == 'factory.preflight/1'
    assert report['ok'] is True
    assert report['status'] == 'ready'
    assert report['platform'] == 'windows'
    assert report['blocking_issues'] == []
    assert report['remediations'] == []
    by_id = {c['id']: c for c in report['checks']}
    assert by_id['java']['ok'] is True
    assert by_id['java']['version'] == '21'
    assert Path(by_id['java']['resolved']) == deveco_java
    assert by_id['tla2tools']['ok'] is True
    assert Path(by_id['tla2tools']['resolved']) == jar.resolve()
    assert by_id['ontology']['ok'] is True
    assert by_id['model_endpoint']['ok'] is True


def test_preflight_reads_bearer_token_from_api_key_file(tmp_path: Path) -> None:
    """Bluezone-style *_API_KEY_FILE env vars authenticate the preflight endpoint probe without raw env secrets."""
    secret = 'bridge-file-token-xyz'
    tok_file = tmp_path / 'bridge.token'
    tok_file.write_text(f'{secret}\n', encoding='utf-8')
    bad_file = tmp_path / 'bad.token'
    bad_file.write_text('wrong-token\n', encoding='utf-8')

    class AuthHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):  # noqa: N802
            if self.headers.get('Authorization') == f'Bearer {secret}':
                body = json.dumps({'data': [{'id': 'gpt-6.2-sol'}]}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(401)
                self.end_headers()

    with _LoopbackServer(AuthHandler) as srv:
        ok_chk = preflight.probe_model_endpoint(
            env={'FACTORY_MODEL_URL': f'{srv.url}/v1', 'FACTORY_AGENT_API_KEY_FILE': str(tok_file)},
            platform_name='linux',
            timeout_s=1.5,
        )
        bad_chk = preflight.probe_model_endpoint(
            env={'FACTORY_MODEL_URL': f'{srv.url}/v1', 'FACTORY_AGENT_API_KEY_FILE': str(bad_file)},
            platform_name='linux',
            timeout_s=1.5,
        )
    assert ok_chk['ok'] is True
    assert ok_chk['status'] == 'ok'
    assert bad_chk['ok'] is False
    assert bad_chk['status'] == 'invalid'
    assert bad_chk['error_code'] == 'model_endpoint_unavailable'


def test_preflight_failure_bait_missing_java_tlc_ontology_and_endpoint_returns_actionable_remediation(tmp_path: Path) -> None:
    """Deliberate counterexamples: missing/old Java, missing/empty TLC jar, missing ontology, unconfigured/401/unreachable endpoint."""
    empty_repo = tmp_path / 'empty-repo'
    empty_repo.mkdir()

    # Case 1: Fresh laptop with nothing installed or configured
    report = preflight.run_preflight(
        env={},
        platform_name='linux',
        repo_root=empty_repo,
        java_search_roots=[],
        tla_search_roots=[],
        probe_network=True,
        timeout_s=0.5,
    )
    assert report['ok'] is False
    assert report['status'] == 'action_required'
    assert len(report['blocking_issues']) == 4
    by_id = {c['id']: c for c in report['checks']}
    assert by_id['java']['error_code'] == 'planner_java_unavailable'
    assert 'FACTORY_JAVA' in by_id['java']['remediation']
    assert by_id['tla2tools']['error_code'] == 'planner_tlc_unavailable'
    assert 'FACTORY_TLA2TOOLS' in by_id['tla2tools']['remediation']
    assert by_id['ontology']['error_code'] == 'intent_ontology_not_ready'
    assert 'FACTORY_ONTOLOGY_DIR' in by_id['ontology']['remediation']
    assert by_id['model_endpoint']['error_code'] == 'model_endpoint_unavailable'
    assert 'FACTORY_MODEL_URL' in by_id['model_endpoint']['remediation']
    assert 'unclassified' not in json.dumps(report).lower()

    # Case 2: Java 8 (too old), 0-byte tla2tools.jar, HTTP 401 auth failure
    old_java = _make_fake_java(tmp_path / 'jdk8' / 'bin' / 'java')
    empty_jar = tmp_path / 'empty.jar'
    empty_jar.write_bytes(b'')

    def fake_401(_req, timeout=1.0):  # noqa: ARG001
        raise HTTPError('http://127.0.0.1:9999/v1/models', 401, 'Unauthorized', {}, None)

    report_invalid = preflight.run_preflight(
        env={
            'FACTORY_JAVA': str(old_java),
            'FACTORY_TLA2TOOLS': str(empty_jar),
            'OPENAI_BASE_URL': 'http://127.0.0.1:9999/v1',
        },
        platform_name='darwin',
        repo_root=empty_repo,
        java_version_probe=lambda _p, _e, _t: (False, 8, None),
        opener=fake_401,
        timeout_s=0.5,
    )
    inv_by_id = {c['id']: c for c in report_invalid['checks']}
    assert inv_by_id['java']['ok'] is False
    assert inv_by_id['java']['status'] == 'invalid'
    assert inv_by_id['java']['version'] == '8'
    assert 'Java 11+' in inv_by_id['java']['remediation']
    assert inv_by_id['tla2tools']['ok'] is False
    assert inv_by_id['tla2tools']['status'] == 'invalid'
    assert inv_by_id['model_endpoint']['ok'] is False
    assert '401' in inv_by_id['model_endpoint']['remediation']
    assert 'API key' in inv_by_id['model_endpoint']['remediation']

    # Case 3: Explicit broken FACTORY_JAVA must NEVER silently fall back to another JDK
    good_java = _make_fake_java(tmp_path / 'good-jdk' / 'bin' / 'java')
    broken_java_check = preflight.discover_java(
        env={'FACTORY_JAVA': str(tmp_path / 'missing-java')},
        platform_name='linux',
        search_roots=[good_java.parent.parent],
        version_probe=lambda _p, _e, _t: (True, 21, None),
    )
    assert broken_java_check['ok'] is False
    assert broken_java_check['error_code'] == 'planner_java_unavailable'


def test_cockpit_preflight_http_endpoint_surfaces_structured_report(monkeypatch) -> None:
    app = FastAPI()
    attach_cockpit_routes(app, service=FactoryCockpitService())
    client = TestClient(app)

    monkeypatch.setattr(
        preflight,
        'run_preflight',
        lambda: {
            'schema': 'factory.preflight/1',
            'ok': False,
            'status': 'action_required',
            'platform': 'linux',
            'checked_at': 1700000000.0,
            'checked_at_iso': '2026-12-17T00:00:00Z',
            'summary': 'Action required before running waves: Java 11+ Runtime.',
            'blocking_issues': [{'id': 'java', 'ok': False, 'required': True, 'error_code': 'planner_java_unavailable'}],
            'checks': [{'id': 'java', 'label': 'Java 11+ Runtime', 'status': 'missing', 'ok': False, 'required': True, 'summary': 'Missing Java', 'remediation': 'Set FACTORY_JAVA', 'error_code': 'planner_java_unavailable'}],
            'remediations': [{'id': 'java', 'code': 'planner_java_unavailable', 'title': 'Java 11+ Runtime', 'status': 'missing', 'message': 'Missing Java', 'action': 'Set FACTORY_JAVA'}],
        },
    )
    resp = client.get('/api/factory/cockpit/preflight')
    assert resp.status_code == 200
    body = resp.json()
    assert body['schema'] == 'factory.preflight/1'
    assert body['ok'] is False
    assert body['remediations'][0]['code'] == 'planner_java_unavailable'


# ---------------------------------------------------------------------------
# 2. Cockpit Backend Generalization: 'auto' shape, full GGUF/KV registries, honest fallback
# ---------------------------------------------------------------------------

def test_continuous_run_defaults_dimension_shape_to_auto_and_accepts_full_gguf_kv_registries() -> None:
    seen_specs: list[dict] = []

    def _runner(_camp: dict, _idx: int, spec: dict) -> dict:
        seen_specs.append(dict(spec))
        return {'status': 'completed', 'best_decode_tok_s': 410.0}

    # Test arbitrary GGUF quants and llama.cpp KV precisions beyond the old closed 4-quant / 3-KV allowlist
    for quant, kv in (('Q5_K_M', 'bf16'), ('Q6_K', 'q5_1'), ('Q8_0', 'iq4_nl'), ('IQ4_XS', 'f32'), ('q4_k_m', 'q4_1')):
        ctrl = ContinuousRunController(iteration_runner=_runner)
        camp = ctrl.start_campaign({
            'prompt': f'Accelerate model in {quant} with {kv} KV cache',
            'target_profile': 'bluezone-sm89',
            'iterations_k': 1,
            'deliveries_per_run': 32,
            'weight_quant': quant,
            'kv_cache': kv,
        })
        done = ctrl.wait_for_campaign(camp['campaign_id'], timeout=5.0)
        assert done is not None and done['status'] == 'completed'
        # Default dimension_shape MUST be 'auto', NEVER '8x2x4' or '4x2x4'!
        assert camp['dimension_shape'] == 'auto'
        assert camp['dimension_shape'] != '8x2x4'
        assert camp['dimension_shape'] != '4x2x4'
        assert camp['weight_quant'] == quant.upper()
        assert camp['kv_cache'] == kv.lower()
        assert seen_specs[-1]['dimension_shape'] == 'auto'

    # Negative controls: bogus quant / bogus KV still fail closed
    ctrl_bad = ContinuousRunController(iteration_runner=_runner)
    with pytest.raises(ValueError, match='Unsupported weight_quant'):
        ctrl_bad.start_campaign({'prompt': 'Bad quant', 'weight_quant': 'FP99_INVALID'})
    with pytest.raises(ValueError, match='Unsupported kv_cache'):
        ctrl_bad.start_campaign({'prompt': 'Bad kv', 'kv_cache': 'int1_invalid'})

    # /models catalog exposes full quant & KV registries for dynamic frontend dropdowns
    app = FastAPI()
    attach_cockpit_routes(app, service=FactoryCockpitService())
    client = TestClient(app)
    models_resp = client.get('/api/factory/cockpit/models')
    assert models_resp.status_code == 200
    models_doc = models_resp.json()
    for expected_q in ('Q5_K_M', 'Q6_K', 'Q8_0', 'IQ4_XS', 'MXFP4', 'Q4_K_M'):
        assert expected_q in models_doc['supported_quants']
        assert expected_q in ORDERED_WEIGHT_QUANTS
    for expected_kv in ('f16', 'bf16', 'q8_0', 'q5_1', 'q4_0', 'iq4_nl', 'f32'):
        assert expected_kv in models_doc['supported_kv_caches']
        assert expected_kv in ORDERED_KV_CACHES


def test_default_run_iteration_never_fakes_completed_without_wave_executor(monkeypatch) -> None:
    """When wave_executor is None: fails honestly with wave_executor_not_configured unless intent_only dispatches start_async."""
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK', raising=False)
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', raising=False)
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MODE', raising=False)

    # Counterexample: wave_executor=None MUST NOT fake status='completed'
    ctrl = ContinuousRunController(factory_adapter=FactoryLoopAdapter(), wave_executor=None)
    started = ctrl.start_campaign({
        'prompt': 'Optimize decode throughput',
        'target_profile': 'bluezone-sm89',
        'iterations_k': 1,
        'deliveries_per_run': 8,
    })
    finished = ctrl.wait_for_campaign(started['campaign_id'], timeout=5.0)
    assert finished is not None
    assert finished['status'] == 'failed'
    assert finished['error_id'] == 'wave_executor_not_configured'
    assert 'wave_executor_not_configured' in (finished['error'] or '')
    assert finished['iterations'][0]['status'] == 'failed'

    # Intent-only mode: invokes real intent_svc.start_async and records real intent_id
    dispatched_payloads: list[dict] = []

    class _AsyncIntentService:
        active: dict = {}

        async def start_async(self, payload: dict) -> dict:
            dispatched_payloads.append(dict(payload))
            return {'id': 'intent-20261217T120000Z-abc123'}

        def detail(self, intent_id: str) -> dict:
            return {'id': intent_id, 'status': {'state': 'succeeded'}}

    adapter = FactoryLoopAdapter(intent_service=_AsyncIntentService())
    ctrl_intent = ContinuousRunController(factory_adapter=adapter, wave_executor=None)
    started_i = ctrl_intent.start_campaign({
        'prompt': 'Compile intent for Granite',
        'target_profile': 'bluezone-sm89',
        'iterations_k': 1,
        'deliveries_per_run': 16,
        'intent_only': True,
    })
    finished_i = ctrl_intent.wait_for_campaign(started_i['campaign_id'], timeout=5.0)
    assert finished_i is not None
    assert finished_i['status'] == 'completed'
    assert finished_i['iterations'][0]['intent_id'] == 'intent-20261217T120000Z-abc123'
    assert len(dispatched_payloads) == 1
    assert dispatched_payloads[0]['text'] == 'Compile intent for Granite'
    assert dispatched_payloads[0]['dimension_shape'] == 'auto'


# ---------------------------------------------------------------------------
# 3. #454 Live Roots Anchoring & Clean ASCII display_title
# ---------------------------------------------------------------------------

def _seed_simple_wave(
    wave_dir: Path,
    *,
    wave_id: str,
    model: str,
    target: str,
    objective: str,
    decode_tok_s: float = 350.0,
) -> None:
    wave_dir.mkdir(parents=True, exist_ok=True)
    (wave_dir / 'wave-handoff.json').write_text(json.dumps({
        'campaign_id': wave_id,
        'wave_id': wave_id,
        'target_profile': target,
        'model': model,
        'objective': objective,
        'dimension_shape': 'auto',
        'deliveries': [{'combo_id': f'{wave_id}-c1'}],
    }), encoding='utf-8')
    (wave_dir / f'{wave_id}-leaderboard.json').write_text(json.dumps({
        'campaign_id': wave_id,
        'target_profile': target,
        'model': model,
        'results': [{
            'id': f'{wave_id}-c1',
            'quant': 'Q4_K_M',
            'decode_tok_s': decode_tok_s,
            'parity': True,
            'stage1_ok': True,
            'eligible': True,
        }],
    }), encoding='utf-8')


def test_live_root_anchoring_tags_historical_smoke_roots_and_generates_display_title(tmp_path: Path, monkeypatch) -> None:
    """#454: 35 stale historical smoke dirs cannot crowd out live root waves; historical tagged explicitly; clean ASCII display_title."""
    live_root = tmp_path / 'live-runs'
    hist_root = tmp_path / 'dec9-smoke-archive'
    live_root.mkdir()
    hist_root.mkdir()

    # Seed 35 historical smoke waves (exceeding the old global [-32:] cap!)
    for idx in range(35):
        _seed_simple_wave(
            hist_root / f'smoke-dec9-wave-{idx:02d}',
            wave_id=f'smoke-dec9-wave-{idx:02d}',
            model='OldSmoke-350M',
            target='spark-gb10',
            objective='Legacy Dec 9 smoke check',
            decode_tok_s=100.0 + idx,
        )

    # Seed 1 live wave in FACTORY_CONTINUOUS_RUN_ROOT (even with older mtime!)
    live_wave_dir = live_root / 'wave-live-granite-01'
    _seed_simple_wave(
        live_wave_dir,
        wave_id='wave-live-granite-01',
        model='Granite-4.0-H-Tiny',
        target='bluezone-sm89',
        objective='Accelerate greedy decode throughput on 2x RTX 4080 SUPER.',
        decode_tok_s=485.0,
    )
    old_ts = time.time() - 3600
    os.utime(live_wave_dir, (old_ts, old_ts))
    os.utime(live_wave_dir / 'wave-handoff.json', (old_ts, old_ts))

    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(live_root))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', str(hist_root))
    monkeypatch.delenv('FACTORY_INTENT_ROOT', raising=False)
    monkeypatch.delenv('FACTORY_PLANNER_ROOT', raising=False)

    app = FastAPI()
    attach_cockpit_routes(
        app,
        live_run_root=live_root,
        lab_adapter=LabBridgeAdapter(manager_url=''),
        rsi_adapter=RsiBridgeAdapter(cockpit_url='', operations_dir=tmp_path / 'no-rsi'),
    )

    client = TestClient(app)
    snap = client.get('/api/factory/cockpit/snapshot').json()
    cdr = snap['cdr_waves']
    waves_by_id = {w['wave_id']: w for w in cdr['waves']}

    # Live wave MUST be present and tagged historical=False, while archive waves are tagged historical=True
    assert 'wave-live-granite-01' in waves_by_id
    live_wave = waves_by_id['wave-live-granite-01']
    assert live_wave['historical'] is False
    assert live_wave['root_scope'] == 'live'
    hist_waves = [w for w in cdr['waves'] if w['wave_id'].startswith('smoke-dec9-wave-')]
    assert len(hist_waves) > 0
    assert all(w['historical'] is True and w['root_scope'] == 'historical' for w in hist_waves)

    # active_profile anchors strictly on live root (bluezone-sm89 / Granite-4.0-H-Tiny), NOT Dec 9 smoke!
    assert cdr['active_profile']['target_profile'] == 'bluezone-sm89'
    assert cdr['active_profile']['model'] == 'Granite-4.0-H-Tiny'

    # Clean ASCII display_title without raw UUIDs
    title = live_wave['display_title']
    assert title.isascii()
    assert 'Granite-4.0-H-Tiny on bluezone-sm89' in title
    assert 'Accelerate greedy decode' in title
    assert not re.search(r'crun-[0-9a-f]{8,}|[0-9a-f]{8}-[0-9a-f]{4}', title)

    # Pure helper never falls back to raw UUID
    uuid_title = format_display_title(fallback_id='crun-04db60dd2349', kind='Campaign')
    assert uuid_title.isascii()
    assert '04db60dd2349' not in uuid_title


@pytest.mark.skipif(sys.platform == 'win32', reason='cockpit_tailnet_server imports POSIX fcntl via scheduler')
def test_tailnet_server_anchors_intent_and_planner_roots_on_live_run_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cockpit_tailnet_server import create_cockpit_app

    live_root = tmp_path / 'live-root'
    live_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(live_root))
    monkeypatch.delenv('FACTORY_INTENT_ROOT', raising=False)
    monkeypatch.delenv('FACTORY_PLANNER_ROOT', raising=False)

    app = create_cockpit_app(dist_dir=tmp_path, lab_url='', rsi_url='', rsi_ops_dir=tmp_path / 'no-rsi', read_only=True)
    cockpit_svc = app.state.factory_cockpit_service
    # Intent & Planner roots must anchor under FACTORY_CONTINUOUS_RUN_ROOT, NOT stale ~/.jiuwenswarm
    assert cockpit_svc.factory_adapter.intent_service.root == (live_root / 'factory-intent').resolve()
    assert cockpit_svc.factory_adapter.planner_service.root == (live_root / 'factory-planner').resolve()


# ---------------------------------------------------------------------------
# 4. 4096 Candidate & Matrix Pagination + Fast Mtime-Cached /snapshot (5x+)
# ---------------------------------------------------------------------------

def _seed_4096_wave(wave_dir: Path, wave_id: str, *, with_native_cdr: bool = True) -> None:
    wave_dir.mkdir(parents=True, exist_ok=True)
    n = 4096
    results = [
        {
            'id': f'cand-{i:04d}',
            'quant': 'Q4_K_M' if i % 2 == 0 else 'Q5_K_M',
            'decode_tok_s': round(500.0 - i * 0.05, 2),
            'vram_peak_mib': 7200 + (i % 64),
            'parity': True,
            'stage1_ok': True,
            'eligible': True,
            'compute_cc': f'c-{i % 16}',
            'runtime_cc': f'r-{(i // 16) % 16}',
        }
        for i in range(n)
    ]
    (wave_dir / 'wave-handoff.json').write_text(json.dumps({
        'campaign_id': wave_id,
        'wave_id': wave_id,
        'target_profile': 'bluezone-sm89',
        'model': 'LFM2.5-24B-A2B',
        'objective': 'Full 4096 combinatorial sweep on Bluezone',
        'dimension_shape': '16x16x16',
        'deliveries': [{'combo_id': f'cand-{i:04d}'} for i in range(n)],
    }), encoding='utf-8')
    (wave_dir / f'{wave_id}-leaderboard.json').write_text(json.dumps({
        'campaign_id': wave_id,
        'target_profile': 'bluezone-sm89',
        'model': 'LFM2.5-24B-A2B',
        'results': results,
    }), encoding='utf-8')
    if with_native_cdr:
        matrix = [
            {
                'combo_id': f'combo-{i:04d}',
                'choices': {
                    'compute': f'c-{i % 16}',
                    'data': f'd-{(i // 16) % 16}',
                    'runtime': f'r-{(i // 256) % 16}',
                },
                'predicted_tok_s': round(505.0 - i * 0.05, 2),
                'actual_tok_s': round(500.0 - i * 0.05, 2),
                'parity': True,
                'status': 'measured',
            }
            for i in range(n)
        ]
        (wave_dir / 'cdr-filter-report.json').write_text(json.dumps({
            'schema': 'cdr_filter_report.v1',
            'wave_id': wave_id,
            'target_profile': 'bluezone-sm89',
            'deliveries_budget': n,
            'dimension_shape': '16x16x16',
            'slots': [
                {'dimension': 'compute', 'slot_id': 'C_compute', 'option_count': 16, 'options': [f'c-{j}' for j in range(16)]},
                {'dimension': 'data', 'slot_id': 'D_data', 'option_count': 16, 'options': [f'd-{j}' for j in range(16)]},
                {'dimension': 'runtime', 'slot_id': 'R_runtime', 'option_count': 16, 'options': [f'r-{j}' for j in range(16)]},
            ],
            'funnel': {
                'patch_count': 48,
                'raw_total': n,
                'rejected_traits': 0,
                'after_traits': n,
                'rejected_ledger': 0,
                'rejected_memory': 0,
                'after_ledger': n,
                'rejected_scorer': 0,
                'selected_top_k': n,
                'unique_source_builds': 16,
                'rejection_samples': [],
            },
            'matrix': matrix,
            'effectiveness': {
                'measured_count': n,
                'spearman_rho': 0.99,
                'mae_tok_s': 5.0,
                'top_3_hit': True,
                'unique_builds': 16,
                'delivered_combos': n,
                'compile_dedup_ratio': 256.0,
                'filtered_out_combos': 0,
                'winner_combo_id': 'combo-0000',
                'winner_actual_tok_s': 500.0,
            },
        }), encoding='utf-8')


def test_4096_pagination_and_mtime_cached_snapshot_speedup_and_invalidation(tmp_path: Path, monkeypatch) -> None:
    """Proves all 4096 candidates & matrix rows paginate cleanly, /snapshot stays compact & >=5x faster warm, and mtime changes invalidate."""
    wave_id = 'wave-4096-full'
    fallback_id = 'wave-4096-fallback'
    _seed_4096_wave(tmp_path / wave_id, wave_id, with_native_cdr=True)
    _seed_4096_wave(tmp_path / fallback_id, fallback_id, with_native_cdr=False)

    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')

    app = FastAPI()
    service = FactoryCockpitService(
        live_run_root=tmp_path,
        lab_adapter=LabBridgeAdapter(manager_url=''),
        rsi_adapter=RsiBridgeAdapter(cockpit_url='', operations_dir=tmp_path / 'no-rsi'),
    )
    attach_cockpit_routes(app, service=service)
    client = TestClient(app)

    # 1. Measure cold vs warm cached /snapshot latency (>= 5x speedup)
    service.factory_adapter.invalidate_cache()
    t0 = time.perf_counter()
    snap_cold = client.get('/api/factory/cockpit/snapshot').json()
    cold_ms = (time.perf_counter() - t0) * 1000.0

    warm_times: list[float] = []
    for _ in range(5):
        t1 = time.perf_counter()
        snap_warm = client.get('/api/factory/cockpit/snapshot').json()
        warm_times.append((time.perf_counter() - t1) * 1000.0)
    warm_median_ms = sorted(warm_times)[len(warm_times) // 2]

    # /snapshot stays compact (<=64 preview) while reporting full total_candidates == 4096
    waves_map = {w['wave_id']: w for w in snap_cold['cdr_waves']['waves']}
    assert waves_map[wave_id]['total_candidates'] == 4096
    assert waves_map[wave_id]['candidates_truncated'] is True
    assert len(waves_map[wave_id]['candidates']) == 64
    assert snap_warm['cdr_waves']['waves'][0]['total_candidates'] == 4096
    assert cold_ms / max(warm_median_ms, 0.01) >= 5.0, (
        f'Expected >=5x mtime-cached /snapshot speedup, got cold={cold_ms:.2f}ms vs warm={warm_median_ms:.2f}ms'
    )

    # 2. Paginate ALL 4096 candidates via GET /waves/{id}/candidates
    collected_cand_ids: list[str] = []
    offset = 0
    while True:
        page_resp = client.get(f'/api/factory/cockpit/waves/{wave_id}/candidates?offset={offset}&limit=500')
        assert page_resp.status_code == 200
        page = page_resp.json()
        assert page['total'] == 4096
        assert page['total_candidates'] == 4096
        collected_cand_ids.extend(row['id'] for row in page['candidates'])
        if not page['has_more']:
            assert page['next_offset'] is None
            break
        offset = page['next_offset']
    assert len(collected_cand_ids) == 4096
    assert len(set(collected_cand_ids)) == 4096
    assert collected_cand_ids[0] == 'cand-0000'
    assert collected_cand_ids[-1] == 'cand-4095'

    # 3. Paginate ALL 4096 matrix rows (both native cdr-filter-report.json AND fallback wave without cdr-filter-report.json!)
    for target_wave, last_prefix in ((wave_id, 'combo-4095'), (fallback_id, 'cand-4095')):
        last_page = client.get(f'/api/factory/cockpit/waves/{target_wave}/matrix?offset=4000&limit=100')
        assert last_page.status_code == 200
        mdata = last_page.json()
        assert mdata['total'] == 4096
        assert len(mdata['matrix']) == 96
        assert mdata['has_more'] is False
        assert mdata['next_offset'] is None
        assert mdata['matrix'][-1]['combo_id'] == last_prefix

    # 4. Benchmark receipt lookup reaches row 4095 (previously dropped past [:64]!)
    row_resp = client.get(f'/api/factory/cockpit/waves/{wave_id}/artifact/{wave_id}-leaderboard.json?row=4095')
    assert row_resp.status_code == 200
    assert row_resp.json()['result']['id'] == 'cand-4095'

    # 5. Pagination negative controls
    assert client.get(f'/api/factory/cockpit/waves/bad!wave/candidates?offset=0&limit=10').status_code == 400
    assert client.get(f'/api/factory/cockpit/waves/missing-wave/candidates?offset=0&limit=10').status_code == 404
    assert client.get(f'/api/factory/cockpit/waves/{wave_id}/candidates?offset=-1&limit=10').status_code == 422
    assert client.get(f'/api/factory/cockpit/waves/{wave_id}/matrix?offset=0&limit=0').status_code == 422

    # 6. Mtime cache invalidates immediately when wave leaderboard is modified!
    board_path = tmp_path / wave_id / f'{wave_id}-leaderboard.json'
    board_doc = json.loads(board_path.read_text(encoding='utf-8'))
    board_doc['results'].append({
        'id': 'cand-4096-new-champion',
        'quant': 'Q6_K',
        'decode_tok_s': 777.7,
        'vram_peak_mib': 7000,
        'parity': True,
        'stage1_ok': True,
        'eligible': True,
    })
    board_path.write_text(json.dumps(board_doc), encoding='utf-8')
    future_ts = time.time() + 5.0
    os.utime(board_path, (future_ts, future_ts))

    snap_after = client.get('/api/factory/cockpit/snapshot').json()
    wave_after = next(w for w in snap_after['cdr_waves']['waves'] if w['wave_id'] == wave_id)
    assert wave_after['total_candidates'] == 4097
    assert wave_after['best_candidate_id'] == 'cand-4096-new-champion'
    assert wave_after['best_decode_tok_s'] == 777.7


def test_historical_root_discovery_cache_hits_and_invalidates_on_new_wave(tmp_path: Path, monkeypatch) -> None:
    """Historical roots cache depth-0..2 discovery across polls and invalidate immediately when a new wave appears."""
    live_root = tmp_path / 'live'
    hist_root = tmp_path / 'studio-runs-hist'
    live_root.mkdir()
    hist_root.mkdir()
    for i in range(60):
        (hist_root / f'noise-dir-{i:03d}' / 'nested').mkdir(parents=True)
    camp = hist_root / 'campaign-alpha'
    camp.mkdir()
    _seed_4096_wave(camp / 'wave-hist-01', 'wave-hist-01', with_native_cdr=False)

    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(live_root))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', str(hist_root))

    adapter = FactoryLoopAdapter(live_run_root=live_root, extra_store_dirs=[hist_root])
    res1 = adapter._scan_cdr_waves()
    ids1 = {w['wave_id'] for w in res1['waves']}
    assert 'wave-hist-01' in ids1
    assert str(hist_root.resolve()) in adapter._root_wave_dirs_cache

    # Warm scan hits cached discovery for historical root
    res2 = adapter._scan_cdr_waves()
    assert {w['wave_id'] for w in res2['waves']} == ids1

    # Adding a brand-new wave inside a campaign bumps campaign dir mtime -> immediate cache invalidation!
    _seed_4096_wave(camp / 'wave-hist-02', 'wave-hist-02', with_native_cdr=False)
    future_ts = time.time() + 5.0
    os.utime(camp, (future_ts, future_ts))

    res3 = adapter._scan_cdr_waves()
    ids3 = {w['wave_id'] for w in res3['waves']}
    assert {'wave-hist-01', 'wave-hist-02'} <= ids3


def test_continuous_run_http_rejects_oversized_dimension_shape_above_4096(tmp_path: Path, monkeypatch) -> None:
    """POST /api/factory/cockpit/continuous-runs must fail closed on dimension_shape > 4096 before creating a campaign."""
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path))
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'test-reviewer')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'http://127.0.0.1:18769/v1')
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'test-token')
    app = FastAPI()
    attach_cockpit_routes(app, service=FactoryCockpitService(live_run_root=tmp_path))
    client = TestClient(app)

    resp_bad = client.post('/api/factory/cockpit/continuous-runs', json={
        'prompt': 'Optimize Granite 4.0 H Tiny',
        'model_id': 'granite-4.0-h-tiny',
        'target_profile': 'bluezone-sm89',
        'dimension_shape': '100x100x100',
    })
    assert resp_bad.status_code == 400
    assert '4096' in resp_bad.text
    # No stray campaign created by the rejected request
    assert client.get('/api/factory/cockpit/continuous-runs').json().get('campaigns') == []

    resp_garbage = client.post('/api/factory/cockpit/continuous-runs', json={
        'prompt': 'Optimize Granite 4.0 H Tiny',
        'model_id': 'granite-4.0-h-tiny',
        'target_profile': 'bluezone-sm89',
        'dimension_shape': 'not-a-shape',
    })
    assert resp_garbage.status_code == 400
    assert client.get('/api/factory/cockpit/continuous-runs').json().get('campaigns') == []
