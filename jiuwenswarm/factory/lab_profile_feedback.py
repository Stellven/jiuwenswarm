"""3-Level Lab critical-path profiling ingestion and actor bottleneck feedback.

Adapted from uSmith (arXiv:2612.02898, Sec. 3.1-3.3 & App. H):
  Level 1: Request-path breakdown (tokenize, queue, prefill, decode, kv_transfer)
  Level 2: Step / Op critical-path timings (top ops, CUDA graph status, achieved HBM BW)
  Level 3: Sync / Launch overhead attribution (producer compute vs. host-sync / handoff wait)
"""
from __future__ import annotations

import json

GB10_PEAK_BW_GBS = 273.0


def extract_lab_profile(store, task_id: str, request_id: str, *, report_result: dict | None = None) -> dict | None:
    """Extract normalized 3-level profile data from a Lab report observation or attached profile JSON."""
    host = getattr(store, '_store', store)
    values = {}
    try:
        obs = host.read(task_id, f'{request_id}:report')
        if isinstance(obs, dict):
            values = obs.get('values') or {}
    except Exception:
        pass
    if not values and isinstance(report_result, dict):
        values = report_result.get('report') if isinstance(report_result.get('report'), dict) else report_result

    raw_profile = values.get('profile') or (values.get('report') or {}).get('profile')
    if not isinstance(raw_profile, dict):
        for fitem in (values.get('files') or ()):
            if isinstance(fitem, dict) and 'profile' in str(fitem.get('name') or '').lower() and fitem.get('artifact_id'):
                try:
                    raw_profile = json.loads(host.artifact_bytes(task_id, fitem['artifact_id']).decode('utf-8'))
                    break
                except Exception:
                    pass
    if not isinstance(raw_profile, dict):
        return None

    step_ms = raw_profile.get('step_ms')
    achieved_bw = raw_profile.get('achieved_bw_gbs')
    peak_bw = float(raw_profile.get('peak_bw_gbs') or GB10_PEAK_BW_GBS)
    bw_util = round((float(achieved_bw) / peak_bw) * 100.0, 1) if achieved_bw is not None and peak_bw > 0 else None

    top_ops = []
    for op in (raw_profile.get('top_ops') or ()):
        if not isinstance(op, dict):
            continue
        top_ops.append(dict(
            op=str(op.get('op') or 'unknown'),
            dtype=str(op.get('dtype') or ''),
            backend=str(op.get('backend') or 'unknown'),
            ms=float(op.get('ms') or 0.0),
            pct_step=float(op.get('pct_step') or 0.0),
        ))
    top_ops.sort(key=lambda x: x['pct_step'] or x['ms'], reverse=True)

    return dict(
        request_id=request_id,
        request_breakdown_ms=dict(raw_profile.get('request_breakdown_ms') or {}),
        step_ms=float(step_ms) if step_ms is not None else None,
        n_kernels=raw_profile.get('n_kernels'),
        cuda_graph_captured=raw_profile.get('cuda_graph_captured'),
        achieved_bw_gbs=float(achieved_bw) if achieved_bw is not None else None,
        bw_utilization_pct=bw_util,
        host_sync_count=raw_profile.get('host_sync_count'),
        launch_overhead_ms=raw_profile.get('launch_overhead_ms'),
        top_ops=top_ops[:8],
    )


def summarize_bottlenecks_for_actor(profile: dict | None) -> dict:
    """Turn a 3-level Lab profile into concrete top-3 bottleneck guidance for coding actors & advisor."""
    if not isinstance(profile, dict):
        return dict(has_profile=False, dominant_class='unknown', top_ops=[], recommendations=[])

    top3 = list(profile.get('top_ops') or ())[:3]
    recs = []
    dominant_class = 'between_kernel'

    cpu_dom = any(op.get('backend', '').upper() == 'CPU' and op.get('pct_step', 0.0) >= 30.0 for op in top3)
    if cpu_dom:
        dominant_class = 'deployment'
        recs.append('Top critical-path op runs on CPU (>30% of step); switch to full GPU offload (-ngl 99, no --cpu-moe) on a <=110 GB pack.')

    if profile.get('cuda_graph_captured') is False or (profile.get('host_sync_count') or 0) > 2:
        if dominant_class != 'deployment':
            dominant_class = 'serving_runtime'
        recs.append('CUDA Graph capture is disabled or host syncs occur inside decode; eliminate host syncs in MUL_MAT_ID so whole-step CUDA Graph replay engages.')

    bw_util = profile.get('bw_utilization_pct')
    if bw_util is not None and bw_util < 50.0 and not cpu_dom:
        if dominant_class == 'between_kernel':
            recs.append(f'Achieved memory bandwidth is only {bw_util}% of 273 GB/s; focus on between-kernel fusion/boundary reduction and SM121 MMVQ/mmq-few dispatch (not blind megakernels).')

    if top3 and top3[0].get('backend', '').upper() == 'CUDA' and top3[0].get('pct_step', 0.0) >= 45.0:
        recs.append(f"Primary GPU bottleneck is {top3[0]['op']} ({top3[0]['dtype']}, {top3[0]['pct_step']:.1f}% of step); target in-register dequantization and batch=2..8 mmq-few speculative verification.")

    req = profile.get('request_breakdown_ms') or {}
    if (req.get('tokenize_ms') or 0) > 50.0 or (req.get('queue_ms') or 0) > 50.0:
        recs.append('Request-path overhead (tokenization/queueing > 50ms) is significant; optimize serving frontend before micro-tuning kernels.')

    return dict(
        has_profile=True,
        dominant_class=dominant_class,
        bw_utilization_pct=bw_util,
        cuda_graph_captured=profile.get('cuda_graph_captured'),
        top_ops=top3,
        recommendations=recs,
    )
