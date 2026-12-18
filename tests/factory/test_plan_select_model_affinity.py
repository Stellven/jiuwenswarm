"""Regression and negative-control tests for general CC model-family affinity filtering (H6)."""
from __future__ import annotations

import copy
from pathlib import Path

from jiuwenswarm.factory import plan_catalog, plan_select, requirements as req

REPO = Path(__file__).resolve().parents[2]
GRANITE_FIXTURE = REPO / 'tests/factory/fixtures/bluezone-stock-contract.yaml'
MIMO_FIXTURE = REPO / 'jiuwenswarm/factory/requirements/mimo-mxfp4-spark-improve.contract.yaml'
MUSE_FIXTURE = REPO / 'jiuwenswarm/factory/requirements/muse-q2-ttft-v2.contract.yaml'


def _clone_with_model(base_doc: dict, *, name: str, checkpoint: str, objective: str) -> dict:
    doc = copy.deepcopy(base_doc)
    subject = doc.setdefault('subject', {})
    model = subject.setdefault('model', {})
    model['name'] = name
    model['description'] = f'model/{name.lower().replace(" ", "-")}'
    if isinstance(model.get('checkpoint'), dict):
        model['checkpoint']['value'] = checkpoint
    else:
        model['checkpoint'] = {'value': checkpoint, 'resolution': 'required'}
    if isinstance(doc.get('objective'), dict):
        doc['objective']['request'] = objective
        doc['objective']['kind'] = 'improve'
    assert req.model_info(doc)['name'] == name
    return doc


def test_lfm_excludes_model_specific_granite_mimo_muse_ccs_but_keeps_general_ccs():
    base = req.load(MIMO_FIXTURE)
    lfm_doc = _clone_with_model(
        base,
        name='LFM2.5-24B-A2B Q4_K_M',
        checkpoint='LFM2.5-24B-A2B-Q4_K_M.gguf',
        objective='Improve decode throughput of LFM2.5-24B-A2B Q4_K_M to surpass our Granite and MiMo baselines.',
    )
    cat = plan_catalog.load()
    sel = plan_select.context(lfm_doc, cat)

    offered = {c['capsule'] for c in sel['candidates']}
    open_means = {c['capsule'] for c in sel['cc_resolution']['open_means_candidates']}
    h6_rejected = {r['capsule']: r for r in sel['rejected'] if r.get('rule') == 'H6'}

    # Model-specific CCs for other families must never leak onto LFM2.5.
    for foreign_cc in (
        'engine.rust_custom_engine_workbench',
        'backend.build_between_kernel_fuser',
        'mimo.moe_specialist',
        'weights.build_muse_nvfp4_reader',
        'weights.build_expert_scale_wiring',
    ):
        assert foreign_cc not in offered, f'{foreign_cc} leaked into LFM2.5 candidates'
        assert foreign_cc not in open_means, f'{foreign_cc} leaked into LFM2.5 open_means_candidates'
        assert foreign_cc in h6_rejected, f'{foreign_cc} should be explicitly rejected by H6'

    # General MoE/CUDA/placement/cache CCs must stay eligible (no false positives from prose examples).
    for general_cc in (
        'backend.build_cuda_decode_optimizer',
        'placement.build_weight_placement_planner',
        'engine.build_expert_weight_cache',
    ):
        assert general_cc not in h6_rejected, f'General CC {general_cc} falsely rejected by H6'


def test_granite_mimo_and_muse_keep_their_own_family_ccs_and_exclude_foreign_ones():
    cat = plan_catalog.load()

    granite_doc = req.load(GRANITE_FIXTURE)
    granite_sel = plan_select.context(granite_doc, cat)
    granite_h6 = {r['capsule'] for r in granite_sel['rejected'] if r.get('rule') == 'H6'}
    assert 'engine.rust_custom_engine_workbench' not in granite_h6
    assert 'backend.build_between_kernel_fuser' not in granite_h6
    assert 'mimo.moe_specialist' in granite_h6
    assert 'weights.build_muse_nvfp4_reader' in granite_h6

    mimo_doc = req.load(MIMO_FIXTURE)
    mimo_sel = plan_select.context(mimo_doc, cat)
    mimo_h6 = {r['capsule'] for r in mimo_sel['rejected'] if r.get('rule') == 'H6'}
    assert 'mimo.moe_specialist' not in mimo_h6
    assert 'engine.rust_custom_engine_workbench' in mimo_h6
    assert 'weights.build_muse_nvfp4_reader' in mimo_h6

    muse_doc = req.load(MUSE_FIXTURE)
    muse_sel = plan_select.context(muse_doc, cat)
    muse_h6 = {r['capsule'] for r in muse_sel['rejected'] if r.get('rule') == 'H6'}
    assert 'weights.build_muse_nvfp4_reader' not in muse_h6
    assert 'weights.build_expert_scale_wiring' not in muse_h6
    assert 'engine.rust_custom_engine_workbench' in muse_h6
    assert 'mimo.moe_specialist' in muse_h6


def test_custom_unlisted_model_family_and_seeded_negative_control(tmp_path):
    # General rule must reject Granite CCs for an unknown new model family ('Acme-Next-12B'),
    # while honoring explicit supported.model_families=['acme'] with zero hardcoded CC IDs.
    acme_dir = tmp_path / 'acme_cc'
    (acme_dir / 'components' / 'acme_kernels').mkdir(parents=True)
    (acme_dir / 'components' / 'acme_kernels' / 'component.yaml').write_text(
        'kind: builder_spec\nsupported:\n  model_families: [acme]\n',
        encoding='utf-8',
    )
    cap = {'id': 'backend.build_custom_kernels', 'component': {'name': 'custom_kernels', 'touches': []}}
    spec = {'supported': {'model_families': ['acme']}}
    fams = plan_select._declared_model_families(cap, spec, acme_dir)
    assert 'acme' in fams
    assert plan_select._model_family_compatible(fams, {'name': 'Acme-Next-12B', 'checkpoint': 'acme-12b.gguf'})
    assert not plan_select._model_family_compatible(fams, {'name': 'LFM2.5-24B-A2B', 'checkpoint': 'lfm2.5.gguf'})

    # Seeded negative control: verify the live rust_custom_engine_workbench CC is caught ONLY because
    # its declared metadata names 'granite'; stripping declared_model_families reproduces the old leak.
    cat = plan_catalog.load()
    rust_cap = cat['capsules']['engine.rust_custom_engine_workbench']
    rust_spec = plan_select._component_spec(rust_cap)
    rust_fams = plan_select._declared_model_families(rust_cap, rust_spec, plan_select._capsule_dir(rust_cap))
    assert rust_fams == frozenset({'granite'})
    lfm_model = {'name': 'LFM2.5-24B-A2B Q4_K_M', 'checkpoint': 'LFM2.5-24B-A2B-Q4_K_M.gguf'}
    assert not plan_select._model_family_compatible(rust_fams, lfm_model)
    assert plan_select._model_family_compatible(frozenset(), lfm_model)
