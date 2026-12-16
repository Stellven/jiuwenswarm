import base64
import hashlib
import json

import pytest

from jiuwenswarm.factory import api, rsi_cc_requests, scheduler, scheduler_actions
from jiuwenswarm.factory.final_binding import release_digest
from jiuwenswarm.factory.store import NotFound, ScopeDenied

from test_node_finalize import CC, planned


def proposal(store, mode, tmp_path):
    finding = store.append_observation('pf', dict(kind='lab_finding', values={'reason': 'fixture mismatch'}))
    change = dict(mode=mode, cc=CC, why='The finding affects the requested operation.', finding_id=finding['obs_id'])
    if mode == 'new':
        change.update(cc='test.missing', capability='count')
    else:
        change['parent_release'] = release_digest(tmp_path / 'contract-capsules' / 'thing')
    if mode == 'direct':
        patch = b'diff --git a/cc.yaml b/cc.yaml\n'
        change.update(check_profile='existing-check', patch_sha256=hashlib.sha256(patch).hexdigest(),
                      patch_base64=base64.b64encode(patch).decode())
    return change


@pytest.mark.parametrize('mode', ['new', 'indirect', 'direct'])
def test_rsi_request_requires_scheduler_and_replays_once(planned, tmp_path, monkeypatch, mode):
    change = proposal(planned, mode, tmp_path)
    # The indirect and new routes use the existing, operator-enrolled generation intake.
    config = dict(component_map=['scope'], request_intakes={change['cc']: dict(path='/intake.json', sha256='a' * 64)})
    planned._db.execute('UPDATE tasks SET constraints=? WHERE task_id=?', (json.dumps({'cc_factory': config}), 'pf'))
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    receipt = rsi_cc_requests.submit(planned, 'pf', 'integrate', change)
    assert rsi_cc_requests.submit(planned, 'pf', 'integrate', change) == receipt
    assert not scheduler_actions.open_cc_requests(planned, 'pf')
    hint, = scheduler.finalize_brief(planned, 'pf', 'integrate')['rsi_cc_proposals']['proposals']
    packet = {'inputs': dict(hint['request'], node_id='integrate')}
    assert packet['inputs']['evidence_ids'] == [receipt['proposal_id']]
    with pytest.raises(ScopeDenied, match='scheduler'):
        api.dispatch(planned.scoped('pf'), 'pf', 'scheduler.cc_request', packet)
    monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=60)
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
    result = api.dispatch(planned.scoped('pf'), 'pf', 'scheduler.cc_request', packet)['result']
    assert result['admitted'] and result['sent']['queued']
    assert not rsi_cc_requests.pending(planned, 'pf', 'integrate')
    # The new capsule can become available and an old release can disappear before an acknowledgement is retried.
    changed_catalog = {change['cc']: {'version': '2.0.0'}} if mode == 'new' else {}
    monkeypatch.setattr(scheduler, 'catalog', lambda *, store=None, task_id=None: changed_catalog)
    replay = api.dispatch(planned.scoped('pf'), 'pf', 'scheduler.cc_request', packet)['result']
    assert replay['request_id'] == result['request_id'] and replay['reused']
    mutated = {'inputs': dict(packet['inputs'], why='A different rationale')}
    conflict = api.dispatch(planned.scoped('pf'), 'pf', 'scheduler.cc_request', mutated)['result']
    assert not conflict['admitted'] and 'conflict' in ' '.join(conflict['problems'])
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['turn_id'] + '.forged')
    invalid = api.dispatch(planned.scoped('pf'), 'pf', 'scheduler.cc_request', packet)['result']
    assert not invalid['admitted']
    req, = scheduler_actions.open_cc_requests(planned, 'pf')
    assert req['rsi_proposal_id'] == receipt['proposal_id']
    patch = rsi_cc_requests.patch_proposal(planned, 'pf', req)
    if mode == 'direct':
        assert patch['patch_sha256'] == change['patch_sha256']
        assert planned.artifact_bytes('pf', patch['patch_artifact_id']) == base64.b64decode(change['patch_base64'])
    else:
        assert patch is None


def test_stale_parent_and_forged_proposal_are_refused(planned, tmp_path):
    change = proposal(planned, 'direct', tmp_path)
    change['parent_release'] = 'a' * 64
    ref = rsi_cc_requests.submit(planned, 'pf', 'integrate', change)['proposal_id']
    request = dict(kind='fix', target={'cc': CC}, evidence_ids=[ref], why=change['why'])
    result = scheduler_actions.request_cc(planned, 'pf', 'integrate', request)
    assert not result['admitted'] and 'parent' in ' '.join(result['problems'])
    forged = planned.scoped('pf').append_observation('pf', {'kind': rsi_cc_requests.KIND, 'values': change})
    result = scheduler_actions.request_cc(planned, 'pf', 'integrate', dict(request, evidence_ids=[forged['obs_id']]))
    assert not result['admitted'] and 'trusted' in ' '.join(result['problems'])
    assert not scheduler_actions.open_cc_requests(planned, 'pf')
    with pytest.raises(ValueError, match='digest'):
        rsi_cc_requests.submit(planned, 'pf', 'integrate', dict(change, patch_sha256='b' * 64))
    with pytest.raises(NotFound):
        rsi_cc_requests.submit(planned, 'pf', 'integrate', dict(change, finding_id='unknown'))


def test_restart_delivers_pending_rsi_request_to_operator(planned, tmp_path, monkeypatch):
    from jiuwenswarm.factory.store import Store

    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    change = proposal(planned, 'new', tmp_path)
    rsi_cc_requests.submit(planned, 'pf', 'integrate', change)
    hint, = rsi_cc_requests.pending(planned, 'pf', 'integrate')
    admitted = scheduler_actions.request_cc(planned, 'pf', 'integrate', hint['request'])
    assert admitted['sent']['forward_pending']
    with Store(planned.home) as restarted:
        scheduler_actions.poll_cc_requests(restarted, 'pf')
        scheduler_actions.poll_cc_requests(restarted, 'pf')
    assert (planned.home / 'CC_REQUESTS.md').read_text().count(admitted['request_id']) == 1


def test_rejected_patch_does_not_publish_artifact_evidence(planned, tmp_path):
    change = proposal(planned, 'direct', tmp_path)
    change.update(parent_release='a' * 64, rsi_resolution_ref={'id': 'qa', 'sha256': 'b' * 64})
    with pytest.raises(ValueError, match='Stale CC lookup'):
        rsi_cc_requests.submit(planned, 'pf', 'integrate', change)
    with pytest.raises(NotFound):
        planned.read_artifact('pf', 'rsi-cc-diff:' + change['patch_sha256'])
    source = planned.put_artifact('pf', 'raw-finding', b'bytes', 'text/plain', None)
    with pytest.raises(ValueError, match='structured values'):
        rsi_cc_requests.submit(planned, 'pf', 'integrate', dict(change, finding_id=source['artifact_id']))
