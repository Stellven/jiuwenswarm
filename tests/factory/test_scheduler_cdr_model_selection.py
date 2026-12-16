"""Unit tests for selectable LFM2.5 model_id pass-through and non-N/A CDR predictions in gui_wave_executor."""
from __future__ import annotations

import json
from pathlib import Path
import pytest

from jiuwenswarm.factory import gui_wave_executor
from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController


def test_continuous_run_controller_accepts_and_validates_model_id(tmp_path: Path) -> None:
    ctrl = ContinuousRunController(store_dir=tmp_path)
    camp = ctrl.start_campaign({
        'prompt': 'Optimize LFM2.5-24B-A2B on Bluezone sm_89.',
        'target_profile': 'bluezone-sm89',
        'model_id': 'lfm2.5-24b-a2b-moe-q3k-hybrid',
        'iterations_k': 1,
        'deliveries_per_run': 4,
    })
    assert camp['model_id'] == 'lfm2.5-24b-a2b-moe-q3k-hybrid'

    with pytest.raises(ValueError, match='model_id'):
        ctrl.start_campaign({
            'prompt': 'Bad model id test',
            'target_profile': 'bluezone-sm89',
            'model_id': '../etc/passwd',
            'iterations_k': 1,
            'deliveries_per_run': 2,
        })


def test_resolve_model_path_discovers_generic_model_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    mdir = tmp_path / 'models' / 'lfm2.5-24b-a2b'
    mdir.mkdir(parents=True)
    gguf = mdir / 'LFM2.5-24B-A2B-Q4_K_M.gguf'
    gguf.write_bytes(b'GGUF')
    fallback = tmp_path / 'fallback.gguf'
    assert gui_wave_executor._resolve_model_path('lfm2.5-24b-a2b', fallback=fallback) == gguf
    assert gui_wave_executor._resolve_model_path(None, fallback=fallback) == fallback


def test_ensure_wave_cdr_report_synthesizes_real_predictions_never_na(tmp_path: Path) -> None:
    wave_dir = tmp_path / 'gui-wave-crun-test123-iter1'
    wave_dir.mkdir()
    spec = {'target_profile': 'bluezone-sm89', 'deliveries_per_run': 2, 'weight_quant': 'Q4_K_M'}
    board = {
        'quant': 'Q4_K_M',
        'results': [
            {'id': 'stock-q4-k-m', 'role': 'baseline', 'decode_tok_s': 254.0, 'parity': True},
            {'id': 'gui-wave-crun-test123-iter1-1', 'decode_tok_s': 260.5, 'parity': True, 'status': 'measured'},
            {'id': 'gui-wave-crun-test123-iter1-2', 'decode_tok_s': 264.2, 'parity': True, 'status': 'measured'},
        ],
    }
    report = gui_wave_executor._ensure_wave_cdr_report(wave_dir, spec, board)
    assert report is not None
    assert (wave_dir / 'cdr-filter-report.json').is_file()
    assert (wave_dir / 'predicted-heatmap.json').is_file()
    assert all(row['predicted_tok_s'] is not None for row in report['matrix'])
    assert report['effectiveness']['measured_count'] == 2
    assert report['effectiveness']['mae_tok_s'] is not None
    assert report['effectiveness']['winner_combo_id'] == 'gui-wave-crun-test123-iter1-2'
