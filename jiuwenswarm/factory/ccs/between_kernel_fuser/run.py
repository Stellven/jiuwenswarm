#!/usr/bin/env python3
"""Native CC runner for selective Spark and Granite graph fusion."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jiuwenswarm.factory.cc_mimo_tools import (
    _strip_c_comments_and_strings, added_c_source, check_opt_in_source, dispatch_actor_tool, local_patch_check,
    snapshot_diff,
)

DOMAIN_HOOK_PATTERNS = (
    'ggml_cuda_can_fuse',
    'GGML_OP_RMS_NORM',
    'GGML_OP_ROPE',
    'GGML_OP_GLU',
    'ggml_cuda_op_swiglu',
    'build_moe_ffn',
    'build_layer_ffn',
    'LLAMA_GRANITE_MOE_SHEXP',
    'LLAMA_GRANITE_RES_SCALE',
    'cudaTriggerProgrammaticLaunchCompletion',
    'cudaGridDependencySynchronize',
)
ENV_GATE = 'LLAMA_KERNEL_FUSE'
MARKER_PREFIX = 'between_kernel_fuser'


def verify(inputs: dict) -> dict:
    checkout = inputs['checkout']
    patch = local_patch_check(checkout, base_commit=inputs.get('base_commit'))
    checks = [
        dict(name='local_patch_check', status='pass' if patch['passed'] else 'fail',
             detail=dict(paths=patch['paths'][:12], issues=patch['issues'][:4], warnings=patch['warnings'][:4])),
    ]
    if not patch['passed']:
        return dict(done=False, checks=checks)
    try:
        candidate = snapshot_diff(checkout, base=patch['base_commit'])
        if sha256(candidate).hexdigest() != patch['diff_sha256']:
            raise ValueError('Checkout changed during verification')
    except (OSError, ValueError) as exc:
        checks.append(dict(name='candidate_diff', status='fail', detail=str(exc)))
        return dict(done=False, checks=checks)

    added = added_c_source(candidate)
    checks.extend(check_opt_in_source(added, ENV_GATE, MARKER_PREFIX))
    code = _strip_c_comments_and_strings(added)
    fusion_patterns = re.findall(r'\bggml_cuda_can_fuse\s*\([^;{}]*\{([^{}]*)\}', code)
    expert_ops = [re.findall(r'\bGGML_OP_MUL_MAT_ID\b', pattern) for pattern in fusion_patterns]
    mixed_pattern = any(experts and re.search(r'\bGGML_OP_FLASH_ATTN(?:_EXT)?\b', pattern)
                        for experts, pattern in zip(expert_ops, fusion_patterns))
    multi_projection = any(len(experts) >= 3 for experts in expert_ops)
    touched = {Path(path).stem.lower() for path in patch['paths']}
    attention = sorted(name for name in touched if re.match(r'(?:fattn|flash[_-]?attn)', name))
    expert = sorted(name for name in touched if re.match(r'(?:mmvq|mmq|mmid|mmvf|mmf)(?:$|[-_])', name))
    checks.extend([
        dict(name='anti_megakernel_guard', status='fail' if attention or mixed_pattern else 'pass',
             detail=dict(attention_kernel_edits=attention, mixed_attention_expert_pattern=mixed_pattern)),
        dict(name='anti_persistent_expert_gemm_guard', status='fail' if expert or multi_projection else 'pass',
             detail=dict(expert_kernel_edits=expert, three_or_more_expert_matmuls=multi_projection)),
    ])
    pdl_calls = ('cudaTriggerProgrammaticLaunchCompletion', 'cudaGridDependencySynchronize')
    pdl_launch = ('cudaLaunchAttributeProgrammaticStreamSerialization', 'cudaGraphDependencyTypeProgrammatic')
    pdl_sites = [symbol for symbol in (*pdl_calls, *pdl_launch) if re.search(rf'\b{symbol}\b', code)]
    if pdl_sites:
        paired = all(symbol in pdl_sites for symbol in pdl_calls) and any(symbol in pdl_sites for symbol in pdl_launch)
        checks.append(dict(name='pdl_launch_contract', status='pass' if paired else 'fail',
                           detail={'found': pdl_sites, 'required_calls': list(pdl_calls),
                                   'required_one_of': list(pdl_launch)}))

    return dict(done=all(check['status'] != 'fail' for check in checks), checks=checks)


def main() -> None:
    packet = json.loads(sys.stdin.read() or '{}')
    cap = packet.get('capability')
    inputs = packet.get('inputs') or {}
    if cap in {'locate_hooks', 'local_patch_check'}:
        reply = dispatch_actor_tool(cap, inputs, domain_patterns=DOMAIN_HOOK_PATTERNS)
        print(json.dumps(reply))
        return
    if cap == 'verify':
        try:
            print(json.dumps(dict(outcome='ok', outputs=verify(inputs))))
            return
        except (KeyError, OSError, TypeError, ValueError) as exc:
            error = dict(code='INVALID_INPUT', message=str(exc))
    else:
        error = dict(code='INVALID_INPUT', message=f'Unknown capability: {cap}')
    print(json.dumps(dict(outcome='error', error=error)))


if __name__ == '__main__':
    main()
