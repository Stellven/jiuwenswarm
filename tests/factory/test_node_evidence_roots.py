"""Reconstruct the #327 engine map topology with synthetic receipts and both shipped specialists."""
import hashlib
import json

import pytest

from jiuwenswarm.factory import node_check, node_contract, node_finalize, scheduler, taskgraph
from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter
from jiuwenswarm.factory.store import encoded

from test_node_check_binding import new_task, node_of, update
from test_node_kit_fixtures import RoleReviewer, judge_candidate
from test_scheduler_runtime_v2 import proposal

TASK = 'inspection'
NODE = 'inspect_engine'
SPECIALISTS = ('factory.engine_inspector', 'factory.source_workbench')


def inspection():
    spec = proposal(NODE)
    spec['outputs'][0]['name'] = 'engine_map'
    spec['ccs'] = [dict(cc=cc, outputs=['engine_map'], checker=dict(tools=[])) for cc in SPECIALISTS]
    return spec


def bind(store, *, revised=False):
    final = node_finalize.draft_final(inspection())
    if revised:
        final['outputs'][0]['criteria'].append('Identify the source revision')
    result = scheduler.finalize(store, TASK, NODE, final, 'Bind source inspection')
    assert result['admitted'], result
    return scheduler.bind_dispatch(store, TASK, node_of(store, TASK, NODE))['digest']


@pytest.fixture
def checks(store, tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', TASK)
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    delivery = dict(node_id='deliver', stage='preliminary', kind='deliver', objective='Deliver evidence',
                    predecessors=[NODE], hands_to='lab_manager', verifier=dict(review=True),
                    outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='factory.evidence', outputs=['request'], checker=dict(tools=[]))])
    new_task(store, tmp_path, TASK, dict(format=node_contract.FORMAT, nodes=[inspection(), delivery]))
    return node_check.NodeChecks(store, reviewer=RoleReviewer())


def observation(store, digest, artifacts=(), node=NODE):
    return store.append_observation(TASK, dict(
        kind='engine_map', values=dict(node_id=node), source_artifacts=list(artifacts),
        host_run=dict(node_id=node, dispatch_digest=digest) if digest else {},
    ))['obs_id']


def candidate(ids):
    return {'engine_map': {'refs': {'evidence_ids': list(ids)}}}


def submit(checks, cc, inputs):
    return checks.start(TASK, NODE, 'cc:' + cc, candidates=inputs, step_claim='Inspect the sources', background=False)


def test_six_supporting_artifacts_are_not_roots_but_reach_all_three_reviewers(store, checks):
    digest = bind(store)
    profiles = [store.put_artifact(TASK, f'profile-{i}', json.dumps({'sample': i}).encode(),
                                   'application/json', None)['artifact_id'] for i in range(6)]
    roots = [observation(store, digest, profiles[i:i + 2]) for i in range(0, 6, 2)]
    submitted = candidate(roots + profiles)
    expected = dict(output='engine_map', unlinked_ids=profiles, stale_ids=[],
                    parent_observations={aid: roots[i // 2] for i, aid in enumerate(profiles)})

    for cc in SPECIALISTS:
        result = submit(checks, cc, submitted)
        assert not result['passed'] and result['outcome'] == 'fail' and result['decided_by'] == 'host'
        assert all(aid in result['reason'] for aid in profiles)
        assert result['evidence_rejection'] == expected
        feedback = checks.status(TASK, NODE)['signoffs'][cc]
        assert feedback['reason'] == result['reason']
        assert {f['evidence']: f['parent_observation'] for f in feedback['findings']} == expected['parent_observations']
        assert result['subjects']['engine_map']['inputs'] == submitted['engine_map']
    assert submitted == candidate(roots + profiles)
    assert not checks.reviewer.packets
    rows = FactoryLoopAdapter(extra_store_dirs=[store.home]).collect()['scheduler_runs']
    row = next(r for r in rows if r['task_id'] == TASK)
    assert row['last_evidence_rejection']['unlinked_ids'] == profiles
    assert row['last_evidence_rejection']['parent_observations'] == expected['parent_observations']

    ids, verdict = judge_candidate(checks, TASK, NODE, candidate(roots))
    assert set(verdict['signoffs']) == set(SPECIALISTS)
    assert len(checks.reviewer.packets) == 3
    for packet in checks.reviewer.packets:
        assert set(profiles) <= packet['artifact_sources'].keys()
    update(store, TASK, node_id=NODE, state='done', evidence_ids=ids)


def test_unowned_artifacts_need_one_provable_parent_and_foreign_roots_stay_invalid(store, checks):
    digest = bind(store)
    ambiguous, untrusted, orphan = [
        store.put_artifact(TASK, name, b'profile', 'text/plain', None)['artifact_id']
        for name in ('ambiguous', 'untrusted', 'orphan')]
    roots = [observation(store, digest, [ambiguous]) for _ in range(2)]
    roots.append(observation(store, None, [untrusted]))
    foreign = observation(store, None, [orphan], node='deliver')
    invalid = [ambiguous, untrusted, orphan, foreign]
    result = submit(checks, SPECIALISTS[0], candidate(roots + invalid))
    assert not result['passed'] and not checks.reviewer.packets
    assert result['evidence_rejection']['unlinked_ids'] == invalid
    assert result['evidence_rejection']['parent_observations'] == {}


def test_new_observation_with_wrong_dispatch_is_stale_at_review_and_closure(store, checks):
    digest = bind(store)
    stale = observation(store, '0' * 64)
    submitted = candidate([observation(store, digest), stale])
    result = submit(checks, SPECIALISTS[0], submitted)
    assert not result['passed'] and not checks.reviewer.packets
    assert result['evidence_rejection']['stale_ids'] == [stale]
    closure = checks.host_check(store.get_task(TASK), node_of(store, TASK, NODE),
                                inspection()['outputs'][0], submitted['engine_map']['refs'])
    assert not closure['passed'] and stale in closure['reason']


def test_revised_inspection_requires_new_receipts_and_both_current_signoffs(store, checks):
    first = bind(store)
    artifact = store.put_artifact(TASK, 'profile', b'profile', 'text/plain', None)['artifact_id']
    old = observation(store, first, [artifact])
    assert submit(checks, SPECIALISTS[0], candidate([old]))['passed']
    taskgraph.operator_patch(store, TASK, 'reopen', NODE, 'Require a new inspection')
    current = bind(store, revised=True)
    assert current != first
    assert checks.status(TASK, NODE)['signoffs'] == {}

    result = submit(checks, SPECIALISTS[1], candidate([old, artifact]))
    assert not result['passed'] and len(checks.reviewer.packets) == 1
    assert result['evidence_rejection'] == dict(
        output='engine_map', unlinked_ids=[artifact], stale_ids=[old], parent_observations={})
    fresh = candidate([observation(store, current, [artifact])])
    assert submit(checks, SPECIALISTS[1], fresh)['passed']
    with pytest.raises(node_check.CheckError, match='needs a passing sign-off'):
        checks.start(TASK, NODE, 'node', candidates=fresh, background=False)
    assert submit(checks, SPECIALISTS[0], fresh)['passed']
    verdict = checks.start(TASK, NODE, 'node', candidates=fresh, background=False)
    assert verdict['passed'] and verdict['binding'] == current
    assert len(checks.reviewer.packets) == 4


def test_explicit_foreign_node_cannot_claim_a_local_attempt(store, checks):
    bind(store)
    attempt = store.create_attempt(TASK, dict(kind='inspect', idem_key='local', fingerprint='local',
                                              request=dict(node_id=NODE)))['attempt_id']
    foreign = store.append_observation(TASK, dict(values=dict(node_id='deliver', attempt_id=attempt)))['obs_id']
    other = store.create_attempt(TASK, dict(kind='inspect', idem_key='other', fingerprint='other',
                                            request=dict(node_id='deliver')))['attempt_id']
    conflict = store.append_observation(TASK, dict(values=dict(node_id=NODE, attempt_id=other)))['obs_id']
    result = submit(checks, SPECIALISTS[0], candidate([foreign, conflict]))
    assert not checks.reviewer.packets
    assert result['evidence_rejection']['unlinked_ids'] == [foreign, conflict]
    local = store.append_observation(TASK, dict(values=dict(attempt_id=attempt)))['obs_id']
    assert submit(checks, SPECIALISTS[0], candidate([local]))['passed']


def test_reopened_attempts_and_their_outputs_are_stale_even_when_cited_again(store, checks):
    def attempt(name, **fields):
        return store.create_attempt(TASK, dict(kind='inspect', idem_key=name, fingerprint=name,
                                               request=dict(node_id=NODE, **fields)))['attempt_id']

    def generation():
        current = scheduler.attempt_generation(store, TASK, node_of(store, TASK, NODE))
        return hashlib.sha256(encoded(current).encode()).hexdigest()

    bind(store)
    original = generation()
    old = attempt('old')
    update(store, TASK, node_id=NODE, attempt_ids=[old])
    taskgraph.operator_patch(store, TASK, 'reopen', NODE, 'Repeat inspection')
    bind(store, revised=True)
    old_output = store.put_artifact(TASK, 'old-output', b'old', 'text/plain', old)['artifact_id']
    claim = store.append_observation(TASK, dict(values=dict(node_id=NODE, attempt_id=old)))['obs_id']
    stale = [old, old_output, claim, attempt('late', dispatch_generation=original)]
    current = attempt('current', dispatch_generation=generation())
    valid = store.put_artifact(TASK, 'current-output', b'new', 'text/plain', current)['artifact_id']
    result = submit(checks, SPECIALISTS[0], candidate(stale + [current, valid]))
    assert not checks.reviewer.packets
    assert result['evidence_rejection']['stale_ids'] == stale
    assert submit(checks, SPECIALISTS[0], candidate([current, valid]))['passed']
