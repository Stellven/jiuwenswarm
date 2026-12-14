#!/usr/bin/env python3
"""Native CC runner for backend.build_cuda_graph_pipeline (uSmith-inspired GB10 optimization CC)."""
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
    'ggml_backend_cuda_graph_compute',
    'ggml_cuda_graph_evaluate_and_capture',
    'ggml_cuda_graph_check_compability',
    'ggml_cuda_mul_mat_id_needs_sync',
    'cudaGraphLaunch',
    'llm_graph_result::can_reuse',
    'llm_graph_result::set_inputs',
    'cudaStreamSynchronize',
)
ENV_GATE = 'LLAMA_CUDA_GRAPH_PIPELINE'
MARKER_PREFIX = 'cuda_graph_pipeline'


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
    for name, api in (
        ('no_blocking_device_sync', 'cudaDeviceSynchronize'),
        ('no_new_stream_sync', 'cudaStreamSynchronize'),
        ('no_new_event_sync', 'cudaEventSynchronize'),
    ):
        found = re.search(rf'\b{api}\s*\(', code)
        checks.append(dict(name=name, status='fail' if found else 'pass',
                           detail=f'New {api} call' if found else f'No new {api} call'))

    if 'replay_evidence' in inputs:
        evidence = inputs['replay_evidence']
        if not isinstance(evidence, dict):
            evidence = {}
        replays = evidence.get('graph_replays')
        syncs = evidence.get('decode_host_syncs')
        passed = type(replays) is int and replays > 0 and type(syncs) is int and syncs == 0
        checks.append(dict(name='decode_graph_replay', status='pass' if passed else 'fail',
                           detail='Require positive graph_replays and zero decode_host_syncs'
                           if not passed else dict(graph_replays=replays, decode_host_syncs=syncs)))
    else:
        checks.append(dict(name='decode_graph_replay', status='skipped',
                           detail='Supply replay_evidence from the candidate Lab run'))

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
