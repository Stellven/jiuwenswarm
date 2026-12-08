"""Receiver-side FIFO, recovery and atomic preparation/claim decisions."""
from concurrent.futures import ThreadPoolExecutor
import json
import shutil
import threading

import pytest

from jiuwenswarm.factory import lab_mailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError, QueueClaimError


FIRST, SECOND, THIRD = ['labreq-' + digit * 24 for digit in ('f', 'a', 'b')]


def stage(box, request):
    box.open_request(request, {'origin': {'task_id': 't-' + request}, 'package_id': 'p-' + request})


def publish(box, request):
    return box.post(request, 'factory', 'request')


def test_receiver_order_survives_clock_rollback_staging_and_restart(tmp_path, monkeypatch):
    box = Mailbox(tmp_path)
    for request in (SECOND, THIRD, FIRST):
        stage(box, request)
    times = iter(('2026-12-01T11:20:00+00:00', '2026-12-01T11:19:59+00:00'))
    monkeypatch.setattr(lab_mailbox, 'now', lambda: next(times))
    publish(box, FIRST)
    publish(box, SECOND)
    with pytest.raises(MailboxError, match='already posted'):
        publish(box, FIRST)
    assert box.requests() == sorted((FIRST, SECOND, THIRD))
    with pytest.raises(MailboxError, match='published'):
        box.set_delivery_readiness(THIRD, False, 'still staged')
    held = box.set_delivery_readiness(FIRST, False, 'operator preparing')
    assert held['state'] == 'requested'
    rows = Mailbox(tmp_path).delivery_queue()
    assert [(r['request_id'], r['receipt_sequence'], r['readiness']) for r in rows] == [
        (FIRST, 1, 'waiting_prep'), (SECOND, 2, 'ready')]
    assert rows[0]['origin'] == {'task_id': 't-' + FIRST}
    assert rows[0]['package_id'] == 'p-' + FIRST
    assert rows[0]['reason'] == 'operator preparing'
    with pytest.raises(QueueClaimError):
        Mailbox(tmp_path).post(FIRST, 'lab', 'accepted')
    assert box.set_delivery_readiness(FIRST, True)['receipt_sequence'] == 1


def test_legacy_directory_import_ignores_broken_threads_and_staged_packages(tmp_path, monkeypatch):
    source, new = Mailbox(tmp_path / 'old'), Mailbox(tmp_path / 'new')
    for request in (FIRST, SECOND, THIRD):
        stage(source, request)
    times = iter(('2026-12-01T11:19:59+00:00', '2026-12-01T11:20:00+00:00'))
    monkeypatch.setattr(lab_mailbox, 'now', lambda: next(times))
    publish(source, FIRST)
    publish(source, SECOND)
    shutil.copytree(source.root / 'requests', new.root / 'requests', dirs_exist_ok=True)
    # A malformed message in the staged thread cannot prevent other requests dispatching.
    bad = new.root / 'requests' / THIRD / 'messages'
    bad.mkdir()
    message = json.loads((new.root / 'requests' / FIRST / 'messages/factory-000001.json').read_text())
    message.update(request_id=THIRD)
    del message['at']
    (bad / 'factory-000001.json').write_text(json.dumps(message))
    # Damaged sealed metadata is isolated to its own request too.
    (new.root / 'requests' / SECOND / 'package.json').write_text('{')
    rows = new.delivery_queue()
    assert [row['request_id'] for row in rows] == [FIRST, SECOND]
    assert rows[1]['package_id'] is None and rows[1]['origin'] == {}
    assert len(new.thread(THIRD)['invalid']) == 1
    monkeypatch.setattr(lab_mailbox, 'now', lambda: '2026-12-01T11:20:01+00:00')
    publish(new, THIRD)
    assert [row['request_id'] for row in new.delivery_queue()] == [FIRST, SECOND, THIRD]


def test_failed_publication_does_not_leave_an_intent_for_future_sends(tmp_path, monkeypatch):
    box = Mailbox(tmp_path)
    stage(box, FIRST)
    stage(box, SECOND)
    assert box.delivery_queue() == []
    with pytest.raises(MailboxError, match='not uploaded'):
        box.post(FIRST, 'factory', 'request', {}, [dict(name='weights', size=1, sha256='0' * 64)])
    with pytest.raises(MailboxError, match='body'):
        box.post(FIRST, 'factory', 'request', [])
    with pytest.raises(ValueError):
        box.post(FIRST, 'factory', 'request', {'invalid': float('nan')})
    original = box.latest

    def checked(request, kind):
        assert request != FIRST, 'invalid send left a pending publication intent'
        return original(request, kind)

    with monkeypatch.context() as m:
        m.setattr(box, 'latest', checked)
        publish(box, SECOND)
    assert [r['request_id'] for r in box.delivery_queue()] == [SECOND]


def test_interrupted_receipt_precedes_next_native_publication_without_full_scan(tmp_path, monkeypatch):
    box = Mailbox(tmp_path)
    for request in (FIRST, SECOND, THIRD):
        stage(box, request)
    publish(box, FIRST)
    def interrupt(*args):
        raise OSError('crash after message install')

    monkeypatch.setattr(box, '_record_delivery', interrupt)
    with pytest.raises(OSError, match='crash'):
        publish(box, SECOND)
    assert box.thread(SECOND)['messages'][0]['type'] == 'request'
    resumed = Mailbox(tmp_path)
    with monkeypatch.context() as m:
        recover = resumed._recover_deliveries

        def no_scan(db, *, scan=False):
            assert not scan, 'full history scanned on publication'
            recover(db)

        m.setattr(resumed, '_recover_deliveries', no_scan)
        publish(resumed, THIRD)
    assert [row['request_id'] for row in resumed.delivery_queue()] == [FIRST, SECOND, THIRD]
    assert [row['receipt_sequence'] for row in resumed.delivery_queue()] == [1, 2, 3]


def test_concurrent_publications_and_claims_are_unique(tmp_path):
    box = Mailbox(tmp_path)
    stage(box, FIRST)
    stage(box, SECOND)
    barrier = threading.Barrier(4)

    def post(request):
        barrier.wait(timeout=10)
        try:
            return publish(Mailbox(tmp_path), request)['id']
        except MailboxError as exc:
            assert 'already posted' in str(exc)
            return 'duplicate'

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(post, [FIRST, FIRST, SECOND, SECOND]))
    assert sorted(results) == ['duplicate', 'duplicate', 'factory-000001', 'factory-000001']
    assert [r['receipt_sequence'] for r in box.delivery_queue()] == [1, 2]
    barrier = threading.Barrier(2)

    def claim_or_hold(claim):
        box = Mailbox(tmp_path)
        barrier.wait(timeout=10)
        try:
            if claim:
                box.post(FIRST, 'lab', 'accepted')
            else:
                box.set_delivery_readiness(FIRST, False, 'waiting for model')
        except MailboxError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim_or_hold, [True, False])) == [False, True]
    row = next(r for r in box.delivery_queue() if r['request_id'] == FIRST)
    assert (row['state'], row['readiness']) in [('requested', 'waiting_prep'), ('accepted', 'ready')]
    with pytest.raises(QueueClaimError):
        box.post(FIRST, 'lab', 'accepted')
