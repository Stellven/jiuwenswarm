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
    config = dict(nodes=['waterloo', 'toronto'], arch='sm_121', nic='ConnectX-7',
                  transport='roce_host_staged', capacity=2, mode='all_reduce', pdl=True)
    gate = {'env': 'AI4R_CROSS_GPU_LAMPORT_P2P', 'unset': 'stock', '0': 'stock',
            '1': 'lamport', 'invalid': 'stock'}
    launch = dict(
        attribute='cudaLaunchAttributeProgrammaticStreamSerialization', serialization_allowed=True,
        producer=dict(device='0', stream='test', signal='cudaTriggerProgrammaticLaunchCompletion'),
        consumer=dict(device='0', stream='test', wait='cudaGridDependencySynchronize',
                      wait_seq=2, dependent_read_seq=3),
    )
    trace, reductions = [], []
    for epoch in range(3):
        slot = epoch % 2
        for step, role, order in [('reserve', 0, 'acquire'), ('write', 0, 'none'),
                                  ('publish', 0, 'release'), ('observe', 1, 'acquire'),
                                  ('read', 1, 'none'), ('reclaim', 1, 'release')]:
            for lane in (0, 1):
                event = dict(epoch=epoch, slot=slot, lane=lane, rank=lane ^ role, step=step, order=order)
                if step == 'reserve':
                    event['flag_epoch'] = epoch - 2 if epoch >= 2 else None
                if step == 'observe':
                    event['flag_epoch'] = epoch
                if step == 'publish':
                    event['transport_complete'] = True
                trace.append(event)
        reductions.append(dict(epoch=epoch, inputs=[[epoch, 1], [2, -1]],
                               outputs=[[epoch + 2, 0], [epoch + 2, 0]]))
    return dict(config=config, gate=gate, launch=launch, trace=trace, reductions=reductions)


def test_replay_checks_wraparound_local_pdl_and_both_reductions():
    inputs = evidence()
    assert invoke('preflight', {'config': inputs['config']})['done']
    assert invoke('verify', inputs)['done']
    inputs['config'].update(mode='spsc', pdl=False)
    inputs['launch'] = None
    del inputs['reductions']
    assert invoke('verify', inputs)['done']


@pytest.mark.parametrize(('step', 'changed'), [
    ('reserve', {'epoch': 3}), ('reserve', {'flag_epoch': 2}),
    ('publish', {'order': 'relaxed'}), ('publish', {'transport_complete': False}),
    ('observe', {'flag_epoch': 0}), ('read', {'rank': 0}), ('reclaim', {'order': 'none'}),
])
def test_ring_rejects_broken_order_or_ownership(step, changed):
    inputs = evidence()
    event = next(event for event in inputs['trace'] if event['epoch'] == 2
                 and event['lane'] == 0 and event['step'] == step)
    event.update(changed)
    result = invoke('verify', inputs)
    assert not result['done']
    assert result['checks'][-1]['status'] == 'fail'


def test_launch_gate_and_collective_fail_independently():
    inputs = evidence()
    inputs['launch']['consumer']['stream'] = 'other-stream'
    inputs['gate']['0'] = 'lamport'
    inputs['reductions'][-1]['outputs'][0][0] += 1
    assert {row['name'] for row in invoke('verify', inputs)['checks'] if row['status'] == 'fail'} == {
        'gate_selection', 'launch_order', 'ring_order',
    }


def test_rejects_unsupported_direct_gpu_transport():
    config = dict(evidence()['config'], transport='gpudirect_rdma')
    assert not invoke('preflight', {'config': config})['done']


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
