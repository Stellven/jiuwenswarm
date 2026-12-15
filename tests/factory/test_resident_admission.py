"""Exercise resident A/B policy and durable queue identity without a GPU or Docker."""
import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory import contract, targets
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.contract_v2 import file_sha256
from jiuwenswarm.factory.jobs import Jobs, KeyConflict
from jiuwenswarm.factory.manager import Manager, freeze_reference
from jiuwenswarm.factory.release import digest_of
from jiuwenswarm.factory.resident_ab import Ineligible

EXTENSION = 'factory.resident-comparison'
VERSION = 'llama-flash-v1'
IMAGE = 'sha256:' + 'a' * 64
DRIVER = 'b' * 64
GPU = 'GPU-01234567-89ab-cdef-0123-456789abcdef'


def _build(store, key, target):
    build = store.create_attempt('resident', dict(kind='build', idem_key=key, fingerprint=key,
                                                  request=dict(target=target)))
    attempt = build['attempt_id']
    store.put_artifact('resident', attempt + ':receipt', json.dumps(dict(image_id=IMAGE)).encode(),
                       'application/json', attempt)
    store.transition_attempt('resident', attempt, 'running')
    store.transition_attempt('resident', attempt, 'succeeded')
    return dict(tag='fixture:' + key, id=IMAGE, build_attempt_id=attempt)


@pytest.fixture
def resident_job(store, tmp_path, monkeypatch, request):
    overrides = getattr(request, 'param', {})
    target = overrides.get('target', 'spark-gb10')
    model = tmp_path / 'fixture.gguf'
    model.write_bytes(b'GGUF fixture')
    policy = dict(version=VERSION, purpose='fast_screening', image_id=IMAGE, driver_sha256=DRIVER,
                  gpu_uuid=GPU, max_variation=0.2, rounds=1, time_budget_s=120)
    policy.update(overrides.get('policy', {}))
    contexts = [dict(id='short', prompt='Red', n_ctx=128, n_predict=16),
                dict(id='long', prompt='Blue', n_ctx=256, n_predict=32)]
    path = tmp_path / 'resident.json'
    contract.atomic_json(path, dict(
        contract_id='resident', version=1, tolerance='byte-identical stdout', scope=overrides.get('scope', 'Decode screening'),
        model=dict(path=str(model), size=model.stat().st_size, sha256=file_sha256(model)),
        workload=dict(tool='llama-resident', contexts=contexts), extensions={EXTENSION: policy}))
    constraints = dict(contract_sha256=file_sha256(path))
    if 'gpu_launches' in overrides:
        constraints['factory_loop'] = dict(experiment_authority=dict(max_gpu_launches=overrides['gpu_launches']))
    store.create_task(dict(task_id='resident', objective='Compare attention kernels', target=target,
                           contract_id='' if overrides.get('explicit_only') else str(path), constraints=constraints))
    manager = Manager(store, store.home / 'lab-spool')
    image = _build(store, 'driver', target)
    labels = {**targets.labels(target), EXTENSION: VERSION, 'factory.resident-driver-sha256': DRIVER}
    row = dict(Id=IMAGE, Architecture='arm64', Config=dict(Labels=labels))
    monkeypatch.setattr('jiuwenswarm.factory.manager.inspect_image', lambda tag: row)
    monkeypatch.setattr('jiuwenswarm.factory.lab_runner.inspect_image', lambda tag: row)
    calls = []

    def queue(self, *args, **kwargs):
        calls.append(args)
        assert args[0] in {'submit', 'show'}
        stdout = f'job-{len(calls)}' if args[0] == 'submit' else json.dumps(dict(state='queued'))
        return subprocess.CompletedProcess([], 0, stdout, '')

    monkeypatch.setattr(Jobs, '_call', queue)
    inputs = dict(contract_id=str(path), base_image=image, candidate_image=dict(image), base_env={}, candidate_env={},
                  rounds=1, idem_key='attention', component='llama.flash_attention',
                  resident_comparison=dict(version=VERSION, baseline='standard', candidate='flash', mode='resident'))
    return manager, inputs, calls, row


def test_lab_client_queues_one_bound_job_and_replays_it(resident_job):
    manager, inputs, calls, _ = resident_job
    attempt = dispatch(manager.store.scoped('resident'), 'resident', 'lab.ab_submit', {'inputs': inputs})
    assert attempt['kind'] == 'lab' and attempt['resources']['job_class'] == 'gpu'
    assert attempt['resources']['timeout_s'] == 120 + 60  # command budget plus cleanup grace
    assert attempt['request']['mode'] == 'ab'
    plan = attempt['request']['spec']['extensions'][EXTENSION]
    expected = dict(inputs['resident_comparison'], target_profile='spark-gb10', gpu_uuid=GPU,
                    purpose='fast_screening', contract_sha256=file_sha256(inputs['contract_id']),
                    workload_sha256=digest_of(attempt['request']['contract']['workload']),
                    build_attempt_id=inputs['base_image']['build_attempt_id'], driver_sha256=DRIVER,
                    image_id=IMAGE, model_sha256=attempt['request']['contract']['model']['sha256'],
                    contexts=attempt['request']['contract']['workload']['contexts'], rounds=1, max_variation=0.2)
    assert {key: plan[key] for key in expected} == expected
    assert plan['plan_sha256'] == digest_of({k: v for k, v in plan.items() if k != 'plan_sha256'})
    assert attempt['attempt_id'] in calls[0] and 'factory:' + attempt['attempt_id'] in calls[0]
    assert manager.ab_submit('resident', **inputs)['attempt_id'] == attempt['attempt_id']
    isolated = dict(inputs['resident_comparison'], mode='isolated')
    with pytest.raises(KeyConflict):
        manager.ab_submit('resident', **dict(inputs, resident_comparison=isolated))
    assert len(calls) == 1
    control = manager.ab_submit('resident', **dict(inputs, resident_comparison=isolated, idem_key='isolated'))
    assert control['request']['spec']['extensions'][EXTENSION]['mode'] == 'isolated'
    assert control['attempt_id'] != attempt['attempt_id'] and len(calls) == 2


@pytest.mark.parametrize('resident_job', [
    dict(target='jetson-orin'),
    dict(scope=None),
    dict(policy=dict(purpose='acceptance_validation')),
    dict(policy=dict(image_id='sha256:' + 'e' * 64)),
    dict(policy=dict(rounds=True)),
    dict(policy=dict(max_variation=0)),
    dict(policy=dict(time_budget_s=-1)),
    dict(policy=dict(decode_screen=dict(task_id='missing', request_id='labreq-' + 'a' * 16))),
], indirect=True)
def test_ineligible_contract_never_reaches_queue(resident_job):
    manager, inputs, calls, _ = resident_job
    with pytest.raises(Ineligible):
        manager.ab_submit('resident', **inputs)
    assert not calls


@pytest.mark.parametrize('change', [
    dict(version='unknown'), dict(candidate='standard'), dict(mode='unsafe'),
    dict(driver_sha256='0' * 64), dict(purpose='acceptance_validation'), dict(max_variation=1),
])
def test_scheduler_cannot_override_operator_pins(resident_job, change):
    manager, inputs, calls, _ = resident_job
    inputs['resident_comparison'].update(change)
    with pytest.raises(Ineligible):
        dispatch(manager.store.scoped('resident'), 'resident', 'lab.ab_submit', {'inputs': inputs})
    assert not calls


@pytest.mark.parametrize('mismatch', ['build', 'env', 'rounds', 'unsupported', 'driver'])
def test_incompatible_selection_fails_before_launch(resident_job, mismatch):
    manager, inputs, calls, row = resident_job
    if mismatch == 'build':
        inputs['candidate_image'] = _build(manager.store, 'other', 'spark-gb10')
    if mismatch == 'env':
        inputs['candidate_env']['LLAMA_EXPERT_PREGATE'] = '1'
    if mismatch == 'rounds':
        inputs['rounds'] = 2
    if mismatch == 'unsupported':
        del row['Config']['Labels'][EXTENSION]
    if mismatch == 'driver':
        row['Config']['Labels']['factory.resident-driver-sha256'] = 'f' * 64
    with pytest.raises(Ineligible):
        manager.ab_submit('resident', **inputs)
    assert not calls


def test_screening_contract_cannot_launch_an_ordinary_run_or_freeze_a_reference(resident_job):
    manager, inputs, calls, _ = resident_job
    image = inputs['base_image']
    admission = manager.admit('resident', dict(tag=image['tag'], id=image['id']), image['build_attempt_id'])
    with pytest.raises(Ineligible):
        manager.submit_run('resident', admission['admission_id'], inputs['contract_id'], {}, 'normal')
    with pytest.raises(Ineligible):
        freeze_reference(manager, inputs['contract_id'], None)
    assert not calls


def test_rechecks_contract_and_refuses_direct_commands(resident_job):
    manager, inputs, calls, _ = resident_job
    with pytest.raises(Ineligible):
        manager.ab_submit('resident', **{key: value for key, value in inputs.items() if key != 'resident_comparison'})
    with pytest.raises(ValueError):
        dispatch(manager.store.scoped('resident'), 'resident', 'lab.ab_submit',
                 {'inputs': dict(inputs, command='unapproved')})
    path = Path(inputs['contract_id'])
    altered = json.loads(path.read_text())
    altered['workload']['contexts'][0]['prompt'] = 'changed'
    contract.atomic_json(path, altered)
    with pytest.raises(ValueError, match='pinned task contract'):
        manager.ab_submit('resident', **inputs)
    assert not calls


@pytest.mark.parametrize('resident_job', [dict(gpu_launches=8)], indirect=True)
@pytest.mark.parametrize('first, second', [('resident', 'isolated'), ('isolated', 'resident')])
def test_one_gpu_job_reserves_actual_launch_count(resident_job, first, second):
    manager, inputs, calls, _ = resident_job
    # Two contexts cost eight isolated launches but only one resident launch.
    inputs['resident_comparison']['mode'] = first
    manager.ab_submit('resident', **inputs)
    inputs['resident_comparison']['mode'] = second
    with pytest.raises(ValueError, match='max_gpu_launches'):
        manager.ab_submit('resident', **dict(inputs, idem_key='second'))
    assert len(calls) == 1


def test_lost_submit_ack_recovers_from_the_original_queue(resident_job, monkeypatch):
    manager, inputs, calls, _ = resident_job

    def lose_ack(*args, **kwargs):
        calls.append(args)
        name = args[args.index('--name') + 1]
        contract.atomic_json(manager.jobs.jobq_dir / 'job-first.json', dict(id='job-first', name=name))
        raise subprocess.TimeoutExpired('submit', 15)

    monkeypatch.setattr(manager.jobs, '_call', lose_ack)
    original = manager.ab_submit('resident', **inputs)
    assert original['jobq_id'] == 'job-first'
    restarted = Manager(manager.store, manager.spool_root)
    assert restarted.ab_submit('resident', **inputs)['attempt_id'] == original['attempt_id']
    assert len(calls) == 1
