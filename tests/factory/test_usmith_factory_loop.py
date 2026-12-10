"""Offline verification tests for uSmith-inspired Software Factory upgrades:
1. Persistent TACTICS.md ledger + immutable GOAL.md lock + injection into build_agent_context.
2. 3-Level Lab critical-path profile extraction and actor bottleneck guidance.
3. Self-calibrating GB10 roofline predictor (RAM overflow pruning + residual calibration + 2D Pareto frontier).
4. Anti-gaming promotion gates in acceptance.validate_promotion (TTFT ceiling, activation markers, parity probe).

Zero live OpenAI calls, zero real Lab execution.
"""
from __future__ import annotations

import pytest

from jiuwenswarm.factory import (
    acceptance,
    campaign_advisor,
    lab_profile_feedback,
    perf_predictor,
    scheduler_direct,
    tactics_ledger,
)
from jiuwenswarm.factory.store import Store


def test_tactics_ledger_persists_winners_and_negative_lessons_into_agent_context(tmp_path):
    home = tmp_path / 'factory'
    goal_path = tactics_ledger.lock_campaign_goal(home, 'Beat 14.06 tok/s on Spark GB10 with IQ2_XS full GPU offload')
    assert goal_path.is_file()
    assert 'Max TTFT Regression' in goal_path.read_text(encoding='utf-8')
    # Re-locking without overwrite=True refuses to redefine SLA gates mid-campaign.
    with pytest.raises(FileExistsError):
        tactics_ledger.lock_campaign_goal(home, 'Relax TTFT gate')

    with Store(home) as store:
        store.create_task(dict(task_id='t-tac', objective='MiMo Spark GB10 IQ2_XS', allowed_effects=[]))
        rec = tactics_ledger.record_tactic(store, 't-tac', dict(
            tactic_id='win-cuda-graph-iq2xs',
            hypothesis='Keep whole-step CUDA Graph capture on Uniform IQ2_XS',
            category='between_kernel',
            pack_id='uniform-iq2-xs',
            cc='backend.build_quantized_matmul_kernel',
            env_gate='LLAMA_QMM_SWITCH=1',
            outcome='promoted',
            predicted_decode_tok_s=42.0,
            measured_decode_tok_s=44.5,
            measured_ttft_s=0.055,
            lesson='Eliminating per-layer host sync kept CUDA Graph intact (+3.1x over --cpu-moe MXFP4).',
        ))
        assert rec['obs_id']
        tactics_md = home / 'TACTICS.md'
        assert tactics_md.is_file()
        md_text = tactics_md.read_text(encoding='utf-8')
        assert 'win-cuda-graph-iq2xs' in md_text
        assert 'seed-anti-megakernel' in md_text

        ctx = scheduler_direct.build_agent_context(
            store,
            store.get_task('t-tac'),
            dict(node_id='integrate_v1', title='v1', branch=dict(hypothesis='h1')),
        )
        assert ctx['tactics_lessons']
        assert any(t['tactic_id'] == 'win-cuda-graph-iq2xs' for t in ctx['tactics_lessons'])


def test_lab_profile_feedback_identifies_critical_path_bottlenecks(tmp_path):
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='t-prof', objective='Profile feedback', allowed_effects=[]))
        # Case 1: --cpu-moe bottleneck (mirrors our Run 1/2 MXFP4 baseline)
        store.append_observation('t-prof', dict(
            obs_id='labreq-cpu:report',
            kind='lab_report',
            values=dict(
                request_id='labreq-cpu',
                profile=dict(
                    step_ms=71.1,
                    n_kernels=1576,
                    cuda_graph_captured=False,
                    achieved_bw_gbs=38.0,
                    host_sync_count=48,
                    top_ops=[
                        dict(op='MUL_MAT_ID', dtype='MXFP4', backend='CPU', ms=54.2, pct_step=76.2),
                        dict(op='FLASH_ATTN', dtype='F16', backend='CUDA', ms=4.1, pct_step=5.8),
                    ],
                ),
            ),
        ))
        prof_cpu = lab_profile_feedback.extract_lab_profile(store, 't-prof', 'labreq-cpu')
        assert prof_cpu['bw_utilization_pct'] == round(38.0 / 273.0 * 100.0, 1)
        summary_cpu = lab_profile_feedback.summarize_bottlenecks_for_actor(prof_cpu)
        assert summary_cpu['dominant_class'] == 'deployment'
        assert any('full GPU offload' in r for r in summary_cpu['recommendations'])
        assert any('CUDA Graph' in r for r in summary_cpu['recommendations'])

        # Case 2: GPU-resident IQ2_XS bandwidth-bound MUL_MAT_ID
        store.append_observation('t-prof', dict(
            obs_id='labreq-gpu:report',
            kind='lab_report',
            values=dict(
                request_id='labreq-gpu',
                profile=dict(
                    step_ms=26.0,
                    n_kernels=640,
                    cuda_graph_captured=True,
                    achieved_bw_gbs=115.0,
                    host_sync_count=0,
                    top_ops=[
                        dict(op='MUL_MAT_ID', dtype='IQ2_XS', backend='CUDA', ms=16.5, pct_step=63.5),
                    ],
                ),
            ),
        ))
        prof_gpu = lab_profile_feedback.extract_lab_profile(store, 't-prof', 'labreq-gpu')
        summary_gpu = lab_profile_feedback.summarize_bottlenecks_for_actor(prof_gpu)
        assert summary_gpu['dominant_class'] == 'between_kernel'
        assert any('mmq-few' in r for r in summary_gpu['recommendations'])


def test_gb10_perf_predictor_prunes_ram_overflow_self_calibrates_and_tracks_pareto(tmp_path):
    mxfp4_full = dict(id='mxfp4-full', label='MXFP4 full', size_gb=167.37, quant_family='MXFP4')
    iq2xs = dict(id='uniform-iq2-xs', label='Uniform IQ2_XS', size_gb=94.04, quant_family='IQ2_XS')

    p_mxfp4 = perf_predictor.predict_candidate(mxfp4_full, full_gpu=True)
    p_iq2xs = perf_predictor.predict_candidate(iq2xs, full_gpu=True, cuda_graph=True)
    p_iq2xs_spec = perf_predictor.predict_candidate(iq2xs, full_gpu=True, cuda_graph=True, speculative_k=4, speculative_al=2.6)

    assert p_mxfp4['fits_ram'] is False
    assert p_mxfp4['effective_full_gpu'] is False
    assert p_iq2xs['fits_ram'] is True
    assert p_iq2xs['predicted_decode_tok_s'] > p_mxfp4['predicted_decode_tok_s'] * 3.0
    assert p_iq2xs_spec['predicted_decode_tok_s'] > p_iq2xs['predicted_decode_tok_s']

    # Self-calibration updates gpu_bw_efficiency toward measured Lab reality
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='t-cal', objective='Calibrate', allowed_effects=[]))
        before = perf_predictor.latest_calibration(store)['gpu_bw_efficiency']
        after = perf_predictor.calibrate_predictor(
            store, 't-cal', 'labreq-1',
            predicted_decode_tok_s=p_iq2xs['predicted_decode_tok_s'],
            measured_decode_tok_s=p_iq2xs['predicted_decode_tok_s'] * 0.8,
            full_gpu=True,
        )
        assert after['gpu_bw_efficiency'] < before
        assert after['samples'] == 1
        assert perf_predictor.latest_calibration(store)['samples'] == 1

    # 2D Pareto frontier keeps non-dominated points only
    front = perf_predictor.pareto_frontier([
        dict(name='dominated', throughput_tok_s=40.0, interactivity_tok_s_per_user=30.0),
        dict(name='fast_single', throughput_tok_s=55.0, interactivity_tok_s_per_user=55.0),
        dict(name='high_batch', throughput_tok_s=180.0, interactivity_tok_s_per_user=35.0),
    ])
    assert [c['name'] for c in front] == ['fast_single', 'high_batch']


def test_acceptance_anti_gaming_gates_block_ttft_regression_missing_markers_and_bad_parity(tmp_path):
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='t-acc', objective='Anti-gaming gates', allowed_effects=[]))

        # 1. Candidate games decode ITL by blowing up TTFT (1.5s vs 0.662s baseline, +126% > +10%)
        obs_ttft = store.append_observation('t-acc', dict(
            kind='lab_report',
            values=dict(
                request_id='labreq-ttft',
                valid=True,
                report=dict(
                    verdict='pass',
                    metrics=dict(decode_tok_s=45.0, ttft_s=1.50),
                    engine_markers=['quantized_matmul_kernel: active'],
                    parity_probe=dict(passed=True, prompts=3),
                ),
            ),
        ))
        with pytest.raises(ValueError, match='TTFT anti-gaming gate'):
            acceptance.validate_promotion(
                store, 't-acc', report_obs_id=obs_ttft['obs_id'],
                baseline_ttft_s=0.662, max_ttft_regression_pct=10.0,
            )

        # 2. Candidate has empty engine_markers (stock path executed, like Run 1C/2A)
        obs_nomark = store.append_observation('t-acc', dict(
            kind='lab_report',
            values=dict(
                request_id='labreq-nomark',
                valid=True,
                report=dict(
                    verdict='pass',
                    metrics=dict(decode_tok_s=45.0, ttft_s=0.06),
                    engine_markers=[],
                    parity_probe=dict(passed=True, prompts=3),
                ),
            ),
        ))
        with pytest.raises(ValueError, match='engine_markers is empty'):
            acceptance.validate_promotion(
                store, 't-acc', report_obs_id=obs_nomark['obs_id'],
                require_activation_markers=True,
            )

        # 3. Candidate fails 3-prompt parity probe
        obs_badpar = store.append_observation('t-acc', dict(
            kind='lab_report',
            values=dict(
                request_id='labreq-badpar',
                valid=True,
                report=dict(
                    verdict='pass',
                    metrics=dict(decode_tok_s=45.0, ttft_s=0.06),
                    engine_markers=['mimo_moe_specialist: active'],
                    parity_probe=dict(passed=False, prompts=3),
                ),
            ),
        ))
        with pytest.raises(ValueError, match='parity_probe'):
            acceptance.validate_promotion(
                store, 't-acc', report_obs_id=obs_badpar['obs_id'],
                require_parity_probe=True,
            )

        # 4. Clean candidate passing all 3 anti-gaming gates is promoted!
        obs_good = store.append_observation('t-acc', dict(
            kind='lab_report',
            values=dict(
                request_id='labreq-good',
                valid=True,
                report=dict(
                    verdict='pass',
                    metrics=dict(decode_tok_s=48.0, ttft_s=0.055),
                    engine_markers=['quantized_matmul_kernel: active'],
                    parity_probe=dict(passed=True, prompts=3),
                ),
            ),
        ))
        promoted = acceptance.validate_promotion(
            store, 't-acc', report_obs_id=obs_good['obs_id'],
            baseline_ttft_s=0.662, max_ttft_regression_pct=10.0,
            require_activation_markers=True, require_parity_probe=True,
        )
        assert promoted['promoted'] is True
