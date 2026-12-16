"""Unit tests for Issue #448: >80 wave-* / cdr-* scan cap fix, patch_count & CDR truthfulness."""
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


def _seed_cdr_wave(wave_dir: Path, wave_id: str) -> None:
    wave_dir.mkdir(parents=True, exist_ok=True)
    (wave_dir / 'wave-handoff.json').write_text(json.dumps({
        'wave_id': wave_id,
        'dimension_shape': '2 x 2 x 2',
        'hardware': 'bluezone-sm89',
        'target_profile': 'bluezone-sm89',
        'model': 'LFM2.5-24B-A2B',
    }), encoding='utf-8')
    c_slot = variant_matrix.SlotSpec(
        name='C_compute',
        dimension='C',
        owned_paths=('ggml/src/ggml-cuda/mmq.cu',),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='c-gemv-v2', patch=b'diff --git a/ggml/src/ggml-cuda/mmq.cu b/ggml/src/ggml-cuda/mmq.cu\n'),
        ),
    )
    d_slot = variant_matrix.SlotSpec(
        name='D_data',
        dimension='D',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='d-q3k-hybrid'),
        ),
    )
    r_slot = variant_matrix.SlotSpec(
        name='R_runtime',
        dimension='R',
        owned_paths=(),
        options=(
            variant_matrix.SlotOption(name='stock'),
            variant_matrix.SlotOption(name='r-graph'),
        ),
    )
    _, report, heatmap = cdr_pipeline.run_cdr_selection(
        [c_slot, d_slot, r_slot],
        wave_id=wave_id,
        target_profile='bluezone-sm89',
        deliveries_budget=4,
        predictor=lambda combo: 420.0 if combo.choices.get('C_compute') == 'c-gemv-v2' else 310.0,
    )
    lab_results = [
        {'id': row['combo_id'], 'decode_tok_s': row['predicted_tok_s'] + 5.0, 'parity': True, 'status': 'measured'}
        for row in report['matrix']
    ]
    report_eff = cdr_pipeline.attach_lab_effectiveness(report, lab_results)
    cdr_pipeline.write_cdr_artifacts(wave_dir, report_eff, heatmap)


def test_collect_wave_dirs_does_not_drop_wave_or_cdr_dirs_past_index_80(tmp_path: Path) -> None:
    """Issue #448: wave-* and cdr-* dirs past alphabetical index 80 must never silently disappear."""
    # Create 95 alphabetically earlier decoy directories (a-000 .. a-094)
    for i in range(95):
        (tmp_path / f'a-decoy-{i:03d}').mkdir()

    # Place real wave-* and cdr-* directories well past index 80 alphabetically
    _seed_cdr_wave(tmp_path / 'wave-lfm25-cdr-wave2', 'wave-lfm25-cdr-wave2')
    _seed_cdr_wave(tmp_path / 'z-cdr-custom-wave', 'z-cdr-custom-wave')
    _seed_cdr_wave(tmp_path / 'cdr-wave2-lfm25-closedloop', 'cdr-wave2-lfm25-closedloop')

    app = FastAPI()
    service = FactoryCockpitService()
    adapter = FactoryLoopAdapter()
    adapter._extra_store_roots = lambda: [tmp_path]  # type: ignore[method-assign]
    service.factory_adapter = adapter
    attach_cockpit_routes(app, service=service)
    client = TestClient(app)

    scanned = adapter._scan_cdr_waves()
    found_ids = {w['wave_id'] for w in scanned['waves']}
    assert 'wave-lfm25-cdr-wave2' in found_ids
    assert 'z-cdr-custom-wave' in found_ids
    assert 'cdr-wave2-lfm25-closedloop' in found_ids

    # Verify /waves/{id}/cdr reports patch_count + 1st/2nd/3rd filter counts cleanly
    resp = client.get('/api/factory/cockpit/waves/wave-lfm25-cdr-wave2/cdr')
    assert resp.status_code == 200
    body = resp.json()
    assert body['funnel']['patch_count'] == 3  # c-gemv-v2, d-q3k-hybrid, r-graph (non-stock)
    assert body['funnel']['raw_total'] == 8
    assert body['funnel']['selected_top_k'] == 4
    assert body['effectiveness']['measured_count'] == 4
