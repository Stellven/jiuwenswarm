"""Queue explicitly profiled experiments against two local worker mailboxes."""
import json

import pytest

from deploy.lab_agent.device_queue import QueueFull
from deploy.lab_agent.lab_loop_manager import NSparkLabManager
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox, now


@pytest.fixture
def lab(tmp_path, monkeypatch):
    workers = {tid: Mailbox(tmp_path / tid) for tid in ('a', 'b')}
    config = tmp_path / 'manager.json'
    config.write_text(json.dumps(dict(
        factory_home=str(tmp_path / 'factory'), factory_token_file='unused', rsi_token_file='unused',
        device_queue=dict(enabled=True, capacity=1),
        targets=[dict(target_id=tid, team_id='team-b', profile='spark-gb10', enabled=True,
                      mailbox_url='http://worker.invalid') for tid in workers],
    )))
    busy = set()
    managers = []

    def probe(tid):
        device = dict(gpu_uuid=f'GPU-12345678-1234-1234-1234-{tid * 12}', free_vram_bytes=32 << 30,
                      busy=tid in busy, lease_owner=None, observed_at=now())
        return dict(profile='spark-gb10', health=dict(reachable=True, body=dict(device=device)))

    def start():
        manager = NSparkLabManager(config)
        managers.append(manager)
        monkeypatch.setattr(manager, '_mailbox', lambda tid, role: workers[tid])
        monkeypatch.setattr(manager, 'probe_target', probe)
        return manager

    yield start, workers, busy
    for manager in managers:
        manager.close()


def test_profiled_experiment_survives_restart_before_assignment(lab):
    start, workers, busy = lab
    gateway = start()
    busy.add('a')
    payload = dict(wait=False, idem_key='one', target_profile='spark-gb10', target_affinity='a',
                   min_free_vram_bytes=8 << 30)
    submitted = gateway.submit_experiment(payload)
    assert submitted['target_id'] is None
    run_id = submitted['run_id']
    gateway._publish_experiment(gateway.runs[run_id])
    rid = gateway.run(run_id)['request_id']
    gateway.dispatcher.tick()
    assert not workers['a'].requests() and not workers['b'].requests()
    assert rid not in gateway.req_to_target
    gateway.close()
    gateway = start()
    assert gateway.submit_experiment(payload)['request_id'] == rid
    record = gateway.runs[run_id]
    gateway._publish_experiment(record)
    job, = gateway.dispatcher.queue.pending()
    assert job['payload']['kind'] == 'experiment'
    assert job['payload']['requirements']['min_free_vram_bytes'] == 8 << 30
    assert record['state'] == 'queued'
    busy.clear()
    gateway.dispatcher.tick()
    gateway._publish_experiment(record)
    assert record['target_id'] == 'a' and record['state'] == 'requested'
    assert workers['a'].latest(rid, 'request')['body']['dispatch_gpu_uuid'].endswith('a' * 12)
    agent = LabAgent(workers['a'])
    agent.accept(rid)
    pkg = workers['a'].package(rid)
    metrics = pkg['contract']['document']['measurement']['metrics']
    results = [dict(test_id=test['id'], arm='candidate', metric=name, unit=metrics[name]['unit'],
                    request=req, samples=[1], value=1)
               for test in pkg['lab_task']['tests'] for name in test.get('measure', [])
               for req in test.get('requests', [])]
    agent.report(rid, dict(outcome='completed', summary='Fixture report', results=results,
                           checks=[dict(test_id='smoke', check='smoke', arm='candidate', verdict='pass')],
                           sections=dict(setup='Fixture', results='Passed', deviations='None')))
    gateway._collect_experiment(record)
    assert record['state'] == 'reported' and record['report_valid']
    assert len(gateway.dispatcher.inbox.thread(rid)['messages']) == 1


def test_profile_mismatch_capacity_and_queued_cancellation(lab):
    start, workers, _ = lab
    manager = start()
    with pytest.raises(ValueError, match='No configured device'):
        manager.submit_experiment(dict(wait=False, target_profile='bluezone-sm89'))
    assert not manager.runs
    payload = dict(wait=False, target_profile='spark-gb10')
    run = manager.submit_experiment(payload)
    with pytest.raises(QueueFull):
        manager.submit_experiment(payload)
    record = manager.runs[run['run_id']]
    manager._publish_experiment(record)
    manager.dispatcher.cancel(record['request_id'], dict(reason='No longer needed'))
    manager._publish_experiment(record)
    assert record['state'] == 'cancelled' and record['target_id'] is None
    assert not any(box.requests() for box in workers.values())
    assert manager.submit_experiment(payload)['state'] == 'queued'


def test_publication_retries_if_another_sender_uses_the_last_slot(lab, monkeypatch):
    start, workers, _ = lab
    manager = start()
    run = manager.submit_experiment(dict(wait=False, target_profile='spark-gb10'))
    queue = manager.dispatcher.queue
    queue.enqueue('other-delivery', {})
    with monkeypatch.context() as patch:
        patch.setattr(manager._stop, 'wait', lambda _: manager._stop.set())
        manager._work_experiments(publish=True)
    manager._stop.clear()
    record = manager.runs[run['run_id']]
    assert record['state'] == 'queued' and 'full' in record['error']
    queue.cancel('other-delivery')
    manager._publish_experiment(record)
    manager._publish_experiment(record)
    assert not record['error'] and not any(box.requests() for box in workers.values())
    assert [job['request_id'] for job in queue.pending()] == [record['request_id']]
    assert len(manager.dispatcher.inbox.thread(record['request_id'])['messages']) == 1


def test_blocked_experiment_can_resume_and_does_not_collect_a_fenced_worker(lab, monkeypatch):
    start, workers, _ = lab
    manager = start()
    run = manager.submit_experiment(dict(wait=False, target_profile='spark-gb10'))
    record = manager.runs[run['run_id']]
    manager._publish_experiment(record)
    rid = record['request_id']
    dispatcher = manager.dispatcher
    queue = dispatcher.queue

    def unavailable(*_):
        raise OSError('Worker unavailable')

    with monkeypatch.context() as patch:
        patch.setattr(queue, 'max_attempts', 1)
        patch.setattr(dispatcher, '_transfer', unavailable)
        dispatcher.tick()
    manager._publish_experiment(record)
    assert record['state'] == 'queued' and record['error'] == 'preflight_failed'
    queue.resume(rid)
    dispatcher.tick()
    manager._publish_experiment(record)
    original = record['target_id']
    alternate = next(tid for tid in workers if tid != original)
    stale = dict(record)
    workers[original].set_delivery_readiness(rid, False, 'Target configuration: prerequisites unavailable')
    dispatcher.tick()
    LabAgent(workers[original]).cancelled(rid)
    manager._collect_experiment(stale)
    assert record['state'] == 'queued' and record['target_id'] is None
    monkeypatch.setattr(queue, 'clock', lambda: 1e12)
    dispatcher.tick()
    manager._publish_experiment(record)
    manager._collect_experiment(stale)
    assert record['state'] == 'requested' and record['target_id'] == alternate
    agent = LabAgent(workers[alternate])
    agent.accept(rid)
    agent.fail(rid, 'Fixture failure on replacement worker')
    manager._collect_experiment(record)
    assert record['state'] == 'failed' and record['summary'] == 'Fixture failure on replacement worker'
