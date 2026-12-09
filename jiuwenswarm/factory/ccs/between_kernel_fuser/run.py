#!/usr/bin/env python3
"""Native CC runner for backend.build_between_kernel_fuser (uSmith-inspired GB10 optimization CC)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jiuwenswarm.factory.cc_mimo_tools import dispatch_actor_tool, local_patch_check

DOMAIN_HOOK_PATTERNS = ['ggml_cuda_op_rms_norm', 'ggml_cuda_op_rope', 'ggml_cuda_op_silu', 'ggml_cuda_op_mul_mat_id', 'ggml_cuda_op_argsort', 'build_moe_ffn']
ENV_GATE = 'LLAMA_KERNEL_FUSE'
MARKER_PREFIX = 'between_kernel_fuser'


def _added_code(checkout: str, base_commit: str | None) -> tuple[str, list[str]]:
    args = ['git', '--no-optional-locks', '-C', checkout, 'diff', '--unified=0']
    if base_commit:
        args.append(base_commit)
    diff = subprocess.run(args, capture_output=True, text=True, check=False).stdout
    added_lines = []
    files = []
    for line in diff.splitlines():
        if line.startswith('+++ b/'):
            files.append(line[6:].strip())
        elif line.startswith('+') and not line.startswith('+++'):
            added_lines.append(line[1:])
    return '\n'.join(added_lines), files


def verify(inputs: dict) -> dict:
    checkout = str(inputs['checkout'])
    base_commit = inputs.get('base_commit')
    patch = local_patch_check(checkout, base_commit=base_commit)
    checks = [
        dict(name='local_patch_check', status='pass' if patch['passed'] else 'fail',
             detail=dict(paths=patch['paths'], issues=patch['issues'], warnings=patch['warnings'])),
    ]
    added, files = _added_code(checkout, base_commit)
    if not files:
        checks.append(dict(name='non_empty_diff', status='fail', detail='No modified source files found'))
        return dict(done=False, checks=checks)

    has_gate = ENV_GATE in added
    checks.append(dict(
        name='opt_in_env_gate',
        status='pass' if has_gate else 'fail',
        detail=f'Required opt-in gate {ENV_GATE} ' + ('found' if has_gate else 'missing in added lines'),
    ))

    marker_re = re.compile(rf'(?:LLAMA_LOG_INFO|GGML_LOG_INFO|LOG_INF)\s*\([^;]*{re.escape(MARKER_PREFIX)}:\s*active')
    has_marker = bool(marker_re.search(added))
    checks.append(dict(
        name='activation_marker_lv3',
        status='pass' if has_marker else 'fail',
        detail=f'Required -lv 3 marker "{MARKER_PREFIX}: active" ' + ('found' if has_marker else 'missing'),
    ))

    touches_attn = any('fattn' in f.lower() or 'flash_attn' in f.lower() for f in files)
    touches_moe = any('mmvq' in f.lower() or 'mmq' in f.lower() or 'mmid' in f.lower() for f in files)
    megakernel_risk = touches_attn and touches_moe
    checks.append(dict(
        name='anti_megakernel_guard',
        status='fail' if megakernel_risk else 'pass',
        detail='Diff touches both FlashAttention and MoE matmul kernels (uSmith +244us megakernel regression risk)' if megakernel_risk else 'Selective fusion scope OK (no Attention+MoE megakernel)',
    ))

    done = all(c['status'] == 'pass' for c in checks)
    return dict(done=done, checks=checks)


def main() -> None:
    packet = json.loads(sys.stdin.read() or '{}')
    cap = packet.get('capability')
    inputs = packet.get('inputs') or {}
    if cap in {'locate_hooks', 'local_patch_check'}:
        reply = dispatch_actor_tool(
            packet,
            default_patterns=DOMAIN_HOOK_PATTERNS,
        )
        print(json.dumps(reply))
        return
    if cap == 'verify':
        out = verify(inputs)
        print(json.dumps(dict(state='succeeded' if out['done'] else 'failed', outputs=out)))
        return
    print(json.dumps(dict(state='failed', error=f'Unknown capability: {cap}')))


if __name__ == '__main__':
    main()
