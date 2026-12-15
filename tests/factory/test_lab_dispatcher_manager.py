"""Factory priority dispatch through the queue-enabled Manager and loopback Spark mailboxes."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event

import pytest

from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_dispatcher import default_dispatcher
from jiuwenswarm.factory.lab_http import RemoteError
from jiuwenswarm.factory.lab_mailbox import request_id_for
from jiuwenswarm.factory.lab_manager import package_run_id

from test_lab_device_dispatch import cluster, heart, rid, send
from test_lab_dispatcher import SPARK, enqueue, lock_dir, spark
from test_lab_manager import good_report


@pytest.fixture
def open_dispatcher(tmp_path, lock_dir, store, cluster):
    _, api, _ = cluster
    # Independent Factory workers reopen this database. The Manager owns its own queue.
    return partial(default_dispatcher, tmp_path / 'factory-jobs.sqlite', spark_mailbox=api, factory_home=store.home)


@pytest.fixture
def enqueue_spark(spark):
    _, _, payload = spark
    return partial(enqueue, profile=SPARK, payload=payload)


def _submit(dispatcher, job, api):
    sent = dispatcher.dispatch_next()
    assert sent is not None and sent.job_id == job.job_id
    assert sent.state == 'running', sent.error
    request_id = sent.receipt['request_id']
    assert request_id == request_id_for(job.payload['task_id'], job.payload['package_id'], job.job_id,
                                        run_id=package_run_id(api.package(request_id)))
    assert not sent.assigned_gpus
    assert SPARK not in dispatcher.status()['active_leases']
    return request_id


def test_spark_priority_fifo_and_slot_reuse(open_dispatcher, cluster, enqueue_spark, tmp_path):
    manager, api, workers = cluster
    dispatcher = open_dispatcher()
    low = enqueue_spark(dispatcher, 'low')
    first = enqueue_spark(dispatcher, 'first', priority=5)
    second = enqueue_spark(dispatcher, 'second', priority=5)

    a, b, waiting = [_submit(dispatcher, job, api) for job in (first, second, low)]
    manager.dispatcher.tick()
    snapshot = api.delivery_queue_snapshot()
    assert [row['request_id'] for row in snapshot['pending']] == [a, b, waiting]
    for job, row in zip((first, second, low), snapshot['pending'], strict=True):
        assert dispatcher.get_job(job.job_id).receipt['manager_sequence'] == row['sequence']
    assert dispatcher.status()['targets'][SPARK]['manager_jobs'] == 3
    assert snapshot['pending'][-1]['state'] == 'queued'
    owners = {d['lease_owner']: d['target_id'] for d in snapshot['devices'] if d['lease_owner']}
    assert set(owners) == {a, b}
    assert set(owners.values()) == {'spark-a', 'spark-b'}
    assert workers[owners[a]].requests() == [a]
    assert workers[owners[b]].requests() == [b]

    agent = LabAgent(workers[owners[a]], 'spark-worker', 'operator', SPARK)
    agent.accept(a)
    samples = tmp_path / 'samples.json'
    samples.write_text('[50, 49, 23, 24]')
    agent.report(a, good_report(), {'samples': samples})
    manager.dispatcher.tick()
    dispatcher.dispatch_next()
    assert dispatcher.status()['targets'][SPARK]['manager_jobs'] == 2
    done = dispatcher.get_job(first.job_id)
    assert done.state == 'completed' and done.receipt['valid']
    assert done.receipt['evidence_id'] == f'{a}:report'
    assert manager.resolve_request_target(waiting, 'factory') == owners[a]
    assert manager.resolve_request_target(b, 'factory') == owners[b]


def test_concurrent_dispatcher_waits_for_admission_commit(open_dispatcher, cluster, enqueue_spark, monkeypatch):
    manager, api, workers = cluster
    first, second = open_dispatcher(), open_dispatcher()
    a = enqueue_spark(first, 'first')
    b = enqueue_spark(first, 'second')
    received, release = Event(), Event()
    read = api.device_queue_sequence

    def pause_after_admission(*args):
        sequence = read(*args)
        received.set()
        assert release.wait(10)
        return sequence

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        patch.setattr(api, 'device_queue_sequence', pause_after_admission)
        pending = pool.submit(first.dispatch_next)
        try:
            assert received.wait(10)
            assert second.dispatch_next() is None
            assert second.get_job(b.job_id).state == 'queued'
            assert list(second.status()['active_leases'][SPARK].values()) == [a.job_id]
        finally:
            release.set()
        first_id = pending.result(timeout=10).receipt['request_id']
    second_id = _submit(second, b, api)
    manager.dispatcher.tick()
    assert workers['spark-a'].requests() == [first_id]
    assert workers['spark-b'].requests() == [second_id]


def test_busy_spark_does_not_block_handoff_of_next_job(open_dispatcher, cluster, enqueue_spark):
    manager, api, workers = cluster
    heart(workers['spark-a'], 2, busy=True)
    dispatcher = open_dispatcher()
    first = enqueue_spark(dispatcher, 'first')
    second = enqueue_spark(dispatcher, 'second')
    a = _submit(dispatcher, first, api)
    manager.dispatcher.tick()
    assert workers['spark-b'].requests() == [a]

    b = _submit(open_dispatcher(), second, api)
    manager.dispatcher.tick()
    assert manager.dispatcher.queue.get(b)['state'] == 'queued'
    assert not workers['spark-a'].requests()
    heart(workers['spark-a'], 2)
    manager.dispatcher.tick()
    assert workers['spark-a'].requests() == [b]
    assert workers['spark-b'].requests() == [a]


def test_lost_ack_recovers_assigned_request_after_reopen(open_dispatcher, cluster, enqueue_spark, monkeypatch):
    manager, api, workers = cluster
    dispatcher = open_dispatcher()
    job = enqueue_spark(dispatcher, 'remote')
    post = api.post

    def offline(*args, **kwargs):
        raise RemoteError('Manager disconnected', status=503)

    def lose_ack(*args, **kwargs):
        post(*args, **kwargs)
        # Also lose the immediate readback, forcing recovery from the durable send intent.
        patch.setattr(api, 'thread', offline)
        raise RemoteError('Lost reply', status=503)

    with monkeypatch.context() as patch:
        patch.setattr(api, 'post', lose_ack)
        assert dispatcher.dispatch_next().receipt['state'] == 'submission_unconfirmed'
    manager.dispatcher.tick()
    original, = manager.dispatcher.queue.pending()
    request_id = _submit(open_dispatcher(), job, api)
    manager.dispatcher.tick()
    assert request_id == original['request_id']
    assert manager.dispatcher.queue.pending() == [original]
    assert [rid for box in workers.values() for rid in box.requests()] == [request_id]
    messages = workers[original['target_id']].thread(request_id)['messages']
    assert [m['type'] for m in messages] == ['request']


def test_full_manager_retries_original_job_before_later_submissions(open_dispatcher, cluster, enqueue_spark):
    manager, api, workers = cluster
    manager.dispatcher.queue.capacity = 1
    send(api, 1)
    dispatcher = open_dispatcher()
    first = enqueue_spark(dispatcher, 'first')
    second = enqueue_spark(dispatcher, 'second')
    assert dispatcher.dispatch_next().receipt['state'] == 'submission_unconfirmed'
    dispatcher.dispatch_next()
    assert dispatcher.get_job(second.job_id).state == 'queued'
    assert [row['request_id'] for row in manager.dispatcher.queue.pending()] == [rid(1)]

    api.post(rid(1), 'factory', 'cancel', {'reason': 'release capacity'})
    dispatcher.dispatch_next()
    request_id = dispatcher.get_job(first.job_id).receipt['request_id']
    manager.dispatcher.tick()
    assert [row['request_id'] for row in manager.dispatcher.queue.pending()] == [request_id]
    assert [rid for box in workers.values() for rid in box.requests()] == [request_id]


def test_direct_http_mailbox_retains_its_slot(cluster, lock_dir, store, tmp_path, enqueue_spark):
    manager, _, workers = cluster
    # Connect to the worker itself. Its HTTP server returns 404 on the Manager-only route.
    direct = manager._mailbox('spark-a', 'factory')
    dispatcher = default_dispatcher(tmp_path / 'direct.sqlite', spark_mailbox=direct, factory_home=store.home)
    first = enqueue_spark(dispatcher, 'first')
    second = enqueue_spark(dispatcher, 'second')
    running = dispatcher.dispatch_next()
    assert workers['spark-a'].requests() == [running.receipt['request_id']]
    assert dispatcher.dispatch_next() is None
    assert dispatcher.get_job(second.job_id).state == 'queued'
    status = dispatcher.status()
    assert status['targets'][SPARK]['manager_jobs'] == 0
    assert list(status['active_leases'][SPARK].values()) == [first.job_id]


def test_admission_recovery_is_independent_of_offline_worker(open_dispatcher, cluster, enqueue_spark, monkeypatch):
    manager, api, workers = cluster
    dispatcher = open_dispatcher()
    first = enqueue_spark(dispatcher, 'first')
    second = enqueue_spark(dispatcher, 'second')

    def offline(*args):
        raise RemoteError('Unavailable', status=503)

    with monkeypatch.context() as patch:
        patch.setattr(api, 'device_queue_sequence', offline)
        request_id = dispatcher.dispatch_next().receipt['request_id']
    manager.dispatcher.tick()
    assert workers['spark-a'].requests() == [request_id]
    thread = api.thread
    monkeypatch.setattr(api, 'thread', lambda rid: offline() if rid == request_id else thread(rid))
    other_id = _submit(open_dispatcher(), second, api)
    manager.dispatcher.tick()
    assert dispatcher.get_job(first.job_id).state == 'running'
    assert workers['spark-a'].requests() == [request_id]
    assert workers['spark-b'].requests() == [other_id]


@pytest.mark.parametrize('corruption', [None, {'request_id': rid(1)}, {'package_sha256': '0' * 64},
                                        {'sequence': 0}, {'sequence': True}],
                         ids=['unavailable', 'wrong-request', 'wrong-package', 'zero', 'boolean'])
def test_missing_or_invalid_admission_keeps_slot(open_dispatcher, cluster, enqueue_spark, monkeypatch, corruption):
    manager, api, _ = cluster
    dispatcher = open_dispatcher()
    job = enqueue_spark(dispatcher, 'remote')
    call = api._call

    def unreliable(method, path, *args, **kwargs):
        response = call(method, path, *args, **kwargs)
        if method == 'GET' and path.startswith('/v1/queue/'):
            if corruption is None:
                raise RemoteError('Lost admission receipt', status=503)
            return dict(response, **corruption)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(api, '_call', unreliable)
        running = dispatcher.dispatch_next()
        assert running.state == 'running' and 'manager_sequence' not in running.receipt
        assert list(dispatcher.status()['active_leases'][SPARK].values()) == [job.job_id]
    monkeypatch.setattr(api, 'post', lambda *a, **k: pytest.fail('Readback must not republish the request'))
    assert _submit(open_dispatcher(), job, api) == running.receipt['request_id']
    queued, = manager.dispatcher.queue.pending()
    assert dispatcher.get_job(job.job_id).receipt['manager_sequence'] == queued['sequence']
