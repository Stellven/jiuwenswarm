"""Regression tests for target-consistent model identity in gui_wave_executor objectives."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from jiuwenswarm.factory.gui_wave_executor import _objective_model_display

ROOT = Path(__file__).resolve().parents[2]
SO_TOOLS = ROOT / 'system-ontology' / 'tools'


def test_objective_model_display_prefers_target_document_subject_model():
    assert _objective_model_display(
        {'model_id': 'model/lfm2.5-24b-a2b-q4_k_m'},
        {'model_meta': {'model_id': 'model/lfm2.5-24b-a2b-q4_k_m', 'label': 'LFM2.5 Q4_K_M'}},
        {'subject': {'model': 'model/lfm2.5-24b-a2b'}},
    ) == 'lfm2.5-24b-a2b'

    assert _objective_model_display(
        {'model_id': 'model/mimo-v2.6-flash-mopd-mxfp4'},
        {'model_meta': {'model_id': 'model/mimo-v2.6-flash-mopd-mxfp4'}},
        {'subject': {'model': 'model/mimo-v2.6-flash-mopd-mxfp4'}},
    ) == 'mimo-v2.6-flash-mopd-mxfp4'


def test_objective_model_display_falls_back_to_metadata_and_default():
    assert _objective_model_display(
        {'model_id': 'model/custom-7b'},
        {'model_meta': {'label': 'Custom 7B Instruct', 'model_id': 'model/custom-7b'}},
        None,
    ) == 'Custom 7B Instruct'
    assert _objective_model_display({'model_id': 'model/qwen3-8b'}, {}, None) == 'qwen3-8b'
    assert _objective_model_display({}, {}, None) == 'Granite 4.0 H Tiny'


@pytest.mark.parametrize(
    ('spec_name', 'model_id', 'prompt'),
    [
        (
            'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml',
            'model/granite-4.0-h-tiny',
            'Improve decode throughput on Bluezone while preserving exact greedy parity.',
        ),
        (
            'lfm2.5-24b-a2b-on-bluezone-sm89.target.yaml',
            'model/lfm2.5-24b-a2b',
            'Improve LiquidAI LFM2.5-24B-A2B decode throughput on Bluezone with exact parity.',
        ),
    ],
)
def test_objective_model_display_matches_so_binding(spec_name, model_id, prompt):
    if not (SO_TOOLS / 'so_binding.py').is_file():
        pytest.skip('system-ontology/tools/so_binding.py not present')
    sys.path.insert(0, str(SO_TOOLS))
    try:
        import so_binding
        import so_core
        import yaml
    finally:
        if sys.path and sys.path[0] == str(SO_TOOLS):
            sys.path.pop(0)

    ontology = ROOT / 'system-ontology'
    target_path = ontology / 'examples' / 'specs' / spec_name
    target_doc = yaml.safe_load(target_path.read_text(encoding='utf-8'))
    ws = so_core.load_workspace(ontology)
    b_catalog = so_binding.build_binding_catalog(ws)
    display = _objective_model_display({'model_id': model_id}, {'model_meta': {'model_id': model_id}}, target_doc)
    objective = f'{prompt}\n\nOptimize {display} on bluezone-sm89. Keep Q4_K_M and f16 KV.'
    res = so_binding.resolve_target_binding(
        objective,
        {'target': target_doc['id']},
        {},
        b_catalog,
    )
    assert res.status != 'mismatch', f'Unexpected mismatch for {model_id}: {res}'
