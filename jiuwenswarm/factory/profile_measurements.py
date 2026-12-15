"""Validate profile evidence and project measured decode work into CC routing inputs."""
from collections import defaultdict
import json
import math
from pathlib import Path
import re

from . import kernel_profile as kp

TIMING_SOURCES = {'tier3a_cuda_events': 'cuda_event_ops', 'tier3a_nsys': 'nsys_decode_trace',
                  'tier3b_ncu': 'nsys_decode_trace_with_ncu_dram_counters'}
BOTTLENECKS = {'memory_bw', 'compute', 'launch_overhead', 'hybrid'}

TARGETS = {
    "MUL_MAT_ID": ("backend.build_moe_block_fuser", "moe_block_fuser"),
    "SSM_SCAN": ("backend.build_mamba_block_fuser", "mamba_block_fuser"),
    "SSM_CONV": ("backend.build_mamba_block_fuser", "mamba_block_fuser"),
    "FLASH_ATTN": ("engine.gpu_kernel_lab", "flash_attention"),
    "ROPE": ("engine.gpu_kernel_lab", "rope"),
    "ATTENTION": ("engine.gpu_kernel_lab", "flash_attention"),
    "RMS_NORM": ("backend.build_between_kernel_fuser", "between_kernel_fuser"),
    "QUANTIZE": ("backend.build_quantized_matmul_kernel", "quantized_matmul_kernel"),
    "MUL_MAT": ("backend.build_quantized_matmul_kernel", "quantized_matmul_kernel"),
    "LAUNCH": ("backend.build_cuda_graph_pipeline", "cuda_graph_pipeline"),
    "FUSE": ("backend.build_between_kernel_fuser", "between_kernel_fuser"),
}
OP_PATTERNS = (
    ("MUL_MAT_ID", r"mul_mat_id|(?:mul_mat|mmvq|mmq)\w*[_<](?:id|moe)\b|topk_moe|moe_weighted"),
    ("SSM_SCAN", r"ssm_scan|selective_scan"),
    ("SSM_CONV", r"ssm_conv|causal_conv"),
    ("FLASH_ATTN", r"flash_att|fattn|flash_fwd|\bgqa\b"),
    ("ROPE", r"\brope|_rope"),
    ("RMS_NORM", r"rms_?norm"),
    ("QUANTIZE", r"quantize_q|quantize_mmq"),
    ("ATTENTION", r"soft_max|softmax"),
    ("MUL_MAT", r"mul_mat|gem[vm]|\bmm(?:q|vq)\w*"),
)

def op_type(name):
    lowered = name.lower()
    for op, pattern in OP_PATTERNS:
        if re.search(pattern, lowered):
            return op
    return "OTHER"

def target_scores(rows, bottleneck):
    """Use the five observed leaders and the decoded launch bottleneck."""
    scores = defaultdict(float)
    for row in sorted(rows, key=lambda r: -r["total_us"])[:5]:
        if (op := row["op_type"]) in TARGETS:
            scores[op] += row["pct_of_decode"] / 100
    if bottleneck == "launch_overhead":
        leader = max(scores.values(), default=0.)
        scores.update(LAUNCH=leader + 2., FUSE=leader + 1.)
    combined = defaultdict(float)
    for op, score in scores.items():
        combined[TARGETS[op]] += score
    return combined


# Stable llama.cpp GGUF general.file_type values for common profiling packs.
_GGUF_QUANT = {0: 'f32', 1: 'f16', 2: 'q4_0', 3: 'q4_1', 7: 'q8_0', 8: 'q5_0',
               9: 'q5_1', 10: 'q2_k', 11: 'q3_k_s', 12: 'q3_k_m', 13: 'q3_k_l',
               14: 'q4_k_s', 15: 'q4_k_m', 16: 'q5_k_s', 17: 'q5_k_m', 18: 'q6_k',
               19: 'iq2_xxs', 20: 'iq2_xs', 21: 'q2_k_s', 22: 'iq3_xs', 23: 'iq3_xxs',
               24: 'iq1_s', 25: 'iq4_nl', 26: 'iq3_s', 27: 'iq3_m', 28: 'iq2_s',
               29: 'iq2_m', 30: 'iq4_xs', 31: 'iq1_m', 32: 'bf16', 36: 'tq1_0',
               37: 'tq2_0', 38: 'mxfp4', 39: 'nvfp4', 40: 'q1_0', 41: 'q2_0', 42: 'f8_e4m3'}


def measured_quant(headers):
    types = {header['metadata'].get('general.file_type') for header in headers}
    return _GGUF_QUANT.get(types.pop()) if len(types) == 1 else None


def model_quant(path):
    from .ccs.performance_baseline.model_layout import inspect_gguf

    return measured_quant([inspect_gguf(Path(path))])


def project_native(doc, *, quant=None, arm=None):
    """Use only kernel timelines validated by the current Tier 3 contract."""
    kp.validate(doc)
    a, b = doc['tier3a'], doc['tier3b']
    if a['status'] != 'completed':
        return None
    wall_ms = a['decode_wall_ms_per_tok']
    launch_ms = a.get('launch_overhead_ms')
    ratio = b.get('arithmetic_intensity_ratio')
    if launch_ms is not None and launch_ms >= 0.15 * wall_ms:
        bottleneck = 'launch_overhead'
    elif b['status'] == 'completed' and ratio is not None:
        bottleneck = 'memory_bw' if ratio < 1 else 'compute'
    else:
        bottleneck = 'hybrid'
    tier = 'tier3b_ncu' if b['status'] == 'completed' else 'tier3a_nsys'
    steps = a['decode_steps']
    rows = [dict(row, op_type=op_type(row['name'])) for row in a['top_kernels']]
    provenance = dict(target_profile=doc['context']['target_profile'], timing_source=TIMING_SOURCES[tier],
                      arm=arm, quant=quant, decode_window_us=wall_ms * steps * 1000,
                      capture_decode_tokens=steps, workload_request_id=doc['context']['workload_sha256'])
    return dict(top_kernels=rows, bottleneck_class=bottleneck, profiler_tier=tier, provenance=provenance,
                recommended_cc_targets=[])


def _legacy_projection(profile):
    """Read the earlier scored-report attachment shape for local Lab custody."""
    tier = profile.get('profiler_tier')
    rows = profile.get('top_kernels')
    provenance = profile.get('provenance')
    recommendations = profile.get('recommended_cc_targets')
    if (profile.get('schema') != kp.SCHEMA or tier not in TIMING_SOURCES
            or profile.get('bottleneck_class') not in BOTTLENECKS
            or not isinstance(rows, list) or not 1 <= len(rows) <= 15 or not isinstance(provenance, dict)
            or not isinstance(recommendations, list) or len(recommendations) > 32
            or any(not isinstance(row, dict) or
                   any(not isinstance(row.get(key), str) or not row[key] for key in ('cc_id', 'slot'))
                   for row in recommendations)):
        raise ValueError('Invalid legacy profile evidence')
    window = provenance.get('decode_window_us')
    if window is not None and (type(window) not in (int, float) or not 0 < window < math.inf):
        raise ValueError('Invalid measured decode window')
    if 'capture_decode_tokens' in provenance:
        tokens = provenance['capture_decode_tokens']
        if type(tokens) is not int or not 1 <= tokens <= kp.MAX_DECODE_STEPS:
            raise ValueError('Invalid measured decode token count')
    previous, seen = math.inf, set()
    for row in rows:
        if (not isinstance(row, dict)
                or not all(isinstance(row.get(k), str) and row[k] for k in ('name', 'op_type'))
                or not all(type(row.get(k)) in (int, float) and 0 < row[k] < math.inf
                           for k in ('calls_per_tok', 'total_us', 'pct_of_decode'))
                or row['pct_of_decode'] > 100 or row['total_us'] > previous):
            raise ValueError('Invalid measured kernel row')
        identity = row['op_type'], row['name']
        implied = 100 * row['total_us'] / row['pct_of_decode']
        if (identity in seen or window is not None and not math.isclose(implied, window, rel_tol=1e-3)):
            raise ValueError('Duplicate or inconsistent measured kernel row')
        previous, window = row['total_us'], window or implied
        seen.add(identity)
    return profile


def read_path(path):
    with Path(path).open('rb') as stream:
        data = stream.read(kp.MAX_BYTES + 1)
    if len(data) > kp.MAX_BYTES:
        raise ValueError('Oversize kernel profile')
    return json.loads(data)


def load_profile(profile=None, *, path=None):
    if profile is not None and path is not None:
        raise ValueError('Supply kernel_profile or kernel_profile_path')
    if path is not None:
        profile = read_path(path)
    if profile is None:
        return None
    if not isinstance(profile, dict) or len(json.dumps(profile, allow_nan=False).encode()) > kp.MAX_BYTES:
        raise ValueError('Invalid kernel profile size or type')
    if 'context' in profile:
        return project_native(profile)
    return _legacy_projection(profile)


def profile_artifact(store, task_id, artifact_id, *, target=None, native=None):
    """Recheck the exact artifact bytes and attach only host-verified native metadata."""
    from .store import FactoryError

    if not isinstance(artifact_id, str) or not re.search(r':kernel-profile(?:-[a-f0-9]{16})?\.json$', artifact_id):
        return None
    try:
        entry = store.read_artifact(task_id, artifact_id)
        if entry['size'] > kp.MAX_BYTES:
            return None
        data = store.artifact_bytes(task_id, artifact_id)
        if native is not None:
            report = kp.read(data, native['context'])
            profile = project_native(report, quant=native['quant'], arm=native['arm'])
        else:
            doc = json.loads(data)
            if 'context' in doc:
                return None
            profile = load_profile(doc)
            # Ranking can use older profiles without capture metadata. Lab measurement custody cannot.
            if not profile or not all(profile['provenance'].get(key) for key in (
                    'capture_decode_tokens', 'decode_window_us')):
                return None
        if profile and (target is None or profile['provenance'].get('target_profile') == target):
            return dict(profile=profile, artifact_id=artifact_id, sha256=entry['sha256'])
    except (FactoryError, OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
