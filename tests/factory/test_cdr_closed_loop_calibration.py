"""Unit tests for closed-loop CDR calibration, auto-ledger pruning, diversity, and screened sweep."""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess

from jiuwenswarm.factory import cdr_calibrator, cdr_pipeline, quant_cc_builder, variant_matrix
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec


def _make_slots(tmp_path: Path) -> list[SlotSpec]:
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.invalid'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
    (repo / 'mmvq.cu').write_text('int mmvq() { return 0; }\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'base'], cwd=repo, check=True)
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()

    (repo / 'mmvq.cu').write_text('int mmvq() { return 2; }\n', encoding='utf-8')
    subprocess.run(['git', 'add', 'mmvq.cu'], cwd=repo, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'mmvq-v2'], cwd=repo, check=True)
    pdir = tmp_path / 'p1'
    pdir.mkdir()
    subprocess.run(['git', 'format-patch', '-1', '-o', str(pdir), 'HEAD'], cwd=repo, check=True)
    raw = next(pdir.glob('*.patch')).read_bytes()
    subprocess.run(['git', 'reset', '--hard', '-q', base], cwd=repo, check=True)

    return [
        SlotSpec(
            name='compute_mmvq',
            dimension='C',
            owned_paths=('mmvq.cu',),
            options=(
                SlotOption(name='stock'),
                SlotOption(name='mmvq_v2', patch=raw, patch_sha256=hashlib.sha256(raw).hexdigest()),
            ),
        ),
        SlotSpec(
            name='data_pack',
            dimension='D',
            owned_paths=(),
            options=(
                SlotOption(name='stock', launch_flags={'-m': 'q4km.gguf'}),
                SlotOption(name='moe_q3k_kvf16', launch_flags={'-m': 'q3k.gguf'}),
                SlotOption(
                    name='moe_q3k_kvq8',
                    launch_flags={'-m': 'q3k.gguf', '-ctk': 'q8_0'},
                    requires_traits=('flash_attn',),
                ),
            ),
        ),
        SlotSpec(
            name='runtime_exec',
            dimension='R',
            owned_paths=(),
            options=(
                SlotOption(name='stock', env_flags={'GGML_CUDA_GRAPH_OPT': '0'}),
                SlotOption(name='flash_attn', launch_flags={'-fa': 'on'}, cdr_traits=('flash_attn',)),
                SlotOption(
                    name='graph_fa',
                    launch_flags={'-fa': 'on', '-ub': '512'},
                    env_flags={'GGML_CUDA_GRAPH_OPT': '1'},
                    cdr_traits=('flash_attn', 'cuda_graph'),
                ),
            ),
        ),
    ]


def test_closed_loop_wave2_auto_prunes_crashes_and_improves_calibration(tmp_path: Path) -> None:
    slots = _make_slots(tmp_path)

    # Intentionally biased Wave 1 predictor (over-scores moe_q3k_kvq8, under-scores moe_q3k_kvf16)
    def biased_predictor(combo: variant_matrix.VariantCombo) -> float:
        d = combo.choices['data_pack']
        r = combo.choices['runtime_exec']
        c = combo.choices['compute_mmvq']
        base = {'moe_q3k_kvq8': 280.0, 'moe_q3k_kvf16': 245.0, 'stock': 240.0}[d]
        if r == 'graph_fa':
            base += 10.0
        elif r == 'flash_attn':
            base += 4.0
        if c == 'mmvq_v2':
            base += 3.0
        return base

    # Ground-truth GPU oracle: moe_q3k_kvf16 + graph_fa wins; (moe_q3k_kvq8, flash_attn) crashes!
    def gpu_oracle(combo_id: str, choices: dict[str, str]) -> dict:
        d, r, c = choices['data_pack'], choices['runtime_exec'], choices['compute_mmvq']
        if d == 'moe_q3k_kvq8' and r == 'flash_attn':
            return {'id': combo_id, 'decode_tok_s': None, 'parity': False, 'status': 'exit_-6'}
        actual = {'moe_q3k_kvf16': 260.0, 'stock': 250.0, 'moe_q3k_kvq8': 242.0}[d]
        if r == 'graph_fa':
            actual += 8.0
        elif r == 'flash_attn':
            actual += 2.0
        if c == 'mmvq_v2':
            actual += 4.0
        return {'id': combo_id, 'decode_tok_s': actual, 'parity': True, 'status': 'measured'}

    # Wave 1 (uncalibrated) — balanced diversity ensures multiple D options are tested
    sel1, rep1, _ = cdr_pipeline.run_cdr_selection(
        slots, wave_id='wave-1', target_profile='bluezone-sm89', deliveries_budget=8,
        predictor=biased_predictor, max_option_share=0.5,
    )
    assert rep1['funnel']['patch_count'] == 1
    d_counts_w1 = {}
    for combo in sel1:
        d_counts_w1[combo.choices['data_pack']] = d_counts_w1.get(combo.choices['data_pack'], 0) + 1
    assert len(d_counts_w1) >= 2
    assert max(d_counts_w1.values()) <= 4  # <= 50% cap respected

    w1_results = [gpu_oracle(row['combo_id'], row['choices']) for row in rep1['matrix']]
    rep1_done = cdr_pipeline.attach_lab_effectiveness(rep1, w1_results)
    assert rep1_done['effectiveness']['mae_tok_s'] > 12.0

    # Wave 2 (closed-loop with prior_reports=[rep1_done])
    sel2, rep2, _ = cdr_pipeline.run_cdr_selection(
        slots, wave_id='wave-2', target_profile='bluezone-sm89', deliveries_budget=8,
        predictor=biased_predictor, prior_reports=[rep1_done], max_option_share=0.5,
    )
    assert rep2['calibration']['samples_used'] >= 4
    assert rep2['calibration']['auto_negative_rules'] >= 1
    # Crashing (moe_q3k_kvq8, flash_attn) must be completely pruned before GPU!
    assert not any(
        c.choices['data_pack'] == 'moe_q3k_kvq8' and c.choices['runtime_exec'] == 'flash_attn'
        for c in sel2
    )
    w2_results = [gpu_oracle(row['combo_id'], row['choices']) for row in rep2['matrix']]
    rep2_done = cdr_pipeline.attach_lab_effectiveness(rep2, w2_results)
    # Calibration slashes MAE and gets Top-3 Hit = True
    assert rep2_done['effectiveness']['mae_tok_s'] < rep1_done['effectiveness']['mae_tok_s'] * 0.5
    assert rep2_done['effectiveness']['top_3_hit'] is True


def test_screened_sweep_compiles_once_per_source_and_certifies_finalists(tmp_path: Path) -> None:
    slots = _make_slots(tmp_path)
    selected, _, _ = cdr_pipeline.run_cdr_selection(
        slots, wave_id='sweep-1', target_profile='bluezone-sm89', deliveries_budget=6,
    )
    build_calls: list[str] = []
    cert_calls: list[str] = []

    def build_fn(src_key: str, combo: variant_matrix.VariantCombo) -> str:
        build_calls.append(src_key)
        return f'/bin/{src_key}'

    def screen_fn(cid: str, combo: variant_matrix.VariantCombo, binary: str) -> dict:
        tok = 260.0 if combo.choices['data_pack'] == 'moe_q3k_kvf16' else 245.0
        return {'id': cid, 'decode_tok_s': tok, 'parity': True, 'status': 'screened'}

    def certify_fn(cid: str, combo: variant_matrix.VariantCombo, binary: str) -> dict:
        cert_calls.append(cid)
        return {'id': cid, 'decode_tok_s': 261.5, 'parity': True, 'status': 'certified'}

    out = cdr_pipeline.run_screened_sweep(
        selected, wave_id='sweep-1', build_fn=build_fn, screen_fn=screen_fn, certify_fn=certify_fn, finalist_k=2,
    )
    assert out['unique_builds'] == len(build_calls) <= 2  # only stock + mmvq_v2
    assert len(cert_calls) == 2
    assert len(out['results']) == len(selected)


def test_quant_cc_builder_proposes_moe_recipes_and_slot_option() -> None:
    recipes = quant_cc_builder.propose_quant_recipes({'is_moe': True, 'size_gb': 14.0}, vram_budget_mib=16376)
    names = [r.name for r in recipes]
    assert 'MoE_Q3K_DownQ4K' in names
    assert 'MoE_Q3K_Hybrid' in names
    opt = quant_cc_builder.pack_to_slot_option(recipes[0], '/models/custom.gguf')
    assert opt.name == 'MoE_Q3K_DownQ4K'
    assert opt.launch_flags['-m'] == '/models/custom.gguf'
    assert opt.gate_policy == 'quality_non_inferiority'
