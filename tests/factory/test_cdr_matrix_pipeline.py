import hashlib
import subprocess
from pathlib import Path

from jiuwenswarm.factory import cdr_pipeline, variant_matrix
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec


def _init_repo_with_patches(tmp_path: Path) -> tuple[Path, str, list[Path]]:
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.invalid'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
    (repo / 'mmvq.cu').write_text('int mmvq() { return 0; }\n', encoding='utf-8')
    (repo / 'norm.cu').write_text('int norm() { return 0; }\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'base'], cwd=repo, check=True)
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()

    patches = []
    for idx, (fname, val) in enumerate([('mmvq.cu', 1), ('mmvq.cu', 2), ('norm.cu', 1)], 1):
        (repo / fname).write_text(f'int {fname[:-3]}() {{ return {val}; }}\n', encoding='utf-8')
        subprocess.run(['git', 'add', fname], cwd=repo, check=True)
        subprocess.run(['git', 'commit', '-q', '-m', f'patch-{idx}'], cwd=repo, check=True)
        patch_dir = tmp_path / f'patch-{idx}'
        patch_dir.mkdir()
        subprocess.run(['git', 'format-patch', '-1', '-o', str(patch_dir), 'HEAD'], cwd=repo, check=True)
        patch_file = next(patch_dir.glob('*.patch'))
        patches.append(patch_file)
        subprocess.run(['git', 'reset', '--hard', '-q', base], cwd=repo, check=True)
    return repo, base, patches


def test_cdr_pipeline_arbitrary_pool_filtering_and_effectiveness(tmp_path: Path):
    repo, base, patches = _init_repo_with_patches(tmp_path)
    p_mmvq_v1, p_mmvq_v2, p_norm_v1 = patches

    def _sealed(name: str, patch_path: Path) -> SlotOption:
        raw = patch_path.read_bytes()
        return SlotOption(name=name, patch=raw, patch_sha256=hashlib.sha256(raw).hexdigest())

    # 3 Compute_mmvq x 2 Compute_norm x 2 Data x 4 Runtime = 48 raw combos (arbitrary ratio -> shrink to K=8)
    slots = [
        SlotSpec(
            name='compute_mmvq',
            dimension='C',
            owned_paths=('mmvq.cu',),
            options=(
                SlotOption(name='stock'),
                _sealed('mmvq_v1', p_mmvq_v1),
                _sealed('mmvq_v2', p_mmvq_v2),
            ),
        ),
        SlotSpec(
            name='compute_norm',
            dimension='C',
            owned_paths=('norm.cu',),
            options=(
                SlotOption(name='stock'),
                _sealed('norm_v1', p_norm_v1),
            ),
        ),
        SlotSpec(
            name='data_kv',
            dimension='D',
            owned_paths=(),
            options=(
                SlotOption(name='stock', cdr_traits=('kv_f16',)),
                SlotOption(
                    name='kv_q8_0',
                    launch_flags={'--cache-type-k': 'q8_0', '--cache-type-v': 'q8_0'},
                    cdr_traits=('kv_q8_0',),
                    requires_traits=('flash_attn',),
                ),
            ),
        ),
        SlotSpec(
            name='runtime_exec',
            dimension='R',
            owned_paths=(),
            options=(
                SlotOption(name='stock'),
                SlotOption(name='cuda_graph', env_flags={'GGML_CUDA_GRAPH': '1'}, cdr_traits=('cuda_graph',)),
                SlotOption(name='flash_attn', launch_flags={'-fa': 'on'}, cdr_traits=('flash_attn',)),
                SlotOption(
                    name='graph_fa',
                    env_flags={'GGML_CUDA_GRAPH': '1'},
                    launch_flags={'-fa': 'on'},
                    cdr_traits=('cuda_graph', 'flash_attn'),
                ),
            ),
        ),
    ]

    # Simple roofline-style predictor
    def predictor(combo: variant_matrix.VariantCombo) -> float:
        score = 300.0
        if combo.choices.get('compute_mmvq') == 'mmvq_v2':
            score += 180.0
        elif combo.choices.get('compute_mmvq') == 'mmvq_v1':
            score += 120.0
        if combo.choices.get('compute_norm') == 'norm_v1':
            score += 45.0
        if combo.choices.get('data_kv') == 'kv_q8_0':
            score += 35.0
        if combo.choices.get('runtime_exec') == 'graph_fa':
            score += 40.0
        elif combo.choices.get('runtime_exec') in {'cuda_graph', 'flash_attn'}:
            score += 20.0
        return score

    # Tactics ledger blocks a known bad interaction (mmvq_v1 + cuda_graph)
    ledger = [
        {'outcome': 'fail', 'choices': {'compute_mmvq': 'mmvq_v1', 'runtime_exec': 'cuda_graph'}},
    ]

    selected, report, heatmap = cdr_pipeline.run_cdr_selection(
        slots,
        wave_id='wave-cdr-test',
        target_profile='bluezone-sm89',
        deliveries_budget=8,
        dimension_shape={'C': 6, 'D': 2, 'R': 4},
        tactics_ledger=ledger,
        predictor=predictor,
    )

    assert len(selected) == 8
    assert report['disjoint_globs_verified'] is True
    assert report['funnel']['patch_count'] == 3
    assert report['funnel']['raw_total'] == 48
    # kv_q8_0 without flash_attn must be rejected by Filter 1 (Trait Admissibility)
    assert report['funnel']['rejected_traits'] > 0
    assert report['funnel']['selected_top_k'] == 8
    assert report['funnel']['unique_source_builds'] <= 6  # fewer unique builds than 8 combos
    assert len(heatmap['cells']) == 8

    # Compose unique source trees only once (zero merge conflicts!)
    composed = cdr_pipeline.compose_unique_sources(repo, base, selected, tmp_path / 'worktrees')
    assert composed['unique_count'] == report['funnel']['unique_source_builds']
    assert all(res.ok for res in composed['unique_sources'].values())

    # Simulate measured Lab results matching predicted ranking closely
    lab_results = [
        {
            'id': row['combo_id'],
            'decode_tok_s': (row['predicted_tok_s'] or 300.0) + (5.0 if idx == 0 else -2.0),
            'parity': True,
            'status': 'measured',
        }
        for idx, row in enumerate(report['matrix'])
    ]
    updated = cdr_pipeline.attach_lab_effectiveness(report, lab_results)
    assert updated['status'] == 'completed'
    assert updated['effectiveness']['measured_count'] == 8
    assert updated['effectiveness']['spearman_rho'] is not None and updated['effectiveness']['spearman_rho'] > 0.8
    assert updated['effectiveness']['top_3_hit'] is True

    rep_path, hm_path = cdr_pipeline.write_cdr_artifacts(tmp_path, updated)
    assert rep_path.is_file() and hm_path.is_file()
