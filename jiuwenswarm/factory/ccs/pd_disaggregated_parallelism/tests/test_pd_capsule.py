import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

RUNNER = Path(__file__).resolve().parents[1] / 'run.py'


def invoke(capability, inputs):
    result = subprocess.run(
        [sys.executable, str(RUNNER)], input=json.dumps(dict(capability=capability, inputs=inputs)),
        capture_output=True, text=True, check=True, timeout=20,
    )
    assert len(result.stdout.encode()) <= 8192
    reply = json.loads(result.stdout)
    assert reply['outcome'] == 'ok', reply
    return reply['outputs']


def evidence():
    worker = dict(arch='sm_121', replicas=1, model_sha256='d' * 64, kv_format='f16-v1')
    config = dict(prefill=dict(worker, node='waterloo'), decode=dict(worker, node='toronto'),
                  transport='roce_host_staged', max_inflight=1, fallback_node='waterloo',
                  timeout_ms=50, ttft_slo_ms=200, itl_slo_ms=30)
    gate = {'env': 'AI4R_PD_DISAGGREGATION', 'unset': 'colocated', '0': 'colocated',
            '1': 'disaggregated', 'invalid': 'colocated'}
    payload = b'KV block sample'
    digest = hashlib.sha256(payload).hexdigest()

    def offer(request):
        return dict(request=request, step='offer', node='waterloo', bytes=len(payload),
                    sha256=digest, model_sha256=worker['model_sha256'], kv_format=worker['kv_format'])

    events = [
        offer('success'),
        dict(request='busy', step='backpressure', action='retry'),
        dict(request='success', step='receive', node='toronto', payload_hex=payload.hex()),
        dict(request='success', step='ack', node='toronto', sha256=digest),
        dict(request='success', step='decode', node='toronto'),
    ]
    for reason in ('kv_integrity', 'kv_timeout', 'link_down'):
        events.append(offer(reason))
        if reason == 'kv_integrity':
            # Same length, wrong digest.
            events.append(dict(request=reason, step='receive', node='toronto',
                               payload_hex=(b'X' + payload[1:]).hex()))
        events.append(dict(request=reason, step='fallback', node='waterloo', reason=reason,
                           kv='recomputed', emitted_tokens=False, completed=True, elapsed_ms=50))
    return dict(config=config, gate=gate, events=events)


def test_split_success_backpressure_and_all_fallbacks():
    inputs = evidence()
    assert invoke('preflight', {key: inputs[key] for key in ('config', 'gate')})['done']
    assert invoke('verify', inputs)['done']


@pytest.mark.parametrize(('key', 'value'), [('node', 'waterloo'), ('kv_format', 'other'),
                                            ('model_sha256', 'a' * 64)])
def test_rejects_incompatible_role_configs(key, value):
    inputs = evidence()
    inputs['config']['decode'][key] = value
    assert not invoke('preflight', {key: inputs[key] for key in ('config', 'gate')})['done']


@pytest.mark.parametrize(('request_id', 'step', 'changed'), [
    ('success', 'receive', {'payload_hex': '0102'}),
    ('success', 'ack', {'sha256': 'e' * 64}),
    ('busy', 'backpressure', {'action': 'drop'}),
    ('kv_integrity', 'fallback', {'kv': 'partial_remote'}),
    ('kv_timeout', 'fallback', {'elapsed_ms': 49}),
    ('link_down', 'fallback', {'emitted_tokens': True}),
])
def test_transfer_trace_rejects_failed_integrity_or_recovery(request_id, step, changed):
    inputs = evidence()
    event = next(row for row in inputs['events'] if row['request'] == request_id and row['step'] == step)
    event.update(changed)
    assert not invoke('verify', inputs)['done']


def test_gate_and_ack_before_decode():
    inputs = evidence()
    inputs['events'][3:5] = reversed(inputs['events'][3:5])
    inputs['gate']['unset'] = 'disaggregated'
    assert [row['status'] for row in invoke('verify', inputs)['checks']] == ['fail', 'fail']


def test_patch_scope_checks_applicability_and_budget(tmp_path):
    checkout = tmp_path / 'repo'
    checkout.mkdir()
    subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
    source = checkout / 'candidate.txt'
    source.write_text('before\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(checkout), 'add', 'candidate.txt'], check=True)
    source.write_text('after\n', encoding='utf-8')
    patch = tmp_path / 'candidate.diff'
    patch.write_bytes(subprocess.check_output(['git', '-C', str(checkout), 'diff']))
    source.write_text('before\n', encoding='utf-8')
    inputs = dict(checkout=str(checkout), diff_path=str(patch),
                  allowed_paths=['candidate.txt'], max_changed_lines=2)
    assert invoke('check_patch', inputs)['done']
    assert source.read_text(encoding='utf-8') == 'before\n'
    assert not invoke('check_patch', dict(inputs, max_changed_lines=1))['done']
    assert not invoke('check_patch', dict(inputs, allowed_paths=['other.txt']))['done']
    source.write_text('concurrent edit\n', encoding='utf-8')
    assert not invoke('check_patch', inputs)['done']
