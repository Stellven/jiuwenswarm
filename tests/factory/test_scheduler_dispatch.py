"""Node-scoped dispatch fails closed (review item 2) and binds to the admitted final (item 3 integration)."""
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import final_binding, node_check, scheduler
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.scheduler_brief import ccs_root
from jiuwenswarm.factory.taskgraph import plan_get, plan_patch, seed_plan

from test_node_check_binding import ccs
from test_node_contracts import tiny_nodes, write_contract
from test_node_finalize import CC, good_final, planned, preliminary_nodes  # noqa: F401
from test_node_kit_fixtures import contract_capsules  # noqa: F401


def attempts(store, task_id):
    return store._db.execute('SELECT COUNT(*) FROM attempts WHERE task_id=?', (task_id,)).fetchone()[0]


@pytest.mark.parametrize('capability', ['builder.submit', 'capped_runner.start', 'lab.submit', 'lab.ab_submit'])
def test_contracted_work_without_its_node_is_refused(planned, capability):
    scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'tolerance from the noise')
    with pytest.raises(ValueError, match='names the graph node'):
        with scheduler.admitted(planned, 'pf', capability, {'idem_key': 'k'}):
            pass


def test_an_unnamed_build_creates_no_attempt_through_the_api(planned):
    scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'tolerance from the noise')
    with pytest.raises(ValueError, match='names the graph node'):
        dispatch(planned.scoped('pf'), 'pf', 'builder.submit', {'inputs': {'request': {}, 'idem_key': 'k'}})
    assert attempts(planned, 'pf') == 0


def test_a_preliminary_node_is_refused_before_its_final(planned):
    with pytest.raises(ValueError, match='preliminary node contract'):
        with scheduler.admitted(planned, 'pf', 'builder.submit', {'node_id': 'integrate', 'idem_key': 'k'}):
            pass
    assert attempts(planned, 'pf') == 0


@pytest.mark.parametrize('breakage', ['missing', 'invalid'])
def test_an_unreadable_or_invalid_pinned_contract_fails_closed(planned, breakage):
    path = Path(planned.get_task('pf')['contract_id'])
    if breakage == 'missing':
        path.unlink()
    else:
        document = json.loads(path.read_text())
        document['extensions']['factory.node-contracts']['nodes'][0]['hands_to'] = 'nowhere'
        path.write_text(json.dumps(document))
    work = scheduler.next_work(planned, 'pf')
    assert not work['runnable'] and not work['to_finalize'] and 'cannot be read or are invalid' in work['contract_problem']
    for inputs in ({'node_id': 'integrate', 'idem_key': 'k'}, {'idem_key': 'k'}):
        with pytest.raises(ValueError, match='cannot be read or are invalid'):
            with scheduler.admitted(planned, 'pf', 'builder.submit', inputs):
                pass
    assert attempts(planned, 'pf') == 0


def test_a_handwritten_node_in_a_contracted_task_needs_a_scheduler_final(planned):
    rev = plan_get(planned, 'pf')['rev']
    plan_patch(planned, 'pf', {'add': [dict(node_id='side', kind='integrate', title='agent side work')]}, rev, 1)
    with pytest.raises(ValueError, match='preliminary node contract'):
        with scheduler.admitted(planned, 'pf', 'builder.submit', {'node_id': 'side', 'idem_key': 'k'}):
            pass
    assert attempts(planned, 'pf') == 0


def test_an_uncontracted_task_keeps_task_level_jobs(store):
    with scheduler.admitted(store, 't', 'builder.submit', {'idem_key': 'k'}):
        pass  # no contract: a task-level build is admitted as before
    with scheduler.admitted(store, 't', 'evidence.read', {}):
        pass


def test_dispatch_freezes_one_binding_and_rechecks_it(planned, ccs, monkeypatch):
    # The scheduler discovers capsules at dispatch. Include the test verifier in its catalog.
    lookup = node_check.capsule_folder
    monkeypatch.setattr(node_check, 'capsule_folder', lambda cc, roots: lookup(cc, [ccs, ccs_root()]))
    scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'tolerance from the noise')
    with pytest.raises(ValueError, match='capsule release changed after finalization'):
        final_binding.freeze_binding(planned, 'pf', 'integrate', expected_releases={})
    assert final_binding.frozen_binding(planned, 'pf', 'integrate') is None
    from unittest.mock import patch
    with patch.object(final_binding, 'dispatch_binding', wraps=final_binding.dispatch_binding) as resolve:
        with scheduler.admitted(planned, 'pf', 'builder.submit', {'node_id': 'integrate', 'idem_key': 'a'}):
            pass
        assert resolve.call_count == 1
    with scheduler.admitted(planned, 'pf', 'builder.submit', {'node_id': 'integrate', 'idem_key': 'b'}):
        pass
    rows = planned._db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=?',
                               ('pf', 'node_dispatch_binding')).fetchall()
    assert len(rows) == 1
    binding = json.loads(rows[0][0])
    assert binding['node_id'] == 'integrate'
    assert binding['releases']['test.build_thing']['release'] == final_binding.release_digest(ccs / 'thing')
    assert any(i['node_id'] == 'integrate' for i in scheduler.next_work(planned, 'pf')['runnable'])
    (ccs / 'thing/METHOD.md').write_text('A changed verifier method.')
    with pytest.raises(ValueError, match='no longer current'):
        with scheduler.admitted(planned, 'pf', 'builder.submit', {'node_id': 'integrate', 'idem_key': 'c'}):
            pass
    work = scheduler.next_work(planned, 'pf')
    assert 'not dispatchable' in work['waiting']['integrate'] and not work['runnable']


def ahead_nodes():
    nodes = preliminary_nodes()
    build = nodes['nodes'][1]
    build.update(stage='preliminary', work=dict(eligible_ccs=[CC]),
                 slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}])
    return nodes


@pytest.fixture
def ahead(store, tmp_path, ccs):
    store.create_task(dict(task_id='ah', objective='o', contract_id=write_contract(tmp_path, ahead_nodes()),
                           constraints={'finalize_ahead_of_dependencies': True}))
    seed_plan(store, store.get_task('ah'))
    store.advance_decision('ah', 0, {'hypothesis': 'h'})
    return store


def test_finalizing_ahead_of_dependencies_never_dispatches_on_a_pending_upstream(ahead):
    assert {i['node_id'] for i in scheduler.next_work(ahead, 'ah')['to_finalize']} == {'integrate', 'build', 'deliver'}
    build = next(n for n in ahead_nodes()['nodes'] if n['node_id'] == 'build')
    final = draft_final(build)
    final['verifier']['review'] = True
    assert scheduler.finalize(ahead, 'ah', 'build', final, 'bound ahead from the catalog')['admitted']
    record = scheduler.recorded_finals(ahead, 'ah')[-1]
    assert record['ahead_of'] == ['integrate'] and record['inputs']['change']['value'] is None
    work = scheduler.next_work(ahead, 'ah')
    assert 'build' not in [i['node_id'] for i in work['runnable']] and 'integrate' in work['waiting']['build']
    with pytest.raises(ValueError, match='Dispatch dependencies not done: integrate is proposed'):
        with scheduler.admitted(ahead, 'ah', 'builder.submit', {'node_id': 'build', 'idem_key': 'k'}):
            pass
    with pytest.raises(ValueError, match='dependency integrate is proposed'):
        final_binding.dispatch_binding(ahead, 'ah', 'build')
    assert attempts(ahead, 'ah') == 0


def test_inputs_resolve_against_the_graph_dependency_and_its_cited_output(planned, monkeypatch):
    from jiuwenswarm.factory import node_check
    monkeypatch.setattr(node_check, 'accepted_output',
                        lambda host, task_id, node, output: {'obs_id': 'check-' + node['node_id'], 'source_artifacts': []})
    contract = tiny_nodes()['nodes'][1]  # build takes integrate.change
    nodes = [dict(node_id='a', node_contract='integrate', state='done', depends_on=[]),
             dict(node_id='a2', node_contract='integrate', state='done', depends_on=[]),
             dict(node_id='b', node_contract='build', state='proposed', depends_on=['a'])]
    task = planned.get_task('pf')
    value = scheduler._resolve(planned, task, contract, nodes, nodes[2])['change']['value']
    assert value['node_id'] == 'a' and value['check'] == 'check-a'  # never the sibling a2
    nodes[2]['depends_on'] = ['a', 'a2']
    item = scheduler._resolve(planned, task, contract, nodes, nodes[2])['change']
    assert item['value'] is None and 'exactly one' in item['pending']
    nodes[2]['depends_on'] = ['a']
    nodes[0]['state'] = 'running'
    item = scheduler._resolve(planned, task, contract, nodes, nodes[2])['change']
    assert item['value'] is None and 'a is running' in item['pending']
