"""CPU-only coverage of interrupted Cockpit claims and native release evidence."""

import hashlib
import json
import subprocess
import sys
from threading import Event
from time import time

import pytest
from fastapi.testclient import TestClient

from jiuwenswarm.factory import run_pause
from jiuwenswarm.factory.cockpit_recovery import CampaignRecovery, RecoveryScope, RecoveryTarget, Refused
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


@pytest.mark.parametrize('index_retained', [True, False], ids=['retained-wal-index', 'missing-wal-index'])
def test_interrupted_cockpit_receipt_with_uncheckpointed_release(operator_recovery, index_retained):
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

    before = snapshot(f.root)
    with TestClient(f.app(read_only=True), base_url=f.origin) as client:
        status = client.get(f.route).json()
    assert status['status'] == 'reconciliation_required'
    if index_retained:
        assert status['code'] == 'interrupted_after_release'
        assert status['release_id'] == native_release['obs_id']
    else:
        assert status['code'] == 'recovery_evidence_ambiguous'
        assert 'release_id' not in status
    assert observer.apply(confirmation) == status
    assert snapshot(f.root) == before
    assert not f.calls
