"""Operator revise: apply a task contract revision to the live graph in one recorded graph revision.

Offline unit tests over a scratch store and contract file; no live agent, image or lab result.
"""
import copy
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import node_contract, scheduler, taskgraph
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.taskgraph import (format_revise, operator_patch, operator_revise, plan_get, plan_patch,
                                           replay, seed_plan)

from test_node_contracts import tiny_nodes, write_contract

from test_node_kit_fixtures import RoleReviewer, complete_diff, contract_capsules
from test_node_check import git

pytestmark = pytest.mark.usefixtures('contract_capsules')
CC = 'test.build_thing'


def v1():
    """integrate -> port -> build -> deliver (the live shape: a port node a revision will remove)."""
    integrate, build, deliver = copy.deepcopy(tiny_nodes()['nodes'])
    integrate['hands_to'] = 'port'
    port = dict(node_id='port', kind='integrate', objective='Port the cache.', predecessors=['integrate'],
                outputs=[dict(name='change', kind='diff')],
                ccs=[dict(cc=CC, outputs=['change'], checker={'tools': [{'tool':CC+'.verify','stage':'native CC execution', 'outputs': ['change']}]})],
                verifier={'review':True}, hands_to='build')
    build.update(predecessors=['port'], inputs=[])
    return dict(format=node_contract.FORMAT, nodes=[integrate, port, build, deliver])


def v2():
    """port removed; a new preliminary image node after integrate; build now after image; text changes on integrate."""
    integrate, _, build, deliver = v1()['nodes']
    integrate.update(hands_to='image', requirement_ids=['C3'], objective='Add the thing, off by default (rev 2 wording).')
    image = dict(node_id='image', kind='build', objective='Build the engine image.', predecessors=['integrate'],
                 stage='preliminary', outputs=[dict(name='image', kind='image')], ccs=[dict(cc=CC,outputs=['image'],checker={'tools': []})], verifier={'review':False},
                 hands_to='build')
    build.update(predecessors=['image'], objective='Bundle the image for the lab.')
    return dict(format=node_contract.FORMAT, nodes=[integrate, image, build, deliver])


def write(path, nodes):
    document = json.loads(open(path).read())
    document['extensions']['factory.node-contracts'] = nodes
    document['version'] = document.get('version', 1) + 1
    with open(path, 'w') as out:
        json.dump(document, out)


@pytest.fixture
def live(store, tmp_path):
    path = write_contract(tmp_path, v1())
    store.create_task(dict(task_id='rv', objective='o', contract_id=path, constraints={}))
    seed_plan(store, store.get_task('rv'))
    store.advance_decision('rv', 0, {'hypothesis': 'work the planned nodes'})
    return store, path


def nodes_of(store):
    return {n['node_id']: n for n in plan_get(store, 'rv')['nodes']}


def finish(store, key):
    from jiuwenswarm.factory.node_check import NodeChecks
    checkout = store.home / ('repo-' + key)
    checkout.mkdir()
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'base')
    (checkout / 'change').write_text('candidate')
    checks = NodeChecks(store, reviewer=RoleReviewer())
    ids, _ = complete_diff(checks, 'rv', checkout, node=key)
    plan_patch(store, 'rv', {'update': [dict(node_id=key, state='done', evidence_ids=ids)]}, plan_get(store, 'rv')['rev'], 1)


def test_revise_cancels_adds_and_rewires_in_one_revision(live):
    store, path = live
    finish(store, 'integrate')
    # A capped job of an unchanged node keeps running through the revise.
    store.create_attempt('rv', dict(attempt_id='busy', kind='lab', idem_key='i', fingerprint='f', request={'node_id': 'deliver'}))
    write(path, v2())
    before = plan_get(store, 'rv')

    dry = operator_revise(store, 'rv', 'rev 2 moves the port to the lab', dry_run=True)
    assert dry['dry_run'] and not dry['applied'] and plan_get(store, 'rv')['rev'] == before['rev']
    actions = {(c['action'], c['node_id']) for c in dry['changes']}
    assert actions == {('cancel', 'port'), ('add', 'image'), ('update', 'build')}
    assert 'dry run, nothing written' in format_revise(dry) and 'add    image' in format_revise(dry)

    result = operator_revise(store, 'rv', 'rev 2 moves the port to the lab')
    assert result['applied'] and result['graph_rev'] == before['rev'] + 1 and result['changes'] == dry['changes']
    graph = plan_get(store, 'rv')
    entry = graph['history'][-1]
    assert entry['origin'] == 'operator' and list(entry['patch']) == ['revise'] and len(graph['history']) == len(before['history']) + 1
    nodes = {n['node_id']: n for n in graph['nodes']}
    assert nodes['port']['state'] == 'cancelled' and nodes['port']['reason'].startswith('retired by operator revise')
    assert nodes['image']['state'] == 'proposed' and nodes['image']['depends_on'] == ['integrate']
    assert nodes['image']['node_contract'] == 'image' and 'final_contract' not in nodes['image']
    assert nodes['image']['check'] == node_contract.check_spec(v2()['nodes'][1]) and nodes['image']['resources'] == {'class': 'build'}
    assert nodes['build']['depends_on'] == ['image'] and nodes['deliver']['depends_on'] == ['build']
    assert nodes['build']['title'] == 'Bundle the image for the lab.'
    update = next(c for c in result['changes'] if c['node_id'] == 'build')
    assert update['was']['depends_on'] == ['port']
    assert nodes['integrate']['state'] == 'done'  # text changes leave a done node as it is
    assert 'version' in entry['patch']['revise'][0]['reason']
    # The history replays to the same graph.
    assert replay('rv', graph['history'])['nodes'] == graph['nodes']

    # The added preliminary node goes through the scheduler's finalize flow like a planned one.
    work = scheduler.next_work(store, 'rv')
    assert [i['node_id'] for i in work['to_finalize']] == ['image']
    contracts = node_contract.for_task(store.get_task('rv'))
    contract, needs = scheduler.effective_contract(store, 'rv', nodes['image'], contracts)
    assert needs and contract['stage'] == 'preliminary'
    final = draft_final(contract)
    admitted = scheduler.finalize(store, 'rv', 'image', final, 'bind the evidence capsule')
    assert admitted['admitted'], admitted
    work = scheduler.next_work(store, 'rv')
    assert [i['node_id'] for i in work['runnable']] == ['image'] and not work['to_finalize']

    # Idempotent: a second revise has nothing to change and records nothing.
    again = operator_revise(store, 'rv', 'again')
    assert not again['applied'] and again['changes'] == [] and plan_get(store, 'rv')['rev'] == admitted['graph_rev']
    assert 'nothing to change' in format_revise(again)


def test_revise_refuses_a_missing_verifier_stage(live):
    store, path = live
    graph = plan_get(store, 'rv')
    revised = v1()
    del revised['nodes'][1]['ccs'][0]['checker']['tools'][0]['stage']
    write(path, revised)
    with pytest.raises(ValueError, match='checker stage must remain at least'):
        operator_revise(store, 'rv', 'change port verification')
    assert plan_get(store, 'rv') == graph


def test_revise_refuses_and_changes_nothing(live):
    store, path = live
    finish(store, 'integrate')
    rev = plan_get(store, 'rv')['rev']

    # A done node's contract removed.
    nodes = v1()
    nodes['nodes'] = nodes['nodes'][1:]
    nodes['nodes'][0]['predecessors'] = []
    write(path, nodes)
    with pytest.raises(ValueError, match='integrate is done but the revision removed'):
        operator_revise(store, 'rv', 'x')
    with pytest.raises(ValueError, match='integrate is done but the revision removed'):
        operator_revise(store, 'rv', 'x', dry_run=True)

    assert plan_get(store, 'rv')['rev'] == rev

    # A done node's predecessors changed.
    write(path, v1())
    finish(store, 'port')
    rev = plan_get(store, 'rv')['rev']
    nodes = v1()
    nodes['nodes'][1]['predecessors'] = []
    nodes['nodes'][0]['hands_to'] = 'deliver'
    nodes['nodes'][3]['predecessors'] = ['build', 'integrate']
    write(path, nodes)
    with pytest.raises(ValueError, match='port is done and the revision changed its predecessors'):
        operator_revise(store, 'rv', 'x')
    assert plan_get(store, 'rv')['rev'] == rev


def test_revise_refuses_a_change_to_a_running_node(live):
    store, path = live
    finish(store, 'integrate')
    plan_patch(store, 'rv', {'update': [dict(node_id='port', state='running')]}, plan_get(store, 'rv')['rev'], 1)
    write(path, v2())
    rev = plan_get(store, 'rv')['rev']
    with pytest.raises(ValueError, match='port is running'):
        operator_revise(store, 'rv', 'x')
    assert plan_get(store, 'rv')['rev'] == rev


def test_a_queued_attempt_counts_as_running(live):
    store, path = live
    finish(store, 'integrate')
    store.create_attempt('rv', dict(attempt_id='q', kind='build', idem_key='i', fingerprint='f', request={'node_id': 'port'}))
    write(path, v2())
    with pytest.raises(ValueError, match='port is running'):
        operator_revise(store, 'rv', 'x')


def test_revise_refuses_a_cycle_or_a_missing_dependency(live, monkeypatch):
    store, path = live
    rev = plan_get(store, 'rv')['rev']
    for depends, message in ((['deliver'], 'cycle'), (['nowhere'], 'does not exist')):
        monkeypatch.setattr(taskgraph, 'revise_changes', lambda *a, d=depends, **k: (
            [dict(node_id='integrate', reason='r', action='update', depends_on=d, was=dict(depends_on=[]))], []))
        with pytest.raises(ValueError, match=message):
            operator_revise(store, 'rv', 'x')
        with pytest.raises(ValueError, match=message):
            operator_revise(store, 'rv', 'x', dry_run=True)
    assert plan_get(store, 'rv')['rev'] == rev


def test_a_finalized_node_whose_preliminary_changed_is_finalized_again(store, tmp_path):
    from test_node_finalize import good_final, preliminary_nodes
    path = write_contract(tmp_path, preliminary_nodes())
    store.create_task(dict(task_id='rv', objective='o', contract_id=path, constraints={}))
    seed_plan(store, store.get_task('rv'))
    store.advance_decision('rv', 0, {'hypothesis': 'h'})
    first = scheduler.finalize(store, 'rv', 'integrate', good_final(), 'first')
    assert first['admitted']
    assert operator_revise(store, 'rv', 'nothing changed yet')['changes'] == []
    changed = preliminary_nodes()
    changed['nodes'][0]['outputs'][0]['criteria'].append('Logs one line when on.')
    write(path, changed)
    result = operator_revise(store, 'rv', 'rev adds a criterion')
    update = next(c for c in result['changes'] if c['node_id'] == 'integrate')
    assert update['unfinalize'] and update['was']['final_contract'] == first['digest']
    node = nodes_of(store)['integrate']
    assert 'final_contract' not in node and node['check'] == node_contract.check_spec(changed['nodes'][0])
    assert [i['node_id'] for i in scheduler.next_work(store, 'rv')['to_finalize']] == ['integrate']
    final = good_final(changed['nodes'][0])
    assert scheduler.finalize(store, 'rv', 'integrate', final, 'under the new preliminary contract')['admitted']


def test_revise_needs_a_reason_and_is_not_a_node_op(live):
    store, _ = live
    with pytest.raises(ValueError, match='reason'):
        operator_revise(store, 'rv', ' ')
    with pytest.raises(ValueError, match='operator_revise'):
        operator_patch(store, 'rv', 'revise', 'port', 'x')


def test_controller_revise_notes_the_agent_and_forgets_step_checkpoints(live):
    store, path = live
    finish(store, 'integrate')
    controller = Controller(store=store, facade=object())
    state = controller._load('rv')
    state.update(stepped=['port', 'integrate'], finalize_tries={'port': 1})
    controller._save('rv', state)
    write(path, v2())
    assert controller.revise('rv', 'apply rev 2', dry_run=True)['applied'] is False
    result = controller.revise('rv', 'apply rev 2')
    assert result['applied']
    state = controller._load('rv')
    assert state['stepped'] == ['integrate'] and state['finalize_tries'] == {}
    from jiuwenswarm.factory.operator_notes import pending
    notes = pending(controller.home, 'rv', state)
    assert any('cancelled port' in n['text'] and 'added image' in n['text'] and 'rewired build' in n['text'] for n in notes)


def test_cli_revise_dry_run(live, capsys, monkeypatch):
    from jiuwenswarm.factory import cli
    store, path = live
    finish(store, 'integrate')
    write(path, v2())
    monkeypatch.setattr('jiuwenswarm.factory.cli.check_legacy_config_or_exit', lambda: None)
    cli.main(['--home', str(store.home), 'revise', 'rv', 'apply rev 2', '--dry-run'])
    out = capsys.readouterr().out
    assert 'dry run, nothing written' in out and 'cancel port' in out and 'update build: depends_on [port] -> [image]' in out
    assert plan_get(store, 'rv')['history'][-1]['origin'] != 'operator'


STAGED_TASK = 'staged-rv'
STAGED_ID = 'staged-contract'
STAGED_REVISION = 'staged-contract-amendment-1'


def staged_nodes(revised=False):
    """build (sealed factory stage) -> deliver -> measure (hardware) -> release gate."""
    verify = 'test.pack_thing.verify'
    nodes = [
        dict(node_id='build', kind='build', objective='Build the image and seal its factory stage.',
             inputs=[{'name': 'source', 'from': 'task:source'}],
             outputs=[dict(name='image', kind='image'), dict(name='factory_stage', kind='evidence')],
             ccs=[dict(cc='test.pack_thing', outputs=['factory_stage'], checker={'tools': [dict(tool=verify,
                          stage='native CC execution', seal='result', outputs=['factory_stage'])]})], verifier={'review':False},
             hands_to='deliver'),
        dict(node_id='deliver', kind='deliver', objective='Send the image to the lab.', predecessors=['build'],
             outputs=[dict(name='lab_package', kind='lab_request')], ccs=[dict(cc=CC,outputs=['lab_package'],checker={'tools': []})], verifier={'review':False},
             hands_to='lab_manager'),
        dict(node_id='measure', kind='measure', objective='Measure the delivered image once.', predecessors=['deliver'],
             outputs=[dict(name='measurements', kind='evidence')],
             ccs=[dict(cc='test.pack_thing',outputs=['measurements'],checker={'tools': [dict(tool=verify,stage='hardware measurement', outputs=['measurements'])]})], verifier={'review':False},
             hands_to='release'),
        dict(node_id='release', kind='accept', objective='Release on the measured verdict.', predecessors=['measure'],
             outputs=[dict(name='release', kind='release')], ccs=[dict(cc=CC,outputs=['release'],checker={'tools': []})], verifier={'review':False}, hands_to='operator')]
    if revised:
        nodes[1]['objective'] = 'Send the image and the revised request list to the lab.'
        nodes[2]['objective'] = 'Measure the delivered image once on the revised request list.'
    return dict(format=node_contract.FORMAT, nodes=nodes,
                staged_release=dict(factory_stage='build.factory_stage', runtime_stage='measure.measurements',
                                    release_gate='release'))


@pytest.fixture
def staged(store, tmp_path, monkeypatch):
    """A staged format-2 contract and a checked-in revision, both in an extension contract directory."""
    from jiuwenswarm.factory import extensions
    from jiuwenswarm.factory.contract_v2 import file_sha256

    directory = tmp_path / 'contracts'
    directory.mkdir()
    monkeypatch.setattr(extensions, '_contract_dirs', [directory])
    base = json.loads(open(write_contract(tmp_path, staged_nodes())).read())
    base.update(contract_id=STAGED_ID, version=1)
    (directory / f'{STAGED_ID}.json').write_text(json.dumps(base))
    revised = dict(base, version=2)
    revised['extensions'] = dict(base['extensions'], **{'factory.node-contracts': staged_nodes(revised=True)})
    (directory / f'{STAGED_REVISION}.json').write_text(json.dumps(revised))
    digest = file_sha256(directory / f'{STAGED_ID}.json')
    store.create_task(dict(task_id=STAGED_TASK, objective='o', contract_id=STAGED_ID,
                           constraints=dict(contract_sha256=digest)))
    seed_plan(store, store.get_task(STAGED_TASK))
    store.advance_decision(STAGED_TASK, 0, {'hypothesis': 'work the planned nodes'})
    return store


def test_operator_repins_staged_contract_and_rejects_stale_sealed_package(staged):
    from jiuwenswarm.factory.contract import load_for_task
    from jiuwenswarm.factory.lab_manager import LabManager

    task = staged.get_task(STAGED_TASK)
    before = plan_get(staged, STAGED_TASK)
    manager = LabManager(staged, route='mailbox')
    old_digest = task['constraints']['contract_sha256']
    stored = dict(package_id='old', origin={}, contract=dict(id=STAGED_ID, sha256=old_digest))
    staged.put_artifact(STAGED_TASK, 'lab-package:old', json.dumps(stored).encode(), 'application/json', None)

    draft = operator_revise(staged, STAGED_TASK, 'Apply amendment 1', contract_revision=STAGED_REVISION, dry_run=True)
    assert {change['node_id'] for change in draft['changes']} == {'deliver', 'measure'}
    assert staged.get_task(STAGED_TASK)['constraints']['contract_sha256'] == old_digest
    assert plan_get(staged, STAGED_TASK) == before

    result = operator_revise(staged, STAGED_TASK, 'Apply amendment 1', contract_revision=STAGED_REVISION)
    assert result['graph']['history'][:-1] == before['history']
    current = staged.get_task(STAGED_TASK)
    contract = load_for_task(current, STAGED_ID)
    assert contract['version'] == 2 and current['constraints']['contract_revision'] == STAGED_REVISION
    assert node_contract.node(node_contract.from_contract(contract), 'measure')['objective'].endswith('revised request list.')
    receipt = staged.read(STAGED_TASK, f'{STAGED_TASK}:contract-revision:{current["revision"]}')
    assert receipt['values']['previous_sha256'] == old_digest
    assert receipt['values']['contract_sha256'] == current['constraints']['contract_sha256']
    assert not operator_revise(staged, STAGED_TASK, 'Repeat 1', contract_revision=STAGED_REVISION)['applied']
    with pytest.raises(ValueError, match='stale contract'):
        manager.send(STAGED_TASK, 'old', 'unsafe-old-retry')


def test_operator_cannot_repin_staged_contract_after_runtime_dispatch(staged):
    staged.create_attempt(STAGED_TASK, dict(kind='model_run', idem_key='measurement', fingerprint='pending',
                                            request={'node_id': 'measure'}))
    before = staged.get_task(STAGED_TASK)
    with pytest.raises(ValueError, match='runtime attempt has been recorded'):
        operator_revise(staged, STAGED_TASK, 'Apply amendment 1', contract_revision=STAGED_REVISION)
    assert staged.get_task(STAGED_TASK) == before
