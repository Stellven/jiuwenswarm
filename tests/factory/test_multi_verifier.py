"""Several bound CCs on one candidate, followed by one node verdict."""
import pytest

from jiuwenswarm.factory import final_binding, node_check, node_contract, taskgraph
from test_node_check_binding import ccs, checkout, new_task, node_of, update
from test_node_contracts import tiny_nodes
from test_node_kit_fixtures import RoleReviewer

FIRST = 'test.build_thing.verify'
SECOND = 'test.checkout_only.verify'


@pytest.fixture
def pair(store, tmp_path, ccs, checkout):
    document = tiny_nodes()
    node = document['nodes'][0]
    node['ccs'].append(dict(cc='test.checkout_only', outputs=['change'], checker={'tools': [dict(tool=SECOND, stage='fixture', outputs=['change'])]}))
    script = ccs / 'checkout_only/run.py'
    script.write_text(script.read_text().replace('"BAD"', '"WRONG"').replace('native CC execution', 'fixture'))
    new_task(store, tmp_path, 'pair', document)
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    (checkout / 'a.c').write_text('int a = 1;\n')
    return checks, checkout


def run(checks, checkout, verifier):
    return checks.start('pair', 'integrate', 'cc:' + verifier.rpartition('.')[0],
                        candidates={'change': {'checkout': str(checkout)}}, step_claim='built', background=False)


def verify_node(checks, checkout):
    return checks.start('pair', 'integrate', 'node', candidates={'change': {'checkout': str(checkout)}}, background=False)


def test_all_parts_and_node_required(pair, store):
    checks, repo = pair
    first = run(checks, repo, FIRST)
    with pytest.raises(ValueError, match='test.checkout_only'):
        verify_node(checks, repo)
    second = run(checks, repo, SECOND)
    ids = [first['obs_id'], second['obs_id']]
    with pytest.raises(ValueError, match='node verdict'):
        update(store, 'pair', node_id='integrate', state='done', evidence_ids=ids)
    verdict = verify_node(checks, repo)
    assert verdict['passed'], verdict['reason']
    update(store, 'pair', node_id='integrate', state='done', evidence_ids=[*ids, verdict['obs_id']])
    accepted = node_check.accepted_output(store, 'pair', node_of(store, 'pair', 'integrate'), 'change')
    assert accepted['node_verdict'] == verdict['obs_id'] and set(accepted['cc_signoffs'].values()) == set(ids)
    binding = final_binding.dispatch_binding(store, 'pair', 'build')
    assert binding['inputs']['change']['digest'] == final_binding.output_digest(accepted)


def test_sibling_pass_cannot_overrule_failure(pair, store):
    checks, repo = pair
    (repo / 'a.c').write_text('int BAD;\n')
    assert run(checks, repo, FIRST)['outcome'] == 'fail'
    assert run(checks, repo, SECOND)['passed']
    with pytest.raises(ValueError, match='test.build_thing'):
        verify_node(checks, repo)
    failures = node_check.part_failures(store, 'pair', node_of(store, 'pair', 'integrate'))
    assert len(failures) == 1 and failures[0]['cc'] == 'test.build_thing'


def test_verdict_refuses_different_candidates(pair, tmp_path):
    import shutil
    checks, repo = pair
    other = tmp_path / 'other'
    shutil.copytree(repo, other)
    (other / 'a.c').write_text('int other;\n')
    assert run(checks, repo, FIRST)['passed'] and run(checks, other, SECOND)['passed']
    with pytest.raises(ValueError, match='passing sign-off'):
        verify_node(checks, other)


def test_failed_infrastructure_can_retry_after_another_cc(pair, monkeypatch):
    checks, repo = pair
    def offline(*args):
        raise node_check.ExecutionError('offline')
    with monkeypatch.context() as patch:
        patch.setattr(checks, '_call_verifier', offline)
        assert run(checks, repo, SECOND)['outcome'] == 'error'
    assert run(checks, repo, FIRST)['passed']
    assert run(checks, repo, SECOND)['passed'] and verify_node(checks, repo)['passed']


def test_single_entry_persisted_request_and_check_ids_replay(store):
    # Request and verdict identities recorded by 751314e7d, before requests named their verifier.
    key = '8153229edc7aae8773f83bc30c988f43f62421305059063ce4e87406c735a9bb'
    check_id = 'node-check:inspect:result:1:8153229e'
    request_id = 'node-check-request:inspect:result:1'
    generation = dict(final=None, final_generation=None, reopen=None)
    entry = dict(name='result', kind='evidence')
    refs = dict(evidence_ids=['replay'])
    task = 'replay'
    store.create_task(dict(task_id=task, objective='inspect'))
    store.advance_decision(task, 0, dict(hypothesis='inspect'))
    taskgraph.plan_patch(store, task, {'add': [dict(node_id='inspect', title='inspect', kind='inspect',
                                                    check=dict(outputs=[entry]))]}, 0, 1)
    values = dict(node_id='inspect', output='result', binding=None, generation=generation, key=key)
    store.append_observation(task, dict(obs_id=request_id, kind=node_check.REQUEST_KIND, host_run=dict(by='node_check'),
        values=dict(values, seq=1, packet_sha256='3633bac86e9f7a64fd2ab907217e47778da63fad0341cf76e8a16bccfd52e148')))
    store.append_observation(task, dict(obs_id=check_id, kind=node_check.KIND, values=dict(values,
        format='factory.node-check/3', entry=entry, kind='evidence', state='finished', passed=True, request_seq=1,
        outcome='pass', reason='passed', decided_by='host', found=refs, refs=refs)))
    graph = update(store, task, node_id='inspect', state='done', evidence_ids=[check_id])
    assert taskgraph.from_records(store.dump(task)) == graph
    assert node_check.NodeChecks(store).status(task, 'inspect')['outputs']['result']['latest']['check_id'] == key[:32]
    taskgraph.operator_patch(store, task, 'reopen', 'inspect', 'verify again')
    result = node_check.NodeChecks(store).start(task, 'inspect', refs=refs, background=False)
    assert result['check_id'] == key[:32] and result['obs_id'] == 'node-check:inspect:result:2:8153229e'
    assert node_check.requests_for(store, task, {'node_id': 'inspect'}, 'result')[-1]['obs_id'] == 'node-check-request:inspect:result:2'
