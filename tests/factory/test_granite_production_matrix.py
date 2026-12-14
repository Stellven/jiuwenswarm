"""Tests for Granite-4.0-H-Tiny disjoint slots, winner stacking, and Lab handoff export."""

import hashlib
import json
import os
import subprocess

import pytest

from jiuwenswarm.factory import scheduler_direct
from jiuwenswarm.factory.lab_screening import gate_policy
from jiuwenswarm.factory.variant_matrix import (
    DEFAULT_GRANITE_HYBRID_SLOTS,
    SlotOption,
    SlotSpec,
    VariantCombo,
    compose_variant_tree,
    export_screening_handoff,
    rebase_matrix_on_winner,
    screening_option_sha256,
    validate_slot_disjointness,
)


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_DATE='2026-12-10T10:00:00Z', GIT_COMMITTER_DATE='2026-12-10T10:00:00Z')
    return subprocess.check_output(
        ['git', '-C', str(repo), '-c', 'user.name=Run4 Test', '-c', 'user.email=test@localhost', *args],
        env=env, stderr=subprocess.PIPE,
    )


def _make_patch(repo, base_commit, rel_path, content, subject):
    _git(repo, 'checkout', '-qf', base_commit)
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(repo, 'add', rel_path)
    _git(repo, 'commit', '-qm', subject)
    patch = _git(repo, 'format-patch', '-1', '--stdout', 'HEAD')
    _git(repo, 'checkout', '-qf', base_commit)
    return patch


def test_default_granite_hybrid_slots_are_disjoint():
    validate_slot_disjointness(DEFAULT_GRANITE_HYBRID_SLOTS)
    names = [s.name for s in DEFAULT_GRANITE_HYBRID_SLOTS]
    assert names == ['compute_intra', 'rust_kernel', 'compute_inter', 'residency_data', 'serving_spec']


def test_granite_five_slot_composition_and_winner_stacking(tmp_path):
    repo = tmp_path / 'llama'
    repo.mkdir()
    _git(repo, 'init', '-q')
    files = [
        'ggml/src/ggml-cpu/arch/x86/quants.c',
        'ggml/src/ggml-cpu/ops.cpp',
        'src/models/granite-hybrid.cpp',
        'src/llama-memory-hybrid.cpp',
        'tools/server/server-context.cpp',
    ]
    for rel in files:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f'// base {rel}\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'base')
    base = _git(repo, 'rev-parse', 'HEAD').decode().strip()

    p_intra = _make_patch(repo, base, files[0], '// base\n// intra opt\n', 'intra opt')
    p_rust = _make_patch(repo, base, files[1], '// base\n// rust mamba2\n', 'rust mamba2')
    p_inter = _make_patch(repo, base, files[2], '// base\n// granite res scale\n', 'granite inter')
    p_mem = _make_patch(repo, base, files[3], '// base\n// hybrid prefault\n', 'hybrid mem')
    p_srv = _make_patch(repo, base, files[4], '// base\n// server prefix\n', 'server prefix')

    slots = (
        SlotSpec('compute_intra', ('ggml/src/ggml-cpu/arch/x86/quants.c', 'ggml/src/ggml-cpu/vec.cpp'),
                 (SlotOption('stock'), SlotOption('q4k_split', p_intra, env_flags={'LLAMA_QMM_SWITCH': '1'}))),
        SlotSpec('rust_kernel', ('rust/bluezone_granite_kernels/**', 'ggml/src/ggml-cpu/CMakeLists.txt', 'ggml/src/ggml-cpu/ops.cpp'),
                 (SlotOption('stock'), SlotOption('rust_mamba2', p_rust, env_flags={'AI4R_RUST_ENGINE': '1'}))),
        SlotSpec('compute_inter', ('src/models/granite-hybrid.cpp', 'src/models/mamba-base.cpp', 'src/llama-graph.cpp'),
                 (SlotOption('stock'), SlotOption('res_scale', p_inter, env_flags={'LLAMA_GRAPH_FUSE_OPT': '1'}))),
        SlotSpec('residency_data', ('src/llama-memory-hybrid.cpp', 'src/llama-memory-recurrent.cpp', 'src/llama-context.cpp'),
                 (SlotOption('stock'), SlotOption('prefault', p_mem, env_flags={'LLAMA_HYBRID_RESIDENCY_OPT': '1'}))),
        SlotSpec('serving_spec', ('tools/server/**', 'common/speculative.*'),
                 (SlotOption('stock'), SlotOption('prefix_reuse', p_srv, env_flags={'LLAMA_SERVING_SPEC_OPT': '1'}))),
    )
    validate_slot_disjointness(slots)

    full_combo = VariantCombo(tuple((s, s.options[1]) for s in slots))
    rev_combo = VariantCombo(tuple(reversed(full_combo.selections)))
    res_fwd = compose_variant_tree(repo, base, full_combo, tmp_path / 'wt-fwd')
    res_rev = compose_variant_tree(repo, base, rev_combo, tmp_path / 'wt-rev')
    assert res_fwd.ok and res_rev.ok
    assert res_fwd.tree == res_rev.tree

    # Simulate Lab selecting res_fwd.commit as Gen-1 winner, then stacking Gen-2 patches in Run 4.3
    winner_commit = res_fwd.commit
    p_gen2_vec = _make_patch(repo, winner_commit, 'ggml/src/ggml-cpu/vec.cpp', '// gen2 vnni vec\n', 'gen2 vec')
    gen2_slots = (
        SlotSpec('compute_intra_gen2', ('ggml/src/ggml-cpu/vec.cpp',),
                 (SlotOption('stock'), SlotOption('vnni_vec', p_gen2_vec, env_flags={'LLAMA_VEC_GEN2': '1'}))),
    )
    locked = (SlotSpec('rust_kernel', ('ggml/src/ggml-cpu/ops.cpp',), (SlotOption('stock'),)),)
    stacked = rebase_matrix_on_winner(winner_commit, res_fwd.choices, gen2_slots, locked_slots=locked)
    assert stacked.base_commit == winner_commit
    assert stacked.parent_choices['rust_kernel'] == 'rust_mamba2'

    gen2_combo = VariantCombo(((stacked.slots[0], stacked.slots[0].options[1]),))
    res_gen2 = compose_variant_tree(repo, stacked.base_commit, gen2_combo, tmp_path / 'wt-gen2')
    assert res_gen2.ok
    assert 'rust mamba2' in (res_gen2.worktree_dir / files[1]).read_text()
    assert 'gen2 vnni vec' in (res_gen2.worktree_dir / 'ggml/src/ggml-cpu/vec.cpp').read_text()

    # Export Lab screening handoff manifest
    t1 = [VariantCombo(tuple((s, s.options[1] if s.name == 'rust_kernel' else s.options[0]) for s in slots))]
    manifest_path = tmp_path / 'lab-handoff-manifest.json'
    manifest = export_screening_handoff(
        manifest_path,
        campaign_id='run4-2-granite',
        model_id='ibm-granite/granite-4.0-h-tiny-GGUF:Q4_K_M',
        model_sha256='0' * 64,
        base_commit=base,
        slots=slots,
        tier1_combos=t1,
        tier2_combos=[full_combo],
        compiled_receipts={'rust_mamba2': {'status': 'PASS', 'binary_sha256': 'abc'}},
    )
    assert manifest['schema'] == 'factory.lab-handoff-manifest/1'
    assert manifest['summary']['total_candidates'] == 2
    assert manifest['screening_plan']['tier1_main_effects'][0]['compiled_receipt']['status'] == 'PASS'
    loaded = json.loads(manifest_path.read_text())
    assert loaded['manifest_sha256'] == manifest['manifest_sha256']


def test_rebase_rejects_locked_slot_name_or_path_overlap():
    locked = (SlotSpec('rust_kernel', ('ggml/src/ggml-cpu/ops.cpp',), (SlotOption('stock'),)),)
    with pytest.raises(ValueError, match='Locked slots cannot be redefined'):
        rebase_matrix_on_winner('abc123', {}, locked, locked_slots=locked)
    overlapping = (SlotSpec('other_slot', ('ggml/src/ggml-cpu/ops.cpp',), (SlotOption('stock'),)),)
    with pytest.raises(ValueError, match='overlap'):
        rebase_matrix_on_winner('abc123', {}, overlapping, locked_slots=locked)


def test_fully_resident_pack_excludes_expert_offload_from_scheduler_and_handoff(tmp_path):
    slots = (
        SlotSpec('expert_offload', (), (SlotOption('stock'), SlotOption('host_experts'))),
        SlotSpec('D_residency', (), (SlotOption('stock'), SlotOption('expert_offload'), SlotOption('prefault'))),
    )
    shape = {'C': 1, 'D': 9, 'R': 1}
    ordinary_wave = scheduler_direct.plan_matrix_batch(slots, dimension_shape=shape)
    settings = {'model_fully_resident': True}
    for task_settings in (settings, {**settings, 'dimension_shape': shape}):
        resident_wave = scheduler_direct.plan_matrix_batch(slots, task={'execution_constraints': task_settings})
        assert [combo.choices for combo in resident_wave] == [
            {'D_residency': 'stock', 'expert_offload': 'stock'},
            {'D_residency': 'prefault', 'expert_offload': 'stock'},
        ]

    common = dict(campaign_id='resident', model_id='pack-q4', model_sha256='0' * 64,
                  base_commit='pinned', slots=slots, tier1_combos=ordinary_wave, tier2_combos=ordinary_wave)
    ordinary = export_screening_handoff(tmp_path / 'ordinary.json', **common)
    assert len(ordinary_wave) == ordinary['summary']['tier1_count'] == 6
    assert 'matrix_applicability' not in ordinary
    assert 'model_fully_resident' not in ordinary

    resident = export_screening_handoff(tmp_path / 'resident.json', **common, model_fully_resident=True,
                                        target_profile='bluezone-sm89')
    assert resident['model_fully_resident'] is True
    assert resident['target_profile'] == 'bluezone-sm89'
    assert resident['matrix_applicability'] == {'expert_offload': 'inapplicable_fully_resident'}
    assert resident['summary']['total_candidates'] == 4
    for tier in ('tier1_main_effects', 'tier2_combinations'):
        assert [row['choices'] for row in resident['screening_plan'][tier]] == [combo.choices for combo in resident_wave]
    assert gate_policy({'handoff_manifest': resident, 'handoff_choices': resident_wave[0].choices}) == 'bit_exact'
    with pytest.raises(ValueError, match='unavailable in the handoff'):
        gate_policy({'handoff_manifest': resident, 'handoff_choices': {'D_residency': 'stock',
                    'expert_offload': 'host_experts'}})


def test_scheduler_prunes_only_the_screened_out_choices_before_composition():
    slots = (
        SlotSpec('C_kernel', (), tuple(SlotOption(name) for name in ('stock', 'suspect', 'fast'))),
        SlotSpec('D_memory', (), tuple(SlotOption(name) for name in ('stock', 'suspect', 'legacy'))),
    )
    context = dict(base_commit='a' * 40, pack_manifest_sha256='b' * 64, target_profile='bluezone-sm89')
    screened_out = [dict(slot=slot.name, option=option.name, reason=reason,
                         option_sha256=screening_option_sha256(slot, option), **context)
                    for slot, option, reason in ((slots[0], slots[0].options[1], 'stage1_gate_failed'),
                                                 (slots[1], slots[1].options[2], 'no_positive_main_effect'))]
    effects = {(slot.name, option.name): dict(decode_gain_pct=5, parity_passed=True, ttft_passed=True,
                                              memory_passed=True)
               for slot in slots for option in slot.options if option.name != 'stock'}
    expected = {'C_kernel': 'fast', 'D_memory': 'suspect'}
    interaction = scheduler_direct.plan_matrix_batch(slots, phase='interactions', measured_main_effects=effects,
                                                      screened_out=screened_out, screening_context=context)
    assert [combo.choices for combo in interaction] == [expected]
    for ranking in ('per_dimension', 'post_cartesian'):
        wave = scheduler_direct.plan_matrix_batch(slots, dimension_shape='3x3x1', ranking_mode=ranking,
                                                  screened_out=screened_out, screening_context=context)
        assert len(wave) == 4
        assert all(combo.choices['C_kernel'] in {'stock', 'fast'} for combo in wave)
        assert all(combo.choices['D_memory'] in {'stock', 'suspect'} for combo in wave)
        assert expected in [combo.choices for combo in wave]

    untrusted = scheduler_direct.plan_matrix_batch(slots, task={'constraints': {'screened_out': screened_out}})
    assert any(combo.choices['C_kernel'] == 'suspect' for combo in untrusted)
    with pytest.raises(ValueError, match='non-stock option'):
        scheduler_direct.plan_matrix_batch(slots, screened_out=[dict(slot='C_kernel', option='stock', reason='invalid')])
