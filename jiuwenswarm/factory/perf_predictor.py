"""Self-calibrating DGX Spark GB10 roofline performance predictor and 2D Pareto frontier tracker.

Adapted from uSmith (arXiv:2612.02898, Sec. 4.2 & 5.2):
- Predict candidate decode tok/s and TTFT BEFORE spending OpenAI actor turns or Spark GPU hours.
- Prune configurations that overflow 121.69 GiB unified RAM or cannot beat the Pareto frontier.
- Self-calibrate effective bandwidth efficiency whenever a measured Lab report misses prediction.
"""
from __future__ import annotations

import json
import time

CALIBRATION_KIND = 'predictor_calibration'
GB10_PEAK_BW_GBS = 273.0
GB10_USABLE_RAM_GIB = 121.69
GB10_KV_RUNTIME_RESERVE_GIB = 10.0

QUANT_BPW = {
    'IQ2_XS': 2.06,
    'IQ2_XXS': 2.06,
    'MIXED_IQ3_XXS': 2.45,
    'MIXED_Q2K_IQ2XS': 2.55,
    'MIXED_MXFP4': 2.95,
    'MXFP4': 4.25,
}


def latest_calibration(store=None) -> dict:
    """Return latest calibrated GB10 efficiency parameters (or sensible first-principles defaults)."""
    default = dict(
        gpu_bw_efficiency=0.62,       # fraction of 273 GB/s achieved on full-GPU decode
        cpu_moe_bw_gbs=38.0,          # effective ARM CPU + unified-RAM bandwidth under --cpu-moe
        launch_overhead_ms=2.4,       # per-step host/kernel launch overhead without CUDA Graph
        cuda_graph_launch_ms=0.35,    # per-step launch overhead with whole-step CUDA Graph
        samples=0,
    )
    if store is None:
        return default
    host = getattr(store, '_store', store)
    try:
        row = host._db.execute(
            'SELECT "values" FROM observations WHERE kind = ? ORDER BY created DESC, rowid DESC LIMIT 1',
            (CALIBRATION_KIND,),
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
    active_params_b: float = 15.0,
    full_gpu: bool = True,
    cuda_graph: bool = True,
    speculative_k: int = 1,
    speculative_al: float = 1.0,
    prompt_tokens: int = 16,
    calibration: dict | None = None,
) -> dict:
    """Predict GB10 decode tok/s, TTFT, and RAM feasibility for a candidate pack + runtime config."""
    cal = dict(latest_calibration(None))
    if calibration:
        cal.update(calibration)

    size_gb = float(pack.get('size_gb') or 94.04)
    quant_family = str(pack.get('quant_family') or 'IQ2_XS')
    bpw = float(QUANT_BPW.get(quant_family, 2.5))

    fits_ram = (size_gb + GB10_KV_RUNTIME_RESERVE_GIB) <= GB10_USABLE_RAM_GIB
    effective_full_gpu = bool(full_gpu and fits_ram)

    # Active bytes read per decode step (GiB)
    active_bytes_gb = (active_params_b * bpw) / 8.0
    if effective_full_gpu:
        eff_bw = GB10_PEAK_BW_GBS * float(cal['gpu_bw_efficiency'])
        launch_ms = float(cal['cuda_graph_launch_ms'] if cuda_graph else cal['launch_overhead_ms'])
    else:
        eff_bw = float(cal['cpu_moe_bw_gbs'])
        launch_ms = float(cal['launch_overhead_ms']) * 1.5

    # Speculative decoding amortizes shared weights across K draft tokens (sublinear extra expert reads).
    k = max(int(speculative_k), 1)
    al = max(float(speculative_al), 1.0) if k > 1 else 1.0
    # Shared dense weights (~35%) read once; routed MoE experts (~65%) overlap across K draft tokens.
    expert_read_multiplier = 1.0 if k == 1 else (0.35 + 0.65 * (1.0 + 0.35 * (k - 1)))
    step_ms = (active_bytes_gb * expert_read_multiplier / max(eff_bw, 1.0)) * 1000.0 + launch_ms
    decode_tok_s = round((al * 1000.0) / max(step_ms, 0.1), 2)

    # TTFT estimate: GPU prefill vs CPU-MoE prefill
    prefill_tok_s = 650.0 if effective_full_gpu else 24.0
    ttft_s = round((prompt_tokens / prefill_tok_s) + (0.015 if effective_full_gpu else 0.04), 3)

    rationale = (
        f"{'Full GPU' if effective_full_gpu else 'CPU-MoE fallback (RAM overflow)'} on {pack.get('label', quant_family)} "
        f"({size_gb:.1f} GB, ~{active_bytes_gb:.2f} GB active/tok @ {eff_bw:.1f} GB/s"
        f"{f', spec K={k} AL={al:.1f}' if k > 1 else ''})"
    )
    return dict(
        pack_id=pack.get('id'),
        fits_ram=fits_ram,
        effective_full_gpu=effective_full_gpu,
        predicted_decode_tok_s=decode_tok_s,
        predicted_ttft_s=ttft_s,
        predicted_step_ms=round(step_ms, 2),
        bw_ceiling_tok_s=round(GB10_PEAK_BW_GBS / max(active_bytes_gb, 0.1), 2),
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
) -> dict:
    """Self-calibrate GB10 bandwidth efficiency from a real Lab measurement (uSmith Sec. 4.2)."""
    host = getattr(store, '_store', store)
    cal = latest_calibration(host)
    ratio = float(measured_decode_tok_s) / max(float(predicted_decode_tok_s), 0.1)
    # Damped multiplicative update (EMA alpha=0.5) clamped to physical bounds.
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
        kind=CALIBRATION_KIND,
        values=cal,
        source_artifacts=[],
        error={},
        host_run={'by': 'perf_predictor'},
        confidence=1.0,
        limitations='Self-calibrated GB10 roofline efficiency from Lab measurement.',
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
