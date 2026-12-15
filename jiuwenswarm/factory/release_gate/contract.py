"""Fixed release workload and credential-free evidence vocabulary (UX-299-IF-001)."""
from __future__ import annotations

import hashlib
from itertools import product
import json
from pathlib import Path
import re

from ..variant_matrix import parse_dimension_shape

SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'[0-9a-f]{64}')
IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}')
TARGET = 'bluezone-sm89'
SHAPE = parse_dimension_shape('4x1x4')
SMOKE_SHAPE = parse_dimension_shape('2x1x1')


def cells_for(shape):
    return tuple(product(*(range(1, shape[axis] + 1) for axis in 'CDR')))


CELLS = cells_for(SHAPE)
CAP = len(CELLS)
EVIDENCE_SCHEMA = 'factory.bluezone-release-evidence/2'
PROMPT_REVISION = 'bluezone-1x16/v1'
MODEL = {
    'id': 'ibm-granite/granite-4.0-h-tiny',
    'filename': 'granite-4.0-h-tiny-Q4_K_M.gguf',
    'quant': 'Q4_K_M',
    'size': 4230976352,
    'sha256': '5a38b08c441ae1adbafb1d2b8a7167e0d48734d83af68b268cefea1eec553dcd',
    'kv': {'k': 'f16', 'v': 'f16'},
}
PREFIX = '/api/factory/cockpit'
RUNS = PREFIX + '/continuous-runs'
RELEASE = PREFIX + '/bluezone-release'
RELEASE_PORT = 19444
RELEASE_LOOPBACK_ORIGIN = f'http://127.0.0.1:{RELEASE_PORT}'
ACTIVE = {'running', 'stopping_after_current'}


class GateError(ValueError):
    def __init__(self, state, reason):
        super().__init__(reason)
        self.state = state
        self.reason = reason


def prompt():
    return Path(__file__).with_name('prompt-v1.txt').read_text(encoding='utf-8').strip()


def workload():
    return {
        'evidence_schema': EVIDENCE_SCHEMA,
        'prompt_revision': PROMPT_REVISION,
        'prompt_sha256': hashlib.sha256(prompt().encode()).hexdigest(),
        'target': TARGET,
        'iterations': 1,
        'candidate_cap': CAP,
        'dimension_shape': dict(SHAPE),
        'matrix_sha256': hashlib.sha256(json.dumps(CELLS, separators=(',', ':')).encode()).hexdigest(),
        'model': MODEL,
    }


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def campaign_id(sha):
    if not matches(SHA, sha):
        raise GateError('failed', 'invalid_m2_sha')
    # Existing managed wave/artifact IDs require exactly 12 hex digits.
    return 'crun-' + sha[:12]


def release_read_path(path, sha):
    return path in {RUNS, PREFIX + '/snapshot', f'{RELEASE}/{sha}', f'{RELEASE}/{sha}/preflight'}


def validate_workload(payload):
    try:
        shape = parse_dimension_shape(payload.get('dimension_shape'))
    except ValueError:
        shape = None
    if (
        payload.get('prompt') != prompt()
        or payload.get('target_profile') != TARGET
        or type(payload.get('iterations_k')) is not int or payload['iterations_k'] != 1
        or type(payload.get('deliveries_per_run')) is not int or payload['deliveries_per_run'] != CAP
        or shape != SHAPE
        or payload.get('weight_quant', MODEL['quant']) != MODEL['quant']
        or payload.get('kv_cache', MODEL['kv']['k']) != MODEL['kv']['k']
    ):
        raise GateError('failed', 'release_request_mismatch')


def validate_submission(payload):
    validate_workload(payload)
    if (
        payload.get('carry_over_best') is not False
        or payload.get('initial_parent_winner') or payload.get('parent_winner')
        or any(key in payload for key in ('kernel_profile', 'profile_tier', 'finalists', 'strict'))
    ):
        raise GateError('failed', 'release_request_mismatch')


def wave_scope(identity, cid):
    expected = workload()
    if (campaign_id(identity.get('m2_sha')) != cid
            or identity.get('executor_sha') != identity['m2_sha']
            or json.dumps({key: identity.get(key) for key in expected}, sort_keys=True)
            != json.dumps(expected, sort_keys=True)):
        raise GateError('failed', 'workload_pin_mismatch')
    return {
        'campaign_id': cid, 'wave_id': f'gui-wave-{cid}-iter1', 'iteration': 1,
        'identity': identity,
    }


def validate_wave_request(request, scope):
    validate_workload(request)
    if (request.get('release_gate') != scope['identity']
            or any(type(request.get(key)) is not type(scope[key]) or request[key] != scope[key]
                   for key in ('campaign_id', 'wave_id', 'iteration'))
            or any(request.get(key) for key in ('parent', 'parent_winner', 'resolved_parent_winner', 'profiling'))):
        raise GateError('failed', 'release_request_mismatch')


def read_object(path):
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError('Expected a JSON object')
    return value
