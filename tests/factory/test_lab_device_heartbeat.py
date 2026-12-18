"""Device status and failover against local mailboxes with simulated GPU tools."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from deploy.lab_agent import spark_command_adapter as spark
from jiuwenswarm.factory import lab_agent, lab_device, lab_mailbox
from jiuwenswarm.factory.gui_wave_isolation import gpu_locks
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, _serve_once, serve
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox, QueueClaimError, now

UUID = 'GPU-8541770f-4028-4dfb-ae75-2bfa8452646f'
OTHER = 'GPU-8541770f-4028-4dfb-ae75-2bfa84526470'
RID = 'labreq-' + 'a' * 24


@pytest.fixture
def clients(tmp_path, monkeypatch):
    for key in ('FACTORY_LAB_PROFILE', 'FACTORY_LAB_NSYS_BIN', 'FACTORY_LAB_NCU_BIN'):
        monkeypatch.delenv(key, raising=False)
    tokens = dict(factory='factory', lab='lab', rsi='rsi')
    with MailboxServer(('127.0.0.1', 0), Mailbox(tmp_path), tokens) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.01))
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            yield tuple(RemoteMailbox(url, token, cache=tmp_path / 'cache', retries=1) for token in tokens.values())
        finally:
            server.shutdown()
            thread.join()


def publish(box, profile='spark-gb10', **fields):
    package = dict(package_id='example', subjects={}, lab_task=dict(lab_profile=profile), contract=dict(document={}))
    box.open_request(RID, package)
    box.post(RID, 'factory', 'request', dict(lab_profile=profile, **fields))


def reading(**changes):
    return dict(dict(gpu_uuid=UUID, observed_at=now(), free_vram_bytes=4096, busy=False, lease_owner=None), **changes)


def test_authenticated_heartbeat_expires_without_losing_its_age(clients, tmp_path, monkeypatch):
    factory, lab, rsi = clients
    assert 'device' not in factory.health()
    device = reading()
    for unauthorized in (factory, rsi):
        with pytest.raises(RemoteError, match='403'):
            unauthorized.publish_device(device)
    lab.publish_device(device)
    assert factory.health()['device'] == device == Mailbox(tmp_path).device()
    with pytest.raises(RemoteError, match='409'):
        lab.publish_device(dict(device, free_vram_bytes=None))
    with pytest.raises(RemoteError, match='400'):
        lab.publish_device(reading(diagnostics='private'))

    class Later(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.now(tz) + timedelta(seconds=lab_device.DEVICE_TTL_S + 1)

    monkeypatch.setattr(lab_mailbox, 'datetime', Later)
    assert factory.health()['device'] == dict(device, busy=True)
    with pytest.raises(RemoteError, match='409'):
        lab.publish_device(device)


@pytest.mark.parametrize('change', [
    dict(gpu_uuid='0'), dict(observed_at='2026-01-01T00:00:00'), dict(free_vram_bytes=True),
    dict(free_vram_bytes=-1), dict(busy=1), dict(lease_owner=RID), dict(lease_owner='user', busy=True),
    dict(profile='x86-64-cpu'), dict(profile=None), dict(profile=['bluezone-sm89']),
    dict(profile='bluezone-sm89', free_vram_bytes=None, available_unified_bytes=4096),
    dict(profile='spark-gb10', available_unified_bytes=4096),
    dict(profile='spark-gb10', free_vram_bytes=None, available_unified_bytes=-1),
    dict(observed_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat()),
])
def test_rejects_invalid_device_status(tmp_path, change):
    box = Mailbox(tmp_path)
    with pytest.raises(ValueError):
        box.publish_device(reading(**change))
    assert box.device() is None


def test_device_inventory_pin_and_exclusion(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE', raising=False)
    monkeypatch.delenv('FACTORY_GPU_LOCK_DIR', raising=False)
    inventory = [f'{UUID}, [N/A], 0']
    pids = []

    def query(field, pin):
        if field == '--query-compute-apps=pid':
            assert pin == UUID
            return '\n'.join(pids)
        return '\n'.join(row for row in inventory if not pin or row.startswith(pin))

    monkeypatch.setattr(lab_device, '_query', query)
    sole = lab_device.sample('spark-gb10', None)
    assert 'profile' not in sole
    assert sole['gpu_uuid'] == UUID and sole['free_vram_bytes'] is None and not sole['busy']
    pids.append('1234')
    assert lab_device.sample('spark-gb10', None)['busy']
    pids.clear()
    inventory[:] = [f'{UUID}, 512, 0', f'{OTHER}, 1, 0']
    assert lab_device.sample('bluezone-sm89', None) is None
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    assert lab_device.sample('spark-gb10', None) is None  # Spark exposes all devices to the command.
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    (tmp_path / f'{UUID}.lock').touch()
    pinned = lab_device.sample('bluezone-sm89', None)
    assert pinned['free_vram_bytes'] == 512 << 20 and not pinned['busy']
    with gpu_locks([UUID]):
        assert lab_device.sample('bluezone-sm89', None)['busy']


def test_verified_gb10_uses_unified_memory_estimate_when_vram_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE', raising=False)
    monkeypatch.delenv('FACTORY_GPU_LOCK_DIR', raising=False)
    meminfo = tmp_path / 'meminfo'
    meminfo.write_text('MemFree: 100 kB\nMemAvailable:  8192 kB\n')
    answers = {'--query-compute-apps=pid': '', '--query-gpu=name': 'NVIDIA GB10',
               '--query-gpu=uuid,memory.free,utilization.gpu': f'{UUID}, [N/A], 0'}
    monkeypatch.setattr(lab_device, '_query', lambda field, _: answers[field])
    read = lab_device._gb10_available
    monkeypatch.setattr(lab_device, '_gb10_available', lambda uuid: read(uuid, meminfo))
    sample = lab_device.sample('spark-gb10', None)
    assert sample['free_vram_bytes'] is None
    assert sample['available_unified_bytes'] == 8 << 20
    box = Mailbox(tmp_path / 'box')
    box.publish_device(dict(sample, profile='spark-gb10'))
    publish(box, dispatch_gpu_uuid=UUID, dispatch_min_free_vram_bytes=8 << 20)
    assert lab_device.dispatch_problem('spark-gb10', box.thread(RID)) is None
    answers['--query-gpu=name'] = 'NVIDIA GeForce RTX 4080 SUPER'
    assert 'memory' in lab_device.dispatch_problem('spark-gb10', box.thread(RID))
    answers['--query-gpu=name'] = 'NVIDIA GB10'
    meminfo.unlink()
    assert lab_device.memory_headroom(lab_device.sample('spark-gb10', None)) is None


def test_assignment_rechecked_before_claim_and_launch(clients, tmp_path, monkeypatch):
    factory, lab, _ = clients
    agent = LabAgent(lab, 'worker', 'command', 'spark-gb10')
    adapter = CommandAdapter('unused', tmp_path / 'work')
    publish(factory, dispatch_gpu_uuid=UUID)
    monkeypatch.setattr(adapter, '_run', lambda *args: pytest.fail('Launched on the wrong GPU'))
    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading(gpu_uuid=OTHER))
    serve(agent, adapter, once=True)
    assert factory.delivery_receipt(RID)['readiness'] == 'waiting_prep'
    lab.set_delivery_readiness(RID, True)
    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading(busy=True))
    serve(agent, adapter, once=True)
    assert factory.delivery_receipt(RID)['readiness'] == 'ready'
    assert factory.thread(RID)['state'] == 'requested'
    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading())
    serve(agent, adapter, once=True)
    assert factory.thread(RID)['state'] == 'accepted'
    assert not factory.close_if_unclaimed(RID)
    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading(gpu_uuid=OTHER))
    serve(agent, adapter, once=True)
    assert 'Assigned physical GPU' in factory.latest(RID, 'failed')['body']['reason']


@pytest.mark.parametrize('available', [None, 4095])
def test_required_memory_rechecked_before_claim_and_after_staging(tmp_path, monkeypatch, available):
    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'spark-gb10')
    adapter = CommandAdapter('unused', tmp_path / 'work')
    publish(box, dispatch_gpu_uuid=UUID, dispatch_min_free_vram_bytes=4096)
    monkeypatch.setattr(adapter, '_run', lambda *args: pytest.fail('Insufficient GPU memory'))
    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading(free_vram_bytes=available))
    serve(agent, adapter, once=True)
    receipt = box.delivery_receipt(RID)
    assert receipt['readiness'] == 'waiting_prep' and receipt['reason'].startswith('Target configuration: ')
    box.set_delivery_readiness(RID, True)
    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading(free_vram_bytes=4096))
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'accepted'
    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading(free_vram_bytes=available))
    serve(agent, adapter, once=True)
    assert 'memory' in box.latest(RID, 'failed')['body']['reason']


@pytest.mark.parametrize('invalid', [True, 0, '4096'])
def test_invalid_memory_requirement_is_refused_before_probing(invalid, monkeypatch):
    monkeypatch.setattr(lab_device, 'sample', lambda *args: pytest.fail('Unexpected hardware probe'))
    body = dict(dispatch_gpu_uuid=UUID, dispatch_min_free_vram_bytes=invalid)
    assert lab_device.dispatch_problem('spark-gb10', dict(messages=[dict(type='request', body=body)]))


def test_configured_spark_lease_is_held_during_command(tmp_path, monkeypatch):
    (tmp_path / f'{UUID}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE', raising=False)
    monkeypatch.setattr(lab_device, '_query', lambda field, _: f'{UUID}, 128, 0' if 'query-gpu' in field else '')
    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'spark', 'command', 'spark-gb10')
    adapter = CommandAdapter('unused', tmp_path / 'work')
    publish(box, dispatch_gpu_uuid=UUID)
    seen = []

    def run(argv, *_):
        with pytest.raises(RuntimeError, match='already reserved'), gpu_locks([UUID]):
            pytest.fail('Another process can take the Spark lease during execution')
        seen.append('executed')
        return subprocess.CompletedProcess(argv, 1, '', 'fixture')

    monkeypatch.setattr(adapter, '_run', run)
    serve(agent, adapter, once=True)
    serve(agent, adapter, once=True)
    assert seen == ['executed']
    with gpu_locks([UUID]):
        pass


@pytest.mark.parametrize('direct', [False, True])
def test_bluezone_worker_waits_for_local_dispatch_then_hands_lease_to_native_child(tmp_path, monkeypatch, direct):
    from jiuwenswarm.factory.lab_dispatcher import BluezoneLocalLabBackend

    (tmp_path / f'{UUID}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'bluezone-sm89')
    assignment = {} if direct else dict(dispatch_gpu_uuid=UUID, dispatch_min_free_vram_bytes=2048)
    publish(box, agent.profile, **assignment)
    # Simulate the native launch without invoking CUDA. A real command failure must
    # stay terminal even if the failed command prints a lock contention message.
    child = """
import os
from pathlib import Path
from deploy.lab_agent import spark_command_adapter as spark
gpu = os.environ['FACTORY_LAB_NATIVE_GPU_DEVICE']
spark._native_bluezone_gpu = lambda: dict(device_uuid=gpu)
with spark._bluezone_execution(None, stage1=False):
    with (Path(os.environ['FACTORY_LAB_OUTPUT']) / 'launches').open('a') as log:
        print(gpu, file=log)
raise SystemExit(f'Bluezone GPU is already reserved ({gpu})')
"""
    adapter = CommandAdapter(shlex.join([sys.executable, '-c', child]), tmp_path / 'work')
    work = adapter.work_root / RID
    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading())
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'accepted'

    def run_local(job):
        # The last reading said idle, but Factory just acquired the physical lock.
        # Keep the command worker outside the local runner's shared-lock context.
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(serve, agent, adapter, once=True).result(timeout=10)
        return {}

    BluezoneLocalLabBackend(run_local).submit(SimpleNamespace(assigned_gpus=(UUID,)))
    assert box.thread(RID)['state'] == 'accepted'
    assert json.loads((work / 'command-state.json').read_text())['phase'] == 'prepared'
    assert not (work / 'out' / 'launches').exists()
    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading(busy=True, free_vram_bytes=0))
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'accepted'
    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading())
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'failed'
    serve(agent, adapter, once=True)
    assert (work / 'out' / 'launches').read_text().splitlines() == [UUID]
    with gpu_locks([UUID]):
        pass


@pytest.mark.parametrize('other,diagnostic', [(OTHER, 'does not match'), (UUID, 'already reserved')])
def test_inherited_bluezone_descriptor_cannot_bypass_a_physical_lease(tmp_path, monkeypatch, other, diagnostic):
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    (tmp_path / f'{UUID}.lock').touch()
    (tmp_path / f'{OTHER}.lock').touch()
    script = ('from jiuwenswarm.factory.gui_wave_isolation import gpu_locks\n'
              f'with gpu_locks([{UUID!r}]): pass')
    with gpu_locks([UUID]), (tmp_path / f'{other}.lock').open() as unlocked:
        proc = CommandAdapter._run([sys.executable, '-c', script], 10, os.environ, bluezone_fd=unlocked.fileno())
    assert proc.returncode != 0 and diagnostic in proc.stderr


def test_idle_probe_does_not_compete_with_preflight_for_the_same_gpu(tmp_path, monkeypatch):
    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'bluezone-sm89')
    adapter = CommandAdapter('unused', tmp_path / 'work', preflight_command='check')
    publish(box, agent.profile)
    updates = []

    def preflight(argv, *_):
        if (None,) in updates:
            pytest.fail('Idle sampling requested during GPU preflight')
        return subprocess.CompletedProcess(argv, 0, '', '')

    monkeypatch.setattr(adapter, '_run', preflight)
    with adapter.target_slot(agent.name):
        assert _serve_once(agent, adapter, print, lambda *args: updates.append(args))
    assert updates[-1] == (RID,)


def test_unsupported_device_route_does_not_break_remote_worker(clients, monkeypatch):
    factory, lab, _ = clients
    agent = LabAgent(lab, 'worker', 'command', 'spark-gb10')
    publish(factory)
    original = lab._call
    attempted = threading.Event()

    def gateway(method, path, *args, **kwargs):
        if path == '/v1/device':
            attempted.set()
            raise RemoteError('Unsupported', status=404)
        return original(method, path, *args, **kwargs)

    monkeypatch.setattr(lab_device, 'sample', lambda *args: reading())
    monkeypatch.setattr(lab, '_call', gateway)
    with lab_device.device_heartbeat(agent) as observe:
        observe(None)
        assert attempted.wait(timeout=3)
        assert agent.accept(RID)['type'] == 'accepted'
    assert 'device' not in lab.health()


def test_command_service_reports_idle_busy_and_release_over_http(clients, tmp_path, monkeypatch):
    factory, lab, _ = clients
    token = tmp_path / 'lab.token'
    token.write_text(lab.token)
    monkeypatch.setenv('FACTORY_LAB_TOKEN_FILE', str(token))
    monkeypatch.delenv('FACTORY_GPU_LOCK_DIR', raising=False)
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE', raising=False)
    monkeypatch.setattr(lab_device, '_query', lambda field, _: f'{UUID}, 128, 0' if 'query-gpu' in field else '')
    idle, busy = threading.Event(), threading.Event()
    write = Mailbox.publish_device

    def publish_device(box, device):
        write(box, device)
        (busy if device['busy'] else idle).set()

    def run(argv, limit, env):
        if '--preflight' in argv:
            return subprocess.CompletedProcess(argv, 0, '', '')
        assert busy.wait(timeout=3)
        assert factory.health()['device']['lease_owner'] == RID
        return subprocess.CompletedProcess(argv, 1, '', 'fixture')

    def between_polls(interval):
        assert interval == 3 and idle.wait(timeout=3)
        device = factory.health()['device']
        assert not device['busy'] and device['profile'] == 'spark-gb10'
        if factory.requests():
            assert factory.thread(RID)['state'] == 'failed'
            raise StopIteration
        idle.clear()
        publish(factory, dispatch_gpu_uuid=UUID)

    monkeypatch.setattr(Mailbox, 'publish_device', publish_device)
    monkeypatch.setattr(CommandAdapter, '_run', staticmethod(run))
    monkeypatch.setattr(lab_agent, 'time', SimpleNamespace(sleep=between_polls))
    with pytest.raises(StopIteration):
        lab_agent.main(['--mailbox', lab.url, '--lab', 'spark', '--profile', 'spark-gb10',
                        '--state', str(tmp_path / 'agent'), 'serve', '--adapter', 'command', '--interval', '3',
                        '--command', 'check {package} {output}', '--preflight-command', 'check --preflight {package}'])


def test_heartbeat_continues_during_blocking_step_and_retries_a_failed_probe(tmp_path, monkeypatch):
    box = Mailbox(tmp_path)
    agent = LabAgent(box, 'worker', 'command', 'spark-gb10')
    adapter = CommandAdapter('unused', tmp_path / 'work')
    publish(box)
    agent.accept(RID)
    polls = iter([box.delivery_queue()])
    observed = []
    done = threading.Event()
    replies = iter([subprocess.TimeoutExpired('smi', 2), f'{UUID}, 512, 0', f'{UUID}, 501, 0'])

    def query(*args):
        reply = next(replies, f'{UUID}, 501, 0')
        if isinstance(reply, Exception):
            raise reply
        return reply

    def record(device):
        Mailbox(tmp_path).publish_device(device)
        observed.append(device)
        if len(observed) == 2:
            done.set()

    def step(*args):
        done.wait(timeout=3)

    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE', raising=False)
    monkeypatch.setattr(box, 'delivery_queue', lambda: next(polls))
    monkeypatch.setattr(lab_device, '_query', query)
    monkeypatch.setattr(lab_device, 'HEARTBEAT_S', 0.01)
    monkeypatch.setattr(box, 'publish_device', record)
    monkeypatch.setattr(adapter, 'step', step)
    with pytest.raises(StopIteration):
        serve(agent, adapter, interval_s=0)
    assert [row['free_vram_bytes'] for row in observed[:2]] == [512 << 20, 501 << 20]
    assert all(row['busy'] and row['lease_owner'] == RID for row in observed)


def test_only_physical_contention_retries_without_operator_release(tmp_path, monkeypatch, capsys):
    # Keep the inventory idle so the actual adapter preflight exercises flock.
    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading())
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    monkeypatch.setenv('FACTORY_LAB_PROFILE', 'bluezone-sm89')
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    monkeypatch.setattr(spark, '_native_bluezone_gpu', lambda: dict(device_uuid=UUID))
    monkeypatch.setattr(spark, '_check_cuda_initialization', lambda gpu: None)
    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'bluezone-sm89')
    adapter = CommandAdapter('unused', tmp_path / 'work', preflight_command='check {package}')

    def preflight(argv, *_):
        result = spark.preflight(Path(argv[-1]))
        return subprocess.CompletedProcess(argv, result, capsys.readouterr().out, '')

    monkeypatch.setattr(adapter, '_run', preflight)
    publish(box, agent.profile)
    serve(agent, adapter, once=True)
    assert box.delivery_receipt(RID)['readiness'] == 'waiting_prep'  # Missing lock file.
    (tmp_path / f'{UUID}.lock').touch()
    serve(agent, adapter, once=True)
    assert box.delivery_receipt(RID)['readiness'] == 'waiting_prep'
    original = box.set_delivery_readiness(RID, True)
    with gpu_locks([UUID]):
        serve(agent, adapter, once=True)
        assert box.delivery_receipt(RID) == original
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'accepted'


def test_only_factory_can_close_before_claim_and_fence_survives_restart(clients, tmp_path):
    factory, lab, rsi = clients
    publish(factory)
    lab.set_delivery_readiness(RID, False, 'Operator approval')
    assert not factory.close_if_unclaimed(RID)
    lab.set_delivery_readiness(RID, False, 'Target configuration: not staged')
    for unauthorized in (lab, rsi):
        with pytest.raises(RemoteError, match='403'):
            unauthorized.close_if_unclaimed(RID)
    assert factory.close_if_unclaimed(RID)
    assert factory.close_if_unclaimed(RID)
    with pytest.raises(RemoteError, match='409'):
        lab.post(RID, 'lab', 'accepted', {})
    assert [m['type'] for m in lab.thread(RID)['messages']] == ['request', 'cancel']
    lab.post(RID, 'lab', 'cancelled', {})
    assert Mailbox(tmp_path).close_if_unclaimed(RID)


def test_fence_blocks_late_publication(tmp_path):
    assert Mailbox(tmp_path).close_if_unclaimed(RID)
    with pytest.raises(QueueClaimError):
        publish(Mailbox(tmp_path))
    assert Mailbox(tmp_path).delivery_queue() == []


def test_claim_and_close_are_mutually_exclusive(tmp_path):
    box = Mailbox(tmp_path)
    publish(box)
    barrier = threading.Barrier(2)

    def claim():
        barrier.wait(timeout=3)
        try:
            Mailbox(tmp_path).post(RID, 'lab', 'accepted', {})
            return True
        except QueueClaimError:
            return False

    with ThreadPoolExecutor(max_workers=1) as pool:
        accepted = pool.submit(claim)
        barrier.wait(timeout=3)
        closed = box.close_if_unclaimed(RID)
        assert accepted.result() is not closed
    assert Mailbox(tmp_path).close_if_unclaimed(RID) is closed
    assert box.thread(RID)['state'] == ('cancel_requested' if closed else 'accepted')


def _publish_package(box, package, profile='bluezone-sm89', **fields):
    box.open_request(RID, package)
    box.post(RID, 'factory', 'request', dict(lab_profile=profile, **fields))


def _ifbench_bundle_package(profile='bluezone-sm89', **extra):
    pkg = {
        'package_id': 'ifbench-import-example',
        'subjects': {},
        'lab_task': {'lab_profile': profile},
        'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle'}}}},
    }
    pkg.update(extra)
    return pkg


def test_bluezone_report_only_ifbench_import_proceeds_when_gpu_occupied(tmp_path, monkeypatch, capsys):
    (tmp_path / f'{UUID}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    monkeypatch.setenv('FACTORY_LAB_PROFILE', 'bluezone-sm89')
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    monkeypatch.setattr(lab_device, '_query', lambda field, _: f'{UUID}, 512, 0' if 'query-gpu' in field else '')

    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'bluezone-sm89')
    adapter = CommandAdapter('run {package} {output}', tmp_path / 'work', preflight_command='preflight {package}')
    launches = []

    def run(argv, limit, env, **launch):
        if argv[0] == 'preflight':
            code = spark.preflight(Path(argv[-1]))
            return subprocess.CompletedProcess(argv, code, capsys.readouterr().out, '')
        launches.append(launch)
        return subprocess.CompletedProcess(argv, 1, '', 'fixture')

    monkeypatch.setattr(adapter, '_run', run)
    _publish_package(box, _ifbench_bundle_package())

    with gpu_locks([UUID]):
        assert lab_device.sample('bluezone-sm89', None)['busy'] is True
        serve(agent, adapter, once=True)
        assert box.thread(RID)['state'] == 'accepted'
        serve(agent, adapter, once=True)
        assert box.thread(RID)['state'] == 'failed'
    assert launches == [{}]


def test_bluezone_report_only_ifbench_import_ignores_unavailable_gpu_probe(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    monkeypatch.setenv('FACTORY_LAB_PROFILE', 'bluezone-sm89')
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    monkeypatch.setattr(lab_device, '_query', lambda *_: (_ for _ in ()).throw(FileNotFoundError('nvidia-smi')))

    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'bluezone-sm89')
    adapter = CommandAdapter('run {package} {output}', tmp_path / 'work', preflight_command='preflight {package}')
    launches = []

    def run(argv, limit, env, **launch):
        if argv[0] == 'preflight':
            code = spark.preflight(Path(argv[-1]))
            return subprocess.CompletedProcess(argv, code, capsys.readouterr().out, '')
        launches.append(launch)
        return subprocess.CompletedProcess(argv, 1, '', 'fixture')

    monkeypatch.setattr(adapter, '_run', run)
    _publish_package(box, _ifbench_bundle_package())

    serve(agent, adapter, once=True)
    assert box.delivery_receipt(RID)['readiness'] == 'ready'
    assert box.thread(RID)['state'] == 'accepted'
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'failed'
    assert launches == [{}]


def test_bluezone_direct_native_benchmark_waits_for_gpu_lock_and_runs_once(tmp_path, monkeypatch):
    (tmp_path / f'{UUID}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    monkeypatch.setenv('FACTORY_LAB_PROFILE', 'bluezone-sm89')
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    monkeypatch.setattr(lab_device, '_query', lambda field, _: f'{UUID}, 512, 0' if 'query-gpu' in field else '')

    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'bluezone-sm89')
    adapter = CommandAdapter('run {package} {output}', tmp_path / 'work')
    launches = []

    def run(argv, limit, env, **launch):
        launches.append(launch)
        return subprocess.CompletedProcess(argv, 1, '', 'fixture')

    monkeypatch.setattr(adapter, '_run', run)
    publish(box, 'bluezone-sm89')

    with gpu_locks([UUID]):
        serve(agent, adapter, once=True)
        assert box.thread(RID)['state'] == 'requested'
        assert box.delivery_receipt(RID)['readiness'] == 'ready'
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'accepted'
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'failed'
    serve(agent, adapter, once=True)
    assert len(launches) == 1 and 'bluezone_fd' in launches[0]


def test_explicit_manager_assignment_overrides_ifbench_report_only_exemption(tmp_path, monkeypatch):
    (tmp_path / f'{UUID}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    box = Mailbox(tmp_path / 'mailbox')
    agent = LabAgent(box, 'worker', 'command', 'bluezone-sm89')
    adapter = CommandAdapter('run {package} {output}', tmp_path / 'work')
    launches = []

    def run(argv, limit, env, **launch):
        launches.append(launch)
        return subprocess.CompletedProcess(argv, 1, '', 'fixture')

    monkeypatch.setattr(adapter, '_run', run)
    _publish_package(box, _ifbench_bundle_package(), dispatch_gpu_uuid=UUID, dispatch_min_free_vram_bytes=4096)

    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading(free_vram_bytes=2048))
    serve(agent, adapter, once=True)
    assert box.delivery_receipt(RID)['readiness'] == 'waiting_prep'

    box.set_delivery_readiness(RID, True)
    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading(busy=True, free_vram_bytes=4096))
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'requested'

    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading(free_vram_bytes=4096))
    serve(agent, adapter, once=True)
    assert box.thread(RID)['state'] == 'accepted'
    serve(agent, adapter, once=True)
    assert len(launches) == 1 and 'bluezone_fd' in launches[0]


@pytest.mark.parametrize('package', [
    {'contract': {'document': {'extensions': {'factory.ifbench': {'config': 'sealed.toml'}}}}},
    {'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle', 'config': 'sealed.toml'}}}}},
    {'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle', 'profile_set': 'prof'}}}}},
    {'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle'}, 'factory.sol-execbench': {}}}}},
    {'contract': {'document': {'extensions': {
        'factory.ifbench': {'bundle': '/bundle'}, 'factory.activation-parity-prefix': {},
    }}}},
    {
        'origin': {'v2_request_id': 'req-v2'},
        'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle'}}}},
    },
    {
        'lab_task': {'extensions': {'factory.lab-package-v2': {}}},
        'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle'}}}},
    },
    {
        'lab_task': {'extensions': {'factory.kernel-profile': {}}},
        'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle'}}}},
    },
    {
        'release': {'document': {'engine': {'requires': {'native_cuda_series': '13.2'}}}},
        'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': '/bundle'}}}},
    },
    {'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': ''}}}}},
    {'contract': {'document': {'extensions': {'factory.ifbench': {'bundle': 123}}}}},
    {'contract': {'document': {'extensions': {'factory.ifbench': ['bundle']}}}},
])
def test_non_report_only_bluezone_packages_do_not_bypass_gpu_checks(monkeypatch, package):
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', UUID)
    monkeypatch.setattr(lab_device, 'sample', lambda *_: reading(busy=True))
    thread = {'messages': [{'type': 'request', 'body': {'lab_profile': 'bluezone-sm89'}}]}
    assert lab_device.is_bluezone_report_only_import(package) is False
    assert lab_device.dispatch_problem('bluezone-sm89', thread, package) is lab_device.GPU_BUSY
