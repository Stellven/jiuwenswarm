#!/usr/bin/env python3
"""Native CC runner for engine.build_speculative_verify (uSmith-inspired GB10 optimization CC)."""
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

DOMAIN_HOOK_PATTERNS = ['common_speculative', 'get_mmvq_mmid_max_batch', 'GGML_TYPE_IQ2_XS', 'GGML_TYPE_MXFP4', 'ggml_cuda_mul_mat_id', 'ngram', 'llama_decode']
ENV_GATE = 'LLAMA_SPEC_VERIFY'
MARKER_PREFIX = 'speculative_verify'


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

    done = all(c['status'] == 'pass' for c in checks)
    return dict(done=done, checks=checks)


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
            out = verify(inputs)
            for row in out['checks']:
                row['stage'] = 'native CC execution'
            print(json.dumps(dict(outcome='ok', outputs=out)))
            return
        except (KeyError, OSError, TypeError, ValueError) as exc:
            error = str(exc)
    else:
        error = f'Unknown capability: {cap}'
    print(json.dumps(dict(outcome='error', error=dict(code='INVALID_INPUT', message=error))))


if __name__ == '__main__':
    main()
