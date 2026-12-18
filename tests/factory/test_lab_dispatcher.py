"""Dispatcher tests using temporary SQLite queues, real flock files and a fixture mailbox."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event

import pytest

from jiuwenswarm.factory import lab_dispatcher
from jiuwenswarm.factory.gui_wave_isolation import GpuLeaseBusy, gpu_locks
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_dispatcher import (
    BluezoneLocalLabBackend, HeterogeneousLabDispatcher, LabTarget, default_dispatcher,
)
from jiuwenswarm.factory.lab_http import RemoteError
from jiuwenswarm.factory.lab_mailbox import Mailbox, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, package_run_id

from test_lab_manager import build, good_report, lab_task


GPU0 = 'GPU-00000000-0000-0000-0000-000000000000'
GPU1 = 'GPU-00000000-0000-0000-0000-000000000001'
BLUEZONE = 'bluezone-sm89'
SPARK = 'spark-gb10'


@pytest.fixture
def lock_dir(tmp_path, monkeypatch):
    directory = tmp_path / 'gpu-locks'
    directory.mkdir()
    for gpu in (GPU0, GPU1):
        (directory / f'{gpu}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(directory))
    monkeypatch.delenv('FACTORY_BLUEZONE_GPU_IDS', raising=False)
    monkeypatch.delenv('FACTORY_SPARK_GPU_ID', raising=False)
    monkeypatch.delenv('FACTORY_LAB_DISPATCH_DB', raising=False)
    monkeypatch.delenv('FACTORY_LAB_MANAGER_URL', raising=False)
    monkeypatch.delenv('FACTORY_LAB_MAILBOX', raising=False)
    return directory


@pytest.fixture
def spark(store, tmp_path):
    class TestMailbox(Mailbox):
        outage = False

        def thread(self, request_id):
            if self.outage:
                raise RemoteError('Temporary outage', status=503)
            return super().thread(request_id)

    mailbox = TestMailbox(tmp_path / 'spark')
    store.create_task(dict(task_id='spark-task', objective='Measure the build', contract_id='star-deepseek-v2'))
    subjects = {}
    for name, digest in [('stock', 'a' * 64), ('cache', 'e' * 64)]:
        attempt = build(store, 'spark-task', digest)
        subjects[name] = dict(kind='native_build', identity=dict(executable_sha256=digest), build_attempt_id=attempt)
    manager = LabManager(store, mailbox=mailbox, route='mailbox')
    package = manager.compose('spark-task', lab_task(subjects))
    agent = LabAgent(mailbox, 'spark-lab', 'operator', SPARK)
    return mailbox, agent, dict(task_id='spark-task', package_id=package['package_id'])


def enqueue(dispatcher, wave, *, profile=BLUEZONE, priority=0, gpus=1, payload=None):
    return dispatcher.enqueue('campaign', wave, profile, 'model', payload or {}, priority=priority, required_gpus=gpus)


def test_default_inventory_is_lazy(tmp_path, lock_dir, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MANAGER_URL', 'https://spark.example')
    monkeypatch.setenv('FACTORY_BLUEZONE_GPU_IDS', f'{GPU1},{GPU0}')
    monkeypatch.setenv('FACTORY_SPARK_GPU_ID', 'spark-device')

    def unavailable(*args, **kwargs):
        pytest.fail('constructing the dispatcher must not open the remote mailbox')

    monkeypatch.setattr(lab_dispatcher, 'RemoteMailbox', unavailable)
    status = default_dispatcher(tmp_path / 'jobs.sqlite').status()
    assert status['targets'][BLUEZONE]['gpu_ids'] == [GPU1, GPU0]
    assert status['targets'][BLUEZONE]['vram_mib_per_gpu'] == 16376
    assert status['targets'][SPARK]['gpu_ids'] == ['spark-device']
    assert status['targets'][SPARK]['vram_mib_per_gpu'] == 131072
    assert status['queue_depth'] == 0


def test_idempotent_enqueue_is_atomic_and_binds_every_input(tmp_path, lock_dir):
    dispatcher = default_dispatcher(factory_home=tmp_path, bluezone_runner=lambda job: {'measured': True})
    assert dispatcher.db_path == tmp_path / 'lab-dispatch.sqlite'
    args = dict(campaign_id='c', wave_id='w', target_profile=BLUEZONE, model_id='m', payload={'x': 1, 'y': 2},
                priority=4, required_gpus=2, idempotency_key='../wave/1')
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = list(pool.map(lambda _: dispatcher.enqueue(**args), range(6)))
    assert all(job == jobs[0] for job in jobs)
    assert len(jobs[0].job_id) == 32 and int(jobs[0].job_id, 16) >= 0
    assert dispatcher.status()['queue_depth'] == 1
    done = dispatcher.dispatch_next()
    assert done.state == 'completed'
    assert dispatcher.enqueue(**dict(args, payload={'y': 2, 'x': 1})) == done
    for field, value in dict(campaign_id='d', wave_id='x', target_profile='other', model_id='n',
                             priority=5, required_gpus=1, payload={'x': True, 'y': 2}).items():
        with pytest.raises(ValueError, match='different Lab job'):
            dispatcher.enqueue(**{**args, field: value})
    with pytest.raises(ValueError, match='nonempty'):
        dispatcher.enqueue(**dict(args, idempotency_key=''))


@pytest.mark.parametrize('other_first', [False, True])
def test_only_owner_can_replay_abandoned_wave(tmp_path, lock_dir, other_first):
    db = tmp_path / 'jobs.sqlite'

    def owner(task):
        def run(job):
            assert job.payload['bluezone_wave_task'] == task
            return {'owner': task}

        run.wave_task_id = task
        return default_dispatcher(db, bluezone_runner=run)

    dispatcher = owner('original')
    interrupted = enqueue(dispatcher, 'wave', gpus=2, payload={'bluezone_wave_task': 'original'})
    child = subprocess.run(
        [sys.executable, '-c',
         'import os,sys; from jiuwenswarm.factory.lab_dispatcher import default_dispatcher; '
         'run=lambda job: os._exit(37); run.wave_task_id="original"; '
         'default_dispatcher(sys.argv[1], bluezone_runner=run).dispatch_next()', str(db)],
        cwd=Path(__file__).resolve().parents[2], timeout=15,
    )
    assert child.returncode == 37
    assert dispatcher.get_job(interrupted.job_id).state == 'running'
    if other_first:
        other = owner('next')
        queued = enqueue(other, 'other', gpus=2, payload={'bluezone_wave_task': 'next'})
        assert other.dispatch_next().job_id == queued.job_id
        assert other.get_job(interrupted.job_id).state == 'queued'
        assert default_dispatcher(db, bluezone_runner=lambda job: {}).dispatch_next() is None
    ordinary = enqueue(dispatcher, 'ordinary', priority=10)
    done = dispatcher.dispatch_next()
    assert done.job_id == interrupted.job_id and done.receipt == {'owner': 'original'}
    assert dispatcher.get_job(ordinary.job_id).state == 'queued'
    assert dispatcher.status()['active_leases'] == {}


@pytest.mark.parametrize('stage', ['waiting', 'qualifying'])
def test_cockpit_retires_only_the_interrupted_wave_attempt(tmp_path, lock_dir, monkeypatch, stage):
    from jiuwenswarm.factory.bluezone_wave_dispatch import wave_task_id
    from jiuwenswarm.factory.gui_wave_attempts import WaveAttemptError
    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor, wave_id

    monkeypatch.setenv('FACTORY_LAB_DISPATCH_DB', str(tmp_path / 'queue.sqlite'))
    monkeypatch.setenv('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '2' if stage == 'waiting' else '15')
    campaign = 'crun-123456789abc'
    directory = tmp_path / wave_id(campaign, 1)
    target = directory if stage == 'waiting' else directory / 'qualification'
    spec = dict(target_profile=BLUEZONE, attempt_id='attempt-' + '1' * 32)
    dispatcher = default_dispatcher()
    other = wave_task_id(target, 'attempt-' + '2' * 32)
    queued = dispatcher.enqueue(campaign, target.name, BLUEZONE, 'model', dict(bluezone_wave_task=other),
                                required_gpus=2, idempotency_key=other)

    # Hold one card to force the whole pair to wait, or exit inside the seed
    # runner with both leases held. Cockpit must retire either attempt.
    worker = """
import json, os, sys, time
from pathlib import Path
from jiuwenswarm.factory.bluezone_wave_dispatch import wave_task_id
from jiuwenswarm.factory.lab_dispatcher import default_dispatcher
target, request = map(Path, sys.argv[1:3])
spec = json.loads(request.read_text())
home = target / 'wave-lab'
home.mkdir(parents=True)
def run(job):
    os._exit(37)
run.wave_task_id = task = wave_task_id(target, spec['attempt_id'])
queue = default_dispatcher(bluezone_runner=run)
job = queue.enqueue(spec['campaign_id'], target.name, spec['target_profile'], 'model',
                    dict(bluezone_wave_task=task), required_gpus=2, idempotency_key=task)
(home / 'job').write_text(job.job_id)
queue.dispatch_next()
time.sleep(60)
"""
    executor = WaveExecutor(tmp_path)
    command = [sys.executable, '-c', worker, str(target)]
    with gpu_locks([GPU0] if stage == 'waiting' else []), pytest.raises(WaveAttemptError) as error:
        executor.run(dict(campaign_id=campaign), 1, spec, command)
    if stage == 'waiting':
        assert error.value.details['error_id'] == 'worker_timeout'
    else:
        assert error.value.details['exit_code'] == 37
    retired = dispatcher.get_job((target / 'wave-lab' / 'job').read_text())
    assert retired.state == 'failed' and retired.finished_at and retired.error
    assert dispatcher.get_job(queued.job_id) == queued
    assert dispatcher.status()['queue_depth'] == 1 and dispatcher.status()['active_leases'] == {}
    with gpu_locks([GPU0, GPU1]):
        pass
    with pytest.raises(ValueError, match='Only the same parked managed wave can be resumed'):
        executor.run(dict(campaign_id=campaign), 1, spec, command)


def test_attempt_cleanup_respects_active_locks_and_committed_receipts(tmp_path, lock_dir):
    db = tmp_path / 'queue.sqlite'
    supervisor = default_dispatcher(db)

    def run(job):
        supervisor.abandon_bluezone_wave('active')
        assert supervisor.get_job(job.job_id) == job
        return {'measured': True}

    run.wave_task_id = 'active'
    owner = default_dispatcher(db, bluezone_runner=run)
    owner.enqueue('campaign', 'wave', BLUEZONE, 'model', dict(bluezone_wave_task='active'),
                  required_gpus=2, idempotency_key='active')
    done = owner.dispatch_next()
    assert done.state == 'completed' and done.receipt == {'measured': True}
    supervisor.abandon_bluezone_wave('active')
    assert supervisor.get_job(done.job_id) == done


def test_routes_both_profiles_and_collects_spark_after_restart(tmp_path, lock_dir, spark, store, monkeypatch):
    box, agent, payload = spark
    db = tmp_path / 'jobs.sqlite'
    local_calls = []
    connections = []

    def connect(endpoint, token):
        connections.append(endpoint)
        return box

    def local(job):
        with gpu_locks(job.assigned_gpus):  # Existing Bluezone runner lock entry point.
            local_calls.append(job.job_id)
        return {'runner': 'bluezone', 'devices': list(job.assigned_gpus)}

    monkeypatch.setattr(lab_dispatcher, 'RemoteMailbox', connect)
    monkeypatch.setenv('FACTORY_LAB_MANAGER_URL', 'https://spark.example')
    dispatcher = default_dispatcher(db, bluezone_runner=local, factory_home=store.home)
    local_job = enqueue(dispatcher, 'local')
    remote_job = enqueue(dispatcher, 'remote', profile=SPARK, priority=10, payload=payload)
    later = enqueue(dispatcher, 'later', profile=SPARK, payload=payload)

    running = dispatcher.dispatch_next()
    assert running.job_id == remote_job.job_id
    assert running.state == 'running', running.error
    assert running.assigned_target == SPARK
    assert running.assigned_gpus == ('0',)
    request_id = running.receipt['request_id']
    assert request_id == request_id_for(payload['task_id'], payload['package_id'], remote_job.job_id,
                                        run_id=package_run_id(box.package(request_id)))
    assert [row['request_id'] for row in agent.inbox()] == [request_id]
    assert local_calls == []
    assert connections == ['https://spark.example']

    reopened = default_dispatcher(db, bluezone_runner=local, spark_mailbox=box, factory_home=store.home)
    box.outage = True
    local_done = reopened.dispatch_next()
    assert local_done.job_id == local_job.job_id
    assert local_done.receipt == {'runner': 'bluezone', 'devices': [GPU0]}
    assert local_calls == [local_job.job_id]
    assert reopened.get_job(later.job_id).state == 'queued'
    assert reopened.status()['active_leases'] == {SPARK: {'0': remote_job.job_id}}
    box.outage = False
    agent.accept(request_id)
    samples = tmp_path / 'samples.json'
    samples.write_text('[50, 49, 23, 24]')
    agent.report(request_id, good_report(), {'samples': samples})
    assert reopened.dispatch_next().job_id == later.job_id
    done = reopened.get_job(remote_job.job_id)
    assert done.state == 'completed'
    assert done.receipt['valid'] and done.receipt['report']['outcome'] == 'completed'
    assert done.receipt['evidence_id'] == f'{request_id}:report'


def test_spark_retries_ambiguous_submission_with_same_request_id(tmp_path, lock_dir, spark, store, monkeypatch):
    box, _, payload = spark
    db = tmp_path / 'jobs.sqlite'
    dispatcher = default_dispatcher(db, spark_mailbox=box, factory_home=store.home)
    first = enqueue(dispatcher, 'first', profile=SPARK, payload=payload)
    second = enqueue(dispatcher, 'second', profile=SPARK, payload=payload)
    send = LabManager.send

    def lose_reply(*args, **kwargs):
        send(*args, **kwargs)
        raise RemoteError('Reply lost after publishing', status=503)

    with monkeypatch.context() as patch:
        patch.setattr(LabManager, 'send', lose_reply)
        assert dispatcher.dispatch_next().receipt == {'state': 'submission_unconfirmed'}
    request_id, = box.requests()
    reopened = default_dispatcher(db, spark_mailbox=box, factory_home=store.home)
    # The Factory send receipt is durable, but the dispatcher hasn't seen it.
    # A failed reconciliation must not release the slot or admit the next job.
    box.outage = True
    assert reopened.dispatch_next() is None
    assert reopened.get_job(first.job_id).receipt == {'state': 'submission_unconfirmed'}
    assert reopened.get_job(second.job_id).state == 'queued'
    assert reopened.status()['active_leases'] == {SPARK: {'0': first.job_id}}
    box.outage = False
    resumed = reopened.dispatch_next()
    assert (resumed.job_id, resumed.receipt['request_id']) == (first.job_id, request_id)
    assert len([message for message in box.thread(request_id)['messages'] if message['type'] == 'request']) == 1
    assert reopened.get_job(second.job_id).state == 'queued'
    assert reopened.status()['active_leases'] == {SPARK: {'0': first.job_id}}


@pytest.mark.parametrize(('message', 'expected'), [('rejected', 'failed'), ('failed', 'failed'), ('cancelled', 'cancelled')])
def test_remote_terminal_outcomes_release_lease(tmp_path, lock_dir, spark, store, message, expected):
    box, _, payload = spark
    dispatcher = default_dispatcher(tmp_path / 'jobs.sqlite', spark_mailbox=box, factory_home=store.home)
    job = enqueue(dispatcher, 'remote', profile=SPARK, payload=payload)
    running = dispatcher.dispatch_next()
    assert running.state == 'running', running.error
    request_id = running.receipt['request_id']
    if message == 'cancelled':
        box.post(request_id, 'factory', 'cancel', {'reason': 'fixture'})
    box.post(request_id, 'lab', message, {'reason': 'fixture outcome'})
    done = dispatcher.dispatch_next()
    assert (done.job_id, done.state, done.error) == (job.job_id, expected, 'fixture outcome')
    assert done.receipt['request_id'] == request_id
    assert dispatcher.status()['active_leases'] == {}


def test_external_lock_on_either_gpu_and_atomic_pair_acquisition(tmp_path, lock_dir):
    dispatcher = default_dispatcher(tmp_path / 'jobs.sqlite',
                                    bluezone_runner=lambda job: {'devices': list(job.assigned_gpus)})
    pair = enqueue(dispatcher, 'pair', priority=5, gpus=2)
    one = enqueue(dispatcher, 'one')
    with gpu_locks([GPU1]):
        done = dispatcher.dispatch_next()
        assert (done.job_id, done.assigned_gpus, done.state) == (one.job_id, (GPU0,), 'completed')
        assert dispatcher.dispatch_next() is None
        assert dispatcher.get_job(pair.job_id).state == 'queued'
        with gpu_locks([GPU0]):
            pass  # The unsuccessful pair did not leave a physical lock behind.
    with gpu_locks([GPU0]):
        second = enqueue(dispatcher, 'second')
        done = dispatcher.dispatch_next()
        assert (done.job_id, done.assigned_gpus) == (second.job_id, (GPU1,))
    assert dispatcher.dispatch_next().assigned_gpus == (GPU0, GPU1)
    assert dispatcher.status()['queue_depth'] == 0


def test_parallel_workers_cannot_double_lease_and_status_reads_live_snapshot(tmp_path, lock_dir):
    db = tmp_path / 'jobs.sqlite'
    started = {gpu: Event() for gpu in (GPU0, GPU1)}
    release = Event()

    def hold(job):
        gpu, = job.assigned_gpus
        started[gpu].set()
        assert release.wait(10)
        return {'gpu': gpu}

    a = default_dispatcher(db, bluezone_runner=hold)
    b = default_dispatcher(db, bluezone_runner=hold)
    c = default_dispatcher(db, bluezone_runner=lambda job: {})
    first = enqueue(a, 'first', priority=1)
    second = enqueue(b, 'second')
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            a_run = pool.submit(a.dispatch_next)
            assert started[GPU0].wait(5)
            assert c.status()['targets'][BLUEZONE]['utilization'] == 0.5
            b_run = pool.submit(b.dispatch_next)
            assert started[GPU1].wait(5)
            pair = enqueue(c, 'pair', priority=10, gpus=2)
            assert c.dispatch_next() is None
            snapshot = c.status()
            assert snapshot['queue_depth'] == 1
            assert snapshot['active_leases'] == {BLUEZONE: {GPU0: first.job_id, GPU1: second.job_id}}
            summary = snapshot['targets'][BLUEZONE]
            assert (summary['total_gpus'], summary['leased_gpus'], summary['unleased_gpus'],
                    summary['utilization'], summary['queued_jobs']) == (2, 2, 0, 1.0, 1)
            assert snapshot['targets'][SPARK]['utilization'] == 0.0
            for gpu in (GPU0, GPU1):
                with pytest.raises(GpuLeaseBusy), gpu_locks([gpu]):
                    pass
        finally:
            release.set()
        assert a_run.result(timeout=5).state == b_run.result(timeout=5).state == 'completed'
    assert c.dispatch_next().job_id == pair.job_id
    assert c.status()['active_leases'] == {}


def test_priority_fifo_and_receipts_survive_reopening_database(tmp_path, lock_dir):
    db = tmp_path / 'jobs.sqlite'
    original = default_dispatcher(db)
    low = enqueue(original, 'low', priority=-1)
    first = enqueue(original, 'first', priority=3, payload={'benchmark': 'fixture'})
    second = enqueue(original, 'second', priority=3)
    original.enqueue('campaign', 'elsewhere', 'unregistered', 'model', {}, priority=100)

    def restart():
        return default_dispatcher(db, bluezone_runner=lambda job: {'payload': job.payload})

    assert restart().dispatch_next().job_id == first.job_id
    assert restart().dispatch_next().job_id == second.job_id
    assert restart().dispatch_next().job_id == low.job_id
    done = restart().get_job(first.job_id)
    assert done.created_at <= done.leased_at <= done.started_at <= done.finished_at == done.updated_at
    assert done.receipt == {'payload': {'benchmark': 'fixture'}}
    assert restart().status()['queue_depth'] == 1
    assert restart().dispatch_next() is None


def test_workers_can_initialize_and_enqueue_into_same_new_queue(tmp_path, lock_dir):
    db = tmp_path / 'jobs.sqlite'
    ready = Barrier(8, timeout=5)

    def start(index):
        ready.wait()
        worker = default_dispatcher(db)
        return enqueue(worker, str(index)).job_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = set(pool.map(start, range(8)))
    dispatcher = default_dispatcher(db, bluezone_runner=lambda job: {})
    assert dispatcher.status()['queue_depth'] == 8
    assert {dispatcher.dispatch_next().job_id for _ in range(8)} == jobs


@pytest.mark.parametrize('bad_receipt', [False, True])
def test_failed_runner_releases_both_sqlite_and_physical_leases(tmp_path, lock_dir, bad_receipt):
    def run(job):
        if job.wave_id == 'broken':
            if bad_receipt:
                return {'invalid': object()}
            raise RuntimeError('fixture runner failed')
        return {'ok': True}

    dispatcher = default_dispatcher(tmp_path / 'jobs.sqlite', bluezone_runner=run)
    broken = enqueue(dispatcher, 'broken', priority=1, gpus=2)
    good = enqueue(dispatcher, 'independent', gpus=2)
    result = dispatcher.dispatch_next()
    assert result.job_id == broken.job_id
    assert result.state == 'failed'
    assert ('not JSON serializable' if bad_receipt else 'fixture runner failed') in result.error
    assert result.receipt is None
    assert result.finished_at
    assert dispatcher.status()['active_leases'] == {}
    with gpu_locks([GPU0, GPU1]):
        pass
    assert dispatcher.dispatch_next().job_id == good.job_id
    assert dispatcher.get_job(good.job_id).state == 'completed'


@pytest.mark.parametrize('wave_task', [None, 'next'])
def test_process_exit_releases_physical_locks_and_reconciles_abandoned_local_job(tmp_path, lock_dir, wave_task):
    db = tmp_path / 'jobs.sqlite'

    def run(job):
        return {}

    run.wave_task_id = wave_task
    dispatcher = default_dispatcher(db, bluezone_runner=run)
    interrupted = enqueue(dispatcher, 'interrupted', priority=1, gpus=2)
    later = enqueue(dispatcher, 'later', gpus=2, payload={'bluezone_wave_task': wave_task} if wave_task else {})
    child = subprocess.run(
        [sys.executable, '-c',
         'import os,sys; from jiuwenswarm.factory.lab_dispatcher import default_dispatcher; '
         'default_dispatcher(sys.argv[1], bluezone_runner=lambda job: os._exit(37)).dispatch_next()', str(db)],
        cwd=Path(__file__).resolve().parents[2], timeout=15,
    )
    assert child.returncode == 37
    assert dispatcher.get_job(interrupted.job_id).state == 'running'
    with gpu_locks([GPU0, GPU1]):
        pass
    assert dispatcher.dispatch_next().job_id == later.job_id
    assert dispatcher.get_job(interrupted.job_id).state == 'failed'
    assert dispatcher.status()['active_leases'] == {}


def test_validation_rejects_impossible_requests_and_duplicate_gpu_inventory(tmp_path, lock_dir, monkeypatch):
    dispatcher = default_dispatcher(tmp_path / 'jobs.sqlite')
    with pytest.raises(ValueError, match='cannot provide'):
        enqueue(dispatcher, 'too-wide', profile=SPARK, gpus=2)
    with pytest.raises(ValueError, match='positive integer'):
        enqueue(dispatcher, 'invalid', gpus=True)
    with pytest.raises(ValueError, match='distinct GPU IDs'):
        LabTarget('invalid', 'local_bluezone', (GPU0, GPU0), 16376)
    with pytest.raises(ValueError, match='integer priority'):
        enqueue(dispatcher, 'invalid', priority=0.5)
    with pytest.raises(ValueError, match='bluezone_wave_task'):
        enqueue(dispatcher, 'invalid', payload={'bluezone_wave_task': ''})
    monkeypatch.setenv('FACTORY_BLUEZONE_GPU_IDS', f'{GPU0},{GPU0}')
    with pytest.raises(ValueError, match='two distinct NVIDIA GPU UUIDs'):
        default_dispatcher(factory_home=tmp_path)
    assert dispatcher.status()['queue_depth'] == 0


def test_register_target_accepts_custom_inventory(tmp_path, lock_dir):
    dispatcher = HeterogeneousLabDispatcher(tmp_path / 'jobs.sqlite')
    target = LabTarget('bluezone-single', 'local_bluezone', (GPU1,), 16376, capabilities={'granite'})
    backend = BluezoneLocalLabBackend(lambda job: {'profile': job.target_profile}, lock_dir=lock_dir)
    dispatcher.register_target(target, backend)
    job = enqueue(dispatcher, 'custom', profile=target.target_id)
    done = dispatcher.dispatch_next()
    assert done.job_id == job.job_id
    assert done.assigned_gpus == (GPU1,)
    assert done.receipt == {'profile': target.target_id}
    json.dumps(dispatcher.status())
