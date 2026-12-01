"""Revision 10 dispatch admission, with no engine or GPU operations."""

import json
from pathlib import Path

import pytest

import jiuwenswarm.factory.demo  # noqa: F401 (registers the demo contract directory)
from jiuwenswarm.factory import api, scheduler, taskgraph
from jiuwenswarm.factory.contract import load_for_task
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_contract import from_contract
from jiuwenswarm.factory.node_finalize import draft_final
from test_node_kit_fixtures import RoleReviewer, judge_fixture_evidence


TASK = 'muse-2bit-demo-r10'


@pytest.fixture
def factory(tmp_path):
    controller = Controller(tmp_path)
    from jiuwenswarm.factory.demo import TASKS
    task = TASKS / f'{TASK}.json'
    controller.init_task(task)
    return controller.store


def nodes_for(store):
    return from_contract(load_for_task(store.get_task(TASK), TASK))['nodes']


def finalize_all(store):
    for draft in nodes_for(store):
        final = draft_final(draft)
        final['verifier']['review'] = True
        assert scheduler.finalize(store, TASK, draft['node_id'], final, 'Bind the declared checkers')['admitted']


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


def finish(store, node_id, output, monkeypatch, payload=None):
    evidence, receipt = judge_fixture_evidence(store, TASK, node_id, output, monkeypatch, payload)
    publish(store, {'type': 'investigate'}, evidence, close=(node_id, evidence))
    return receipt


def test_eager_scheduler_still_requires_never_weaker_proposals(factory):
    nodes = nodes_for(factory)
    assert [n['node_id'] for n in scheduler.next_work(factory, TASK)['to_finalize']] == [n['node_id'] for n in nodes]
    draft = draft_final(nodes[2])
    draft['node_limits']['gpu_launches'] = 1
    assert scheduler.finalize(factory, TASK, 'verify_fixtures', draft, 'Fixture-only simulated proposal')['admitted'] is False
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

    finish(factory, 'pin_inputs', 'pinned_inputs', monkeypatch)
    checked = finish(factory, 'trace_dispatch', 'dispatch_trace', monkeypatch, dict(eligibility=eligibility, may_build=False))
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
    from jiuwenswarm.factory.final_binding import require_for_node
    from jiuwenswarm.factory.node_check import NodeChecks, tool_entries
    from test_node_check import git

    finalize_all(factory)
    finish(factory, 'pin_inputs', 'pinned_inputs', monkeypatch)
    trace = dict(eligibility='eligible', may_build=True)
    trace_check = finish(factory, 'trace_dispatch', 'dispatch_trace', monkeypatch, trace)
    node_id = 'verify_fixtures'
    checks = NodeChecks(factory, reviewer=RoleReviewer())
    node = by_id(factory, node_id)
    task = factory.get_task(TASK)
    context = require_for_node(factory, task, node, purpose='fixture check')
    entry, = [row for row in tool_entries(node['check']) if row['name'] == 'fixture_evidence']

    def fixture_check(ids, verifier_inputs=None):
        return checks._measure(task, node, context, entry, refs={'evidence_ids': ids},
                               verifier_inputs=verifier_inputs)

    with pytest.raises(ValueError, match='patch sign-off'):
        fixture_check([trace_check])
    checkout = factory.home / 'checkout'
    checkout.mkdir()
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'fixture base')
    source = checkout / 'candidate.c'
    source.write_text('int gated(void) { return 1; }\n')
    part = checks.start(TASK, node_id, 'cc:factory.node_check',
                        candidates=dict(candidate_patch=dict(checkout=str(checkout))),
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
        with pytest.raises(ValueError, match='only host-bound inputs'):
            fixture_check(ids, verifier_inputs={port: {}})
    with pytest.raises(ValueError, match='host-imported candidate_fixture_receipt'):
        fixture_check([trace_check, patch_id, bogus['obs_id']])
    with pytest.raises(ValueError, match='current candidate_patch check'):
        fixture_check([trace_check, trusted['obs_id']])
    wrong = factory.append_observation(TASK, dict(kind='operator_input',
        values=dict(fixture_fields, sha256='0' * 64), source_artifacts=[fixture_file['artifact_id']]))
    with pytest.raises(ValueError, match='host-pinned JSON digest'):
        fixture_check([trace_check, patch_id, wrong['obs_id']])
    monkeypatch.setattr(checks, '_start_records', lambda _task, _node, _entry, _refs, _context, inputs: inputs)
    inputs = fixture_check(ids)

    def pin(artifact):
        return dict(uri=(factory.home / artifact['location']).as_uri(), sha256=artifact['sha256'])

    assert inputs == dict(dispatch_trace=trace, fixture_receipt=pin(fixture_file), candidate_patch=pin(patch_file))
    request = dict(task_id=TASK, node_id=node_id, refs={'evidence_ids': ids}, verifier_inputs=inputs,
                   verifier={'cc': 'engine.gpu_kernel_lab', 'capability': 'verify_candidate'})
    source.write_text('int gated(void) { return 2; }\n')
    with pytest.raises(ValueError, match='patch sign-off'):
        checks._call_verifier(request, factory.home)
