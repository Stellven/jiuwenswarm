"""Replay the queue worker and Manager with an offline substitute for the Docker recorder."""
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import ab, ab_runner, acceptance, bridge, lab_baseline_reuse, resident_ab, resident_worker
from jiuwenswarm.factory.contract import atomic_json
from jiuwenswarm.factory.manager import Manager, UploadConflict
from jiuwenswarm.factory.release import digest_of
from jiuwenswarm.factory.store import Store
from test_resident_admission import resident_job  # noqa: F401
from test_resident_evidence import isolated_bytes, native_bytes


def _run(resident_job, monkeypatch, *, mode='resident', fault=None, host_change=None):
    manager, inputs, _, _ = resident_job
    inputs['resident_comparison']['mode'] = mode
    attempt = manager.ab_submit('resident', **inputs)
    run = attempt['attempt_id']
    root = manager.spool_root / run
    plan = resident_ab.get_plan(attempt['request'])
    monkeypatch.setenv('FACTORY_HOME', str(manager.store.home))
    monkeypatch.setenv('JOBQ_JOB_ID', attempt['jobq_id'])
    monkeypatch.setattr(resident_worker.subprocess, 'check_output', lambda *a, **kw:
                        ('GPU-other' if fault == 'wrong_gpu' else plan['gpu_uuid']) + ', NVIDIA GB10')
    monkeypatch.setattr(resident_worker, '_gpu_processes', lambda: [] if fault != 'busy' else [987])
    # Keep simulated driver time within the host-observed duration.
    clock = iter(range(100))
    monkeypatch.setattr(resident_worker, 'time', SimpleNamespace(monotonic=lambda: next(clock)))
    streams = [native_bytes(plan, 1)] if mode == 'resident' else isolated_bytes(plan)
    launched = []

    def record(argv, *, output, image, mounts, gpu, **kwargs):
        i = len(launched)
        launched.append(argv)
        assert gpu and image == inputs['candidate_image']['id']
        assert mounts[1] == (root / f'input-{i}.json', '/screen.json')
        data = mounts[1][0].read_bytes()
        bound = dict(event='bound', attempt=run, plan_sha256=plan['plan_sha256'],
                     input_sha256=hashlib.sha256(data).hexdigest())
        if fault == 'previous_attempt':
            bound['attempt'] = 'old'
        if fault == 'wrong_workload':
            bound['input_sha256'] = '0' * 64
        raw = streams[i]
        if fault == 'output':
            rows = [json.loads(row) for row in raw.splitlines()]
            rows[2]['tokens'][0] += 1
            raw = b''.join(json.dumps(r).encode() + b'\n' for r in rows)
        if fault == 'switch':
            raw = raw.splitlines(keepends=True)[0]
        output.mkdir()
        (output / 'stdout.log').write_bytes(json.dumps(bound).encode() + b'\n' + raw)
        identity = dict(pid=456)
        sample = dict(monotonic_ns=2, available_bytes=10 * 2**30, gpu_processes=[456],
                      memory_events=dict(oom=0, oom_kill=0, oom_group_kill=0))
        idle = dict(sample, monotonic_ns=1, gpu_processes=[])
        cid = f'{i+1:064x}'
        recovery = dict(container_id=cid, reason='completed', removed=True, was_running=False,
                        container_missing=False, container_exit_code=0, container_oom_killed=False)
        report = dict(image=image, engine_argv=argv, guard_gib=8, reason='timeout' if fault == 'timeout' else 'completed',
                      quiescent=True, container_removed=True, container_exit_code=0,
                      container_oom_killed=False, evidence_completeness='complete')
        if host_change:
            section, change = host_change
            records = dict(identity=identity, sample=sample, idle=idle, recovery=recovery, report=report)
            records[section].update(change)
        atomic_json(output / 'host-process.json', dict(identity=identity))
        (output / 'samples.jsonl').write_text(json.dumps(idle) + '\n' + json.dumps(sample) + '\n')
        atomic_json(output / 'container.json', dict(container_id=cid))
        atomic_json(output / 'recovery.json', recovery)
        atomic_json(output / 'report.json', report)
        return report

    monkeypatch.setattr(resident_worker.lab_recorder, 'run_container', record)
    config = next((manager.spool_root / 'configs').glob('*.json'))
    if fault == 'wrong_model':
        Path(attempt['request']['contract']['model']['path']).write_bytes(b'GGUF altered')
    rc = ab_runner.run('resident', run, config, manager.spool_root)
    assert (rc == 0) == (fault not in {'timeout', 'busy', 'wrong_gpu', 'wrong_model'})
    assert len(launched) == (0 if fault in {'busy', 'wrong_gpu', 'wrong_model'} else len(streams))
    with pytest.raises(ValueError, match='terminal'):
        manager.ingest_upload('resident', run, root)

    state = 'cancelled' if fault == 'cancel' else 'failed' if rc else 'succeeded'
    if fault == 'orphan':
        monkeypatch.setattr(manager.jobs, '_cleanup', lambda job: 'process_group_remaining')
    mock_job = dict(state=state, concurrent_jobs=['job-2'] if fault == 'queue_overlap' else [])
    monkeypatch.setattr(manager.jobs, '_call', lambda *a, **kw:
                        subprocess.CompletedProcess([], 0, json.dumps(mock_job), ''))
    result = manager.ab_result(run)
    return run, root, result


@pytest.mark.parametrize('mode,loads', [('resident', 1), ('isolated', 8)])
def test_screen_custody_recollection_and_independent_acceptance(resident_job, monkeypatch, mode, loads):
    run, root, result = _run(resident_job, monkeypatch, mode=mode)
    manager = resident_job[0]
    values = result['ab_result']
    receipt = values['resident_comparison']
    assert result['execution_outcome'] == 'ok' and values['gate'] == 'screening_pass'
    assert receipt['model_loads'] == loads and receipt['mode'] == mode
    assert receipt['attempt_id'] == run and receipt['order'] == ['standard', 'flash', 'flash', 'standard'] * 2
    assert receipt['sha256'] == digest_of({k: v for k, v in receipt.items() if k != 'sha256'})
    assert result['evaluation']['acceptance']['verdict'] == 'invalid'
    assert ab.acceptance({}, values, result['evaluation'])['verdict'] == 'invalid'
    registry = lab_baseline_reuse.BaselineReuseRegistry(root.parent / 'reuse.json')
    for data in (values, receipt):
        relabelled = dict(data, outcome='completed', report_valid=True, report_sha256=receipt['sha256'])
        check = lab_baseline_reuse.evaluate_baseline_compatibility({}, relabelled)
        assert not check['compatible'] and 'screening_only' in {item['code'] for item in check['mismatches']}
        with pytest.raises(ValueError, match='Resident screening'):
            registry.register_receipt(relabelled)
    with Store(manager.store.home) as reopened:
        again = Manager(reopened, manager.spool_root).ab_result(run)
        assert again['ab_result'] == values
        assert reopened.artifact_bytes('resident', run + ':process-0/stdout.log') == (root/'process-0/stdout.log').read_bytes()
        with pytest.raises(ValueError):
            acceptance.validate_promotion(reopened, 'resident', report_obs_id=run + ':observation')
        reopened.append_observation('resident', dict(kind='lab_result', values=dict(verdict='accept')))
        with pytest.raises(ValueError, match='Resident screening'):
            acceptance.validate_promotion(reopened, 'resident', acceptance_attempt_id=run)
    (root / 'process-0/stdout.log').write_bytes(b'changed')
    with pytest.raises(UploadConflict):
        manager.ab_result(run)


@pytest.mark.parametrize('host_change', [
    ('identity', dict(pid=456.0)),
    ('sample', dict(gpu_processes=[])),
    ('sample', dict(gpu_processes=[456.0])),
    ('idle', dict(gpu_processes=[456, 678])),
    ('sample', dict(monotonic_ns=1)),
    ('sample', dict(available_bytes=8 * 2**30 - 1)),
    ('sample', dict(memory_events={})),
    ('sample', dict(memory_events=dict(oom=0, oom_kill=0))),
    ('sample', dict(memory_events=dict(oom=False, oom_kill=0, oom_group_kill=0))),
    ('sample', dict(memory_events=dict(oom=0, oom_kill=0, oom_group_kill=0, low=-1))),
    ('sample', dict(memory_events=dict(oom=1, oom_kill=0, oom_group_kill=0))),
    ('sample', dict(memory_events=dict(oom=0, oom_kill=1, oom_group_kill=0))),
    ('idle', dict(memory_events=dict(oom=0, oom_kill=0, oom_group_kill=1))),
    ('report', dict(guard_gib=1)),
    ('report', dict(container_exit_code=False)),
    ('report', dict(cleanup_error='container not removed')),
    ('recovery', dict(removed=False)),
    ('recovery', dict(reason='deadline')),
    ('recovery', dict(container_missing=True)),
    ('recovery', dict(was_running=True)),
    ('recovery', dict(container_oom_killed=True)),
    ('recovery', dict(container_exit_code=0.0)),
])
def test_manager_rejects_false_clean_host_evidence(resident_job, monkeypatch, host_change):
    _, _, result = _run(resident_job, monkeypatch, host_change=host_change)
    assert result['state'] == 'succeeded'  # The worker and the queue both claimed success.
    assert result['execution_outcome'] == 'measurement_failed'
    assert result['ab_result']['gate'] == 'inconclusive' and result['ab_result']['problems']
    assert result['evaluation']['evidence_completeness'] == 'partial'


@pytest.mark.parametrize('fault', ['previous_attempt', 'wrong_workload', 'output', 'switch',
                                   'queue_overlap', 'orphan', 'timeout', 'cancel', 'wrong_model', 'busy', 'wrong_gpu'])
def test_no_shortlist_on_contaminated_partial_or_unbound_results(resident_job, monkeypatch, fault):
    run, _, result = _run(resident_job, monkeypatch, fault=fault)
    values = result['ab_result']
    assert values['gate'] == 'inconclusive' and values['problems']
    assert result['evaluation']['evidence_completeness'] == 'partial'
    assert result['execution_outcome'] != 'ok'
    assert run + ':worker.json' in result['evidence_refs']
    if fault == 'output':
        assert values['resident_comparison']['rejections'] == {'short': ['flash_output_mismatch']}
    if fault == 'wrong_gpu':
        assert values['resident_comparison']['error_code'] == 'RESIDENT_INELIGIBLE'


def test_prelaunch_cancellation_gets_a_terminal_receipt(resident_job, monkeypatch):
    manager, inputs, _, _ = resident_job
    run = manager.ab_submit('resident', **inputs)['attempt_id']
    monkeypatch.setattr(manager.jobs, '_call', lambda *a, **kw:
                        subprocess.CompletedProcess([], 0, '{"state":"cancelled","concurrent_jobs":[]}', ''))
    result = manager.ab_result(run)
    assert result['execution_outcome'] == 'cancelled'
    assert result['ab_result']['gate'] == 'inconclusive'


def test_bridge_recovers_only_terminal_resident_attempts(resident_job, monkeypatch, tmp_path):
    manager, inputs, _, _ = resident_job
    run = manager.ab_submit('resident', **inputs)['attempt_id']
    monkeypatch.setenv('FACTORY_BRIDGE_HOME', str(manager.store.home))
    packet = dict(operation='recover_lab', attempt_id=run)
    with pytest.raises(ValueError, match='terminal'):
        bridge.handle(packet, tmp_path, None, None)
    manager.store.transition_attempt('resident', run, 'cancelled')
    assert bridge.handle(packet, tmp_path, None, None)['returncode'] == 0
    values = manager.ab_result(run)['ab_result']
    assert values['gate'] == 'inconclusive'
    assert any('cancelled_before_launch' in problem for problem in values['problems'])
    manifest = manager.spool_root / run / 'manifest.json'
    before = manifest.read_bytes()
    assert bridge.handle(packet, tmp_path, None, None)['returncode'] == 0
    assert manifest.read_bytes() == before
