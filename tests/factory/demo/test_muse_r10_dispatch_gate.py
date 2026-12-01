"""Revision 10 dispatch admission, with no engine or GPU operations."""

import hashlib
import json

import pytest

from jiuwenswarm.factory import api, scheduler, taskgraph
from jiuwenswarm.factory.contract import load_for_task
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.demo import TASKS
from jiuwenswarm.factory.final_binding import frozen_binding
from jiuwenswarm.factory.node_check import NodeChecks, accepted_output, accepted_tool_receipts
from jiuwenswarm.factory.node_contract import from_contract
from jiuwenswarm.factory.node_finalize import draft_final
from test_node_check import git
from test_node_kit_fixtures import RoleReviewer, judge_candidate


TASK = 'muse-2bit-demo-r10'


@pytest.fixture
def factory(tmp_path):
    task = json.loads((TASKS / f'{TASK}.json').read_text())
    contract = load_for_task(task, TASK)
    parent = tmp_path / 'parent-reference.json'
    parent.write_text('{"format":"fixture-parent"}')
    pin = dict(path=str(parent), sha256=hashlib.sha256(parent.read_bytes()).hexdigest())
    contract['extensions']['muse.r10-dispatch']['parent_reference'] = pin
    trace_node = next(node for node in from_contract(contract)['nodes'] if node['node_id'] == 'trace_dispatch')
    trace_tool, = trace_node['ccs'][0]['checker']['tools']
    trace_tool['inputs']['request'] = dict(parent=pin, source_root=str(tmp_path))
    revision = tmp_path / 'contract.json'
    revision.write_text(json.dumps(contract))
    task['constraints'].update(contract_revision=str(revision),
                               contract_sha256=hashlib.sha256(revision.read_bytes()).hexdigest())
    task['plan'] = str(TASKS / task['plan'])
    path = tmp_path / 'task.json'
    path.write_text(json.dumps(task))
    controller = Controller(tmp_path / 'factory')
    controller.init_task(path)
    store = controller.store
    store.put_artifact(TASK, 'prior-aqbc_parent', parent.read_bytes(), 'application/json', None)
    try:
        yield store
    finally:
        store.close()


def nodes_for(store):
    return from_contract(load_for_task(store.get_task(TASK), TASK))['nodes']


def finalize_all(store):
    for draft in nodes_for(store):
        final = draft_final(draft)
        result = scheduler.finalize(store, TASK, draft['node_id'], final, 'Bind the declared checkers')
        assert result['admitted'], result
    finals = scheduler.recorded_finals(store, TASK)
    assert {record['node_id']: record['digest'] for record in finals} == {
        node['node_id']: node['final_contract'] for node in taskgraph.plan_get(store, TASK)['nodes']
    }
    assert len(finals) == len(nodes_for(store))


def by_id(store, key):
    return next(n for n in taskgraph.plan_get(store, TASK)['nodes'] if n['node_id'] == key)


def publish(store, action, evidence=(), close=None):
    record = {'action': action, 'evidence_ids': list(evidence)}
    if close:
        node_id, checks = close
        record.update(expected_graph_rev=taskgraph.plan_get(store, TASK)['rev'],
                      plan_patch={'update': [{'node_id': node_id, 'state': 'done', 'evidence_ids': checks}]})
    return api.dispatch(store, TASK, 'evidence.publish', {'inputs': {
        'type': 'decision', 'expected_rev': store.get_task(TASK)['current_decision_rev'], 'record': record,
    }})


def tool_receipt(request, port, result):
    verifier = request['verifier']
    return dict(release=verifier['release'], capability=verifier['capability'], state='succeeded',
                call='fixture-measurement', outputs={'done': True, port: result, 'checks': [
                    dict(name=port, status='pass', stage=request['entry']['stage'])]})


def finish_trace(store, monkeypatch, trace):
    checks = NodeChecks(store, reviewer=RoleReviewer())

    def close(node_id, output, refs):
        evidence, verdict = judge_candidate(checks, TASK, node_id, {
            output: {'refs': {'evidence_ids': refs}},
        })
        publish(store, {'type': 'investigate'}, evidence, close=(node_id, evidence))
        return verdict

    close('pin_inputs', 'pinned_inputs', ['prior-aqbc_parent'])
    pinned = accepted_output(store, TASK, by_id(store, 'pin_inputs'), 'pinned_inputs')

    def trace_fixture(request, _work):
        assert request['verifier']['capability'] == 'trace_dispatch'
        return tool_receipt(request, 'dispatch_trace', trace)

    with monkeypatch.context() as patch:
        patch.setattr(checks, '_call_verifier', trace_fixture)
        close('trace_dispatch', 'dispatch_trace', [pinned['obs_id']])
    sealed, = accepted_tool_receipts(store, TASK, by_id(store, 'trace_dispatch'), 'dispatch_trace')
    binding = frozen_binding(store, TASK, 'trace_dispatch')
    actor = scheduler.actor_kits(store, binding)['engine.gpu_kernel_lab']
    assert actor['release'] == sealed['verifier']['release']
    assert 'trace_dispatch' not in actor['capabilities']
    return sealed['obs_id']


def test_eager_scheduler_still_requires_never_weaker_proposals(factory):
    nodes = nodes_for(factory)
    assert [n['node_id'] for n in scheduler.next_work(factory, TASK)['to_finalize']] == [n['node_id'] for n in nodes]
    draft = draft_final(next(node for node in nodes if node['node_id'] == 'verify_fixtures'))
    draft['node_limits']['gpu_launches'] = 1
    result = scheduler.finalize(factory, TASK, 'verify_fixtures', draft, 'Fixture-only simulated proposal')
    assert result['admitted'] is False
    assert 'node_limits.gpu_launches: 1 exceeds the ceiling 0' in result['problems']
    assert not scheduler.next_work(factory, TASK)['runnable']


@pytest.mark.parametrize('eligibility', ['already_batched', 'no_eligible_shapes', 'unresolved'])
def test_missing_or_negative_trace_blocks_submissions_and_supports_a_sourced_stop(factory, eligibility, monkeypatch):
    finalize_all(factory)
    assert [n['node_id'] for n in scheduler.next_work(factory, TASK)['runnable']] == ['pin_inputs']

    blocked = [('builder.submit', {'node_id': 'build_image'}), ('builder.submit', {}),
               ('lab_manager.compose', {'node_id': 'deliver_to_lab'}),
               ('capped_runner.start', {'node_id': 'trace_dispatch', 'recipe': 'serve'})]
    for capability, args in blocked:
        with pytest.raises(ValueError):
            with scheduler.admitted(factory, TASK, capability, args):
                pytest.fail(f'Admitted {capability} without a positive trace')
    stop = dict(type='stop_missing_prerequisite', eligibility=eligibility, reason='Fixture eligibility stopped candidate work.')
    with pytest.raises(ValueError):
        publish(factory, stop)

    checked = finish_trace(factory, monkeypatch, dict(eligibility=eligibility, may_build=False))
    assert not scheduler.next_work(factory, TASK)['runnable']
    with pytest.raises(ValueError, match='Dispatch checkpoint refused candidate work'):
        taskgraph.dispatch_precondition(factory, TASK, 'verify_fixtures')
    for capability, args in blocked:
        with pytest.raises(ValueError):
            with scheduler.admitted(factory, TASK, capability, args):
                pytest.fail(f'Admitted {capability} with a sealed negative trace')

    with pytest.raises(ValueError, match='cite its accepted node check'):
        publish(factory, stop)
    with pytest.raises(ValueError, match='cite its accepted node check'):
        publish(factory, dict(stop, eligibility='eligible'), [checked])
    decision = publish(factory, stop, [checked])
    assert decision['action'] == stop
    assert decision['evidence_ids'] == [checked]


def test_candidate_verifier_only_accepts_current_host_bound_trace_diff_and_receipt(factory, monkeypatch):
    finalize_all(factory)
    trace = dict(eligibility='eligible', may_build=True)
    trace_check = finish_trace(factory, monkeypatch, trace)
    node_id = 'verify_fixtures'
    reviewer = RoleReviewer()
    checks = NodeChecks(factory, reviewer=reviewer)
    cc = 'cc:engine.gpu_kernel_lab'

    def fixture_check(ids, **inputs):
        candidates = dict(fixture_evidence=dict(refs={'evidence_ids': ids}, **inputs))
        return checks.start(TASK, node_id, cc, candidates=candidates,
                            step_claim='Check fixtures against the signed patch', background=False)

    def rejected(ids, reason, **inputs):
        result = fixture_check(ids, **inputs)
        assert not result['passed']
        assert reason in result['reason']

    rejected([trace_check], 'patch sign-off')
    checkout = factory.home / 'checkout'
    checkout.mkdir()
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'fixture base')
    source = checkout / 'candidate.c'
    original = 'int gated(void) { return 1; }\n'
    source.write_text(original)
    candidate = dict(checkout=str(checkout))
    part = checks.start(TASK, node_id, 'cc:factory.node_check', candidates=dict(candidate_patch=candidate),
                        step_claim='Check the patch against source criteria', background=False)
    assert part['passed'], part
    patch_id = part['obs_id']
    patch_file = factory.read_artifact(TASK, part['checked_diffs']['candidate_patch']['artifact_id'])
    fixture_file = factory.put_artifact(TASK, 'test-fixture', b'{"format":"fixture-test"}', 'application/json', None)
    fixture_fields = dict(key='candidate_fixture_receipt', artifact_id=fixture_file['artifact_id'],
                          sha256=fixture_file['sha256'])
    bogus = factory.append_observation(TASK, dict(kind='measurement', values=fixture_fields,
                                                 source_artifacts=[fixture_file['artifact_id']]))
    trusted = factory.append_observation(TASK, dict(kind='operator_input', values=fixture_fields,
                                                   source_artifacts=[fixture_file['artifact_id']]))
    ids = [trace_check, patch_id, trusted['obs_id']]
    for port in ('dispatch_trace', 'fixture_receipt', 'candidate_patch'):
        rejected(ids, 'only host-bound inputs', verifier_inputs={port: {}})
    rejected([trace_check, patch_id, bogus['obs_id']], 'host-imported candidate_fixture_receipt')
    rejected([trace_check, trusted['obs_id']], 'current candidate_patch check')
    wrong = factory.append_observation(TASK, dict(kind='operator_input',
        values=dict(fixture_fields, sha256='0' * 64), source_artifacts=[fixture_file['artifact_id']]))
    rejected([trace_check, patch_id, wrong['obs_id']], 'host-pinned JSON digest')

    def pin(artifact):
        return dict(uri=(factory.home / artifact['location']).as_uri(), sha256=artifact['sha256'])

    original_call = checks._call_verifier
    requests = []

    def fixture_tool(request, _work):
        requests.append(request)
        assert request['verifier']['capability'] == 'verify_candidate'
        assert request['verifier_inputs'] == dict(dispatch_trace=trace, fixture_receipt=pin(fixture_file),
                                                 candidate_patch=pin(patch_file))
        return tool_receipt(request, 'fixture_evidence', {'format': 'fixture-result'})

    monkeypatch.setattr(checks, '_call_verifier', fixture_tool)
    fixtures = fixture_check(ids)
    assert fixtures['passed'], fixtures
    request, = requests
    source.write_text('int gated(void) { return 2; }\n')
    with pytest.raises(ValueError, match='patch sign-off'):
        original_call(request, factory.home)
    source.write_text(original)
    verdict = checks.start(TASK, node_id, 'node', candidates=dict(
        candidate_patch=candidate, fixture_evidence={'refs': {'evidence_ids': ids}}), background=False)
    assert verdict['passed'], verdict
    evidence = [patch_id, fixtures['obs_id'], verdict['obs_id']]
    publish(factory, {'type': 'investigate'}, evidence, close=(node_id, evidence))
    assert [packet['role'] for packet in reviewer.packets] == ['checker', 'checker', 'node_verifier']
    assert [row['node_id'] for row in scheduler.next_work(factory, TASK)['runnable']] == ['build_image']
