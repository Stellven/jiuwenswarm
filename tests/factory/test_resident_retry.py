"""Retries keep the original identity and must pass fresh Manager admission."""
import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory.jobs import KeyConflict
from jiuwenswarm.factory.manager import AdmissionError, import_baseline_build
from jiuwenswarm.factory.resident_ab import Ineligible
from test_resident_admission import IMAGE, resident_job  # noqa: F401


def _reject(*args, **kwargs):
    raise subprocess.CalledProcessError(1, 'submit', stderr='queue unavailable')


@pytest.mark.parametrize('resident_job', [{}, {'explicit_only': True}], indirect=True)
def test_retry_rejected_submission_without_job_id(resident_job, monkeypatch):
    manager, inputs, calls, _ = resident_job
    with monkeypatch.context() as patch:
        patch.setattr(manager.jobs, '_call', _reject)
        rejected = manager.ab_submit('resident', **inputs)
    assert rejected['state'] == 'failed' and rejected['jobq_id'] is None
    run = rejected['attempt_id']
    retried = manager.jobs.retry(run, 'recovered')
    assert retried['jobq_id'] and retried['state'] == 'queued'
    assert retried['request'] == rejected['request'] and retried['attempt_id'] != run
    assert any(entry.get('retry_of') == run for entry in retried['history'])
    assert manager.jobs.retry(run, 'recovered')['attempt_id'] == retried['attempt_id']
    values = manager.ab_result(run)['ab_result']
    assert values['gate'] == 'inconclusive'
    assert 'queue_submission_failed' in values['problems'][0]
    assert len(calls) == 1


def test_generic_queue_rejection_does_not_require_an_environment_file(jobs, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(jobs, '_call', _reject)
        attempt = jobs.submit('t', 'test', {}, 'unavailable', 'cpu', ['true'], 10, {})
    assert attempt['jobq_id'] is None
    retry = jobs.retry(attempt['attempt_id'], 'available')
    assert retry['jobq_id'] and retry['state'] == 'queued'


@pytest.mark.parametrize('change', ['contract', 'build', 'driver', 'config'])
def test_retry_rechecks_the_original_inputs_before_queueing(resident_job, change):
    manager, inputs, calls, row = resident_job
    run = manager.ab_submit('resident', **inputs)['attempt_id']
    manager.store.transition_attempt('resident', run, 'cancelled')
    if change == 'contract':
        path = Path(inputs['contract_id'])
        path.write_text(path.read_text() + ' ')
    elif change == 'build':
        row['Id'] = 'sha256:' + '9' * 64
    elif change == 'driver':
        row['Config']['Labels']['factory.resident-driver-sha256'] = 'a' * 64
    else:
        next((manager.spool_root / 'configs').glob('*.json')).write_text('{}')
    with pytest.raises((ValueError, Ineligible, AdmissionError)):
        manager.jobs.retry(run, 'forbidden')
    assert sum(args[0] == 'submit' for args in calls) == 1
    assert manager.store.read('resident', run)['state'] == 'cancelled'


def test_retry_cannot_relabel_an_existing_job(resident_job):
    manager, inputs, _, _ = resident_job
    parent = manager.ab_submit('resident', **inputs)
    other = manager.ab_submit('resident', **dict(inputs, idem_key='independent'))
    manager.store.transition_attempt('resident', parent['attempt_id'], 'cancelled')
    with pytest.raises(KeyConflict):
        manager.jobs.retry(parent['attempt_id'], other['idem_key'])
    original = manager.store.read('resident', other['attempt_id'])
    assert not any('retry_of' in event for event in original['history'])


def test_retry_reconstructs_the_environment_and_retains_isolated_mode(resident_job, monkeypatch):
    manager, inputs, _, _ = resident_job
    inputs['resident_comparison']['mode'] = 'isolated'
    original = manager.ab_submit('resident', **inputs, node_id='screen')
    run = original['attempt_id']
    manager.store.transition_attempt('resident', run, 'cancelled')
    manager.jobs.jobq_dir.mkdir(exist_ok=True, parents=True)
    prior = manager.jobs.jobq_dir / (original['jobq_id'] + '.json')
    prior.write_text(json.dumps(dict(env_file='no-longer-available')))
    enqueue = manager.jobs._call

    def check_submission(*args, **kwargs):
        if args[0] == 'submit':
            assert kwargs['env_extra'] == {'FACTORY_HOME': str(manager.store.home)}
            snapshot = manager.store.read('resident', args[args.index('--run') + 1])
            assert any(event.get('retry_of') == run for event in snapshot['history'])
        return enqueue(*args, **kwargs)

    monkeypatch.setattr(manager.jobs, '_call', check_submission)
    result = manager.jobs.retry(run, 'again')
    assert result['request'] == original['request']


def test_cross_task_build_reference_and_provenance(resident_job):
    manager, inputs, _, _ = resident_job
    store = manager.store
    build = store.create_attempt('t', dict(kind='build', idem_key='existing', fingerprint='existing',
                                           request=dict(tag='fixture:existing', target='spark-gb10')))
    bid = build['attempt_id']
    store.put_artifact('t', bid + ':receipt', json.dumps(dict(image_id=IMAGE)).encode(), 'application/json', bid)
    store.transition_attempt('t', bid, 'running')
    store.transition_attempt('t', bid, 'succeeded')
    linked = import_baseline_build(manager, 'resident', 't', bid)
    image = {key: linked[key] for key in ('tag', 'id', 'build_attempt_id')}
    result = manager.ab_submit('resident', **dict(inputs, base_image=image, candidate_image=image))
    assert result['state'] == 'queued'
    assert store.read('resident', image['build_attempt_id'])['request']['imported_from'] == 't:' + bid


def test_retry_after_spool_retirement_keeps_the_original_receipt(resident_job, tmp_path):
    manager, inputs, _, _ = resident_job
    run = manager.ab_submit('resident', **inputs)['attempt_id']
    manager.store.transition_attempt('resident', run, 'cancelled')
    original = manager.ab_result(run)['ab_result']
    root = manager.spool_root / run
    root.rename(tmp_path / 'retired')
    retry = manager.jobs.retry(run, 'retry-after-retirement')
    assert retry['attempt_id'] != run and retry['state'] == 'queued'
    assert not root.exists()
    assert manager.ab_result(run)['ab_result'] == original
