"""Day 1 tests for the unified 3-Loop Software Factory Cockpit BFF (/api/factory/cockpit/*).

Covers:
1. Full online aggregation (mock Lab :8790 + mock RSI :19207 + local Studio Factory services)
2. Full offline graceful degradation (Mac / no Spark / no systemd environment)
3. Partial file fallback (local Lab Mailbox directory + local RSI_OPERATIONS_DIR/view/*.json & sessions)
4. Cross-loop lineage lookup across intent_id, plan_id, run_id, lab_request_id, release_digest, report_sha256
5. Multi-delivery (C1..C3 -> deliver_1..3) IE/h calculation
6. Custody export via real lab_report_custody.export_received_report() + archive download
7. Extension slots registry (6 built-in slots, 501 contract descriptor, dynamic handler promotion)
8. Security: Origin enforcement on POST routes, path-traversal rejection, zero token/path leakage
9. WebChannel gateway route wiring
"""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tarfile
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from jiuwenswarm.factory import lab_mailbox
from jiuwenswarm.factory.cockpit_adapters import (
    LabBridgeAdapter,
    RsiBridgeAdapter,
    _extract_metrics_from_report,
)
from jiuwenswarm.factory.cockpit_schema import (
    CapabilityStatus,
    SCHEMA_LINEAGE,
    SCHEMA_LIVE_BENCHMARK,
    SCHEMA_SLOTS,
    SCHEMA_SLOT_RESULT,
    SCHEMA_SNAPSHOT,
    build_cockpit_snapshot,
    build_delivery_record,
    build_live_benchmark_series,
    compute_ie_per_hour,
)
from jiuwenswarm.factory.cockpit_slots import SlotRegistry
from jiuwenswarm.factory.store import Store
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import (
    FactoryCockpitService,
    attach_cockpit_routes,
)


# ---------------------------------------------------------------------------
# Lightweight test doubles & local HTTP mock servers
# ---------------------------------------------------------------------------

class _MockServer:
    """Context-managed loopback ThreadingHTTPServer for mock :8790 / :19207."""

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


def _start_mock_lab_server(token: str, req_id: str, package: dict, messages: list[dict], diagnoses: list[dict]):
    seen_headers: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _send(self, code: int, body: dict):
            raw = json.dumps(body).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            seen_headers.append(dict(self.headers))
            if self.headers.get('Authorization') != f'Bearer {token}':
                return self._send(401, {'error': 'A valid bearer token is required'})
            path = self.path.split('?')[0]
            if path == '/v1/health':
                return self._send(200, {'format': 'factory.lab-mailbox/1', 'role': 'factory'})
            if path == '/v1/requests':
                return self._send(200, {'requests': [req_id]})
            if path == f'/v1/requests/{req_id}/package':
                return self._send(200, package)
            if path == f'/v1/requests/{req_id}/messages':
                return self._send(200, {'messages': messages, 'invalid': []})
            if path == f'/v1/requests/{req_id}/diagnoses':
                return self._send(200, {'messages': diagnoses, 'cursor': len(diagnoses)})
            return self._send(404, {'error': 'Not found'})

    return _MockServer(Handler), seen_headers


def _start_mock_rsi_server(
    operator_token: str,
    status_payload: dict,
    run_evidence: dict[str, dict],
    *,
    conflict_error: str | None = None,
):
    recorded_controls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _send(self, code: int, body: dict):
            raw = json.dumps(body).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            path = self.path.split('?')[0]
            presented = self.headers.get('X-RSI-Operator')
            authorized = presented == operator_token
            if path == '/status.json':
                if presented is not None and not authorized:
                    return self._send(403, {'error': 'Operator session is invalid.'})
                return self._send(200, status_payload)
            if path.startswith('/operator/run-evidence/'):
                if not authorized:
                    return self._send(403, {'error': 'Operator access is required.'})
                rid = path.rsplit('/', 1)[-1]
                if rid in run_evidence:
                    return self._send(200, run_evidence[rid])
                return self._send(404, {'error': 'No current verified run source.'})
            return self._send(404, {'error': 'Not found'})

        def do_POST(self):  # noqa: N802
            path = self.path.split('?')[0]
            host = self.headers.get('Host')
            origin = self.headers.get('Origin')
            presented = self.headers.get('X-RSI-Operator')
            if path != '/operator/orchestration':
                return self._send(404, {'error': 'Not found'})
            if presented != operator_token or origin != f'http://{host}':
                return self._send(403, {'error': 'Operator access is required.'})
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length).decode('utf-8'))
            recorded_controls.append({'origin': origin, 'body': body})
            if conflict_error:
                return self._send(409, {'ok': False, 'error': conflict_error})
            return self._send(200, {'ok': True})

    return _MockServer(Handler), recorded_controls


class _StubIntentService:
    def __init__(self, runs: list[dict], busy: list[str] | None = None):
        self._runs = runs
        self._busy = busy or []

    def listing(self):
        return {'runs': list(self._runs), 'busy': list(self._busy)}


class _StubPlannerService:
    def __init__(self, runs: list[dict], busy: list[str] | None = None):
        self._runs = runs
        self._busy = busy or []

    def listing(self):
        return {'runs': list(self._runs), 'busy': list(self._busy)}


class _StubSchedulerService:
    def __init__(self, runs: list[dict], homes: list[tuple[str, Path, str, dict]], active: list[str] | None = None):
        self._runs = runs
        self._home_rows = homes
        self._active = active or []

    def listing(self):
        return {'runs': list(self._runs), 'active_controllers': list(self._active)}

    def _homes(self):
        return list(self._home_rows)


def _seed_factory_store_with_report(
    home: Path,
    *,
    task_id: str,
    run_id: str,
    req_id: str,
    release_digest: str,
    deliver_nodes: list[str] | None = None,
    valid: bool = True,
) -> tuple[dict, str]:
    """Create a real Factory SQLite store with a task, graph, release, lab_request, and lab_report."""
    home.mkdir(parents=True, exist_ok=True)
    store = Store(home)
    try:
        store.create_task({
            'task_id': task_id,
            'objective': 'Test MiMo delivery',
            'constraints': {},
            'allowed_effects': ['workspace.read'],
            'target': 'spark-gb10',
            'budget': {'max_turns': 20, 'wall_clock_s': 600},
            'contract_id': 'contract.json',
            'initial_run_config': {'env': {}},
            'component_cc': 'engine.build_host_expert_store',
            'source': {'subpath': 'llama.cpp', 'pre_integration_commit': '9048bad8d6e3a0f9f1726e238e451181c7e02613'},
        })
        # Seed sealed release artifact
        release_doc = {
            'schema': 'factory.release/1',
            'engine': {'platform': {'os': 'linux', 'architecture': 'arm64'}},
            'contract': {'id': task_id, 'sha256': 'c' * 64},
        }
        store.put_artifact(
            task_id,
            f'release:{release_digest}',
            json.dumps(release_doc).encode('utf-8'),
            'application/vnd.factory.release+json',
            None,
        )

        package_id = 'pkg-' + release_digest[:12]
        package_doc = {
            'schema': 'factory.lab-package/1',
            'package_id': package_id,
            'origin': {'task_id': task_id, 'run_id': run_id},
            'contract': {
                'id': task_id,
                'sha256': 'c' * 64,
                'document': {
                    'subject': {'engine': {'name': 'llama.cpp', 'revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613'}},
                    'target': {'profile': 'spark-gb10'},
                    'workload': {'requests': []},
                },
            },
            'release': {'digest': release_digest, 'document': release_doc},
            'lab_task': {'purpose': 'Spark A/B evaluation', 'arms': {'changed': {'subject': 'cand'}}, 'extensions': {}},
            'subjects': {'cand': {'build_attempt_id': 'att-1'}},
        }
        store.put_artifact(
            task_id,
            f'lab-package:{package_id}',
            lab_mailbox.canonical(package_doc).encode('utf-8'),
            'application/json',
            None,
        )

        report_body = {
            'schema': 'factory.lab-report/1',
            'request_id': req_id,
            'lab_task_id': 'labtask-1',
            'package_id': package_id,
            'contract': {'id': task_id, 'sha256': 'c' * 64},
            'outcome': 'completed' if valid else 'failed',
            'verdict': 'pass' if valid else 'fail',
            'admission': {'decision': 'admitted', 'admission_id': 'adm-001'},
            'setup': {'started_at': '2026-12-07T18:00:00+00:00', 'ended_at': '2026-12-07T18:01:00+00:00'},
            'results': [
                {'test_id': 'speed_128', 'arm': 'changed', 'metric': 'c-ttft', 'value': 123.4, 'unit': 'ms'},
                {'test_id': 'speed_128', 'arm': 'changed', 'metric': 'c-decode', 'value': 48.2, 'unit': 'tok/s'},
            ],
            'checks': [],
            'not_run': [],
            'files': [],
        }
        report_sha = hashlib.sha256(lab_mailbox.canonical(report_body).encode('utf-8')).hexdigest()
        envelope = {
            'schema': lab_mailbox.MESSAGE,
            'id': 'lab-000001',
            'seq': 1,
            'sender': 'lab',
            'type': 'report',
            'request_id': req_id,
            'at': '2026-12-07T18:01:05+00:00',
            'body': report_body,
            'files': [],
        }
        aid = f'{req_id}:report.json'
        store.put_artifact(
            task_id,
            aid,
            lab_mailbox.canonical(envelope).encode('utf-8'),
            'application/json',
            None,
        )
        store.append_observation(
            task_id,
            {
                'obs_id': f'{req_id}:request',
                'kind': 'lab_request',
                'values': {'request_id': req_id, 'package_id': package_id, 'release_digest': release_digest, 'state': 'reported'},
                'source_artifacts': [f'lab-package:{package_id}'],
            },
        )
        store.append_observation(
            task_id,
            {
                'obs_id': f'{req_id}:report',
                'kind': 'lab_report',
                'values': {
                    'request_id': req_id,
                    'package_id': package_id,
                    'valid': valid,
                    'problems': [] if valid else ['Synthetic rejection'],
                    'verdict': 'pass' if valid else 'fail',
                    'report_sha256': report_sha,
                    'results': report_body['results'],
                    'files': [],
                },
                'source_artifacts': [aid],
            },
        )
    finally:
        store.close()
    return package_doc, report_sha


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_cockpit_full_online_aggregation_lineage_custody_and_zero_secret_leak(tmp_path):
    now = time.time()
    lab_token = 'lab_secret_token_' + 'a' * 32
    rsi_token = 'b' * 64
    req_id = 'labreq-' + '1' * 24
    release_digest = 'd' * 64
    run_id = 'a1b2c3d4e5f6a1b2c3d4e5f6'
    intent_id = 'intent-20261207T180000Z-112233'
    plan_id = 'plan-20261207T180100Z-445566'
    task_id = 'mimo-mxfp4-spark-improve'

    factory_home = tmp_path / 'sched-home'
    package_doc, report_sha = _seed_factory_store_with_report(
        factory_home,
        task_id=task_id,
        run_id=run_id,
        req_id=req_id,
        release_digest=release_digest,
    )

    lab_messages = [
        {
            'schema': lab_mailbox.MESSAGE,
            'id': 'factory-000001',
            'seq': 1,
            'sender': 'factory',
            'type': 'request',
            'request_id': req_id,
            'at': '2026-12-07T18:00:00+00:00',
            'body': {'note': 'Run Spark A/B'},
            'files': [],
        },
        {
            'schema': lab_mailbox.MESSAGE,
            'id': 'lab-000001',
            'seq': 1,
            'sender': 'lab',
            'type': 'accepted',
            'request_id': req_id,
            'at': '2026-12-07T18:00:10+00:00',
            'body': {},
            'files': [],
        },
        {
            'schema': lab_mailbox.MESSAGE,
            'id': 'lab-000002',
            'seq': 2,
            'sender': 'lab',
            'type': 'report',
            'request_id': req_id,
            'at': '2026-12-07T18:01:05+00:00',
            'body': {
                'schema': 'factory.lab-report/1',
                'request_id': req_id,
                'lab_task_id': 'labtask-1',
                'package_id': package_doc['package_id'],
                'contract': {'id': task_id, 'sha256': 'c' * 64},
                'outcome': 'completed',
                'verdict': 'pass',
                'admission': {'decision': 'admitted', 'admission_id': 'adm-001'},
                'setup': {'started_at': '2026-12-07T18:00:00+00:00', 'ended_at': '2026-12-07T18:01:00+00:00'},
                'results': [{'test_id': 'speed_128', 'arm': 'changed', 'metric': 'c-ttft', 'value': 123.4, 'unit': 'ms'}],
                'checks': [],
                'not_run': [],
                'files': [],
            },
            'files': [],
        },
    ]
    lab_diags = [
        {
            'id': 'lab-000003',
            'seq': 3,
            'sender': 'lab',
            'type': 'request_diagnosis',
            'request_id': req_id,
            'body': {'report_sha256': report_sha, 'question': 'Why did TTFT spike on cold run?'},
        },
    ]
    rsi_status_doc = {
        'autonomy_level': 'A1',
        'mode': 'Manual',
        'orchestration': {
            'started': True,
            'mode': 'Manual',
            'allowance': {'remaining_tokens': 42000},
            'pending_approvals': [{'key': 'diag-001', 'kind': 'fix'}],
        },
        'report_handoffs': [
            {
                'receipt_sha256': 'e' * 64,
                'report_sha256': report_sha,
                'request_id': req_id,
                'run_id': run_id,
                'state': 'assessed',
                'updated_at': now,
            },
        ],
        'diagnoses': [
            {
                'diagnosis_key': 'diag-001',
                'request_id': req_id,
                'report_sha256': report_sha,
                'status': 'awaiting_approval',
                'updated_at': now,
            },
        ],
        'studio_devices': [{'name': 'spark-gb10', 'online': True}],
        'debug_path': str(tmp_path / 'secret-host-dir'),
    }

    lab_server, lab_headers = _start_mock_lab_server(lab_token, req_id, package_doc, lab_messages, lab_diags)
    rsi_server, rsi_controls = _start_mock_rsi_server(
        rsi_token,
        rsi_status_doc,
        {run_id: {'run_id': run_id, 'events': [{'kind': 'observed', 'note': f'path={tmp_path}'}]}},
    )

    with lab_server, rsi_server:
        intent_svc = _StubIntentService(
            [{'id': intent_id, 'contract_id': task_id, 'state': 'succeeded', 'finished': now - 120}],
        )
        planner_svc = _StubPlannerService(
            [{'id': plan_id, 'intent_run_id': intent_id, 'requirements_id': task_id, 'state': 'succeeded', 'finished': now - 60}],
        )
        sched_svc = _StubSchedulerService(
            [{
                'run_id': run_id,
                'task_id': task_id,
                'source_plan_id': plan_id,
                'source_intent_id': intent_id,
                'created_at': now - 30,
                'controller_running': False,
                'counts': {'done': 1, 'delivered': True},
            }],
            homes=[(run_id, factory_home, task_id, {
                'source_plan_id': plan_id,
                'source_intent_id': intent_id,
                'created_at': now - 30,
            })],
        )

        token_file = tmp_path / 'rsi.env'
        token_file.write_text(f'RSI_OPERATOR_TOKEN={rsi_token}\n', encoding='utf-8')

        app = FastAPI()
        attach_cockpit_routes(
            app,
            intent_service=intent_svc,
            planner_service=planner_svc,
            scheduler_service=sched_svc,
            lab_adapter=LabBridgeAdapter(
                manager_url=lab_server.url,
                token=lab_token,
                custody_export_root=tmp_path / 'custody-exports',
            ),
            rsi_adapter=RsiBridgeAdapter(
                cockpit_url=rsi_server.url,
                operator_token_file=token_file,
            ),
        )
        client = TestClient(app)

        # 1. Unified snapshot
        snap_resp = client.get('/api/factory/cockpit/snapshot')
        assert snap_resp.status_code == 200
        snap = snap_resp.json()
        assert snap['schema'] == SCHEMA_SNAPSHOT
        assert snap['loops']['factory']['status'] == CapabilityStatus.LIVE.value
        assert snap['loops']['lab']['status'] == CapabilityStatus.LIVE.value
        assert snap['loops']['rsi']['status'] == CapabilityStatus.LIVE.value
        assert snap['kpi']['factory']['tlc_pass_rate'] == 1.0
        assert snap['kpi']['lab']['reported_valid_count'] == 1
        assert snap['kpi']['lab']['diagnosis_requests'] == 1
        assert snap['kpi']['rsi']['autonomy_level'] == 'A1'
        assert snap['kpi']['rsi']['pending_approvals'] == 1
        assert snap['kpi']['rsi']['codex_tokens_remaining'] == 42000
        assert len(snap['connections']) == 7
        assert len(snap['slots']) == 6
        assert snap['kpi']['ie_per_hour']['window_1h']['delivered_count'] >= 1
        assert any(h.get('Authorization') == f'Bearer {lab_token}' for h in lab_headers)

        # 2. Cross-loop lineage lookup by every anchor type
        for ref in (intent_id, plan_id, run_id, req_id, release_digest[:12], report_sha):
            lin_resp = client.get(f'/api/factory/cockpit/lineage/{ref}')
            assert lin_resp.status_code == 200, f'Lineage lookup failed for {ref}'
            lin = lin_resp.json()
            assert lin['schema'] == SCHEMA_LINEAGE
            assert lin['intent_run_id'] == intent_id
            assert lin['plan_id'] == plan_id
            assert lin['scheduler_run_id'] == run_id
            assert len(lin['lab_requests']) == 1
            assert len(lin['rsi_handoffs']) == 1
            assert len(lin['diagnoses']) == 1
            assert len(lin['timeline']) >= 5

        # 3. Lab requests list & detail (including rendered markdown)
        lab_list_resp = client.get('/api/factory/cockpit/lab/requests')
        assert lab_list_resp.status_code == 200
        assert lab_list_resp.json()['requests'][0]['request_id'] == req_id

        lab_detail_resp = client.get(f'/api/factory/cockpit/lab/requests/{req_id}')
        assert lab_detail_resp.status_code == 200
        detail = lab_detail_resp.json()
        assert detail['request_id'] == req_id
        assert detail['state'] == 'reported'
        assert detail['admission']['admission_id'] == 'adm-001'
        assert len(detail['diagnoses']) == 1
        assert isinstance(detail['report_markdown'], str) and 'Summary and scope' in detail['report_markdown']

        # 4. Custody export & archive download
        origin_headers = {'Origin': 'http://127.0.0.1:5175'}
        export_resp = client.post(
            f'/api/factory/cockpit/lab/requests/{req_id}/export-custody',
            headers=origin_headers,
        )
        assert export_resp.status_code == 200, export_resp.text
        exported = export_resp.json()
        assert exported['request_id'] == req_id
        assert exported['valid'] is True
        assert 'receipt.json' in exported['files']
        assert 'report.md' in exported['files']
        dl_resp = client.get(exported['download_url'])
        assert dl_resp.status_code == 200
        with tarfile.open(fileobj=io.BytesIO(dl_resp.content), mode='r:gz') as tar:
            names = tar.getnames()
            assert f'{req_id}/receipt.json' in names
            assert f'{req_id}/report.md' in names

        # 5. RSI status, run evidence, and orchestration proxy
        rsi_st_resp = client.get('/api/factory/cockpit/rsi/status')
        assert rsi_st_resp.status_code == 200
        assert rsi_st_resp.json()['operator_configured'] is True

        ev_resp = client.get(f'/api/factory/cockpit/rsi/run-evidence/{run_id}')
        assert ev_resp.status_code == 200
        assert ev_resp.json()['status'] == CapabilityStatus.LIVE.value

        orch_payload = {
            'action': 'reply',
            'expected': None,
            'key': 'diag-001',
            'kind': 'fix',
            'approval': 'f' * 64,
            'text': 'approve',
        }
        orch_resp = client.post(
            '/api/factory/cockpit/rsi/orchestration',
            json=orch_payload,
            headers=origin_headers,
        )
        assert orch_resp.status_code == 200, orch_resp.text
        assert orch_resp.json()['ok'] is True
        assert len(rsi_controls) == 1
        assert rsi_controls[0]['origin'] == rsi_server.url
        assert rsi_controls[0]['body']['action'] == 'reply'

        # 6. Strict zero-leak check across all responses (tokens & host paths must NEVER appear)
        for resp in (snap_resp, lab_list_resp, lab_detail_resp, export_resp, rsi_st_resp, ev_resp, orch_resp):
            body_text = resp.text
            assert lab_token not in body_text
            assert rsi_token not in body_text
            assert str(tmp_path) not in body_text


def test_laptop_rsi_reads_published_status_only(monkeypatch):
    base = 'https://factory.example/lab'
    route = '/api/factory/cockpit/rsi/status'
    upstream = {
        'status': 'live', 'source': 'rsi_cockpit_http', 'degraded_reason': None, 'operator_configured': True,
        'summary': {'diagnosis_count': 1, 'handoff_count': 0, 'pending_approvals': 0},
        'diagnoses': [{'diagnosis_key': 'diag-1', 'summary': 'Decode stalled'}], 'report_handoffs': [],
        'raw_status': {'plannerAdmissions': [{'summary': 'Reuse a tested plan'}]},
    }
    forwarded = []

    def read(url, method, path, *, headers, timeout, max_bytes):
        assert (url, method, path) == (base, 'GET', route)
        assert headers == {'X-Factory-RSI-Read': '1'}
        forwarded.append(headers)
        return 200, upstream

    monkeypatch.setenv('RSI_COCKPIT_READ_URL', base)
    monkeypatch.setattr('jiuwenswarm.factory.cockpit_adapters._http_json', read)
    app = FastAPI()
    attach_cockpit_routes(app, rsi_adapter=RsiBridgeAdapter(cockpit_url='', operator_token='private-token'))
    client = TestClient(app)
    for state, source in [('live', 'rsi_cockpit_http'), ('degraded_file_fallback', 'rsi_operations_dir'),
                          ('degraded_offline', 'none')]:
        upstream.update(status=state, source=source)
        assert client.get(route).json() == {**upstream, 'operator_configured': False}

    assert client.get(route, headers=forwarded[-1]).status_code == 508
    assert client.get('/api/factory/cockpit/rsi/run-evidence/run-1').status_code == 403
    assert client.post('/api/factory/cockpit/rsi/orchestration', json={'action': 'start'},
                       headers={'Origin': 'http://testserver'}).status_code == 403
    assert len(forwarded) == 3

    upstream.update(status='live', source='rsi_cockpit_http', diagnoses=['invalid row'])
    result = client.get(route).json()
    assert result['status'] == 'degraded_offline' and result['diagnoses'] == []
    assert 'invalid RSI status' in result['degraded_reason']

    def disconnected(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr('jiuwenswarm.factory.cockpit_adapters._http_json', disconnected)
    result = client.get(route).json()
    assert result['status'] == 'degraded_offline' and not result['operator_configured']
    assert 'RSI_COCKPIT_READ_URL' in result['degraded_reason']

    monkeypatch.setenv('RSI_COCKPIT_READ_URL', '/')
    result = RsiBridgeAdapter(cockpit_url='').get_status()
    assert 'RSI_COCKPIT_READ_URL' in result['degraded_reason']


def test_cockpit_full_offline_and_partial_file_fallback(tmp_path, monkeypatch):
    # Ensure env vars don't point to external services during offline test
    for var in (
        'FACTORY_LAB_MANAGER_URL',
        'FACTORY_LAB_MAILBOX',
        'FACTORY_LAB_TOKEN',
        'FACTORY_LAB_TOKEN_FILE',
        'RSI_COCKPIT_URL',
        'RSI_OPERATOR_TOKEN',
        'RSI_OPERATOR_TOKEN_FILE',
        'RSI_OPERATIONS_DIR',
    ):
        monkeypatch.delenv(var, raising=False)

    # 1. Complete offline (Mac local dev with no Lab or RSI)
    app_off = FastAPI()
    attach_cockpit_routes(
        app_off,
        intent_service=_StubIntentService([]),
        planner_service=_StubPlannerService([]),
        scheduler_service=_StubSchedulerService([], homes=[]),
        lab_adapter=LabBridgeAdapter(manager_url='http://127.0.0.1:1', timeout=0.3),
        rsi_adapter=RsiBridgeAdapter(cockpit_url='http://127.0.0.1:1', timeout=0.3),
    )
    client_off = TestClient(app_off)
    snap_off = client_off.get('/api/factory/cockpit/snapshot')
    assert snap_off.status_code == 200
    body_off = snap_off.json()
    assert body_off['loops']['factory']['status'] == CapabilityStatus.LIVE.value
    assert body_off['loops']['lab']['status'] == CapabilityStatus.DEGRADED_OFFLINE.value
    assert body_off['loops']['rsi']['status'] == CapabilityStatus.DEGRADED_OFFLINE.value
    assert client_off.get('/api/factory/cockpit/rsi/status').json()['status'] == CapabilityStatus.DEGRADED_OFFLINE.value
    assert client_off.get('/api/factory/cockpit/lab/requests').json()['status'] == CapabilityStatus.DEGRADED_OFFLINE.value

    # 2. Partial file fallback: offline HTTP -> local Mailbox dir + local RSI_OPERATIONS_DIR/view/*.json
    mb_dir = tmp_path / 'local-mailbox'
    mb = lab_mailbox.Mailbox(mb_dir)
    req_id = 'labreq-' + '2' * 24
    mb.open_request(req_id, {
        'schema': 'factory.lab-package/1',
        'package_id': 'pkg-local',
        'origin': {'task_id': 'local-task', 'run_id': 'run-local'},
        'release': {'digest': 'a' * 64},
    })
    mb.post(req_id, 'factory', 'request', {'note': 'queued locally'})

    rsi_ops = tmp_path / 'rsi-ops'
    (rsi_ops / 'view').mkdir(parents=True)
    (rsi_ops / 'sessions').mkdir(parents=True)
    (rsi_ops / 'view' / 'status.json').write_text(
        json.dumps({'autonomy_level': 'A1', 'mode': 'Manual', 'orchestration': {'started': True}}),
        encoding='utf-8',
    )
    (rsi_ops / 'sessions' / 'run-local.jsonl').write_text(
        json.dumps({'event': 'diagnosis', 'finding': 'cached fallback'}) + '\n',
        encoding='utf-8',
    )

    app_fb = FastAPI()
    attach_cockpit_routes(
        app_fb,
        intent_service=_StubIntentService([]),
        planner_service=_StubPlannerService([]),
        scheduler_service=_StubSchedulerService([], homes=[]),
        lab_adapter=LabBridgeAdapter(manager_url='http://127.0.0.1:1', mailbox_dir=mb_dir, timeout=0.3),
        rsi_adapter=RsiBridgeAdapter(cockpit_url='http://127.0.0.1:1', operations_dir=rsi_ops, timeout=0.3),
    )
    client_fb = TestClient(app_fb)
    snap_fb = client_fb.get('/api/factory/cockpit/snapshot').json()
    assert snap_fb['loops']['lab']['status'] == CapabilityStatus.DEGRADED_FILE_FALLBACK.value
    assert snap_fb['loops']['lab']['source'] == 'local_mailbox'
    assert snap_fb['loops']['lab']['summary']['queue_depth'] == 1
    assert snap_fb['loops']['rsi']['status'] == CapabilityStatus.DEGRADED_FILE_FALLBACK.value
    assert snap_fb['loops']['rsi']['source'] == 'rsi_operations_dir'

    ev_fb = client_fb.get('/api/factory/cockpit/rsi/run-evidence/run-local')
    assert ev_fb.status_code == 200
    assert ev_fb.json()['status'] == CapabilityStatus.DEGRADED_FILE_FALLBACK.value
    assert ev_fb.json()['evidence']['entries'][0]['finding'] == 'cached fallback'


def test_multi_delivery_ie_per_hour_and_extension_slots_and_security(tmp_path):
    now = 1_765_000_000.0
    deliveries = [
        build_delivery_record(
            delivery_id='run1:deliver_1', node_id='deliver_1', candidate_id='C1',
            run_id='run1', delivered_at=now - 600, valid=True, verdict='pass',
        ),
        build_delivery_record(
            delivery_id='run1:deliver_2', node_id='deliver_2', candidate_id='C2',
            run_id='run1', delivered_at=now - 1200, valid=False, verdict='fail',
        ),
        build_delivery_record(
            delivery_id='run1:deliver_3', node_id='deliver_3', candidate_id='C3',
            run_id='run1', delivered_at=now - 5 * 3600, valid=True, verdict='pass',
        ),
    ]
    ie = compute_ie_per_hour(deliveries, now_ts=now)
    assert ie['window_1h']['delivered_count'] == 2
    assert ie['window_1h']['valid_count'] == 1
    assert ie['window_1h']['ie_per_hour'] == 2.0
    assert ie['window_24h']['delivered_count'] == 3
    assert ie['window_24h']['valid_count'] == 2
    assert ie['window_24h']['winning_count'] == 2
    assert ie['multi_delivery_runs'] == 1

    # Slots contract & dynamic promotion + security gates
    registry = SlotRegistry()
    rsi_token = 'c' * 64
    rsi_server, _ = _start_mock_rsi_server(
        rsi_token,
        {'autonomy_level': 'A1'},
        {},
        conflict_error='Mode changed. Refresh and retry.',
    )

    with rsi_server:
        app = FastAPI()
        attach_cockpit_routes(
            app,
            slot_registry=registry,
            lab_adapter=LabBridgeAdapter(manager_url='', mailbox_dir=tmp_path / 'missing'),
            rsi_adapter=RsiBridgeAdapter(cockpit_url=rsi_server.url, operator_token=rsi_token),
        )
        client = TestClient(app)

        slots_resp = client.get('/api/factory/cockpit/slots')
        assert slots_resp.status_code == 200
        slots_body = slots_resp.json()
        assert slots_body['schema'] == SCHEMA_SLOTS
        assert slots_body['count'] == 6
        expected_ids = {
            'factory.multi_delivery_feed',
            'lab.autonomous_daemon',
            'lab.general_benchmark_validator',
            'rsi.approved_fix_to_iteration',
            'rsi.a2_a4_factory_writeback',
            'rsi.diagnosis_reply_to_lab',
        }
        assert {s['id'] for s in slots_body['slots']} == expected_ids

        # Planned slot invocation returns standardized 501
        ok_origin = {'Origin': 'http://127.0.0.1:5175'}
        res_501 = client.post(
            '/api/factory/cockpit/slots/rsi.a2_a4_factory_writeback/invoke',
            json={'action': 'create_child'},
            headers=ok_origin,
        )
        assert res_501.status_code == 501
        body_501 = res_501.json()
        assert body_501['schema'] == SCHEMA_SLOT_RESULT
        assert body_501['implemented'] is False
        assert body_501['status'] == CapabilityStatus.PLANNED_SLOT.value
        assert body_501['contract_schema'] == 'software-factory-rsi/factory-writeback/1'
        assert len(body_501['prerequisites']) >= 1

        # Unknown slot returns 404
        assert client.post('/api/factory/cockpit/slots/unknown.slot/invoke', json={}, headers=ok_origin).status_code == 404

        # Promoting a slot dynamically makes it immediately invocable
        registry.register_handler(
            'factory.multi_delivery_feed',
            lambda payload, _ctx: {'accepted_candidates': payload.get('candidates', [])},
        )
        res_200 = client.post(
            '/api/factory/cockpit/slots/factory.multi_delivery_feed/invoke',
            json={'candidates': ['C1', 'C2']},
            headers=ok_origin,
        )
        assert res_200.status_code == 200
        assert res_200.json()['implemented'] is True
        assert res_200.json()['result']['accepted_candidates'] == ['C1', 'C2']

        # Upstream 409 conflict on RSI orchestration passes through without leaking token
        conflict_resp = client.post(
            '/api/factory/cockpit/rsi/orchestration',
            json={'action': 'mode', 'expected': None, 'mode': 'Manual', 'modeVersion': 'v1'},
            headers=ok_origin,
        )
        assert conflict_resp.status_code == 409
        assert rsi_token not in conflict_resp.text

        # Bad Origin rejected with 403 on all POST routes
        bad_origin = {'Origin': 'https://evil.example'}
        assert client.post('/api/factory/cockpit/slots/rsi.a2_a4_factory_writeback/invoke', json={}, headers=bad_origin).status_code == 403
        assert client.post('/api/factory/cockpit/rsi/orchestration', json={'action': 'start'}, headers=bad_origin).status_code == 403
        assert client.post('/api/factory/cockpit/lab/requests/labreq-1111111111111111/export-custody', headers=bad_origin).status_code == 403

        # Invalid / path traversal IDs rejected
        assert client.get('/api/factory/cockpit/lineage/..%2Fetc%2Fpasswd').status_code in {400, 404}
        assert client.get('/api/factory/cockpit/lab/custody/..%2Fsecret/download').status_code in {400, 404}
        assert client.get('/api/factory/cockpit/rsi/run-evidence/..%2Fsecret').status_code in {400, 404}


def test_web_channel_app_mounts_cockpit_routes(monkeypatch):
    from jiuwenswarm.gateway.channel_manager.web import production_studio

    monkeypatch.setattr(production_studio, "settings", lambda: None)
    from jiuwenswarm.gateway.channel_manager.web import web_channel_app

    class _DummyChannel:
        container_file_client = None

    app = FastAPI()
    web_channel_app.register_http_routes(app, _DummyChannel())
    paths = {getattr(route, 'path', None) for route in app.routes}
    expected = {
        '/api/factory/cockpit/snapshot',
        '/api/factory/cockpit/lineage/{ref_id}',
        '/api/factory/cockpit/lab/requests',
        '/api/factory/cockpit/lab/requests/{req_id}',
        '/api/factory/cockpit/lab/requests/{req_id}/export-custody',
        '/api/factory/cockpit/lab/custody/{export_id}/download',
        '/api/factory/cockpit/rsi/status',
        '/api/factory/cockpit/rsi/run-evidence/{run_id}',
        '/api/factory/cockpit/rsi/orchestration',
        '/api/factory/cockpit/slots',
        '/api/factory/cockpit/slots/{slot_id}/invoke',
    }
    assert expected <= paths
    assert isinstance(app.state.factory_cockpit_service, FactoryCockpitService)


def test_live_benchmark_series_roofline_guard_block_rebound_and_honest_unmeasured():
    now = time.time()
    d1 = build_delivery_record(
        delivery_id='run-1:deliver',
        task_id='mimo-mxfp4-spark',
        run_id='run-1',
        plan_id='plan-1',
        intent_run_id='intent-1',
        delivered_at=now - 3600,
        release_digest='sha256:' + 'a' * 64,
        lab_request_id='labreq-0001',
        lab_state='reported',
        report_sha256='1' * 64,
        verdict='pass',
        valid=True,
        metrics={
            'decode_tokens_per_second': 33.4,
            'client_ttft_ms': 210.0,
            'sampled_peak_memory_bytes': int(106.1 * (1024 ** 3)),
            'bit_exact_parity': 'Bit-Exact',
            'p99_tail_latency_ms': 31.2,
        },
    )
    d2 = build_delivery_record(
        delivery_id='run-2:deliver',
        task_id='mimo-mxfp4-spark',
        run_id='run-2',
        plan_id='plan-2',
        intent_run_id='intent-2',
        delivered_at=now - 2400,
        release_digest='sha256:' + 'b' * 64,
        lab_request_id='labreq-0002',
        lab_state='reported',
        report_sha256='2' * 64,
        verdict='blocked',
        valid=False,
        metrics={
            'decode_tokens_per_second': 42.2,
            'client_ttft_ms': 188.0,
            'cgroup_peak_memory_bytes': int(114.2 * (1024 ** 3)),
            'bit_exact_parity': True,
            'p99_tail_latency_ms': 34.5,
        },
    )
    d3 = build_delivery_record(
        delivery_id='run-3:deliver',
        task_id='mimo-mxfp4-spark',
        run_id='run-3',
        plan_id='plan-3',
        intent_run_id='intent-3',
        delivered_at=now - 1200,
        release_digest='sha256:' + 'c' * 64,
        lab_request_id='labreq-0003',
        lab_state='reported',
        report_sha256='3' * 64,
        verdict='pass',
        valid=True,
        metrics={
            'decode_tokens_per_second': 48.2,
            'client_ttft_ms': 123.0,
            'sampled_peak_memory_gib': 101.4,
            'bit_exact_parity': 'Bit-Exact',
            'p99_tail_latency_ms': 18.4,
        },
    )
    # In-flight delivery awaiting Lab hardware verdict (zero fabricated scores)
    d4 = build_delivery_record(
        delivery_id='run-4:deliver',
        task_id='mimo-mxfp4-spark',
        run_id='run-4',
        plan_id='plan-4',
        intent_run_id='intent-4',
        delivered_at=now - 60,
        release_digest='sha256:' + 'd' * 64,
        lab_request_id='labreq-0004',
        lab_state='running',
        metrics={},
    )

    bench = build_live_benchmark_series(
        deliveries=[d3, d1, d4, d2],  # intentionally unsorted to verify chronological sorting
        lab_requests=[],
        rsi_diagnoses=[{'diagnosis_key': 'diag-001', 'request_id': 'labreq-0002', 'summary': 'Prefetch thrashing'}],
    )

    assert bench['schema'] == SCHEMA_LIVE_BENCHMARK
    assert bench['roofline']['score_pct'] == 100.0
    assert bench['measured_count'] == 3
    assert bench['in_flight_count'] == 1
    assert len(bench['series']) == 4

    s1, s2, s3, s4 = bench['series']
    assert s1['generation_label'] == 'Gen #01'
    assert s1['status'] == 'baseline'
    assert s1['measured'] is True
    assert s1['guard_passed'] is True
    assert 0 < s1['composite_pct'] < 100

    assert s2['generation_label'] == 'Gen #02'
    assert s2['status'] == 'guard_blocked'
    assert s2['guard_passed'] is False
    assert s2['dimensions']['mem']['guard_failed'] is True
    assert s2['rsi_driver']['diagnosis_key'] == 'diag-001'

    assert s3['generation_label'] == 'Gen #03'
    assert s3['status'] == 'live_peak'
    assert s3['direction'] == 'up'
    assert s3['composite_pct'] > s1['composite_pct']
    assert s3['headroom_pct'] == round(100.0 - s3['composite_pct'], 1)

    assert s4['generation_label'] == 'Gen #04'
    assert s4['measured'] is False
    assert s4['status'] == 'running'
    assert s4['composite_pct'] is None
    assert s4['dimensions']['decode']['measured'] is False
    assert s4['dimensions']['decode']['raw_display'] == 'N/A (unmeasured)'

    # Latest scorecard reflects latest measured point (s3), not unmeasured in-flight s4
    assert bench['latest_scorecard']['generation_label'] == 'Gen #03'
    assert bench['latest_scorecard']['composite_pct'] == s3['composite_pct']
    assert bench['latest_scorecard']['measured_dimension_count'] == 5

    # Partial metrics remain honestly unmeasured rather than fabricated
    partial = build_delivery_record(
        delivery_id='run-partial:deliver',
        lab_request_id='labreq-partial',
        lab_state='reported',
        report_sha256='9' * 64,
        valid=True,
        metrics={'decode_tokens_per_second': 41.1},
    )
    partial_bench = build_live_benchmark_series(deliveries=[partial])
    pt = partial_bench['series'][0]
    assert pt['measured'] is True
    assert pt['dimensions']['decode']['measured'] is True
    assert pt['dimensions']['ttft']['measured'] is False
    assert pt['dimensions']['mem']['measured'] is False
    assert partial_bench['latest_scorecard']['measured_dimension_count'] == 1

    # Verify _extract_metrics_from_report prefers candidate arm & extracts cgroup_peak_memory_bytes
    extracted = _extract_metrics_from_report({
        'cgroup_peak_memory_bytes': 1024 ** 3 * 100,
        'results': [
            {'arm': 'reference', 'metric': 'decode_tokens_per_second', 'value': 33.4},
            {'arm': 'candidate', 'metric': 'decode_tokens_per_second', 'value': 48.2},
        ],
    })
    assert extracted['reference:decode_tokens_per_second'] == 33.4
    assert extracted['candidate:decode_tokens_per_second'] == 48.2
    assert extracted['decode_tokens_per_second'] == 48.2
    assert extracted['cgroup_peak_memory_bytes'] == 1024 ** 3 * 100

    # Verify snapshot exposes kpi.factory.delivery_count, sealed_release_count, and live_benchmark
    snap = build_cockpit_snapshot(
        factory_loop={'status': 'live', 'summary': {}},
        lab_loop={'status': 'live', 'summary': {}, 'requests': []},
        rsi_loop={'status': 'live', 'summary': {}, 'diagnoses': []},
        deliveries=[d1, d2, d3, d4],
        lineages=[],
        slots=[],
        now_ts=now,
    )
    assert snap['kpi']['factory']['delivery_count'] == 4
    assert snap['kpi']['factory']['sealed_release_count'] == 4
    assert snap['live_benchmark']['measured_count'] == 3
    assert snap['live_benchmark']['in_flight_count'] == 1


def test_lab_bridge_role_split_fields_and_diagnosis_inbox(tmp_path: Path):
    adapter = LabBridgeAdapter(mailbox_dir=tmp_path)
    pkg = {
        'package_id': 'pkg-day3-001',
        'origin': {'task_id': 'mimo-mxfp4-spark', 'run_id': 'a' * 24, 'node_id': 'deliver'},
        'release': {'digest': 'sha256:' + 'e' * 64},
        'lab_task': {'lab_task_id': 'lt-1', 'constraints': {'lab_profile': 'hw/dgx-spark'}},
        'created': '2026-12-09T10:00:00Z',
    }
    report_body = {
        'request_id': 'labreq-day3000000000001',
        'package_id': 'pkg-day3-001',
        'lab_task_id': 'lt-1',
        'outcome': 'ok',
        'verdict': 'pass',
        'admission': {'ok': True, 'profile': 'hw/dgx-spark'},
        'results': [
            {'arm': 'reference', 'metric': 'decode_tokens_per_second', 'value': 33.4},
            {'arm': 'candidate', 'metric': 'decode_tokens_per_second', 'value': 48.2},
        ],
    }
    messages = [
        {'id': 'factory-000001', 'sender': 'factory', 'seq': 1, 'type': 'request', 'body': {}, 'at': '2026-12-09T10:00:01Z'},
        {
            'id': 'lab-000001',
            'sender': 'lab',
            'seq': 1,
            'type': 'accepted',
            'body': {'lab': {'name': 'spark-gb10-01', 'profile': 'hw/dgx-spark'}},
            'at': '2026-12-09T10:00:05Z',
        },
        {
            'id': 'lab-000002',
            'sender': 'lab',
            'seq': 2,
            'type': 'report',
            'body': report_body,
            'at': '2026-12-09T10:02:00Z',
        },
        {
            'id': 'lab-000003',
            'sender': 'lab',
            'seq': 3,
            'type': 'request_diagnosis',
            'body': {
                'run_id': 'a' * 24,
                'report_sha256': '1' * 64,
                'question': 'Why did cold-start P99 spike on request #1?',
            },
            'at': '2026-12-09T10:02:10Z',
        },
    ]

    thread = lab_mailbox.fold('labreq-day3000000000001', messages, [])
    inbox = lab_mailbox.diagnosis_inbox(thread, 0)
    diags = list(inbox.get('requests') or [])
    summary = adapter._summarize_thread(
        'labreq-day3000000000001',
        pkg,
        thread,
        diags,
        source='local_mailbox',
        custody_available=True,
    )

    assert summary['accepted_by'] == 'spark-gb10-01'
    assert summary['accepted_profile'] == 'hw/dgx-spark'
    assert summary['admission_ok'] is True
    assert summary['manager_verified'] is True
    assert summary['invalid_count'] == 0
    assert summary['ignored_count'] == 0
    assert summary['diagnosis_count'] == 1
    assert summary['diagnosis_ids'] == ['lab-000003']
    assert summary['latest_diagnosis_question'] == 'Why did cold-start P99 spike on request #1?'
    # Raw mailbox thread preserves PR #105 security boundary (valid stays None until origin custody check)
    assert summary['valid'] is None

    # Failed admission + invalid message marks admission_ok=False and manager_verified=False
    bad_report_msgs = [
        messages[0],
        messages[1],
        {
            'id': 'lab-000002',
            'sender': 'lab',
            'seq': 2,
            'type': 'report',
            'body': {'outcome': 'failed', 'admission': {'status': 'rejected', 'errors': ['swap>0']}},
            'at': '2026-12-09T10:02:00Z',
        },
    ]
    bad_thread = lab_mailbox.fold('labreq-day3000000000002', bad_report_msgs, [{'file': 'corrupt.json'}])
    bad_summary = adapter._summarize_thread(
        'labreq-day3000000000002',
        pkg,
        bad_thread,
        [],
        source='local_mailbox',
    )
    assert bad_summary['admission_ok'] is False
    assert bad_summary['manager_verified'] is False
    assert bad_summary['invalid_count'] == 1


def test_rsi_bridge_real_status_json_schema_proxy_approval_and_missing_token(tmp_path: Path):
    """Day 4: verify RsiBridgeAdapter parses real :19207/status.json payloads, proxies approvals, and enforces token rules."""
    rsi_token = 'b' * 64
    approval_hash = 'c' * 64
    received_controls: list[dict] = []

    class _RealRsiHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == '/status.json':
                is_op = self.headers.get('X-RSI-Operator') == rsi_token
                body = {
                    'operator': is_op,
                    'labDiagnosis': {'requested': 2, 'completed': 1},
                    'observe': {
                        'decision': 'Recommend diagnosis',
                        'eligible': 1,
                        'requested': 1,
                        'diagnosis': 'The Lab Manager requested diagnosis. The orchestrator is waiting for Manual approval.',
                    },
                    'orchestration': {
                        'state': 'Waiting for operator approval.',
                        'mode': 'Manual',
                        'started': True,
                        'modeVersion': 'mv-42',
                        'pending': {
                            'kind': 'diagnosis',
                            'key': 'diag-day4-001',
                            'approval': approval_hash,
                            'runId': 'run-day4-001',
                            'message': 'Cold-start P99 spike linked to warm-up prefix eviction.',
                            'evidence': ['7' * 64],
                        },
                        'logs': [{'at': '2026-12-09T10:15:00Z', 'message': 'Lab Manager requested a read-only diagnosis.'}],
                    },
                    'usage': {
                        'level': 'A1',
                        'ready': True,
                        'allowance': {'id': 'al-1', 'active': True, 'tokens': 50000, 'used': 8200, 'expires': '2026-12-16T00:00:00Z'},
                        'tokens': 8200,
                        'modelCalls': 11,
                        'workers': [{'role': 'Observer', 'count': 1}, {'role': 'Orchestrator', 'count': 1}],
                    },
                    'sources': {'observers': 2, 'polling': 2, 'studios': 1, 'monitoredRuns': 5, 'failedRuns': 1},
                    'map': {'files': 48, 'findings': 12, 'gaps': 0, 'operations': 3, 'verified': 3},
                    'reportHandoff': {'total': 2, 'counts': {'assessed': 1, 'observed': 1}},
                    'operatorReportHandoff': {
                        'items': [
                            {
                                'status': 'assessed',
                                'runId': 'run-day4-001',
                                'requestId': 'labreq-day4-1',
                                'receiptSha256': '9' * 64,
                                'reportSha256': '7' * 64,
                            }
                        ]
                    },
                }
                raw = json.dumps(body).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            if self.path == '/operator/orchestration':
                if self.headers.get('X-RSI-Operator') != rsi_token:
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get('Content-Length') or 0)
                payload = json.loads(self.rfile.read(length).decode('utf-8'))
                received_controls.append(payload)
                raw = json.dumps({'ok': True, 'echo': payload['action']}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    with _MockServer(_RealRsiHandler) as srv:
        adapter = RsiBridgeAdapter(cockpit_url=srv.url, operator_token=rsi_token)
        status = adapter.get_status()
        assert status['status'] == CapabilityStatus.LIVE.value
        assert status['operator_configured'] is True
        s = status['summary']
        assert s['autonomy_level'] == 'A1'
        assert s['mode'] == 'Manual'
        assert s['mode_version'] == 'mv-42'
        assert s['started'] is True
        assert s['pending_approvals'] == 1
        assert s['codex_tokens_total'] == 50000
        assert s['codex_tokens_used'] == 8200
        assert s['codex_tokens_remaining'] == 41800
        assert s['model_calls'] == 11
        assert s['active_workers'] == 2
        assert s['handoff_count'] == 1
        assert s['diagnosis_count'] == 2
        assert s['polling_observers'] == 2
        assert s['map_files'] == 48
        assert len(status['report_handoffs']) == 1
        assert rsi_token not in json.dumps(status)

        # Proxy approve reply via FastAPI route with valid Origin
        app = FastAPI()
        attach_cockpit_routes(app, rsi_adapter=adapter)
        client = TestClient(app)
        ok_origin = {'Origin': 'http://testserver'}
        resp = client.post(
            '/api/factory/cockpit/rsi/orchestration',
            json={
                'action': 'reply',
                'expected': 'mv-42',
                'key': 'diag-day4-001',
                'kind': 'diagnosis',
                'approval': approval_hash,
                'text': 'approve',
            },
            headers=ok_origin,
        )
        assert resp.status_code == 200
        assert resp.json()['ok'] is True
        assert received_controls[-1]['action'] == 'reply'
        assert received_controls[-1]['text'] == 'approve'
        assert rsi_token not in resp.text

        # Missing operator token returns 403 without reaching upstream
        no_tok_app = FastAPI()
        attach_cockpit_routes(no_tok_app, rsi_adapter=RsiBridgeAdapter(cockpit_url=srv.url, operator_token=''))
        no_tok_client = TestClient(no_tok_app)
        resp_403 = no_tok_client.post(
            '/api/factory/cockpit/rsi/orchestration',
            json={'action': 'start', 'expected': None, 'mode': 'Manual', 'modeVersion': 'mv-1', 'tokens': 50000, 'days': 7},
            headers=ok_origin,
        )
        assert resp_403.status_code == 403


def test_day5_nspark_lab_gateway_19220_simulated_null_honesty_and_backend_seams(tmp_path: Path):
    """Day 5: verify read-only wiring to :19220 lab_loop_manager endpoints, simulated=null honesty, report_valid vs outcome, and backend_seams."""
    lab_token = 'factory_gateway_secret_' + 'f' * 24
    req_blocked = 'labreq-' + '3' * 24
    pkg_blocked = {
        'schema': 'factory.lab-package/1',
        'package_id': 'pkg-gen03',
        'origin': {'task_id': 'mimo-mxfp4-spark-improve', 'run_id': 'run-spark-003', 'node_id': 'deliver'},
        'release': {'digest': 'sha256:' + 'c' * 64},
        'contract': {'id': 'mimo-mxfp4-spark-improve', 'document': {'target': {'profile': 'spark-gb10'}}},
    }
    report_blocked = {
        'schema': 'factory.lab-report/1',
        'request_id': req_blocked,
        'package_id': 'pkg-gen03',
        'report_valid': True,
        'outcome': 'failed',
        'target_id': 'tpc-spark-001',
        'hardware': 'gn100-730a/spark-gb10',
        'admission': {'decision': 'admitted'},
        'results': [
            {
                'id': 'decode_tokens_per_second',
                'unified_metric': 'decode_rate',
                'arm': 'candidate',
                'value': 42.2,
                'unit': 'tokens/s',
                'measurement_status': 'measured',
            },
            {
                'id': 'client_ttft_ms',
                'unified_metric': 'ttft',
                'arm': 'candidate',
                'value': 188.0,
                'unit': 'ms',
                'measurement_status': 'measured',
            },
            {
                'id': 'p99_tail_latency_ms',
                'arm': 'candidate',
                'value': None,
                'unit': 'ms',
                'measurement_status': 'simulated',
            },
        ],
        'checks': [
            {'id': 'c-mem', 'verdict': 'fail', 'observed_gib': 114.2},
            {'id': 'bit_exact_parity', 'verdict': 'pass'},
        ],
    }

    class _MockNSparkGateway(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _send(self, code: int, body: dict):
            raw = json.dumps(body).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            path = self.path.split('?')[0]
            if path == '/v1/health':
                return self._send(200, {
                    'format': 'factory.lab-mailbox/1',
                    'role': 'factory',
                    'gateway': 'multi-target',
                    'factory_home': str(tmp_path / 'private-lab-home'),
                    'enabled_targets': ['tpc-spark-001'],
                    'all_targets_ready': True,
                })
            if path == '/v1/requests':
                return self._send(200, {'requests': [{'request_id': req_blocked, 'target_id': 'tpc-spark-001'}]})
            if path == f'/v1/requests/{req_blocked}/package':
                return self._send(200, pkg_blocked)
            if path == f'/v1/requests/{req_blocked}/messages':
                return self._send(200, {
                    'messages': [
                        {'id': 'factory-000001', 'seq': 1, 'sender': 'factory', 'type': 'request', 'request_id': req_blocked, 'body': {'package_id': 'pkg-gen03'}, 'at': '2026-12-09T11:59:00Z'},
                        {'id': 'lab-000001', 'seq': 1, 'sender': 'lab', 'type': 'accepted', 'request_id': req_blocked, 'body': {'lab': {'name': 'tpc-spark-001', 'profile': 'spark-gb10'}}, 'at': '2026-12-09T11:59:10Z'},
                        {'id': 'lab-000002', 'seq': 2, 'sender': 'lab', 'type': 'report', 'request_id': req_blocked, 'body': report_blocked, 'at': '2026-12-09T12:00:00Z'},
                    ],
                    'invalid': [],
                })
            if path == f'/v1/requests/{req_blocked}/diagnoses':
                return self._send(200, {
                    'requests': [
                        {'id': 'lab-000002', 'type': 'request_diagnosis', 'body': {'question': 'Memory guard 114.2 GiB > 108.0 GiB'}},
                    ],
                })
            if path == '/v1/queue':
                return self._send(200, {
                    'deliveries': [{'request_id': req_blocked, 'receipt_sequence': 1, 'state': 'reported', 'target_id': 'tpc-spark-001'}],
                    'unavailable_targets': [],
                })
            if path == '/v1/targets':
                return self._send(200, {
                    'schema': 'lab-loop.targets/1',
                    'factory_home': str(tmp_path / 'private-lab-home'),
                    'targets': [
                        {
                            'target_id': 'tpc-spark-001',
                            'team_id': 'core',
                            'profile': 'spark-gb10',
                            'enabled': True,
                            'health': {'reachable': True},
                            'target': {'host': 'gn100-730a', 'profile': 'spark-gb10'},
                            'readiness': {'ready': True, 'advertised': True, 'issues': []},
                        },
                    ],
                })
            if path == '/v1/measurements':
                return self._send(200, {
                    'schema': 'lab-loop.measurements/1',
                    'db_path': str(tmp_path / 'measurement-index.sqlite'),
                    'count': 2,
                    'measurements': [
                        {
                            'id': 'm-mem-1',
                            'unified_metric': 'peak_memory',
                            'original_metric': 'peak_memory',
                            'value': float(114.2 * (1024 ** 3)),
                            'unit': 'bytes',
                            'memory_pool': None,
                            'boundary': 'container_cgroup_memory_peak',
                            'measurement_status': 'measured',
                            'arm': 'candidate',
                            'target_id': 'tpc-spark-001',
                            'hardware': 'gn100-730a/spark-gb10',
                            'outcome': 'failed',
                            'request_id': req_blocked,
                        },
                        {
                            'id': 'm-sim-ignored',
                            'unified_metric': 'whole_request_latency',
                            'original_metric': 'p99_tail_latency_ms',
                            'value': 0.0,
                            'unit': 'ms',
                            'measurement_status': 'simulated',
                            'arm': 'candidate',
                            'request_id': req_blocked,
                        },
                    ],
                })
            if path == '/v1/runs':
                return self._send(200, {
                    'runs': [
                        {
                            'run_id': 'mgr-run-03',
                            'request_id': req_blocked,
                            'target_id': 'tpc-spark-001',
                            'state': 'reported',
                            'outcome': 'failed',
                            'report_valid': True,
                        },
                    ],
                })
            if path == '/v1/retries':
                return self._send(200, {'retries': []})
            return self._send(404, {'error': 'Not found'})

    with _MockServer(_MockNSparkGateway) as gw:
        app = FastAPI()
        attach_cockpit_routes(
            app,
            intent_service=_StubIntentService([]),
            planner_service=_StubPlannerService([]),
            scheduler_service=_StubSchedulerService([], homes=[]),
            lab_adapter=LabBridgeAdapter(manager_url=gw.url, token=lab_token),
            rsi_adapter=RsiBridgeAdapter(cockpit_url='http://127.0.0.1:1', timeout=0.2),
        )
        client = TestClient(app)
        snap_resp = client.get('/api/factory/cockpit/snapshot')
        assert snap_resp.status_code == 200
        snap = snap_resp.json()

        lab_loop = snap['loops']['lab']
        assert lab_loop['status'] == 'live'
        assert lab_loop['source'] == 'lab_loop_gateway'
        assert lab_loop['gateway_capabilities'] == {
            'health': True,
            'requests': True,
            'queue': True,
            'targets': True,
            'measurements': True,
            'runs': True,
            'retries': True,
        }
        assert len(lab_loop['targets']) == 1
        assert lab_loop['targets'][0]['target_id'] == 'tpc-spark-001'
        assert lab_loop['targets'][0]['hardware'] == 'gn100-730a/spark-gb10'
        assert lab_loop['measurement_index']['available'] is True
        assert lab_loop['measurement_index']['measured_row_count'] == 1  # simulated row excluded!

        req_summary = lab_loop['requests'][0]
        assert req_summary['report_valid'] is True
        assert req_summary['outcome'] == 'failed'
        assert req_summary['checks_summary'] == 'checks[c-mem]: fail'
        assert req_summary['target_id'] == 'tpc-spark-001'
        assert req_summary['hardware'] == 'gn100-730a/spark-gb10'
        assert req_summary['valid'] is None  # raw mailbox unverified security boundary preserved

        # Live benchmark reflects :19220 measurement index, blocks >108 GiB guard, and leaves simulated P99 unmeasured!
        bench = snap['live_benchmark']
        assert bench['source'] == 'lab_measurement_index'
        pt = bench['series'][0]
        assert pt['measured'] is True
        assert pt['guard_passed'] is False
        assert pt['status'] == 'guard_blocked'
        assert pt['dimensions']['decode']['measured'] is True
        assert pt['dimensions']['ttft']['measured'] is True
        assert pt['dimensions']['mem']['measured'] is True
        assert pt['dimensions']['mem']['guard_failed'] is True
        assert pt['dimensions']['quality']['measured'] is True
        assert pt['dimensions']['quality']['pct'] == 100.0
        assert pt['dimensions']['p99']['measured'] is False
        assert pt['dimensions']['p99']['pct'] is None
        assert pt['dimensions']['p99']['raw_display'] == 'N/A (unmeasured)'

        # Backend seams matrix accurately reports wired vs pending seams
        seams = {s['id']: s for s in snap['backend_seams']}
        assert seams['lab.gateway_targets_and_index']['status'] == 'live'
        assert seams['lab.gateway_targets_and_index']['wired'] is True
        assert seams['lab.sla_p99_and_parity_metrics']['wired'] is False  # p99 unmeasured -> honestly marked pending!
        assert seams['rsi.approved_fix_to_iteration']['status'] == 'cli_only'
        assert seams['rsi.a2_a4_factory_writeback']['status'] == 'planned_slot'

        # Zero token or host filesystem path leak
        assert lab_token not in snap_resp.text
        assert str(tmp_path) not in snap_resp.text


def test_seams_patch_slots_1_2_3_and_6_end_to_end_and_rsi_advisory_security(tmp_path: Path):
    """Issue #173: verify Slots 1, 2, 3, and 6 live wiring, P99/parity indexing, and scoped RSI advisory security."""
    from deploy.lab_agent.lab_loop_manager import MeasurementIndex
    from jiuwenswarm.factory import lab_http, lab_observed_report
    from jiuwenswarm.factory.cockpit_slots import default_slot_registry

    factory_token = 'factory_tok_173_' + 'a' * 24
    lab_token = 'lab_tok_173_' + 'b' * 24
    rsi_token = 'rsi_tok_173_' + 'c' * 24

    # 1. Start a REAL Lab HTTP server (jiuwenswarm/factory/lab_http.py) with distinct factory/lab/rsi tokens
    mb_dir = tmp_path / 'real-lab-mailbox'
    server = lab_http.MailboxServer(
        ('127.0.0.1', 0),
        lab_mailbox.Mailbox(mb_dir),
        tokens={'factory': factory_token, 'lab': lab_token, 'rsi': rsi_token},
    )
    t_lab = threading.Thread(target=server.serve_forever, daemon=True)
    t_lab.start()
    lab_url = f'http://127.0.0.1:{server.server_address[1]}'

    req_id = 'labreq-' + '7' * 24
    pkg = {
        'schema': 'factory.lab-package/1',
        'package_id': 'pkg-seams-173',
        'origin': {'task_id': 'task-173', 'run_id': 'run-173', 'node_id': 'deliver_1'},
        'release': {'digest': 'e' * 64},
        'lab_task': {'lab_task_id': 'lt-173'},
    }
    report_body = {
        'schema': 'factory.lab-report/1',
        'request_id': req_id,
        'package_id': 'pkg-seams-173',
        'lab_task_id': 'lt-173',
        'outcome': 'passed',
        'verdict': 'pass',
        'report_valid': True,
        'checks': {'bit_exact_parity': True},
        'results': [
            {'arm': 'candidate', 'metric': 'decode_tokens_per_second', 'value': 126.4, 'unit': 'tokens/s', 'measurement_status': 'measured'},
            {'arm': 'candidate', 'metric': 'client_ttft_ms', 'value': 108.5, 'unit': 'ms', 'measurement_status': 'measured'},
            {'arm': 'candidate', 'metric': 'peak_memory', 'value': 101.2 * (1024 ** 3), 'unit': 'bytes', 'measurement_status': 'measured'},
            {'arm': 'candidate', 'metric': 'p99_tail_latency_ms', 'value': 15.8, 'unit': 'ms', 'measurement_status': 'measured'},
            {'arm': 'candidate', 'metric': 'bit_exact_parity', 'value': 1.0, 'unit': 'ratio', 'measurement_status': 'measured'},
        ],
    }

    try:
        mb_factory = lab_http.RemoteMailbox(lab_url, factory_token)
        mb_lab = lab_http.RemoteMailbox(lab_url, lab_token)
        mb_rsi = lab_http.RemoteMailbox(lab_url, rsi_token)

        mb_factory.open_request(req_id, pkg)
        mb_factory.post(req_id, 'factory', 'request', {'package_id': 'pkg-seams-173'})
        mb_lab.post(req_id, 'lab', 'accepted', {'lab': {'name': 'spark-173', 'profile': 'spark-gb10'}})
        report_msg = mb_lab.post(req_id, 'lab', 'report', report_body)
        report_env_sha = hashlib.sha256((lab_mailbox.canonical(report_msg) + '\n').encode('utf-8')).hexdigest()
        mb_lab.post(
            req_id,
            'lab',
            'request_diagnosis',
            {'run_id': 'a' * 24, 'report_sha256': report_env_sha, 'question': 'Verify P99 tail latency headroom'},
        )

        # Verify negative security on real lab_http server: RSI token is STILL blocked from everything except GET /diagnoses and POST diagnosis_advisory
        try:
            mb_rsi.package(req_id)
            raise AssertionError('RSI token must not read package')
        except lab_http.RemoteError as exc:
            assert exc.status == 403
        try:
            mb_rsi.post(req_id, 'rsi', 'report', {'verdict': 'pass'})
            raise AssertionError('RSI token must not post report')
        except lab_http.RemoteError as exc:
            assert exc.status == 403
        try:
            mb_rsi.post(req_id, 'lab', 'diagnosis_advisory', {'diagnosis_key': 'k', 'report_sha256': report_env_sha, 'advisory': 'x'})
            raise AssertionError('RSI token must not spoof sender=lab')
        except lab_http.RemoteError as exc:
            assert exc.status == 403

        # Build a multi-delivery Factory stub + Cockpit app wired to the REAL Lab HTTP server
        class _MultiDeliveryFactoryStub:
            def collect(self):
                now_ts = time.time()
                deliveries = [
                    build_delivery_record(
                        delivery_id='run-173:deliver_1:c1',
                        node_id='deliver_1',
                        candidate_id='C1',
                        task_id='task-173',
                        run_id='run-173',
                        delivered_at=now_ts - 60,
                        release_digest='e' * 64,
                        lab_request_id=req_id,
                        lab_state='reported',
                        report_sha256=report_env_sha,
                        verdict='pass',
                        valid=True,
                    ),
                    build_delivery_record(
                        delivery_id='run-173:deliver_2:c2',
                        node_id='deliver_2',
                        candidate_id='C2',
                        task_id='task-173',
                        run_id='run-173',
                        delivered_at=now_ts - 30,
                        release_digest='f' * 64,
                        lab_request_id='labreq-' + '8' * 24,
                        lab_state='running',
                    ),
                ]
                return {
                    'status': 'live',
                    'source': 'studio_factory_services',
                    'degraded_reason': None,
                    'summary': {'delivery_count': len(deliveries), 'sealed_release_count': 2},
                    'intents': [],
                    'plans': [],
                    'scheduler_runs': [],
                    'deliveries': deliveries,
                    'stored_lab_requests': [],
                }

            def find_store_for_request(self, _rid: str):
                return None

        app = FastAPI()
        service = attach_cockpit_routes(
            app,
            lab_adapter=LabBridgeAdapter(
                manager_url=lab_url,
                token=factory_token,
                rsi_token=rsi_token,
                custody_export_root=tmp_path / 'custody',
            ),
            rsi_adapter=RsiBridgeAdapter(cockpit_url='', operations_dir=tmp_path / 'missing-rsi'),
            slot_registry=default_slot_registry(),
        )
        service.factory_adapter = _MultiDeliveryFactoryStub()
        service.aggregator.factory_adapter = service.factory_adapter
        client = TestClient(app)
        ok_origin = {'Origin': 'http://testserver'}

        # Confirm default slot registry statuses: Slots 1/2/3/6 LIVE; Slots 4/5 untouched
        slots_resp = client.get('/api/factory/cockpit/slots').json()
        by_id = {s['id']: s for s in slots_resp['slots']}
        assert by_id['factory.multi_delivery_feed']['status'] == 'live'
        assert by_id['factory.multi_delivery_feed']['invocable'] is True
        assert by_id['lab.autonomous_daemon']['status'] == 'live'
        assert by_id['lab.general_benchmark_validator']['status'] == 'live'
        assert by_id['rsi.diagnosis_reply_to_lab']['status'] == 'live'
        assert by_id['rsi.approved_fix_to_iteration']['status'] == 'cli_only'
        assert by_id['rsi.a2_a4_factory_writeback']['status'] == 'planned_slot'

        # Slots 4 & 5 still return 501 (packages/software-factory-rsi/ untouched)
        assert client.post('/api/factory/cockpit/slots/rsi.approved_fix_to_iteration/invoke', json={}, headers=ok_origin).status_code == 501
        assert client.post('/api/factory/cockpit/slots/rsi.a2_a4_factory_writeback/invoke', json={}, headers=ok_origin).status_code == 501

        # Slot 1: live multi-delivery feed + IE/h
        s1 = client.post(
            '/api/factory/cockpit/slots/factory.multi_delivery_feed/invoke',
            json={'run_id': 'run-173'},
            headers=ok_origin,
        )
        assert s1.status_code == 200
        s1_res = s1.json()['result']
        assert s1_res['schema'] == 'factory.multi-delivery-feed/1'
        assert s1_res['delivery_count'] == 2
        assert s1_res['multi_delivery_runs'] == 1
        assert s1_res['per_run_counts']['run-173'] == 2
        assert s1_res['ie_per_hour']['window_1h']['delivered_count'] == 2

        # Slot 3: live general benchmark validator (catalog probe + passing 5-metric report + guard-failing report + unmeasured report)
        s3_cat = client.post('/api/factory/cockpit/slots/lab.general_benchmark_validator/invoke', json={}, headers=ok_origin)
        assert s3_cat.status_code == 200
        assert s3_cat.json()['result']['mode'] == 'catalog'
        assert 'p99_max_ms' in s3_cat.json()['result']['available_validators']
        assert 'bit_exact_parity' in s3_cat.json()['result']['available_validators']

        s3_pass = client.post(
            '/api/factory/cockpit/slots/lab.general_benchmark_validator/invoke',
            json={
                'request_id': req_id,
                'rules': {
                    'decode_min_tps': 110.0,
                    'ttft_max_ms': 130.0,
                    'peak_memory_max_gib': 108.0,
                    'bit_exact_parity': True,
                    'p99_max_ms': 18.0,
                },
            },
            headers=ok_origin,
        )
        assert s3_pass.status_code == 200
        receipt = s3_pass.json()['result']
        assert receipt['schema'] == lab_observed_report.VALIDATOR_RECEIPT_SCHEMA
        assert receipt['passed'] is True
        assert len(receipt['report_sha256']) == 64
        assert len(receipt['receipt_sha256']) == 64
        assert all(c['status'] == 'pass' for c in receipt['checks'])

        s3_fail = client.post(
            '/api/factory/cockpit/slots/lab.general_benchmark_validator/invoke',
            json={
                'report': {
                    'checks': {'bit_exact_parity': False},
                    'results': [{'metric': 'peak_memory', 'value': 115.0 * (1024 ** 3), 'measurement_status': 'measured'}],
                },
                'rules': {'peak_memory_max_gib': 108.0, 'bit_exact_parity': True, 'p99_max_ms': 18.0},
            },
            headers=ok_origin,
        )
        assert s3_fail.status_code == 200
        fail_checks = {c['plugin']: c for c in s3_fail.json()['result']['checks']}
        assert s3_fail.json()['result']['passed'] is False
        assert fail_checks['peak_memory_max_gib']['status'] == 'fail'
        assert fail_checks['bit_exact_parity']['status'] == 'fail'
        assert fail_checks['p99_max_ms']['status'] == 'unmeasured'

        # Slot 6: live scoped RSI diagnosis_advisory -> Lab thread reply
        before_thread = mb_factory.thread(req_id)
        assert before_thread['state'] == 'reported'
        s6_bad_sha = client.post(
            '/api/factory/cockpit/slots/rsi.diagnosis_reply_to_lab/invoke',
            json={
                'request_id': req_id,
                'diagnosis_key': 'diag-173',
                'report_sha256': '0' * 64,
                'advisory': 'Forged digest must be rejected',
            },
            headers=ok_origin,
        )
        assert s6_bad_sha.status_code == 409

        advisory_payload = {
            'request_id': req_id,
            'diagnosis_key': 'diag-173',
            'report_sha256': report_env_sha,
            'advisory': 'Pin KV page prefetch window to 64 to keep cold-start P99 under 16ms.',
            'proposed_fix': 'Tune kv_prefetch_pages=64 in runtime_config.json',
            'confidence': 0.92,
        }
        s6_ok = client.post(
            '/api/factory/cockpit/slots/rsi.diagnosis_reply_to_lab/invoke',
            json=advisory_payload,
            headers=ok_origin,
        )
        assert s6_ok.status_code == 200
        posted_msg = s6_ok.json()['result']['message']
        assert posted_msg['id'] == 'rsi-000001'
        assert posted_msg['sender'] == 'rsi'
        assert posted_msg['type'] == 'diagnosis_advisory'

        # Idempotent re-post returns the same message ID
        s6_dup = client.post(
            '/api/factory/cockpit/slots/rsi.diagnosis_reply_to_lab/invoke',
            json=advisory_payload,
            headers=ok_origin,
        )
        assert s6_dup.status_code == 200
        assert s6_dup.json()['result']['message']['id'] == 'rsi-000001'

        # Lab thread state & verdict are NEVER mutated by RSI advisory
        after_thread = mb_factory.thread(req_id)
        assert after_thread['state'] == 'reported'
        assert lab_mailbox.diagnosis_report(after_thread)['body']['verdict'] == 'pass'
        assert len(lab_mailbox.diagnosis_advisories(after_thread)) == 1

        # Snapshot surfaces all 5 Roofline dimensions, solid Slot 6 pipe, advisory_count, and ZERO token leakage
        snap_resp = client.get('/api/factory/cockpit/snapshot')
        assert snap_resp.status_code == 200
        snap = snap_resp.json()
        conn_map = {c['id']: c for c in snap['connections']}
        assert conn_map['rsi_diagnosis_reply_to_lab']['kind'] == 'solid'
        assert conn_map['rsi_diagnosis_reply_to_lab']['status'] == 'live'
        assert conn_map['rsi_diagnosis_reply_to_lab']['count'] == 1

        bench_pt = snap['live_benchmark']['series'][0]
        assert bench_pt['dimensions']['quality']['measured'] is True
        assert bench_pt['dimensions']['p99']['measured'] is True
        assert bench_pt['dimensions']['p99']['raw_value'] == 15.8
        seams = {s['id']: s for s in snap['backend_seams']}
        assert seams['lab.sla_p99_and_parity_metrics']['status'] == 'live'
        assert seams['lab.sla_p99_and_parity_metrics']['wired'] is True
        assert seams['factory.multi_delivery_feed']['wired'] is True
        assert seams['rsi.diagnosis_reply_to_lab']['wired'] is True

        # MeasurementIndex indexes p99_tail_latency_ms (p99) and bit_exact_parity via real Store sync
        from jiuwenswarm.factory.store import Store

        idx_home = tmp_path / 'idx-factory-home'
        with Store(idx_home) as idx_store:
            idx_store.create_task({'task_id': 'task-173', 'objective': 'seams-test'})
            idx_store.put_artifact('task-173', f'{req_id}:report.json', json.dumps(report_msg).encode('utf-8'), 'application/json', None)
            idx_store.append_observation(
                'task-173',
                {
                    'obs_id': f'{req_id}:report',
                    'kind': 'lab_report',
                    'values': {'request_id': req_id, 'valid': True, 'verdict': 'pass'},
                    'source_artifacts': [f'{req_id}:report.json'],
                },
            )
        idx_db = MeasurementIndex(tmp_path / 'idx.sqlite', idx_home)
        idx_db.rebuild_from_store()
        p99_rows = idx_db.query({'unified_metric': 'p99_tail_latency'})['measurements']
        parity_rows = idx_db.query({'unified_metric': 'bit_exact_parity'})['measurements']
        assert len(p99_rows) == 1 and p99_rows[0]['aggregation'] == 'p99' and p99_rows[0]['value'] == 15.8
        assert len(parity_rows) == 1 and parity_rows[0]['value'] == 1.0

        # Zero secret leak across snapshot & slot responses
        for secret in (factory_token, lab_token, rsi_token):
            assert secret not in snap_resp.text
            assert secret not in s6_ok.text
            assert secret not in s6_bad_sha.text
    finally:
        server.shutdown()
        server.server_close()


def test_slot2_lab_autonomous_daemon_status_submit_retry_and_offline_honesty():
    """Issue #173: verify Slot 2 (lab.autonomous_daemon) status/submit_experiment/retry_request against :19220 gateway."""
    from jiuwenswarm.factory.cockpit_slots import default_slot_registry

    gw_token = 'gw_daemon_tok_' + 'd' * 24
    received_posts: list[tuple[str, dict]] = []

    class _GatewayHandler(BaseHTTPRequestHandler):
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
            if self.headers.get('Authorization') != f'Bearer {gw_token}':
                return self._send(401, {'error': 'unauthorized'})
            path = self.path.split('?', 1)[0]
            if path == '/v1/health':
                return self._send(200, {'status': 'ok', 'role': 'factory'})
            if path == '/v1/requests':
                return self._send(200, {'requests': []})
            if path == '/v1/targets':
                return self._send(200, {'targets': [{'target_id': 'spark-01', 'enabled': True, 'health': {'reachable': True}, 'readiness': {'ready': True, 'advertised': True}}]})
            if path == '/v1/queue':
                return self._send(200, {'deliveries': [], 'unavailable_targets': []})
            return self._send(404, {'error': 'not found'})

        def do_POST(self):  # noqa: N802
            if self.headers.get('Authorization') != f'Bearer {gw_token}':
                return self._send(401, {'error': 'unauthorized'})
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length).decode('utf-8')) if length else {}
            received_posts.append((self.path, body))
            if self.path == '/v1/experiments':
                return self._send(202, {'request_id': 'labreq-' + '9' * 24, 'status': 'queued'})
            if self.path == '/v1/retries':
                return self._send(200, {'retried': True, 'request_id': body.get('request_id')})
            return self._send(404, {'error': 'not found'})

    srv = ThreadingHTTPServer(('127.0.0.1', 0), _GatewayHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    gw_url = f'http://127.0.0.1:{srv.server_address[1]}'
    ok_origin = {'Origin': 'http://testserver'}

    try:
        app = FastAPI()
        attach_cockpit_routes(
            app,
            lab_adapter=LabBridgeAdapter(manager_url=gw_url, token=gw_token),
            rsi_adapter=RsiBridgeAdapter(cockpit_url=''),
            slot_registry=default_slot_registry(),
        )
        client = TestClient(app)

        st = client.post('/api/factory/cockpit/slots/lab.autonomous_daemon/invoke', json={'action': 'status'}, headers=ok_origin)
        assert st.status_code == 200
        assert st.json()['result']['online_devices'] == 1
        assert st.json()['result']['targets'][0]['target_id'] == 'spark-01'

        sub = client.post(
            '/api/factory/cockpit/slots/lab.autonomous_daemon/invoke',
            json={'action': 'submit_experiment', 'experiment': {'wait': False, 'idem_key': 'exp-173'}},
            headers=ok_origin,
        )
        assert sub.status_code == 200
        assert sub.json()['result']['submission']['status'] == 'queued'

        ret = client.post(
            '/api/factory/cockpit/slots/lab.autonomous_daemon/invoke',
            json={'action': 'retry_request', 'retry': {'request_id': 'labreq-' + '9' * 24}},
            headers=ok_origin,
        )
        assert ret.status_code == 200
        assert ret.json()['result']['retry']['retried'] is True
        assert [p for p, _ in received_posts] == ['/v1/experiments', '/v1/retries']
        assert gw_token not in st.text and gw_token not in sub.text and gw_token not in ret.text

        # Offline gateway returns clean 503 for submit_experiment
        off_app = FastAPI()
        attach_cockpit_routes(
            off_app,
            lab_adapter=LabBridgeAdapter(manager_url='', token=''),
            rsi_adapter=RsiBridgeAdapter(cockpit_url=''),
            slot_registry=default_slot_registry(),
        )
        off_client = TestClient(off_app)
        off_res = off_client.post(
            '/api/factory/cockpit/slots/lab.autonomous_daemon/invoke',
            json={'action': 'submit_experiment', 'experiment': {'wait': False}},
            headers=ok_origin,
        )
        assert off_res.status_code == 503
    finally:
        srv.shutdown()
        srv.server_close()
