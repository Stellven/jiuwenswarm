"""The normal output and CC sign-off routes use the sealed source verifier."""

import shutil

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import final_binding, node_check, taskgraph
from test_node_check import Reviewer, PASS, git
from test_node_contracts import tiny_nodes, write_contract
from test_node_kit_fixtures import RoleReviewer


CC = 'factory.engine_inspector'
TOOL = CC + '.verify_source'


def inspect_source(store, task_id, node_id, workspace, monkeypatch):
    binding = final_binding.freeze_binding(store, task_id, node_id)
    release = binding['releases'][CC]['release']
    with monkeypatch.context() as patch:
        patch.setenv('FACTORY_HOME', str(store.home))
        patch.setenv('FACTORY_TASK_ID', task_id)
        patch.setenv('FACTORY_NODE_ID', node_id)
        patch.setenv('FACTORY_ACTOR_DISPATCH_DIGEST', binding['digest'])
        patch.setenv('FACTORY_DOCKER', '/bin/false')
        patch.delenv('FACTORY_PYTHON', raising=False)
        host = Host(store.home / 'ccstore', resources={'owned': dict(kind='workspace', path=str(workspace))})
        receipt = host.call(release, 'inspect', {'source': 'owned'}, grants=['workspace.read', 'process.exec'])
    assert receipt['state'] == 'succeeded', receipt
    return receipt['outputs']['evidence']['observation_id']


@pytest.fixture(params=['output', 'signoff'])
def source_check(request, store, tmp_path, monkeypatch):
    task_id, node_id, output = 'source-task', 'inspect_engine', 'engine_map'
    checkout = store.home / 'agent-workspace' / 'engine'
    checkout.mkdir(parents=True)
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'stock')
    commit = git(checkout, 'rev-parse', 'HEAD')
    stage = 'native CC execution'
    entry = dict(tool=TOOL, stage=stage, inputs=dict(expected_commit=commit), outputs=[output])
    task = dict(task_id=task_id, objective='Inspect the pinned source', source=dict(subpath=checkout.name))
    if request.param == 'signoff':
        document = tiny_nodes()
        source, build, _ = document['nodes']
        source.update(node_id=node_id, kind='inspect',
                      outputs=[dict(name=output, kind='evidence', criteria=['Inspect the current source.'])],
                      work=dict(helpful_ccs=[CC]),
                      ccs=[dict(cc=CC, outputs=[output], checker=dict(tools=[entry]))])
        build.update(predecessors=[node_id], inputs=[dict(name='source', **{'from': f'{node_id}.{output}'})],
                     ccs=[dict(cc=CC, outputs=['sources'], checker=dict(tools=[]))])
        document['nodes'][-1]['ccs'][0]['cc'] = CC
        task['contract_id'] = write_contract(tmp_path, document)
    task = store.create_task(task)
    store.advance_decision(task_id, 0, dict(hypothesis='Inspect current source'))
    if request.param == 'signoff':
        taskgraph.seed_plan(store, task)
    else:
        taskgraph.plan_patch(store, task_id, dict(add=[dict(node_id=node_id, kind='inspect', title='Inspect',
                check=dict(outputs=[dict(name=output, kind='evidence', verifier=TOOL, stage=stage,
                                     inputs=entry['inputs'], review=True)]))]), 0, 1)
    monkeypatch.setenv('FACTORY_DOCKER', '/bin/false')
    obs_id = inspect_source(store, task_id, node_id, checkout, monkeypatch)
    reviewer = RoleReviewer() if request.param == 'signoff' else Reviewer(PASS)

    def submit(refs, *, given=None, configured=reviewer):
        args = dict(refs=dict(evidence_ids=refs))
        if given is not None:
            args['verifier_inputs'] = given
        checks = node_check.NodeChecks(store, reviewer=configured)
        if request.param == 'signoff':
            return checks.start(task_id, node_id, 'cc:' + CC, candidates={output: args},
                                step_claim='Inspected source', background=False)
        return checks.start(task_id, node_id, output, **args, background=False)

    return store, task_id, node_id, checkout, commit, obs_id, submit


def test_resolves_cited_source_before_dispatch(source_check):
    _, _, _, _, _, obs_id, submit = source_check
    result = submit([obs_id])
    assert result['passed'], result['reason']


def test_missing_commit_is_rejected_before_reviewer_or_child_check(source_check, monkeypatch):
    store, task_id, node_id, _, commit, _, submit = source_check
    actor_record = store.scoped(task_id).append_observation(
        task_id, dict(kind='engine_map', values=dict(node_id=node_id, commit=commit, revision=commit)))

    def reviewer():
        pytest.fail('Missing source input must be rejected before selecting a reviewer')

    monkeypatch.setattr(node_check, 'default_reviewer', reviewer)
    for _ in range(2):
        with pytest.raises(node_check.CheckError, match='cite.*inspector.inspect'):
            submit([actor_record['obs_id']], configured=None)
    with pytest.raises(node_check.CheckError, match='cite.*inspector.inspect'):
        submit([actor_record['obs_id']], given={'commit': commit}, configured=None)
    assert not node_check.checks_for(store, task_id, node_id)


def test_explicit_commit_must_agree_with_the_observation(source_check):
    store, task_id, node_id, _, commit, obs_id, submit = source_check
    with pytest.raises(node_check.CheckError, match='supplied commit disagrees'):
        submit([obs_id], given={'commit': 'f' * 40})
    with pytest.raises(node_check.CheckError, match='contract pins verifier inputs expected_commit'):
        submit([obs_id], given={'expected_commit': 'f' * 40})
    assert not node_check.checks_for(store, task_id, node_id)
    assert submit([obs_id], given={'commit': commit})['passed']


def test_checkout_and_expected_pin_are_verified_independently(source_check, monkeypatch):
    store, task_id, node_id, checkout, _, original, submit = source_check
    git(checkout, 'commit', '--allow-empty', '-qm', 'new revision')
    updated = inspect_source(store, task_id, node_id, checkout, monkeypatch)
    for obs_id in (original, updated):
        result = submit([obs_id])
        assert result['outcome'] == 'fail', result
        measurement = result['measurements'][0] if 'measurements' in result else result
        verifier = measurement['verifier']
        assert verifier['call'] and verifier['checks'][0]['name'] == 'source_pin'
        assert verifier['checks'][0]['status'] == 'fail'
    with pytest.raises(node_check.CheckError, match='observations disagree'):
        submit([original, updated])


@pytest.mark.parametrize('scope', ['other_checkout', 'other_node', 'other_task', 'stale_dispatch'])
def test_only_current_owned_candidate_evidence_is_accepted(source_check, monkeypatch, scope):
    store, task_id, node_id, checkout, commit, obs_id, submit = source_check
    if scope == 'other_checkout':
        other = checkout.parent / 'other'
        shutil.copytree(checkout, other)  # Even an identical HEAD in a different checkout is foreign.
        cited = inspect_source(store, task_id, node_id, other, monkeypatch)
    elif scope == 'stale_dispatch':
        taskgraph.operator_patch(store, task_id, 'reopen', node_id, 'new dispatch')
        cited = obs_id
    else:
        producing_task = task_id
        if scope == 'other_task':
            producing_task = 'foreign-task'
            store.create_task(dict(task_id=producing_task, objective='Inspect another task',
                                   source=dict(subpath=checkout.name)))
            store.advance_decision(producing_task, 0, dict(hypothesis='Inspect source'))
        producing_node = 'unrelated' if scope == 'other_node' else node_id
        graph = taskgraph.plan_get(store, producing_task)
        entry = dict(name='engine_map', kind='evidence', verifier=TOOL, stage='native CC execution',
                     inputs=dict(expected_commit=commit))
        taskgraph.plan_patch(store, producing_task, dict(add=[dict(node_id=producing_node, kind='inspect',
                             title='Separate inspection', check=dict(outputs=[entry]))]), graph['rev'], 1)
        cited = inspect_source(store, producing_task, producing_node, checkout, monkeypatch)
    with pytest.raises(node_check.CheckError, match='cite.*inspector.inspect'):
        submit([cited])
    assert not node_check.checks_for(store, task_id, node_id)
