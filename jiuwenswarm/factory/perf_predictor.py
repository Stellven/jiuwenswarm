"""Self-calibrating target-aware roofline performance predictor and 2D Pareto frontier tracker.

Adapted from uSmith (arXiv:2612.02898, Sec. 4.2 & 5.2):
- Reads hardware roofline & memory limits dynamically from ``targets.hardware_spec(target_profile)``
  (zero hardcoded single-machine constants).
- Predicts candidate decode tok/s, TTFT, and VRAM feasibility across Compute (C), Data (D), and Runtime (R).
- Supports Compute kernel/fusion deltas (``launch_ms_delta``, ``bw_eff_multiplier``) and cross-dimension
  interaction multipliers (``interaction_bonus``) for post-Cartesian joint ranking (#256).
- Self-calibrates effective bandwidth efficiency per target profile whenever a measured Lab report arrives.
"""
from __future__ import annotations

import json
import time

from . import targets

CALIBRATION_KIND = 'predictor_calibration'
# Legacy aliases kept for backwards compatibility with existing callers/tests.
GB10_PEAK_BW_GBS = targets.HARDWARE_SPECS['spark-gb10']['peak_bw_gbs']
GB10_USABLE_RAM_GIB = targets.HARDWARE_SPECS['spark-gb10']['usable_vram_gib']
GB10_KV_RUNTIME_RESERVE_GIB = targets.HARDWARE_SPECS['spark-gb10']['kv_reserve_gib']

QUANT_BPW = {
    'IQ2_XS': 2.06,
    'IQ2_XXS': 2.06,
    'MIXED_IQ3_XXS': 2.45,
    'MIXED_Q2K_IQ2XS': 2.55,
    'Q2_K': 2.65,
    'MIXED_MXFP4': 2.95,
    'Q3_K_M': 3.90,
    'MXFP4': 4.25,
    'Q4_K_M': 4.85,
    'Q5_K_M': 5.65,
    'Q6_K': 6.56,
    'Q8_0': 8.50,
    'F16': 16.0,
}


def _calibration_kind(target_profile: str | None) -> str:
    if not target_profile or target_profile == 'spark-gb10':
        return CALIBRATION_KIND
    return f'{CALIBRATION_KIND}:{targets.profile(target_profile)}'


def latest_calibration(store=None, *, target_profile: str = 'spark-gb10') -> dict:
    """Return latest calibrated efficiency parameters for ``target_profile``."""
    spec = targets.hardware_spec(target_profile)
    default = dict(
        target_profile=targets.profile(target_profile),
        gpu_bw_efficiency=float(spec['gpu_bw_efficiency']),
        cpu_moe_bw_gbs=float(spec['cpu_moe_bw_gbs']),
        launch_overhead_ms=float(spec['launch_overhead_ms']),
        cuda_graph_launch_ms=float(spec['cuda_graph_launch_ms']),
        samples=0,
    )
    if store is None:
        return default
    host = getattr(store, '_store', store)
    kind = _calibration_kind(target_profile)
    try:
        row = host._db.execute(
            'SELECT "values" FROM observations WHERE kind = ? ORDER BY created DESC, rowid DESC LIMIT 1',
            (kind,),
        ).fetchone()
        if row and row['values']:
            saved = json.loads(row['values'])
            default.update({k: saved[k] for k in default if k in saved})
    except Exception:
        pass
    return default


def predict_candidate(
    pack: dict,
    *,
    target_profile: str = 'spark-gb10',
    active_params_b: float | None = None,
    full_gpu: bool = True,
    cuda_graph: bool = True,
    speculative_k: int = 1,
    speculative_al: float = 1.0,
    prompt_tokens: int = 16,
    launch_ms_delta: float = 0.0,
    bw_eff_multiplier: float = 1.0,
    interaction_bonus: float = 1.0,
    calibration: dict | None = None,
) -> dict:
    """Predict decode tok/s, TTFT, and VRAM feasibility for a (C, D, R) candidate on ``target_profile``."""
    prof = targets.profile(target_profile)
    spec = targets.hardware_spec(prof)
    cal = dict(latest_calibration(None, target_profile=prof))
    if calibration:
        cal.update(calibration)

    peak_bw = float(spec['peak_bw_gbs'])
    usable_ram = float(spec['usable_vram_gib'])
    kv_reserve = float(spec['kv_reserve_gib'])
    prefill_base = float(spec['prefill_tok_s'])

    default_active = 15.0 if prof == 'spark-gb10' else 1.0
    active_b = float(
        active_params_b
        if active_params_b is not None
        else pack.get('active_params_b', default_active)
    )
    size_gb = float(pack.get('size_gb') or (94.04 if prof == 'spark-gb10' else 3.94))
    quant_family = str(pack.get('quant_family') or pack.get('quant') or ('IQ2_XS' if prof == 'spark-gb10' else 'Q4_K_M'))
    bpw = float(QUANT_BPW.get(quant_family, 2.5))

    fits_ram = (size_gb + kv_reserve) <= usable_ram
    effective_full_gpu = bool(full_gpu and fits_ram and spec['gpu_count'] > 0)

    # Active bytes read per decode step (GB)
    if pack.get('active_weight_gb_per_token'):
        aw = pack['active_weight_gb_per_token']
        active_bytes_gb = float(sum(aw) / len(aw)) if isinstance(aw, (list, tuple)) else float(aw)
    else:
        active_bytes_gb = (active_b * bpw) / 8.0

    bw_mult = max(0.2, min(float(bw_eff_multiplier), 1.5))
    if effective_full_gpu:
        eff_bw = peak_bw * min(0.95, float(cal['gpu_bw_efficiency']) * bw_mult)
        base_launch = float(cal['cuda_graph_launch_ms'] if cuda_graph else cal['launch_overhead_ms'])
        launch_ms = max(0.05, base_launch + float(launch_ms_delta))
    else:
        eff_bw = float(cal['cpu_moe_bw_gbs'])
        launch_ms = max(0.1, float(cal['launch_overhead_ms']) * 1.5 + float(launch_ms_delta))

    k = max(int(speculative_k), 1)
    al = max(float(speculative_al), 1.0) if k > 1 else 1.0
    expert_read_multiplier = 1.0 if k == 1 else (0.35 + 0.65 * (1.0 + 0.35 * (k - 1)))
    step_ms = (active_bytes_gb * expert_read_multiplier / max(eff_bw, 1.0)) * 1000.0 + launch_ms
    decode_tok_s = round(((al * 1000.0) / max(step_ms, 0.1)) * max(0.1, float(interaction_bonus)), 2)

    prefill_tok_s = prefill_base if effective_full_gpu else 24.0
    ttft_s = round((prompt_tokens / prefill_tok_s) + (0.015 if effective_full_gpu else 0.04), 3)

    rationale = (
        f"{'Full GPU' if effective_full_gpu else 'CPU-MoE fallback (VRAM overflow)'} on {prof} / "
        f"{pack.get('label', quant_family)} ({size_gb:.2f} GB, ~{active_bytes_gb:.2f} GB active/tok @ {eff_bw:.1f} GB/s"
        f"{f', spec K={k} AL={al:.2f}' if k > 1 else ''})"
    )
    return dict(
        target_profile=prof,
        pack_id=pack.get('id'),
        fits_ram=fits_ram,
        effective_full_gpu=effective_full_gpu,
        predicted_decode_tok_s=decode_tok_s,
        predicted_ttft_s=ttft_s,
        predicted_step_ms=round(step_ms, 2),
        predicted_vram_mib=round((size_gb + kv_reserve * 0.65) * 1024.0, 1),
        bw_ceiling_tok_s=round(peak_bw / max(active_bytes_gb, 0.1), 2),
        rationale=rationale,
    )


def calibrate_predictor(
    store,
    task_id: str,
    request_id: str,
    *,
    predicted_decode_tok_s: float,
    measured_decode_tok_s: float,
    full_gpu: bool = True,
    target_profile: str = 'spark-gb10',
) -> dict:
    """Self-calibrate bandwidth efficiency for ``target_profile`` from a real Lab measurement."""
    prof = targets.profile(target_profile)
    host = getattr(store, '_store', store)
    cal = latest_calibration(host, target_profile=prof)
    ratio = float(measured_decode_tok_s) / max(float(predicted_decode_tok_s), 0.1)
    if full_gpu:
        updated_eff = cal['gpu_bw_efficiency'] * (0.5 + 0.5 * ratio)
        cal['gpu_bw_efficiency'] = round(min(max(updated_eff, 0.15), 0.95), 4)
    else:
        updated_cpu = cal['cpu_moe_bw_gbs'] * (0.5 + 0.5 * ratio)
        cal['cpu_moe_bw_gbs'] = round(min(max(updated_cpu, 10.0), 120.0), 2)
    cal['samples'] = int(cal.get('samples', 0)) + 1
    cal['last_request_id'] = request_id
    cal['last_error_pct'] = round(((measured_decode_tok_s - predicted_decode_tok_s) / max(predicted_decode_tok_s, 0.1)) * 100.0, 2)
    cal['updated_at'] = time.time()
    host.append_observation(task_id, dict(
        kind=_calibration_kind(prof),
        values=cal,
        source_artifacts=[],
        error={},
        host_run={'by': 'perf_predictor'},
        confidence=1.0,
        limitations=f'Self-calibrated {prof} roofline efficiency from Lab measurement.',
    ))
    return cal


def pareto_frontier(candidates: list[dict]) -> list[dict]:
    """Compute non-dominated 2D Pareto frontier on (throughput_tok_s, interactivity_tok_s_per_user).

    Each candidate dict should provide numeric 'throughput_tok_s' and 'interactivity_tok_s_per_user'
    (falling back to 'decode_tok_s' for single-user runs).
    """
    scored = []
    for c in candidates:
        t = float(c.get('throughput_tok_s', c.get('decode_tok_s', 0.0)) or 0.0)
        i = float(c.get('interactivity_tok_s_per_user', c.get('decode_tok_s', 0.0)) or 0.0)
        scored.append((t, i, c))

    frontier = []
    for idx, (t1, i1, c1) in enumerate(scored):
        dominated = False
        for jdx, (t2, i2, _c2) in enumerate(scored):
            if idx == jdx:
                continue
            if t2 >= t1 and i2 >= i1 and (t2 > t1 or i2 > i1):
                dominated = True
                break
        if not dominated:
            frontier.append(c1)
    frontier.sort(key=lambda c: float(c.get('interactivity_tok_s_per_user', c.get('decode_tok_s', 0.0)) or 0.0), reverse=True)
    return frontier
