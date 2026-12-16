"""Unit tests for the Cockpit CDR matrix & 3-stage filter inspection endpoint (#430)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from jiuwenswarm.factory import cdr_pipeline, variant_matrix
from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import (
    FactoryCockpitService,
    attach_cockpit_routes,
)


def _build_client(wave_root: Path) -> TestClient:
    app = FastAPI()
    service = FactoryCockpitService()
    adapter = FactoryLoopAdapter()
    adapter._extra_store_roots = lambda: [wave_root]  # type: ignore[method-assign]
    service.factory_adapter = adapter
    attach_cockpit_routes(app, service=service)
    return TestClient(app)


def test_cockpit_wave_cdr_endpoint_returns_native_report_and_effectiveness(tmp_path: Path) -> None:
    wave_dir = tmp_path / 'wave-cdr-native'
    wave_dir.mkdir(parents=True)
    # Minimal wave-handoff so _scan_cdr_waves indexes wave-cdr-native
    (wave_dir / 'wave-handoff.json').write_text(json.dumps({
        'wave_id': 'wave-cdr-native',
        'dimension_shape': '2 x 2 x 2',
        'hardware': 'bluezone-sm89',
    }), encoding='utf-8')

    c_slot = variant_matrix.VariantSlot(
        dimension='compute',
        slot_id='C_compute',
        options=(
            variant_matrix.VariantOption(
                option_id='c-gemv-v1',
                traits=('cuda_sm89',),
                metadata={'predicted_speedup': 1.15},
            ),
            variant_matrix.VariantOption(
                option_id='c-gemv-v2',
                traits=('cuda_sm89',),
                metadata={'predicted_speedup': 1.25},
            ),
        ),
    )
    d_slot = variant_matrix.VariantSlot(
        dimension='data',
        slot_id='D_data',
        options=(
            variant_matrix.VariantOption(option_id='d-q4km', traits=('quant_q4km',), metadata={'vram_gib': 5.2}),
            variant_matrix.VariantOption(option_id='d-q3k-hybrid', traits=('quant_q3k',), metadata={'vram_gib': 4.1}),
        ),
    )
    r_slot = variant_matrix.VariantSlot(
        dimension='runtime',
        slot_id='R_runtime',
        options=(
            variant_matrix.VariantOption(option_id='r-graph', traits=('cuda_graph',), metadata={'predicted_speedup': 1.10}),
            variant_matrix.VariantOption(option_id='r-eager', traits=('eager',), metadata={'predicted_speedup': 1.00}),
        ),
    )

    selected, report, heatmap = cdr_pipeline.run_cdr_selection(
        wave_id='wave-cdr-native',
        slots=[c_slot, d_slot, r_slot],
        deliveries_budget=4,
        target_profile='bluezone-sm89',
        base_tok_s=300.0,
    )
    assert len(selected) == 4

    # Attach synthetic measured Lab outcomes so effectiveness metrics populate
    lab_results = [
        {
            'id': row['combo_id'],
            'decode_tok_s': row['predicted_tok_s'] * (1.02 if i == 0 else 0.98),
            'parity': True,
            'status': 'measured',
        }
        for i, row in enumerate(report['matrix'])
    ]
    report_with_eff = cdr_pipeline.attach_lab_effectiveness(report, lab_results)
    cdr_pipeline.write_cdr_artifacts(wave_dir, report_with_eff, heatmap)

    client = _build_client(tmp_path)
    resp = client.get('/api/factory/cockpit/waves/wave-cdr-native/cdr')
    assert resp.status_code == 200
    body = resp.json()
    assert body['source'] == 'cdr_report'
    assert body['wave_id'] == 'wave-cdr-native'
    assert body['funnel']['raw_total'] == 8
    assert body['funnel']['selected_top_k'] == 4
    assert body['effectiveness']['measured_count'] == 4
    assert body['effectiveness']['top_3_hit'] is True
    assert body['effectiveness']['spearman_rho'] is not None
    assert body['effectiveness']['compile_dedup_ratio'] >= 1.0
    assert 'heatmap' in body and len(body['heatmap']['cells']) == 4


def test_cockpit_wave_cdr_endpoint_fallback_and_errors(tmp_path: Path) -> None:
    wave_dir = tmp_path / 'wave-legacy-01'
    wave_dir.mkdir(parents=True)
    (wave_dir / 'wave-handoff.json').write_text(json.dumps({
        'wave_id': 'wave-legacy-01',
        'dimension_shape': '2 x 1 x 1',
        'hardware': 'bluezone-sm89',
    }), encoding='utf-8')
    (wave_dir / 'wave-legacy-01-leaderboard.json').write_text(json.dumps({
        'wave_id': 'wave-legacy-01',
        'results': [
            {
                'candidate_id': 'cand-1',
                'compute_cc': 'c-base',
                'quant': 'Q4_K_M',
                'runtime_cc': 'cuda_graph',
                'decode_tok_s': 512.5,
                'eligible': True,
            },
        ],
    }), encoding='utf-8')

    client = _build_client(tmp_path)
    resp = client.get('/api/factory/cockpit/waves/wave-legacy-01/cdr')
    assert resp.status_code == 200
    body = resp.json()
    assert body['source'] == 'wave_fallback'
    assert body['wave_id'] == 'wave-legacy-01'
    assert body['effectiveness']['spearman_rho'] is None

    assert client.get('/api/factory/cockpit/waves/nonexistent-wave-999/cdr').status_code == 404
    assert client.get('/api/factory/cockpit/waves/bad..id/cdr').status_code == 400
