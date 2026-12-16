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
    (wave_dir / 'wave-handoff.json').write_text(json.dumps({
        'wave_id': 'wave-cdr-native',
        'dimension_shape': '2 x 2 x 2',
        'hardware': 'bluezone-sm89',
    }), encoding='utf-8')

    c_slot = variant_matrix.SlotSpec(
        name='C_compute',
        dimension='C',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='c-gemv-v2', cdr_traits=('cuda_sm89',)),
        ),
    )
    d_slot = variant_matrix.SlotSpec(
        name='D_data',
        dimension='D',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock', cdr_traits=('quant_q4km',)),
            variant_matrix.SlotOption(name='d-q3k-hybrid', cdr_traits=('quant_q3k',)),
        ),
    )
    r_slot = variant_matrix.SlotSpec(
        name='R_runtime',
        dimension='R',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='r-graph', cdr_traits=('cuda_graph',)),
        ),
    )

    def predictor(combo: variant_matrix.VariantCombo) -> float:
        score = 300.0
        if combo.choices.get('C_compute') == 'c-gemv-v2':
            score += 90.0
        if combo.choices.get('D_data') == 'd-q3k-hybrid':
            score += 40.0
        if combo.choices.get('R_runtime') == 'r-graph':
            score += 55.0
        return score

    selected, report, heatmap = cdr_pipeline.run_cdr_selection(
        [c_slot, d_slot, r_slot],
        wave_id='wave-cdr-native',
        target_profile='bluezone-sm89',
        deliveries_budget=4,
        predictor=predictor,
    )
    assert len(selected) == 4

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
    assert client.get('/api/factory/cockpit/waves/bad!id/cdr').status_code == 400


def test_cockpit_wave_cdr_endpoint_hydrates_lab_report_json(tmp_path: Path) -> None:
    """When cdr-filter-report.json is pre-Lab, lab-report.json hydrates actual_tok_s & winner (#430)."""
    wave_dir = tmp_path / 'wave-cdr-lab-hydrate'
    wave_dir.mkdir(parents=True)
    (wave_dir / 'wave-handoff.json').write_text(json.dumps({
        'wave_id': 'wave-cdr-lab-hydrate',
        'dimension_shape': '2 x 2 x 1',
        'hardware': 'bluezone-sm89',
    }), encoding='utf-8')

    c_slot = variant_matrix.SlotSpec(
        name='C_compute',
        dimension='C',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='c-mmq-v2'),
        ),
    )
    d_slot = variant_matrix.SlotSpec(
        name='D_data',
        dimension='D',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='q2_k'),
        ),
    )
    r_slot = variant_matrix.SlotSpec(
        name='R_runtime',
        dimension='R',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='cuda_graph'),
        ),
    )

    _, report, heatmap = cdr_pipeline.run_cdr_selection(
        [c_slot, d_slot, r_slot],
        wave_id='wave-cdr-lab-hydrate',
        target_profile='bluezone-sm89',
        deliveries_budget=4,
        predictor=lambda combo: 480.0 if combo.choices.get('C_compute') == 'c-mmq-v2' else 320.0,
    )
    # Persist pre-Lab cdr-filter-report.json + predicted-heatmap.json (measured_count == 0)
    cdr_pipeline.write_cdr_artifacts(wave_dir, report, heatmap)

    # Persist separate lab-report.json with measured results
    lab_candidates = [
        {
            'combo_id': row['combo_id'],
            'decode_tok_s': row['predicted_tok_s'] + (14.5 if row['choices'].get('C_compute') == 'c-mmq-v2' and idx == 1 else -4.0),
            'parity': True,
            'status': 'measured',
        }
        for idx, row in enumerate(report['matrix'])
    ]
    expected_winner = max(lab_candidates, key=lambda c: c['decode_tok_s'])
    (wave_dir / 'lab-report.json').write_text(json.dumps({
        'wave_id': 'wave-cdr-lab-hydrate',
        'candidates': lab_candidates,
    }), encoding='utf-8')

    client = _build_client(tmp_path)
    resp = client.get('/api/factory/cockpit/waves/wave-cdr-lab-hydrate/cdr')
    assert resp.status_code == 200
    body = resp.json()
    assert body['source'] == 'cdr_report'
    assert body['effectiveness']['measured_count'] == 4
    assert body['effectiveness']['winner_combo_id'] == expected_winner['combo_id']
    assert body['effectiveness']['winner_actual_tok_s'] == expected_winner['decode_tok_s']
    assert body['heatmap']['cells'] and len(body['heatmap']['cells']) == 4
