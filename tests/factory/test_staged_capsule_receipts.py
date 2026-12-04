"""Node-check credit from sealed capsule receipts, using CPU-only evidence."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory.node_check import NodeChecks, assess
from test_baseline_numerical_replay import fixture as vectors, pack
from test_capsules import setup as inspector
from test_cc_qualification import pair_v2, v2_setup
from test_prefix_reuse_cpu_fixture import log_slice

CCS = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs'
NATIVE = 'native CC execution'


def test_incomplete_native_check_passes_actionable_guard_detail_to_repair():
    guard = dict(status='inconclusive', name='gate_unset_silence', stage=NATIVE,
                 detail='No local gate recognized at ledger.cpp:195')
    checks = [dict(status='info', name='high_churn_signatures'), guard]
    outputs = dict(done=False, checks=checks)
    passed, _, reason = assess(dict(state='succeeded', outputs=outputs), None)
    assert not passed and 'gate_unset_silence (inconclusive)' in reason
    failure = NodeChecks.failure(dict(reason=reason, verifier=dict(checks=checks)))
    assert failure['failed_checks'] == [guard]


def invoke(root, package, capability, inputs, grants=('process.exec',)):
    host = Host(root / 'capsules', session_grants=grants, python=sys.executable)
    return host.call(host.prepare(CCS / package), capability, inputs)


def rows(receipt, done, stage):
    outputs = receipt['outputs']
    assert outputs['done'] is done
    checks = outputs['checks']
    assert checks and all(r['stage'] == stage and r['name'] and r['detail'] for r in checks)
    assert len({r['name'] for r in checks}) == len(checks)
    assert assess(receipt, stage)[0] is done
    return {r['name']: r['status'] for r in checks}


@pytest.mark.parametrize('package,expected', [('kv_reuse_lab', 'prefix-invalidation'),
                                              ('serving_scheduler_lab', 'decode-rotation')])
def test_reference_invariants(tmp_path, package, expected):
    receipt = invoke(tmp_path, package, 'verify', {})
    checks = rows(receipt, True, NATIVE)
    assert checks[expected] == 'pass' and set(checks.values()) == {'pass'}


@pytest.mark.parametrize('package,function', [('kv_reuse_lab', 'prefix'), ('serving_scheduler_lab', 'schedule')])
def test_reference_failure_survives_python_optimization(tmp_path, package, function):
    bundle = tmp_path / package
    shutil.copytree(CCS / package, bundle)
    # Break the first invariant in a private copy of the subject implementation.
    with (bundle / 'reference.py').open('a') as f:
        f.write(f"\ndef {function}(spec):\n    return {{'complete': False, 'matched_tokens': 0}}\n")
    proc = subprocess.run([sys.executable, '-O', str(bundle / 'run.py')],
                          input=json.dumps(dict(capability='verify', inputs={})),
                          capture_output=True, text=True, check=True)
    outputs = json.loads(proc.stdout)['outputs']
    assert outputs['done'] is False
    assert outputs['checks'][-1]['status'] == 'fail'


def test_cpu_fixture_compares_recorded_logs(tmp_path):
    window = 512
    prefix = list(range(769))
    startup = 'n_swa = 512\nCPU_Mapped model buffer size = 240 MiB\ncontext checkpoints enabled, max = 32\n'
    row = dict(model_sha256='a' * 64, executable_sha256='b' * 64, cache_prompt=True,
               request_logs=[log_slice().decode(), log_slice(769, task=42).decode()])
    evidence = dict(model=dict(sha256='a' * 64, bytes=250_000_000, window_tokens=window),
                    executable_sha256='b' * 64, request_tokens=[prefix + [0]*17, prefix + [1]*17],
                    configurations=dict(stock=dict(row, extra_args=[], startup_log=startup),
                                        configured=dict(row, extra_args=['--swa-full', '--ctx-checkpoints', '32'],
                                                        startup_log=startup + 'using full-size SWA cache\n')))
    receipt = invoke(tmp_path, 'kv_reuse_lab', 'verify_cpu_fixture', dict(evidence=evidence))
    assert set(rows(receipt, True, 'fixture').values()) == {'pass'}
    assert assess(receipt, NATIVE)[:2] == (False, 'fixture')
    evidence['configurations']['configured']['model_sha256'] = 'c' * 64
    failed = invoke(tmp_path, 'kv_reuse_lab', 'verify_cpu_fixture', dict(evidence=evidence))
    assert failed['state'] == 'failed' and assess(failed, 'fixture')[1] is None


@pytest.mark.parametrize('count,overlap_status', [(1, 'skipped'), (2, 'pass')])
def test_memory_verifier_runs_liveness_and_content_checks(tmp_path, count, overlap_status):
    tensors = [dict(name='a', bytes=32, start=0, end=2), dict(name='b', bytes=16, start=1, end=3)]
    receipt = invoke(tmp_path, 'memory_residency_lab', 'verify', dict(request=dict(tensors=tensors[:count])))
    assert rows(receipt, True, NATIVE) == {'live_allocations': overlap_status, 'arena_contents': 'pass'}
    assert receipt['outputs']['result']['checked_bytes'] > 0


@pytest.mark.parametrize('change,statuses', [
    (None, ['pass', 'pass']), ('output.f32', ['fail', 'pass']),
    ('reference.f64', ['pass', 'fail']), ('missing', ['skipped', 'skipped']),
])
def test_vector_replay_checks_each_comparison(tmp_path, vectors, change, statuses):
    expected, artifacts, weights = vectors
    model = tmp_path / 'weights'
    model.write_bytes(b'padding12345' + weights)
    if change == 'missing':
        del artifacts['replay.json']
    elif change == 'output.f32':
        artifacts[change] = pack([99] * 6)
    elif change == 'reference.f64':
        artifacts[change] = pack([99, 99], 'd')
    for name, data in artifacts.items():
        (tmp_path / name).write_bytes(data)
    receipt = invoke(tmp_path, 'performance_baseline', 'verify_vectors', dict(weights_path=str(model),
                     replay_root=str(tmp_path), expected=expected,
                     artifact_sha256={n: hashlib.sha256(b).hexdigest() for n, b in artifacts.items()}))
    checks = rows(receipt, change is None, NATIVE)
    assert [checks['output_vectors'], checks['producer_reference']] == statuses
    # Both comparisons must pass before the node can receive credit for this stage.
    assert assess(receipt, NATIVE)[1] == (NATIVE if change is None else None)


@pytest.mark.parametrize('chunk,passed', [(1024, True), (2048, False)])
def test_qualification_credit_comes_from_unit_verdict(v2_setup, tmp_path, monkeypatch, chunk, passed):
    store, release = v2_setup
    store.append_observation('v2', dict(obs_id='pair', values=pair_v2(chunk)))
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'v2')
    receipt = invoke(tmp_path, 'cc_qualification', 'verify_unit',
                     dict(release=release, unit_id='profile-single-change-v2', evidence_id='pair'))
    assert rows(receipt, passed, 'fixture') == {'profile-single-change-v2': 'pass' if passed else 'fail'}
    assert assess(receipt, NATIVE)[0] is False


@pytest.mark.parametrize('requested,passed', [('8', True), ('10', False)])
def test_inspector_reports_config_probe(inspector, tmp_path, monkeypatch, requested, passed):
    # The existing inspector fixture supplies a fake container CLI; no image/model is run.
    monkeypatch.setenv('FAKE_MODE', 'effective')
    receipt = invoke(tmp_path, 'engine_inspector', 'verify_effective_config',
                     dict(image={'id': 'sha256:' + 'a' * 64}, env={'LLAMA_EXPERT_PREGATE_K': requested}),
                     ('process.exec', 'gpu.use'))
    assert rows(receipt, passed, 'runtime acceptance')['effective_config'] == ('pass' if passed else 'fail')


def test_inspector_only_credits_exit_when_setting_has_no_effective_config_line(inspector, tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_MODE', 'effective')
    receipt = invoke(tmp_path, 'engine_inspector', 'verify_effective_config',
                     dict(image={'id': 'sha256:' + 'a' * 64}, env={'LLAMA_TEST_FLAG': '1'}),
                     ('process.exec', 'gpu.use'))
    assert rows(receipt, True, 'runtime acceptance') == {'probe_exit': 'pass'}
    assert receipt['outputs']['effective'] == {}
