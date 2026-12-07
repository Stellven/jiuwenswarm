"""Synthetic evidence at the real Manager, report publisher and receiver boundary."""
import json

import pytest

from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import MailboxError
from jiuwenswarm.factory.store import ScopeDenied
from test_lab_manager import build, good_report, lab_task, setup  # noqa: F401


@pytest.fixture
def running(setup, tmp_path):
    manager, agent, subjects = setup
    composed = manager.compose('lt', lab_task(subjects))
    request = manager.send('lt', composed['package_id'], 'report-return')['request_id']
    agent.accept(request)
    sample = tmp_path / 'samples.json'
    sample.write_bytes(b'[50,49,23,24]')
    return manager, agent, request, sample


@pytest.mark.parametrize('key,value', [
    ('request_id', 'labreq-' + '1' * 24), ('package_id', 'labpkg-' + '2' * 24),
    ('lab_task_id', 'other-task'), ('contract', {'id': 'other', 'sha256': '3' * 64}),
])
def test_sender_refuses_cross_request_or_contract_evidence(running, key, value):
    _, agent, request, sample = running
    with pytest.raises(MailboxError, match=key):
        agent.report(request, dict(good_report(), **{key: value}), {'samples': sample})
    assert agent.mailbox.thread(request)['state'] == 'accepted'


def test_reverse_order_reports_follow_their_request_across_tasks(setup, tmp_path):
    manager, agent, first_subjects = setup
    manager.store.create_task(dict(task_id='other', objective='Try another candidate', contract_id='star-deepseek-v2'))
    other_subjects = {}
    for name, subject in first_subjects.items():
        attempt = build(manager.store, 'other', subject['identity']['executable_sha256'])
        other_subjects[name] = dict(subject, build_attempt_id=attempt)
    first = manager.compose('lt', lab_task(first_subjects))['package_id']
    other = manager.compose('other', lab_task(other_subjects))['package_id']
    submitted = [('lt', manager.send('lt', first, 'A1')['request_id'], 'pass'),
                 ('lt', manager.send('lt', first, 'A2')['request_id'], 'fail'),
                 ('other', manager.send('other', other, 'B1')['request_id'], 'pass')]
    assert len({request for _, request, _ in submitted}) == 3
    for _, request, _ in submitted:
        agent.accept(request)
    sample = tmp_path / 'samples.json'
    sample.write_text('[]')
    for owner, request, verdict in reversed(submitted):
        report = good_report()
        report['checks'][0]['verdict'] = verdict
        agent.report(request, report, {'samples': sample})
        recorded = manager.report(owner, request)
        assert recorded['valid'] and recorded['report']['verdict'] == verdict
        assert recorded == manager.report(owner, request)
        with pytest.raises(ScopeDenied, match='belongs to another task'):
            manager.report('other' if owner == 'lt' else 'lt', request)
    assert manager.send('lt', first, 'A2')['request_id'] == submitted[1][1]


@pytest.mark.parametrize('key,value', [('sha256', '0' * 64), ('size', 99)])
def test_sender_checks_declared_attachment_against_actual_bytes(running, key, value):
    _, agent, request, sample = running
    ref = agent.mailbox.attach(request, sample, 'samples')
    bad = dict(good_report(), files=[dict(ref, **{key: value})])
    assert any(key in msg for msg in agent.check_report(request, bad, {'samples': sample}))
    with pytest.raises(MailboxError, match=key):
        agent.report(request, bad, {'samples': sample})


@pytest.mark.parametrize('change', ['size', 'extra', 'duplicate', 'malformed'])
def test_manager_records_invalid_report_and_preserves_raw_envelope(running, change):
    manager, agent, request, sample = running
    ref = agent.mailbox.attach(request, sample, 'samples')
    attached = [ref]
    body = agent.complete_report(request, good_report(), attached)
    if change == 'size':
        body['files'][0]['size'] += 1
    elif change == 'extra':
        attached.append(dict(ref, name='unlisted'))
    elif change == 'duplicate':
        attached.append(dict(ref))
    else:
        body['files'].append(None)
    msg = agent.mailbox.post(request, 'lab', 'report', body, attached)
    receipt = manager.report('lt', request)
    assert not receipt['valid'] and receipt['report']['verdict'] == 'invalid'
    assert any('files' in problem for problem in receipt['problems'])
    archived = manager.store.artifact_bytes('lt', request + ':report.json')
    assert json.loads(archived) == msg
    assert agent.mailbox.file_path(request, ref).read_bytes() == sample.read_bytes()


def test_ack_lost_after_commit_reconciles_across_sender_restart(running, monkeypatch):
    manager, agent, request, sample = running
    original = agent.mailbox.post
    def drop_ack(*args, **kwargs):
        original(*args, **kwargs)
        raise TimeoutError('synthetic return acknowledgment loss')
    monkeypatch.setattr(agent.mailbox, 'post', drop_ack)
    first = agent.report(request, good_report(), {'samples': sample})
    monkeypatch.setattr(agent.mailbox, 'post', original)
    restarted = LabAgent(agent.mailbox, agent.name, agent.kind, agent.profile)
    second = restarted.report(request, good_report(), {'samples': sample})
    assert first == second
    with pytest.raises(MailboxError, match='different|conflict'):
        restarted.report(request, dict(good_report(), summary='conflicting evidence'), {'samples': sample})
    assert len([m for m in agent.mailbox.thread(request)['messages'] if m['type'] == 'report']) == 1
    assert manager.report('lt', request)['valid']


def test_interrupted_post_replays_saved_envelope_after_local_files_disappear(running, monkeypatch, tmp_path):
    manager, initial, request, sample = running
    state = tmp_path / 'state'
    sender = LabAgent(initial.mailbox, initial.name, initial.kind, state=state)
    original = sender.mailbox.post

    def drop_before_commit(*args, **kwargs):
        raise TimeoutError('synthetic connection loss before post')

    monkeypatch.setattr(sender.mailbox, 'post', drop_before_commit)
    with pytest.raises(TimeoutError):
        sender.report(request, good_report(), {'samples': sample})
    assert initial.mailbox.thread(request)['state'] == 'accepted'
    (pending,) = (state / 'reports' / request).glob('*.json')
    sample.unlink()
    monkeypatch.setattr(sender.mailbox, 'post', original)
    restarted = LabAgent(initial.mailbox, initial.name, initial.kind, state=state)
    message = restarted.retry_report(request, pending.stem)
    receipt = manager.report('lt', request)
    assert receipt['valid'] and receipt['report_message_id'] == message['id']
    assert manager.store.artifact_bytes('lt', receipt['report']['files'][0]['artifact_id']) == b'[50,49,23,24]'
    assert json.loads(manager.store.artifact_bytes('lt', receipt['report_artifact_id'])) == message
    saved = json.loads(pending.read_bytes())
    saved['body']['summary'] = 'different'
    pending.write_text(json.dumps(saved))
    with pytest.raises(MailboxError, match='digest'):
        restarted.retry_report(request, pending.stem)


def test_transient_receiver_download_does_not_insert_permanent_rejection(running, monkeypatch):
    from jiuwenswarm.factory.lab_http import RemoteError
    manager, agent, request, sample = running
    agent.report(request, good_report(), {'samples': sample})
    original = manager.mailbox.file_path

    def unavailable(*args):
        raise RemoteError('synthetic transient connection loss')

    monkeypatch.setattr(manager.mailbox, 'file_path', unavailable)
    with pytest.raises(RemoteError):
        manager.report('lt', request)
    monkeypatch.setattr(manager.mailbox, 'file_path', original)
    receipt = manager.report('lt', request)
    assert receipt['valid'] and manager.store.read('lt', receipt['evidence_id'])['values']['valid']


def test_symlinked_report_file_is_rejected_before_upload(running, tmp_path):
    _, agent, request, sample = running
    link = tmp_path / 'outside.json'
    link.symlink_to(sample)
    with pytest.raises(MailboxError, match='files/samples'):
        agent.report(request, good_report(), {'samples': link})
    assert agent.mailbox.thread(request)['state'] == 'accepted'


def test_no_report_distinguishes_unpublished_and_terminal_failure(running, monkeypatch):
    manager, agent, request, _ = running
    original = manager.mailbox.thread
    thread = original(request)
    monkeypatch.setattr(manager.mailbox, 'thread', lambda _: dict(thread, messages=[], state='requested'))
    staged = manager.report('lt', request)
    assert staged['state'] == 'staged' and not staged['published'] and staged['report'] is None
    monkeypatch.setattr(manager.mailbox, 'thread', original)
    failed = agent.fail(request, 'engine startup failed', ['checkpoint unavailable'])
    status = manager.report('lt', request)
    assert status['published'] and status['report'] is None and status['state'] == 'failed'
    assert status['message_id'] == failed['id'] and status['problems'] == ['checkpoint unavailable']
    assert status['note'] == 'engine startup failed'


def test_requested_media_type_is_enforced_at_both_ends(setup, tmp_path):
    manager, agent, subjects = setup
    task = lab_task(subjects)
    task['deliverables']['files'][0]['media_type'] = 'application/json'
    request = manager.send('lt', manager.compose('lt', task)['package_id'], 'media-type')['request_id']
    agent.accept(request)
    raw = tmp_path / 'raw'
    raw.write_text('[1,2]')
    assert any('files/samples/media_type' in p for p in agent.check_report(request, good_report(), {'samples': raw}))
    ref = manager.mailbox.attach(request, raw, 'samples', 'text/plain')
    forged = agent.complete_report(request, good_report(), [dict(ref, media_type='application/json')])
    manager.mailbox.post(request, 'lab', 'report', forged, [ref])
    receipt = manager.report('lt', request)
    assert not receipt['valid'] and any('files/samples/media_type' in p for p in receipt['problems'])


def test_store_response_loss_preserves_the_single_durable_receipt(running, monkeypatch):
    from jiuwenswarm.factory.lab_manager import LabManager
    from jiuwenswarm.factory.store import PersistenceFailed
    manager, agent, request, sample = running
    agent.report(request, good_report(), {'samples': sample})
    original = manager._observation

    def fail_after_commit(*args):
        original(*args)
        raise PersistenceFailed('synthetic store acknowledgment loss')

    monkeypatch.setattr(manager, '_observation', fail_after_commit)
    with pytest.raises(PersistenceFailed):
        manager.report('lt', request)
    receipt = LabManager(manager.store, manager.mailbox).report('lt', request)
    assert receipt['valid'] and manager.store.read('lt', receipt['evidence_id'])['values'] == receipt['report']
    rows = manager.store.query('lt', kinds=['lab_report'])['items']
    assert [row['id'] for row in rows] == [receipt['evidence_id']]


def test_recollection_cannot_return_an_evidence_id_with_a_different_verdict(running):
    manager, agent, request, sample = running
    message = agent.report(request, good_report(), {'samples': sample})
    first = manager.report('lt', request)
    accepted = manager.store.read('lt', first['evidence_id'])
    path = manager.mailbox.file_path(request, message['files'][0])
    path.unlink()
    with pytest.raises(MailboxError, match='differs.*missing'):
        manager.report('lt', request)
    assert manager.store.read('lt', first['evidence_id']) == accepted


def test_dispatched_product_matches_sealed_capsule_and_rejects_tampering(running, monkeypatch):
    from jiuwenswarm.factory.api import dispatch
    from jiuwenswarm.factory.ccs.lab_manager.check import check
    manager, agent, request, sample = running
    agent.report(request, good_report(), {'samples': sample})
    monkeypatch.setenv('FACTORY_HOME', str(manager.store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'lt')
    source = {'request_id': request}
    result = dispatch(manager.store.scoped('lt'), 'lt', 'lab_manager.report', {'inputs': source})
    packet = dict(operation='report', source=source, product={'result': result})
    assert check(packet)['done']
    assert result['valid'] and result['report']['verdict'] == 'pass'
    packet['product']['result'] = dict(result, report=dict(result['report'], verdict='fail'))
    refused = check(packet)
    assert not refused['done'] and refused['checks'][0]['status'] == 'fail'
