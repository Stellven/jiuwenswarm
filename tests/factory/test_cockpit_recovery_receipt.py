"""CPU-only coverage of interrupted Cockpit claims and native release evidence."""

import asyncio
import hashlib
import json
import os
import select
import signal
import subprocess
import sys
from threading import Event
from time import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from jiuwenswarm.factory import cockpit_recovery, run_pause
from jiuwenswarm.factory.cockpit_recovery import CampaignRecovery, RecoveryScope, RecoveryTarget, Refused
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.gui_wave_isolation import file_lease
from jiuwenswarm.factory.store import Store

from test_gui_campaign_recovery import CAMPAIGN, operator_recovery, put, retained, snapshot


def recovery_scope(fixture):
    async def no_wave(*args, **kwargs):
        pytest.fail('receipt reconciliation must not launch a wave')

    return RecoveryScope(fixture.root, CAMPAIGN, 1, fixture.task_id, fixture.origin, 'fixture-q4-target',
                         RecoveryTarget(fixture.inspect_target, no_wave), dry_run=False)


class RecoveryOwnerInterrupted(BaseException):
    """Stop the fixture owner without running its Exception-based receipt update."""


@pytest.mark.parametrize('committed', [False, True], ids=['before-native-commit', 'after-native-commit'])
def test_interrupted_cockpit_receipt(operator_recovery, monkeypatch, committed):
    f = operator_recovery
    f.app()  # Apply the dedicated worker defaults before constructing the direct owner.
    owner = CampaignRecovery(recovery_scope(f), f.auth[1])
    preview = owner.preview()
    confirmation = preview['confirmation']
    expires, checkpoint, _ = confirmation.split(':')
    native_resume = run_pause.resume
    native_release = None

    def cut_after_claim(store, *args, **kwargs):
        nonlocal native_release
        # Read through a separate observer while the actual incumbent owns the
        # accepted claim. The same observation must work after the native commit.
        if committed:
            native_release = native_resume(store, *args, **kwargs)
        before = snapshot(f.root)
        observer = CampaignRecovery(recovery_scope(f))
        assert observer.status()['status'] == 'accepted'
        assert observer.preview()['status'] == 'accepted'
        replay = CampaignRecovery(recovery_scope(f), f.auth[1])
        assert replay.apply(confirmation)['status'] == 'accepted'
        assert snapshot(f.root) == before
        raise RecoveryOwnerInterrupted()

    monkeypatch.setattr(run_pause, 'resume', cut_after_claim)
    with pytest.raises(RecoveryOwnerInterrupted):
        owner._restore(expires, checkpoint, hashlib.sha256(confirmation.encode()).hexdigest(), {}, Event())

    stored_bytes = owner._path.read_bytes()
    assert json.loads(stored_bytes)['status'] == 'accepted'
    if committed:
        assert f.pause() != f.pause_id
    before = snapshot(f.root)
    with TestClient(f.app(read_only=True), base_url=f.origin) as observer:
        result = observer.get(f.route)
        assert result.status_code == 200
        status = result.json()
        assert status['status'] == 'reconciliation_required'
        assert status['pause_id'] == f.pause_id
        if committed:
            assert status['code'] == 'interrupted_after_release'
            assert status['release_id'] == native_release['obs_id']
            assert status['released_at'] == native_release['at']
        else:
            assert status['code'] == 'interrupted_before_release'
            assert 'release_id' not in status
        assert observer.post(f.route, json={'action': 'resume', 'confirmation': confirmation}).status_code == 403

    with TestClient(f.app(), base_url=f.origin) as restarted:
        def post(body):
            return restarted.post(f.route, auth=f.auth, headers={'origin': f.origin}, json=body)

        assert post({'action': 'resume', 'confirmation': confirmation}).json() == status
        assert post({'action': 'preview'}).json() == status
        assert post({'action': 'resume', 'confirmation': 'unrelated'}).json()['code'] == 'already_requested'

    assert snapshot(f.root) == before
    assert owner._path.read_bytes() == stored_bytes
    assert not f.calls


@pytest.mark.parametrize('evidence', ['other-receipt', 'other-pause', 'untrusted-event', 'foreign-owner', 'missing-lock'])
def test_interrupted_cockpit_receipt_requires_exact_evidence(operator_recovery, evidence):
    f = operator_recovery
    f.app()
    observer = CampaignRecovery(recovery_scope(f), f.auth[1])
    preview = observer.preview()
    confirmation = preview['confirmation']
    accepted_at = time()
    receipt_id = 'recovery-' + preview['checkpoint']
    with Store(f.home) as store:
        if evidence == 'other-receipt':
            run_pause.resume(store, f.task_id, 'Cockpit recovery recovery-' + 'b' * 64)
        elif evidence == 'other-pause':
            run_pause.resume(store, f.task_id, 'Operator released the original pause')
            run_pause.pause(store, f.task_id, 'Replacement pause')
            run_pause.resume(store, f.task_id, 'Cockpit recovery ' + receipt_id)
        elif evidence == 'untrusted-event':
            store.append_observation(f.task_id, dict(
                kind=run_pause.KIND,
                values=dict(action='resume', by='operator', pause=f.pause_id,
                            reason='Cockpit recovery ' + receipt_id, at=time()),
            ))
    # Existing on-disk receipts predate the receipt-specific owner lease.
    put(observer._path, dict(observer.identity, schema='factory.cockpit-recovery/1', status='accepted',
                             receipt_id=receipt_id, wave_id=preview['wave_id'],
                             pause_id=f.pause_id, checkpoint=preview['checkpoint'], accepted_at=accepted_at,
                             confirmation_sha256=hashlib.sha256(confirmation.encode()).hexdigest()))
    lock = f.root / '.gui-wave.lock'
    if evidence == 'missing-lock':
        lock.unlink()
    before = snapshot(f.root)

    def assert_ambiguous():
        status = observer.status()
        assert status['status'] == 'reconciliation_required'
        assert status['code'] == 'recovery_evidence_ambiguous'
        assert 'release_id' not in status
        assert observer.apply(confirmation) == status
        with pytest.raises(Refused, match='already requested'):
            observer.apply('unrelated')

    if evidence == 'foreign-owner':
        with file_lease(lock, 'fixture owner'):
            assert_ambiguous()
    else:
        assert_ambiguous()
    assert snapshot(f.root) == before
    assert not f.calls


@pytest.mark.parametrize(('index_retained', 'published_id'), [
    pytest.param(True, None, id='retained-wal-index'),
    pytest.param(False, None, id='missing-wal-index'),
    pytest.param(True, 'b' * 32, id='mismatched-published-release'),
])
def test_interrupted_cockpit_receipt_with_uncheckpointed_release(operator_recovery, index_retained, published_id):
    f = operator_recovery
    f.app()
    observer = CampaignRecovery(recovery_scope(f), f.auth[1])
    preview = observer.preview()
    confirmation = preview['confirmation']
    receipt_id = 'recovery-' + preview['checkpoint']
    put(observer._path, dict(observer.identity, schema='factory.cockpit-recovery/1', status='accepted',
                             receipt_id=receipt_id, wave_id=preview['wave_id'], pause_id=f.pause_id,
                             checkpoint=preview['checkpoint'], accepted_at=time(),
                             confirmation_sha256=hashlib.sha256(confirmation.encode()).hexdigest()))
    # Leave the committed native event in the WAL by exiting the synthetic
    # writer before SQLite closes. No worker or runtime is launched.
    writer = subprocess.run([sys.executable, '-B', '-c', """
import json
import os
from pathlib import Path
import sys
from jiuwenswarm.factory import run_pause
from jiuwenswarm.factory.store import Store

home, task_id, receipt_id = sys.argv[1:]
store = Store(Path(home))
record = run_pause.resume(store, task_id, f'Cockpit recovery {receipt_id}')
print(json.dumps(record), flush=True)
os._exit(0)
""", str(f.home), f.task_id, receipt_id], check=True, capture_output=True, text=True, timeout=15)
    native_release = json.loads(writer.stdout)
    assert (f.home / 'factory.sqlite-wal').stat().st_size > 0
    if not index_retained:
        (f.home / 'factory.sqlite-shm').unlink()
    if published_id:
        receipt = observer._receipt()
        put(observer._path, dict(receipt, status='pause_released', release_id=published_id, released_at=time()))

    before = snapshot(f.root)
    with TestClient(f.app(read_only=True), base_url=f.origin) as client:
        status = client.get(f.route).json()
    assert status['status'] == 'reconciliation_required'
    if published_id:
        assert status['code'] == 'recovery_evidence_ambiguous'
        assert status['release_id'] == published_id != native_release['obs_id']
    elif index_retained:
        assert status['code'] == 'interrupted_after_release'
        assert status['release_id'] == native_release['obs_id']
    else:
        assert status['code'] == 'recovery_evidence_ambiguous'
        assert 'release_id' not in status
    assert observer.apply(confirmation) == status
    assert snapshot(f.root) == before
    assert not f.calls


def test_killed_controller_projects_durable_release_read_only(operator_recovery, monkeypatch):
    f = operator_recovery
    f.app()
    owner = CampaignRecovery(recovery_scope(f), f.auth[1])
    confirmation = owner.preview()['confirmation']
    expires, checkpoint, _ = confirmation.split(':')

    import cockpit_tailnet_server

    async def inline(operation, *args):
        return operation(*args)

    monkeypatch.setattr(cockpit_tailnet_server, 'asyncio', SimpleNamespace(to_thread=inline))

    async def read_all():
        async with AsyncClient(transport=ASGITransport(f.app(read_only=True)), base_url=f.origin) as observer:
            public = (await observer.get(f.route)).json()
        async with AsyncClient(transport=ASGITransport(f.app()), base_url=f.origin) as operator:
            options = dict(auth=f.auth, headers={'origin': f.origin})
            assert (await operator.get(f.route, auth=f.auth)).json() == public
            assert (await operator.post(f.route, json={'action': 'preview'}, **options)).json() == public
            assert (await operator.post(f.route, json={'action': 'resume', 'confirmation': confirmation},
                                        **options)).json() == public
            other = await operator.post(f.route, json={'action': 'resume', 'confirmation': 'unrelated'}, **options)
            assert (other.status_code, other.json()['code']) == (409, 'already_requested')
        return public

    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_fd)

        def stop_at_native_entry(*args):
            os.write(write_fd, b'1')
            signal.pause()

        monkeypatch.setattr(Controller, '_run', f.native_run)
        monkeypatch.setattr(Controller, '_reconcile', stop_at_native_entry)
        try:
            # Keep the committed release in the WAL across the process cut.
            with Store(f.home):
                owner._restore(expires, checkpoint, hashlib.sha256(confirmation.encode()).hexdigest(), {}, Event())
        finally:
            os._exit(1)

    os.close(write_fd)
    try:
        assert select.select([read_fd], [], [], 20)[0] and os.read(read_fd, 1) == b'1'
        stored_bytes = owner._path.read_bytes()
        before = snapshot(f.root)
        live = asyncio.run(read_all())
        assert live['status'] == 'pause_released'
        assert snapshot(f.root) == before
    finally:
        os.kill(child, signal.SIGKILL)
        _, status = os.waitpid(child, 0)
        os.close(read_fd)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    assert (f.home / 'factory.sqlite-wal').stat().st_size > 0

    before = snapshot(f.root)
    interrupted = asyncio.run(read_all())
    assert interrupted.pop('detail').endswith('Operator reconciliation is required.')
    assert interrupted == dict(live, status='reconciliation_required', code='interrupted_after_release')
    with file_lease(f.home / 'controller.lock', 'unrelated owner'):
        ambiguous = asyncio.run(read_all())
    assert (ambiguous['status'], ambiguous['code'], ambiguous['release_id']) == (
        'reconciliation_required', 'recovery_evidence_ambiguous', live['release_id'])
    assert snapshot(f.root) == before
    assert owner._path.read_bytes() == stored_bytes
    assert json.loads(f.ledger.read_bytes())['completed_iterations'] == 0


def test_receipt_read_returns_concurrent_terminal_publication(operator_recovery, monkeypatch):
    f = operator_recovery
    f.app()
    owner = CampaignRecovery(recovery_scope(f), f.auth[1])
    confirmation = owner.preview()['confirmation']
    expires, checkpoint, _ = confirmation.split(':')

    async def interrupt(*args):
        raise RecoveryOwnerInterrupted()

    monkeypatch.setattr(Controller, '_run', interrupt)
    with pytest.raises(RecoveryOwnerInterrupted):
        owner._restore(expires, checkpoint, hashlib.sha256(confirmation.encode()).hexdigest(), {}, Event())
    receipt = owner._receipt()
    assert receipt['status'] == 'pause_released'
    terminal = dict(receipt, status='continuation_blocked', continuation='factory_batch_unsettled', finished_at=time())
    original_read = owner._receipt

    def read_with_concurrent_publish():
        found = original_read()
        if found == receipt:
            cockpit_recovery.atomic_json(owner._path, terminal)
        return found

    monkeypatch.setattr(owner, '_receipt', read_with_concurrent_publish)
    assert owner.status() == owner._public(terminal)
