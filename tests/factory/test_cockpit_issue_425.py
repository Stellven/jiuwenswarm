"""TDD tests for #425: Continuous-run quant/KV lock, live batch progress, and model-bridge quota diagnostics."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jiuwenswarm.factory.cockpit_adapters import (
    ContinuousRunController,
    FactoryLoopAdapter,
)

DEPLOY_FACTORY = Path(__file__).resolve().parents[2] / 'deploy' / 'factory'
if str(DEPLOY_FACTORY) not in sys.path:
    sys.path.insert(0, str(DEPLOY_FACTORY))

from cockpit_tailnet_server import create_cockpit_app  # noqa: E402


def test_standard_continuous_run_accepts_and_propagates_weight_quant_and_kv_cache():
    seen_specs: list[dict] = []

    def _runner(_camp, _idx, spec):
        seen_specs.append(dict(spec))
        return {'status': 'completed', 'note': 'ok'}

    ctrl = ContinuousRunController(iteration_runner=_runner)
    camp = ctrl.start_campaign({
        'prompt': 'Optimize Granite 4.0 H Tiny decode on RTX 4080 SUPER',
        'target_profile': 'bluezone-sm89',
        'iterations_k': 2,
        'deliveries_per_run': 4,
        'dimension_shape': '4x1x4',
        'carry_over_best': True,
        'weight_quant': 'Q4_K_M',
        'kv_cache': 'f16',
    })
    ctrl.wait_for_campaign(camp['campaign_id'], timeout=5.0)

    assert camp['weight_quant'] == 'Q4_K_M'
    assert camp['kv_cache'] == 'f16'
    assert len(seen_specs) == 2
    assert all(s['weight_quant'] == 'Q4_K_M' and s['kv_cache'] == 'f16' for s in seen_specs)

    with pytest.raises(ValueError, match='Unsupported weight_quant'):
        ctrl.start_campaign({
            'prompt': 'Bad quant',
            'target_profile': 'bluezone-sm89',
            'weight_quant': 'FP99_INVALID',
        })
    with pytest.raises(ValueError, match='Unsupported kv_cache'):
        ctrl.start_campaign({
            'prompt': 'Bad kv',
            'target_profile': 'bluezone-sm89',
            'kv_cache': 'int1_invalid',
        })


def test_retained_campaign_surfaces_batch_progress_and_bridge_quota_diagnostics(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)

    root = tmp_path / 'climb-root'
    cid = 'crun-abcdef012345'
    wave = root / f'gui-wave-{cid}-iter1'
    (wave / 'lab').mkdir(parents=True)
    (root / '.campaigns').mkdir(parents=True)

    # Create 16 batch receipts: 7 admitted, 4 active builders, 3 warm cache hits
    for idx in range(1, 17):
        doc = {
            'batch_id': idx,
            'admitted': idx <= 7,
            'status': 'completed' if idx <= 6 else ('running' if idx == 7 else 'pending'),
            'deliveries': [
                {
                    'id': f'd-{idx}',
                    'status': 'completed' if idx <= 3 else ('running' if idx <= 7 else 'pending'),
                    'cache_hit': idx <= 3,
                }
            ],
        }
        (wave / f'batch-{idx:02d}.json').write_text(json.dumps(doc), encoding='utf-8')

    # Lab Tier 1 & Tier 2 receipts
    for i in range(5):
        (wave / 'lab' / f'cand-{i}-tier1.json').write_text('{}', encoding='utf-8')
    for i in range(2):
        (wave / 'lab' / f'cand-{i}-tier2.json').write_text('{}', encoding='utf-8')

    # Simulate repeated :18768 model-bridge TURN_FAILED + credit depletion
    intent_dir = wave / 'intent-01'
    intent_dir.mkdir()
    (intent_dir / 'status.json').write_text(
        json.dumps({
            'state': 'failed',
            'error': 'http://127.0.0.1:18768 returned provider_error:TURN_FAILED (workspace credit depleted)',
        }),
        encoding='utf-8',
    )

    (root / '.campaigns' / f'{cid}.json').write_text(
        json.dumps({
            'schema': 'factory.continuous-run/1',
            'campaign_id': cid,
            'prompt': 'Optimize decode throughput',
            'target_profile': 'bluezone-sm89',
            'dimension_shape': '16x1x4',
            'iterations_k': 4,
            'deliveries_per_run': 16,
            'total_deliveries_budget': 64,
            'weight_quant': 'Q4_K_M',
            'kv_cache': 'f16',
            'carry_over_best': True,
            'initial_parent_winner': None,
            'status': 'running',
            'current_iteration': 1,
            'completed_iterations': 0,
            'stop_after_current': False,
            'error': 'provider_error:TURN_FAILED on http://127.0.0.1:18768',
            'updated_at': 100.0,
            'iterations': [{'iteration': 1, 'status': 'running', 'note': 'provider_error:TURN_FAILED'}],
        }),
        encoding='utf-8',
    )

    app = create_cockpit_app(
        dist_dir=tmp_path,
        extra_stores=[root],
        lab_url='',
        rsi_url='',
        rsi_ops_dir=tmp_path / 'rsi',
        read_only=True,
    )
    with TestClient(app) as client:
        snap = client.get('/api/factory/cockpit/snapshot').json()
        camp = snap['continuous_runs']['campaigns'][0]
        assert camp['weight_quant'] == 'Q4_K_M'
        assert camp['kv_cache'] == 'f16'

        bp = camp['batch_progress']
        assert bp['planning_batch_current'] == 7
        assert bp['planning_batch_total'] == 16
        assert bp['active_parallel_builders'] == 4
        assert bp['warm_build_cache_hits'] == 3
        assert bp['tier1_completed'] == 5
        assert bp['tier2_completed'] == 2

        bd = camp['bridge_diagnostic']
        assert bd['code'] == 'model_bridge_quota_depleted'
        assert bd['endpoint'] == 'http://127.0.0.1:18768'
        assert bd['failure_count'] >= 2
        assert 'credit' in bd['summary'].lower() or 'quota' in bd['summary'].lower()
